"""Unauthenticated administrative configuration; actor is self-reported."""
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, StrictStr

from app.services.registry import MissingSnapshot, registry

router = APIRouter(prefix='/api')


class EditRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    updates: dict[str, Any]
    actor: StrictStr | None = None


def _edit(resource: str, req: EditRequest):
    try:
        return registry.edit(resource, req.updates, req.actor)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get('/admin/constants')
def get_constants():
    return registry.constants()


@router.put('/admin/constants')
def put_constants(req: EditRequest):
    return _edit('constants', req)


@router.get('/admin/prompts')
def get_prompts():
    return registry.prompts()


@router.put('/admin/prompts')
def put_prompts(req: EditRequest):
    return _edit('prompts', req)


@router.get('/session/{sid}/registry')
def get_session_registry(sid: str):
    try:
        return registry.for_session(sid)
    except MissingSnapshot as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
