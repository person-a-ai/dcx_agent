from collections.abc import Callable, Iterable
from dataclasses import dataclass
import hashlib
import re
import time
from typing import Any

from app.config import settings
from app.services.voyage import get_embeddings

DOCUMENT_NAMESPACE = ""  # Preserve searches against existing document vectors.
KNOWN_NAMESPACE = "known_insights"
KNOWN_STATE_NAMESPACE = "known_insights_state"
KNOWN_STATE_ID = "baseline"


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


def known_ids(index) -> set[str]:
    return {item.id for page in index.list(prefix="", namespace=KNOWN_NAMESPACE) for item in page}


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


@dataclass(frozen=True)
class ValidatedKnownBaseline:
    index: Any
    count: int


def validate_known_baseline(
    sid: str, *, retries: int = 3, retry_interval: float = 0.1,
    sleep: Callable[[float], None] | None = None,
) -> ValidatedKnownBaseline:
    """Validate once before a STEP 09 query loop; reuse the returned handle.

    Retry count visibility mismatches (including declared zero) three times by
    default. Inject sleep to avoid real waits in tests. SDK errors propagate.
    This is not a snapshot: serialize session writers through the query loop
    and validate again after any baseline replacement.
    """
    if retries < 0 or retry_interval < 0:
        raise ValueError("retry settings must be nonnegative")
    wait = time.sleep if sleep is None else sleep
    index = get_index(sid)
    if index is None:
        raise ValueError(f"Pinecone index not found for {sid}")
    marker = index.fetch(ids=[KNOWN_STATE_ID], namespace=KNOWN_STATE_NAMESPACE)["vectors"].get(KNOWN_STATE_ID)
    metadata = marker["metadata"] if marker else {}
    count = metadata.get("count")
    if metadata.get("state") != "complete" or not isinstance(count, (int, float)) or count < 0:
        raise ValueError("Known insight baseline is missing or incomplete")
    for attempt in range(retries + 1):
        if len(known_ids(index)) == count:
            return ValidatedKnownBaseline(index=index, count=int(count))
        if attempt < retries:
            wait(retry_interval)
    raise ValueError("Known insight baseline count mismatch")


def query_known_similarity(doc_vector: list[float], baseline: ValidatedKnownBaseline) -> float:
    """Query a validated baseline without client creation or validation reads."""
    if baseline.count == 0:
        return 0.0
    results = baseline.index.query(vector=doc_vector, top_k=1, namespace=KNOWN_NAMESPACE)
    if not results.matches:
        raise ValueError("Known insight baseline query returned no matches")
    return max(0.0, min(1.0, float(results.matches[0].score)))


def max_sim_to_known(doc_vector: list[float], sid: str) -> float:
    """Validate and return maximum cosine clipped to [0, 1]; STEP 09 ranks.

    Only a completed empty declaration returns zero without querying. Missing
    or incomplete state fails closed. Pinecone search visibility can lag writes:
    changing text under the same IDs can score against the OLD baseline even
    when marker and count agree. CHANGE-005 accepts this; per-query vector reads
    are deliberately excluded because of their round-trip cost.
    """
    return query_known_similarity(doc_vector, validate_known_baseline(sid))
