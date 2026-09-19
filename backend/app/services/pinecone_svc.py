from collections.abc import Callable, Iterable
from dataclasses import dataclass
import hashlib
import logging
import re
import time
from typing import Any

from app.config import settings
from app.services.voyage import get_embeddings

DOCUMENT_NAMESPACE = ""  # Preserve searches against existing document vectors.
KNOWN_NAMESPACE = "known_insights"
KNOWN_STATE_NAMESPACE = "known_insights_state"
KNOWN_STATE_ID = "baseline"
KNOWN_ALLOCATION_ID = "generation_allocator"


def index_name_for(sid: str) -> str:
    """Preserve lossless names; isolate lossy names with a hash prefix.

    CHANGE-005 migration: sessions with changed names (uppercase, underscores,
    or >42 characters) must re-embed under the new name; manually retire the old
    index. Baselines without a marker require STEP 05 again. Legacy doc_N vectors
    are cleaned automatically by STEP 05 after successful document upserts.
    """
    normalized = re.sub(r"[^a-z0-9-]", "-", sid.lower()).strip("-") or "session"
    name = f"cx-{normalized}"
    if normalized != sid or len(name) > 45:
        return f"cxh-{hashlib.sha256(sid.encode()).hexdigest()[:8]}-{normalized[:32].rstrip('-')}"
    return name


def known_namespace(generation: int) -> str:
    return f"known_insights_v{generation}"


def known_ids(index, generation: int) -> set[str]:
    return {item.id for page in index.list(prefix="", namespace=known_namespace(generation))
            for item in page}


def read_known_marker(index, marker_id: str = KNOWN_STATE_ID) -> dict:
    marker = index.fetch(ids=[marker_id], namespace=KNOWN_STATE_NAMESPACE)["vectors"].get(marker_id)
    return dict(marker["metadata"] or {}) if marker else {}


def _write_known_marker(index, metadata: dict, marker_id: str = KNOWN_STATE_ID) -> None:
    index.upsert(vectors=[{"id": marker_id, "values": [1.0] + [0.0] * 1023,
                           "metadata": metadata}], namespace=KNOWN_STATE_NAMESPACE)


def reserve_known_generation(index) -> int:
    """Serialize session writers. Reserve before writes, keeping the active pointer.

    A separate allocator record preserves the high-water mark across failed
    attempts without rewriting the active pointer. Stats also protect migrations with orphan generations.
    Pinecone has no CAS: this is not a concurrent-writer lock. Writers must wait
    for their predecessor's marker visibility before starting another attempt.
    """
    metadata = read_known_marker(index)
    allocation = read_known_marker(index, KNOWN_ALLOCATION_ID)
    generations = [int(allocation.get("allocated_generation", 0)),
                   int(metadata.get("generation", 0))]
    for namespace in index.describe_index_stats()["namespaces"]:
        match = re.fullmatch(r"known_insights_v(\d+)", namespace)
        if match:
            generations.append(int(match[1]))
    generation = max(generations) + 1
    _write_known_marker(index, {"allocated_generation": generation}, KNOWN_ALLOCATION_ID)
    return generation


def mark_known_baseline(index, state: str, count: int = 0, *,
                        generation: int, ids: list[str]) -> None:
    # Control vector is isolated from similarity queries. IDs are small (5–10).
    _write_known_marker(index, {"state": state, "count": count, "ids": ids,
                               "generation": generation})


def cleanup_known_generations(index, active_generation: int) -> None:
    """Best effort after publication; retry remaining namespaces on each run."""
    try:
        namespaces = index.describe_index_stats()["namespaces"]
    except Exception:
        logging.getLogger(__name__).warning("Known baseline cleanup listing failed", exc_info=True)
        return
    for namespace in namespaces:
        match = re.fullmatch(r"known_insights_v(\d+)", namespace)
        if namespace == KNOWN_NAMESPACE or (match and int(match[1]) != active_generation):
            try:
                index.delete(delete_all=True, namespace=namespace)
            except Exception:
                logging.getLogger(__name__).warning("Known baseline cleanup failed: %s", namespace,
                                                    exc_info=True)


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


@dataclass(frozen=True)
class ValidatedKnownBaseline:
    index: Any
    count: int
    generation: int


def _complete_marker(index) -> tuple[int, frozenset[str]]:
    metadata = read_known_marker(index)
    generation, count, ids = (metadata.get(key) for key in ("generation", "count", "ids"))
    # Pinecone numeric metadata is returned as floats as well as ints.
    def integer(value):
        return (type(value) in (int, float) and value >= 0 and value == int(value))
    if (metadata.get("state") != "complete" or not integer(generation) or generation < 1
            or not integer(count) or not isinstance(ids, list)
            or any(not isinstance(id, str) for id in ids)
            or len(set(ids)) != len(ids) or len(ids) != count):
        raise ValueError("Known insight baseline is missing or incomplete")
    return int(generation), frozenset(ids)


def validate_known_baseline(
    sid: str, *, retries: int = 3, retry_interval: float = 0.1,
    sleep: Callable[[float], None] | None = None,
) -> ValidatedKnownBaseline:
    """Validate exact membership, retrying only same-generation list visibility.

    Retries are a convenience for newly written IDs, never a cleanup mechanism.
    Legacy markers without generation/IDs require STEP 05 again.
    """
    if retries < 0 or retry_interval < 0:
        raise ValueError("retry settings must be nonnegative")
    wait = time.sleep if sleep is None else sleep
    index = get_index(sid)
    if index is None:
        raise ValueError(f"Pinecone index not found for {sid}")
    generation, ids = _complete_marker(index)
    for attempt in range(retries + 1):
        if known_ids(index, generation) == ids:
            if _complete_marker(index) != (generation, ids):
                raise ValueError("Known insight baseline generation changed during validation")
            return ValidatedKnownBaseline(index=index, count=len(ids), generation=generation)
        if attempt < retries:
            wait(retry_interval)
    raise ValueError("Known insight baseline ID set mismatch")


def query_known_similarity(doc_vector: list[float], baseline: ValidatedKnownBaseline) -> float:
    """Recheck the pointer even for empty handles; never query another generation."""
    def check_generation():
        generation, _ = _complete_marker(baseline.index)
        if generation != baseline.generation:
            raise ValueError("Known insight baseline generation changed; validate again")
    check_generation()
    if baseline.count == 0:
        return 0.0
    results = baseline.index.query(vector=doc_vector, top_k=1,
                                   namespace=known_namespace(baseline.generation))
    check_generation()
    if not results.matches:
        raise ValueError("Known insight baseline query returned no matches")
    return max(0.0, min(1.0, float(results.matches[0].score)))


def max_sim_to_known(doc_vector: list[float], sid: str) -> float:
    """Return max cosine clipped to [0, 1] for the active generation only.

    Same-generation query visibility can lag writes (CHANGE-005 decision 4).
    Pointer fetches detect observed transitions; Pinecone is eventually
    consistent, so they cannot promise immediate invalidation of a stale marker.
    """
    return query_known_similarity(doc_vector, validate_known_baseline(sid))
