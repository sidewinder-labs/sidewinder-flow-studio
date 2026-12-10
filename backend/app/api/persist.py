"""Persisted data: the local persisted tables, orphans, dropping and compacting
(Meta → Persisted data). See app.services.persist_service."""
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from app.auth.permissions import needs
from app.services import persist_service

router = APIRouter()


@router.get("/tables")
async def tables():
    return await run_in_threadpool(persist_service.list_tables)


class DropIn(BaseModel):
    tables: list[str]


@router.post("/drop")
async def drop(body: DropIn):
    return await run_in_threadpool(persist_service.drop, body.tables)


@router.post("/compact")
@needs("settings.admin")
async def compact():
    try:
        return await run_in_threadpool(persist_service.compact)
    except persist_service.Busy as exc:
        raise HTTPException(409, str(exc))
    except OSError as exc:
        raise HTTPException(507, str(exc))
