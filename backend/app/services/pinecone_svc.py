from collections.abc import Iterable
import hashlib
import re
import time

from app.config import settings
from app.services import known_baseline
from app.services.voyage import get_embeddings

DOCUMENT_NAMESPACE = ""  # Preserve searches against existing document vectors.
_SCOPE_KEYS = ("cluster_id", "persona_id", "context_id")
_MAPPING_VISIBILITY_ATTEMPTS = 10
_MAPPING_VISIBILITY_DELAY = 0.2


def update_context_mappings(sid: str, mappings: list[dict]) -> None:
    """T4 boundary: update document scopes before evidence retrieval.

    Each mapping contains doc_id, cluster_id, persona_id and context_id.
    Implementations must resolve document IDs to indexed vectors, preserve other
    metadata, and return only when all mappings are visible to scoped searches.
    Missing documents or unsuccessful updates must raise, never silently succeed.
    """
    patches = {}
    for mapping in mappings:
        for key in ("doc_id", *_SCOPE_KEYS):
            if not isinstance(mapping.get(key), str) or not mapping[key].strip():
                raise ValueError(f"{key} is required")
        doc_id = mapping["doc_id"]
        fields = {key: mapping[key] for key in ("doc_id", *_SCOPE_KEYS)}
        if doc_id in patches and patches[doc_id] != fields:
            raise ValueError(f"Conflicting context mappings for {doc_id}")
        patches[doc_id] = fields
    if not patches:
        return
    update_doc_metadata_batch(sid, patches.items())
    index = get_index(sid)
    if index is None:
        raise ValueError(f"Pinecone index not found for {sid}")
    # Fetch alone does not prove visibility in Pinecone's search index. Probe
    # each exact document + scope, avoiding top_k truncation of large scopes.
    ids = list(patches)
    vectors = {}
    for i in range(0, len(ids), 100):
        vectors.update(index.fetch(ids=ids[i:i + 100], namespace=DOCUMENT_NAMESPACE)["vectors"])
    missing = set(ids) - set(vectors)
    if missing:
        raise ValueError(f"Document vectors missing after metadata update: {sorted(missing)}")
    pending = set(ids)
    for attempt in range(_MAPPING_VISIBILITY_ATTEMPTS):
        for doc_id in sorted(pending):
            fields = patches[doc_id]
            result = index.query(
                vector=vectors[doc_id]["values"], top_k=1, include_metadata=True,
                namespace=DOCUMENT_NAMESPACE,
                filter={key: {"$eq": value} for key, value in fields.items()},
            )
            if any(m.id == doc_id and all((m.metadata or {}).get(k) == v
                                         for k, v in fields.items()) for m in result.matches):
                pending.remove(doc_id)
        if not pending:
            return
        if attempt + 1 < _MAPPING_VISIBILITY_ATTEMPTS:
            time.sleep(_MAPPING_VISIBILITY_DELAY)
    raise RuntimeError(f"Context mappings not visible to scoped searches: {sorted(pending)}")


def index_name_for(sid: str) -> str:
    """Preserve lossless names; isolate lossy names with a hash prefix.

    CHANGE-005 migration: sessions with changed names (uppercase, underscores,
    or >42 characters) must re-embed under the new name; manually retire the old
    index. Legacy doc_N vectors
    are cleaned automatically by STEP 05 after successful document upserts.
    """
    normalized = re.sub(r"[^a-z0-9-]", "-", sid.lower()).strip("-") or "session"
    name = f"cx-{normalized}"
    if normalized != sid or len(name) > 45:
        return f"cxh-{hashlib.sha256(sid.encode()).hexdigest()[:8]}-{normalized[:32].rstrip('-')}"
    return name


def get_index(sid: str, create: bool = False):
    """Client creation seam shared by embedding, metadata updates and retrieval."""
    from pinecone import Pinecone

    pc = Pinecone(api_key=settings.pinecone_api_key)
    name = index_name_for(sid)
    if name not in [idx.name for idx in pc.list_indexes()]:
        if not create:
            return None
        pc.create_index(
            name=name, dimension=1024, metric="cosine",
            spec={"serverless": {"cloud": "aws", "region": "us-east-1"}},
        )
    return pc.Index(name)


def update_doc_metadata(sid: str, doc_id: str, fields: dict) -> None:
    """STEP 07/08 patch: preserve vector values and all unspecified metadata.

    None values are omitted, not deletions. Missing indexes/errors propagate so
    callers cannot mistake a failed enrichment for success.
    """
    update_doc_metadata_batch(sid, [(doc_id, fields)])


