"""Persisted data: the local persisted tables, orphans, dropping and compacting
(Meta → Persisted data). See app.services.persist_service."""
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from app.auth.access import access
from app.auth.permissions import needs
from app.services import persist_service

router = APIRouter()


@router.get("/tables")
async def tables():
    out, a = await run_in_threadpool(persist_service.list_tables), access()
    if a.limited:
        who = await run_in_threadpool(persist_service.projects_by_table)
        out["tables"] = [t for t in out["tables"] if a.sees(who.get(t["name"], ()))]
        for t in out["tables"]:
            t["writers"] = [w for w in t["writers"] if a.can("projects.view", project=w["project_id"])]
    return out


class DropIn(BaseModel):
    tables: list[str]


@router.post("/drop")
@needs("projects.edit")
async def drop(body: DropIn):
    for t in body.tables:
        if not access().sees(persist_service.projects_of(t), "projects.edit"):
            raise HTTPException(403, f"You can't drop '{t}': it belongs to a project you can't edit.")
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
