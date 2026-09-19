from collections.abc import Iterable

from app.config import settings
from app.services.voyage import get_embeddings

DOCUMENT_NAMESPACE = ""  # Preserve searches against existing document vectors.
KNOWN_NAMESPACE = "known_insights"


def index_name_for(sid: str) -> str:
    return f"cx-{sid.replace('_', '-').lower()}"[:45]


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

    Empty known namespaces return zero. Infrastructure errors propagate rather
    than silently disabling the penalty. Ranking itself belongs to STEP 09.
    """
    index = get_index(sid)
    if index is None:
        raise ValueError(f"Pinecone index not found for {sid}")
    results = index.query(vector=doc_vector, top_k=1, namespace=KNOWN_NAMESPACE)
    if not results.matches:
        return 0.0
    return max(0.0, min(1.0, float(results.matches[0].score)))
