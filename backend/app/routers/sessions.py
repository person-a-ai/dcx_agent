import json
import logging
import secrets
from fastapi import APIRouter

from app.services.s3 import load_json, list_prefixes, delete_object
from app.services import s3
from app.services.registry import start_session
from app.jobs.manager import job_manager
from app.models.schemas import SessionSaveRequest

router = APIRouter()
logger = logging.getLogger(__name__)


def _normalize_known_insights(data: dict) -> tuple[dict, list[dict]]:
    if "known_insights" not in data:
        return data, []

    warnings = []
    incoming = data["known_insights"]
    if not isinstance(incoming, list):
        warnings.append({"code": "known_insights_invalid_type"})
        incoming = []

    # Uniqueness is guaranteed within this request and against existing items
    # when the client sends the full current list. Retired IDs and IDs across
    # requests are not tracked; their collision risk is accepted probabilistically
    # with 64-bit random IDs.
    # Reserve all nonblank client IDs up front, including those appearing after a row
    # that needs an ID, so the first supplied occurrence is always preserved.
    def valid_id(identifier):
        return (isinstance(identifier, str) and 1 <= len(identifier) <= 512
                and bool(identifier.strip()) and identifier.isascii() and "\x00" not in identifier)

    reserved_ids = {
        item["id"] for item in incoming
        if isinstance(item, dict) and valid_id(item.get("id"))
    }

    def allocate_id():
        for _ in range(1000):
            identifier = "ki_" + secrets.token_hex(8)
            if identifier not in reserved_ids:
                reserved_ids.add(identifier)
                return identifier
        raise RuntimeError("Unable to allocate known insight ID after 1000 attempts")

    normalized = []
    seen_ids = set()
    for index, item in enumerate(incoming):
        if not isinstance(item, dict) or not isinstance(item.get("text"), str):
            warnings.append({"code": "known_insight_invalid_item", "index": index})
            continue
        text = item["text"].strip()
        if not text:
            continue
        row = {**item, "text": text}
        if isinstance(row.get("id"), str) and not row["id"].isascii():
            warnings.append({"code": "known_insight_non_ascii_id", "index": index, "id": row["id"]})
            row["id"] = allocate_id()
        elif not valid_id(row.get("id")):
            if "id" in row:
                warnings.append({"code": "known_insight_invalid_id", "index": index, "id": row["id"]})
            row["id"] = allocate_id()
        elif row["id"] in seen_ids:
            warnings.append({"code": "known_insight_duplicate_id", "index": index, "id": row["id"]})
            row["id"] = allocate_id()
        seen_ids.add(row["id"])
        normalized.append(row)

    count = len(normalized)
    if not 5 <= count <= 10:
        warnings.append({"code": "known_insights_out_of_range", "count": count, "expected": [5, 10]})
    return {**data, "known_insights": normalized}, warnings


@router.post("/save-session")
def save_session(req: SessionSaveRequest):
    warnings = []
    try:
        key = f"sessions/{req.sid}/session.json"
        data, warnings = _normalize_known_insights(req.data)
        # Unknown body existence fails closed. Only new sessions depend on the
        # live registry; pinning must finish before their first body write.
        existing, version = s3.load_json_versioned(key)
        if existing is None:
            start_session(req.sid)
            expected = None
        else:
            expected = version
            # Sidecar diagnostics are best-effort: never block ongoing progress
            # or assign current settings to a legacy session.
            try:
                if s3.load_json_strict(f"sessions/{req.sid}/registry.json") is None:
                    warnings.append({"code": "registry_snapshot_missing"})
            except Exception:
                logger.exception("Unable to read registry snapshot for session %s", req.sid)
                warnings.append({"code": "registry_snapshot_unavailable"})
        s3.save_json_cas(key, data, expected)
        return {"status": "saved", "warnings": warnings}
    except s3.StorageConflict as e:
        return {"status": "error", "code": "storage_conflict", "error": str(e), "warnings": warnings}
    except Exception as e:
        return {"status": "error", "error": str(e), "warnings": warnings}


@router.get("/session/{sid}")
def get_session(sid: str):
    data = load_json(f"sessions/{sid}/session.json")
    if data:
        return {"status": "ok", "data": data}
    return {"status": "not_found", "data": None}


@router.get("/sessions")
def list_sessions():
    try:
        prefixes = list_prefixes("sessions/")
        sessions = []
        for p in prefixes:
            sid = p.replace("sessions/", "").rstrip("/")
            d = load_json(f"sessions/{sid}/session.json")
            if d is not None:
                sessions.append({"sid": sid, "bk": d.get("bk", ""), "step": d.get("step", "")})
        return {
            "status": "ok",
            "sessions": sorted(sessions, key=lambda x: x["sid"], reverse=True)[:20],
        }
    except Exception:
        return {"status": "error", "sessions": []}


@router.delete("/delete-session/{sid}")
def delete_session(sid: str):
    try:
        # Keep the snapshot reservation so an in-flight new save stays pinned
        # if DELETE runs between snapshot publication and body creation.
        # Recreating this SID intentionally inherits its original settings.
        delete_object(f"sessions/{sid}/session.json")
        return {"status": "ok"}
    except Exception as e:
        return {"status": "error", "error": str(e)}


@router.get("/pipeline-status/{sid}")
def pipeline_status(sid: str):
    result = {
        "session": None,
        "crawl": job_manager.get("crawl", sid),
        "preprocess": job_manager.get("preprocess", sid),
        "train": job_manager.get("train", sid),
        "cluster": job_manager.get("cluster", sid),
        "embed": job_manager.get("embed", sid),
        "persona": job_manager.get("persona", sid),
    }
    data = load_json(f"sessions/{sid}/session.json")
    if data:
        result["session"] = data
    return result