def update_doc_metadata_batch(sid: str, updates: Iterable[tuple[str, dict]]) -> None:
    """Apply (doc_id, fields) patches; not atomic across documents."""
    patches = []
    for doc_id, fields in updates:
        if not isinstance(doc_id, str) or not doc_id.strip():
            raise ValueError("doc_id is required")
        if "doc_id" in fields and fields["doc_id"] != doc_id:
            raise ValueError("metadata doc_id must match vector id")
        patch = {key: value for key, value in fields.items() if value is not None}
        if patch:
            patches.append((doc_id, patch))
    if not patches:
        return
    index = get_index(sid)
    if index is None:
        raise ValueError(f"Pinecone index not found for {sid}")
    for doc_id, patch in patches:
        index.update(id=doc_id, set_metadata=patch, namespace=DOCUMENT_NAMESPACE)
    missing = set()
    ids = list(dict.fromkeys(doc_id for doc_id, _ in patches))
    for i in range(0, len(ids), 100):
        batch = ids[i:i + 100]
        fetched = index.fetch(ids=batch, namespace=DOCUMENT_NAMESPACE)["vectors"]
        missing.update(set(batch) - set(fetched))
    if missing:
        raise ValueError(f"Document vectors missing after metadata update: {sorted(missing)}")


def provisional_combo_rarities(hits: list[dict]) -> list[float]:
    """잠정: uncalibrated lexical rarity; requires empirical review before adoption.

    For each nonempty kw/title/desc token set, return 1 minus its mean
    Jaccard similarity to all other hits in this search result, clipped to
    [0, 1]. Singletons and empty token sets receive no bonus (0.0).
    """
    vocabularies = []
    for hit in hits:
        tokens = set()
        for key in ("kw", "title", "desc"):
            value = hit.get(key)
            parts = value if isinstance(value, list) else [value]
            for part in parts:
                if isinstance(part, str):
                    tokens.update(token for token in re.findall(r"[^\W_]+", part.lower())
                                  if len(token) > 1)
        vocabularies.append(tokens)
    rarities = []
    for i, tokens in enumerate(vocabularies):
        if len(hits) < 2 or not tokens:
            rarities.append(0.0)
            continue
        mean_similarity = sum(
            len(tokens & other) / len(tokens | other)
            for j, other in enumerate(vocabularies) if i != j
        ) / (len(hits) - 1)
        rarities.append(max(0.0, min(1.0, 1.0 - mean_similarity)))
    return rarities


def search_similar(
    sid: str, query: str, top_k: int = 10, *,
    cluster_id: str | None = None, persona_id: str | None = None,
    context_id: str | None = None, filters: dict[str, str] | None = None,
) -> list[dict]:
    """Search documents with ANDed equality filters.

    Nonempty ``filters`` opts into Lane B evidence retrieval: include document
    values, load one baseline snapshot and propagate failures. Legacy keyword
    scopes and unfiltered callers retain lightweight, best-effort retrieval.
    """
    scopes = {key: value for key, value in {
        "cluster_id": cluster_id, "persona_id": persona_id,
        "context_id": context_id,
    }.items() if value is not None}
    enriched = bool(filters)
    if filters is not None:
        for key, value in filters.items():
            if key not in _SCOPE_KEYS:
                raise ValueError(f"Unsupported scope filter: {key}")
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{key} must be a nonempty string")
            if key in scopes and scopes[key] != value:
                raise ValueError(f"Conflicting scope filter: {key}")
            scopes[key] = value
    try:
        index = get_index(sid)
        if index is None:
            if enriched:
                raise ValueError(f"Pinecone index not found for {sid}")
            return []
        baseline = known_baseline.load_known_baseline(sid) if enriched else None
        query_emb = get_embeddings([query])[0]
        kwargs = {"filter": {key: {"$eq": value} for key, value in scopes.items()}} if scopes else {}
        if enriched:
            kwargs["include_values"] = True
        results = index.query(
            vector=query_emb, top_k=top_k, include_metadata=True,
            namespace=DOCUMENT_NAMESPACE, **kwargs,
        )
        hits = []
        for match in results.matches:
            hit = {"score": match.score, **match.metadata}
            if baseline is not None:
                hit["max_sim_to_known"] = known_baseline.similarity_to_known(match.values, baseline)
            hits.append(hit)
        if enriched:
            # 잠정: no empirical basis yet; replace this isolated heuristic after review.
            for hit, rarity in zip(hits, provisional_combo_rarities(hits)):
                hit["combo_rarity"] = rarity
        return hits
    except Exception as e:
        if enriched:
            raise
        print(f"Search error: {e}")
        return []
