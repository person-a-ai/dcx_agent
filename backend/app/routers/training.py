import threading
from fastapi import APIRouter, Depends, HTTPException, Request

from app.services.training import train_models
from app.jobs.manager import job_manager
from app.models.schemas import TrainRequest

router = APIRouter()


async def _reject_threshold_override(request: Request) -> None:
    # TrainRequest ignores extra fields; reject this one explicitly before a job
    # starts so callers cannot mistake an ignored override for an applied one.
    body = await request.json() if await request.body() else {}
    if "escalate_threshold" in request.query_params or (
        isinstance(body, dict) and "escalate_threshold" in body
    ):
        raise HTTPException(status_code=422, detail="escalate_threshold is derived from alpha")


@router.post("/train", dependencies=[Depends(_reject_threshold_override)])
def start_train(req: TrainRequest):
    sid = req.sid
    config = req.model_dump()
    job_manager.set("train", sid, {"status": "running", "phase": "init", "progress": 0})
    threading.Thread(target=lambda: train_models(config), daemon=True).start()
    return {"sid": sid, "status": "started"}


@router.get("/train-status/{sid}")
def get_train_status(sid: str):
    return job_manager.get("train", sid)
