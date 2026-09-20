from collections.abc import Iterable
import hashlib
import re

from app.config import settings
from app.services.voyage import get_embeddings

DOCUMENT_NAMESPACE = ""  # Preserve searches against existing document vectors.


def update_context_mappings(sid: str, mappings: list[dict]) -> None:
    """T4 boundary: update document scopes before evidence retrieval.

    Each mapping contains doc_id, cluster_id, persona_id and context_id.
    Implementations must resolve document IDs to indexed vectors, preserve other
    metadata, and return only when all mappings are visible to scoped searches.
    Missing documents or unsuccessful updates must raise, never silently succeed.
    """
    raise NotImplementedError('T4 document-context metadata updates are unavailable')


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
