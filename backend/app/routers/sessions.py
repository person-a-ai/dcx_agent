import json
import re
from fastapi import APIRouter

from app.services.s3 import save_json, load_json, list_prefixes, delete_object
from app.jobs.manager import job_manager
from app.models.schemas import SessionSaveRequest

router = APIRouter()


def _normalize_known_insights(data: dict, previous: dict) -> tuple[dict, list[dict]]:
    if "known_insights" not in data:
        return data, []

    warnings = []
    incoming = data["known_insights"]
    if not isinstance(incoming, list):
        warnings.append({"code": "known_insights_invalid_type"})
        incoming = []

    existing = previous.get("known_insights", [])
    if not isinstance(existing, list):
        existing = []
    # Persist the high-water mark across deletions. bool is not a valid counter.
    saved_seq = previous.get("known_insights_seq")
    maximum = max(0, saved_seq) if type(saved_seq) is int else 0
    # Reserve every supplied ID before assigning any missing IDs, including
    # IDs from legacy sessions that do not yet have a persisted counter.
    for item in [*existing, *incoming]:
        identifier = item.get("id") if isinstance(item, dict) else None
        if isinstance(identifier, str) and re.fullmatch(r"ki_[0-9]+", identifier):
            maximum = max(maximum, int(identifier[3:]))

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
        if not isinstance(row.get("id"), str):
            maximum += 1
            row["id"] = f"ki_{maximum:02d}"
        if row["id"] in seen_ids:
            warnings.append({"code": "known_insight_duplicate_id", "index": index, "id": row["id"]})
        seen_ids.add(row["id"])
        normalized.append(row)

    count = len(normalized)
    if not 5 <= count <= 10:
        warnings.append({"code": "known_insights_out_of_range", "count": count, "expected": [5, 10]})
    return {**data, "known_insights": normalized, "known_insights_seq": maximum}, warnings


@router.post("/save-session")
def save_session(req: SessionSaveRequest):
    warnings = []
    try:
        key = f"sessions/{req.sid}/session.json"
        previous = load_json(key) if "known_insights" in req.data else None
        data, warnings = _normalize_known_insights(
            req.data, previous if isinstance(previous, dict) else {}
        )
        save_json(key, data)
        return {"status": "saved", "warnings": warnings}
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
            if d:
                sessions.append({"sid": sid, "bk": d.get("bk", ""), "step": d.get("step", "")})
            else:
                sessions.append({"sid": sid, "bk": "", "step": ""})
        return {
            "status": "ok",
            "sessions": sorted(sessions, key=lambda x: x["sid"], reverse=True)[:20],
        }
    except Exception:
        return {"status": "error", "sessions": []}


@router.delete("/delete-session/{sid}")
def delete_session(sid: str):
    try:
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
