from collections.abc import Iterable
import hashlib
import re

from app.config import settings
from app.services.voyage import get_embeddings

DOCUMENT_NAMESPACE = ""  # Preserve searches against existing document vectors.
KNOWN_NAMESPACE = "known_insights"
KNOWN_STATE_NAMESPACE = "known_insights_state"
KNOWN_STATE_ID = "baseline"


def index_name_for(sid: str) -> str:
    normalized = re.sub(r"[^a-z0-9-]", "-", sid.lower()).strip("-") or "session"
    name = f"cx-{normalized}"
    if normalized != sid or len(name) > 45:
        return f"{name[:36].rstrip('-')}-{hashlib.sha256(sid.encode()).hexdigest()[:8]}"
    return name


def known_ids(index) -> set[str]:
    return {id for page in index.list(prefix="", namespace=KNOWN_NAMESPACE) for id in page}


def mark_known_baseline(index, state: str, count: int = 0) -> None:
    # Separate namespace prevents this control vector from affecting similarities.
    # All indexes created here use 1024 dimensions.
    index.upsert(vectors=[{"id": KNOWN_STATE_ID, "values": [1.0] + [0.0] * 1023,
                           "metadata": {"state": state, "count": count}}],
                 namespace=KNOWN_STATE_NAMESPACE)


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


def search_similar(
    sid: str, query: str, top_k: int = 10, *,
    cluster_id: str | None = None, persona_id: str | None = None,
    context_id: str | None = None,
) -> list[dict]:
    """Search documents; optional equality filters are ANDed by Pinecone."""
    try:
        index = get_index(sid)
        if index is None:
            return []
        query_emb = get_embeddings([query])[0]
        filters = {key: {"$eq": value} for key, value in {
            "cluster_id": cluster_id, "persona_id": persona_id,
            "context_id": context_id,
        }.items() if value is not None}
        kwargs = {"filter": filters} if filters else {}
        results = index.query(
            vector=query_emb, top_k=top_k, include_metadata=True,
            namespace=DOCUMENT_NAMESPACE, **kwargs,
        )
        return [{"score": m.score, **m.metadata} for m in results.matches]
    except Exception as e:
        print(f"Search error: {e}")
        return []


def max_sim_to_known(doc_vector: list[float], sid: str) -> float:
    """Maximum cosine against known insights, clipped to [0, 1].

    Only a completed empty declaration returns zero without querying. Missing
    or incomplete state fails closed. Ranking itself belongs to STEP 09.
    """
    index = get_index(sid)
    if index is None:
        raise ValueError(f"Pinecone index not found for {sid}")
    marker = index.fetch(ids=[KNOWN_STATE_ID], namespace=KNOWN_STATE_NAMESPACE)["vectors"].get(KNOWN_STATE_ID)
    metadata = marker["metadata"] if marker else {}
    count = metadata.get("count")
    if metadata.get("state") != "complete" or not isinstance(count, (int, float)) or count < 0:
        raise ValueError("Known insight baseline is missing or incomplete")
    if len(known_ids(index)) != count:
        raise ValueError("Known insight baseline count mismatch")
    if count == 0:
        return 0.0
    results = index.query(vector=doc_vector, top_k=1, namespace=KNOWN_NAMESPACE)
    if not results.matches:
        raise ValueError("Known insight baseline query returned no matches")
    return max(0.0, min(1.0, float(results.matches[0].score)))
