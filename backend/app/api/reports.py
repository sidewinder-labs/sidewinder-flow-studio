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


@router.get("/viewer")
async def viewer():
    """Where the report viewer is and whether it's running, for the Reports
    button and Open report links. url is None when REPORTS_URL is blank: the
    browser uses its own host on `port`."""
    return await report_service.viewer_status()


# ── Drafts: changes made in the report viewer ────────────────────────────────

class DraftIn(BaseModel):
    code: str
    title: str | None = None
    folder: str | None = None
    description: str | None = None
    tags: list[str] | None = None
    note: str | None = None             # what changed and why (the assistant fills it in)


@router.get("/drafts")
async def drafts():
    from app.core import report_store
    return {"drafts": await run_in_threadpool(report_store.list_drafts)}


@router.put("/drafts/{name}")
async def put_draft(name: str, body: DraftIn):
    """Create or replace a report's draft; a new name makes a live report
    once published. Nothing changes in the viewer until it's published."""
    from app.core import report_store
    return await run_in_threadpool(lambda: report_store.write_draft(name, **body.model_dump()))


@router.post("/drafts/{name}/publish")
async def publish_draft(name: str):
    out = await run_in_threadpool(report_service.publish_draft, name)
    if out is None:
        raise HTTPException(404, "No draft for this report")
    return out


@router.delete("/drafts/{name}")
async def discard_draft(name: str):
    from app.core import report_store
    if not await run_in_threadpool(report_store.discard_draft, name):
        raise HTTPException(404, "No draft for this report")
    return {"ok": True}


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
