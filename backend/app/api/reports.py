"""Published reports: listing with writers, orphans and stale ones, changing
their folder and description, dropping and compacting (Meta → Reports).
See app.services.report_service."""
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from app.auth.access import access
from app.auth.permissions import needs
from app.services import report_service

router = APIRouter()


@router.get("/")
async def reports():
    out, a = await run_in_threadpool(report_service.list_reports), access()
    if a.limited:
        known = await run_in_threadpool(report_service.projects_by_report)
        mine = {n for n, ps in known.items() if a.sees(ps)}
        out["reports"] = [r for r in out["reports"] if r["name"] in mine or r["name"] not in known and a.sees(())]
        for r in out["reports"]:
            r["writers"] = [w for w in r["writers"] if a.can("projects.view", project=w["project_id"])]
    return out


@router.get("/visible")
async def visible():
    """For the report viewer, which reads the reports file itself: what this
    person may see. all: no limit. others: whether reports of no known project
    are included. edit: whether they may change any."""
    a = access()
    edit = a.can("projects.edit")
    if not a.limited:
        return {"all": True, "names": [], "hidden": [], "others": True, "edit": edit}
    who = await run_in_threadpool(report_service.projects_by_report)
    return {"all": False, "names": sorted(r for r, ps in who.items() if a.sees(ps)),
            "hidden": sorted(r for r, ps in who.items() if not a.sees(ps)), "others": a.sees(()), "edit": edit}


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
    out, a = await run_in_threadpool(report_store.list_drafts), access()
    if a.limited:
        who = await run_in_threadpool(report_service.projects_by_report)
        out = [d for d in out if a.sees(who.get(d["name"], ()), "projects.edit")]
    return {"drafts": out}


@router.put("/drafts/{name}")
@needs("projects.edit")
async def put_draft(name: str, body: DraftIn):
    """Create or replace a report's draft; a new name makes a live report
    once published. Nothing changes in the viewer until it's published."""
    await run_in_threadpool(report_service.check_may_edit, name)
    from app.core import report_store
    return await run_in_threadpool(lambda: report_store.write_draft(name, **body.model_dump()))


@router.post("/drafts/{name}/publish")
@needs("projects.edit")
async def publish_draft(name: str):
    await run_in_threadpool(report_service.check_may_edit, name)
    out = await run_in_threadpool(report_service.publish_draft, name)
    if out is None:
        raise HTTPException(404, "No draft for this report")
    return out


@router.delete("/drafts/{name}")
@needs("projects.edit")
async def discard_draft(name: str):
    await run_in_threadpool(report_service.check_may_edit, name)
    from app.core import report_store
    if not await run_in_threadpool(report_store.discard_draft, name):
        raise HTTPException(404, "No draft for this report")
    return {"ok": True}


class DropIn(BaseModel):
    reports: list[str]


@router.post("/drop")
@needs("projects.edit")
async def drop(body: DropIn):
    for name in body.reports:
        await run_in_threadpool(report_service.check_may_edit, name)
    return await run_in_threadpool(report_service.drop, body.reports)


class MetaIn(BaseModel):
    title: str | None = None
    folder: str | None = None
    description: str | None = None
    tags: list[str] | None = None


@router.patch("/{name}")
@needs("projects.edit")
async def update(name: str, body: MetaIn):
    """Change what the viewer shows about a report. A value the Report node
    sets replaces it at the node's next run; a blank on the node keeps it."""
    await run_in_threadpool(report_service.check_may_edit, name)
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
