"""Published reports: listing with writers, orphans and stale ones, changing
their folder and description, dropping and compacting (Meta → Reports).
See app.services.report_service."""
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from app.auth.permissions import needs
from app.services import report_service

router = APIRouter()


@router.get("/")
async def reports():
    return await run_in_threadpool(report_service.list_reports)


class DropIn(BaseModel):
    reports: list[str]


@router.post("/drop")
async def drop(body: DropIn):
    return await run_in_threadpool(report_service.drop, body.reports)


class MetaIn(BaseModel):
    title: str | None = None
    folder: str | None = None
    description: str | None = None
    tags: list[str] | None = None


@router.patch("/{name}")
async def update(name: str, body: MetaIn):
    """Change what the viewer shows about a report. A value the Report node
    sets replaces it at the node's next run; a blank on the node keeps it."""
    fields = body.model_dump(exclude_unset=True)
    if not await run_in_threadpool(report_service.update_meta, name, fields):
        raise HTTPException(404, "No such report")
    return {"ok": True}


@router.post("/compact")
@needs("settings.admin")
async def compact():
    try:
        return await run_in_threadpool(report_service.compact)
    except report_service.Busy as exc:
        raise HTTPException(409, str(exc))
    except OSError as exc:
        raise HTTPException(507, str(exc))
