import re

from app.services.s3 import load_data, load_json
from app.services.voyage import get_embeddings
from app.services import pinecone_svc
from app.jobs.manager import job_manager
from app.utils.text import get_text


def _sync_known_insights(index, insights: list[dict]) -> int:
    """Upsert before removing stale IDs; failures leave an incomplete marker.

    This is not an atomic replacement. Serialize writers for each session and
    only rank after completion; Pinecone visibility can lag acknowledged writes.
    Even after marker/count agree, edits under the same IDs may still score
    against old text/vectors. CHANGE-005 accepts this delay; do not add per-query
    vector reads to prove freshness because of their round-trip cost.
    """
    pinecone_svc.mark_known_baseline(index, "incomplete")
    old_ids = pinecone_svc.known_ids(index)
    vectors = []
    for i in range(0, len(insights), 50):
        batch = insights[i:i + 50]
        embeddings = get_embeddings([item["text"] for item in batch])
        if len(embeddings) != len(batch) or any(not any(v != 0 for v in emb) for emb in embeddings):
            raise ValueError("known_insights embedding failed")
        vectors.extend({"id": item["id"], "values": emb,
                        "metadata": {"text": item["text"]}}
                       for item, emb in zip(batch, embeddings))
    for i in range(0, len(vectors), 50):
        index.upsert(vectors=vectors[i:i + 50], namespace=pinecone_svc.KNOWN_NAMESPACE)
    stale = sorted(old_ids - {v["id"] for v in vectors})
    for i in range(0, len(stale), 1000):
        index.delete(ids=stale[i:i + 1000], namespace=pinecone_svc.KNOWN_NAMESPACE)
    pinecone_svc.mark_known_baseline(index, "complete", len(vectors))
    return len(vectors)


def run_embedding(config: dict) -> None:
    """STEP 05: embed documents and the session's known-insight baseline."""
    sid = config.get("sid", "s0")
    job_manager.set("embed", sid, {"status": "running", "progress": 0, "phase": "loading"})

    try:
        data = load_data(f"classified/{sid}/relevant_")
        if not data:
            data = load_data(f"preprocessed/{sid}/")
        session = load_json(f"sessions/{sid}/session.json")
        has_declaration = session is not None and "known_insights" in session
        insights = session["known_insights"] if has_declaration else []
        skipped = {"known_insights_skipped": "session_unreadable"} if session is None else {}
        if not data and not has_declaration:
            job_manager.set("embed", sid, {"status": "error", "error": "no data", **skipped})
            return

        index = pinecone_svc.get_index(sid, create=True)
        valid = [d for d in data if isinstance(d.get("doc_id"), str) and d["doc_id"].strip()]
        skipped_missing = len(data) - len(valid)
        embedded = skipped_zero = 0
        job_manager.update("embed", sid, progress=20, phase="embedding",
                           skipped_missing_doc_id=skipped_missing)
        for i in range(0, len(valid), 50):
            batch = valid[i:i + 50]
            embeddings = get_embeddings([get_text(d) for d in batch])
            if len(embeddings) != len(batch):
                raise ValueError("document embedding count mismatch")
            vectors = []
            for d, emb in zip(batch, embeddings):
                if not any(v != 0.0 for v in emb):
                    skipped_zero += 1
                    continue
                # Only facts available at STEP 05. STEP 07/08 derived keys are
                # added later through update_doc_metadata, never null placeholders.
                metadata = {
                    "doc_id": d["doc_id"],
                    "title": (d.get("title") or "")[:200],
                    "desc": (d.get("desc") or "")[:500],
                    "kw": d.get("kw") or "",
                    "cafe": d.get("cafe") or "",
                    "cluster": d.get("cluster") if d.get("cluster") is not None else -1,
                    "date": d.get("date") or "",
                    "author_hash": d.get("author_hash"),
                }
                vectors.append({"id": d["doc_id"], "values": emb,
                                "metadata": {k: v for k, v in metadata.items() if v is not None}})
            if vectors:
                index.upsert(vectors=vectors, namespace=pinecone_svc.DOCUMENT_NAMESPACE)
            embedded += len(vectors)
            job_manager.update("embed", sid, progress=20 + int(70 * (i + len(batch)) / len(valid)))

        # Only after every document upsert succeeded; keep unrelated doc_* IDs.
        if embedded:
            legacy = [item.id for page in index.list(prefix="doc_", namespace=pinecone_svc.DOCUMENT_NAMESPACE)
                      for item in page if re.fullmatch(r"doc_\d+", item.id)]
            for i in range(0, len(legacy), 1000):
                index.delete(ids=legacy[i:i + 1000], namespace=pinecone_svc.DOCUMENT_NAMESPACE)

        known_result = ({"known_insights_embedded": _sync_known_insights(index, insights)}
                        if has_declaration else skipped)
        job_manager.set("embed", sid, {
            "status": "done", "progress": 100, "total": len(data),
            "index": pinecone_svc.index_name_for(sid), "embedded": embedded,
            "skipped_missing_doc_id": skipped_missing, "skipped_zero_vector": skipped_zero,
            **known_result,
        })
    except Exception as e:
        job_manager.update("embed", sid, status="error", error=str(e))
