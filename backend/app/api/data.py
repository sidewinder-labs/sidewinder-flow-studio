"""SFS data for report code: sfs.read / sfs.sources in the report viewer.
See app.services.data_read. Reads need data.query, like Explore's queries."""
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.core.config import settings
from app.core.database import get_db
from app.services import data_read

router = APIRouter()


class ReadIn(BaseModel):
    connection: str | None = None
    table: str | None = None
    sql: str | None = None
    persisted: str | None = None
    project: str | None = None
    flow: str | None = None
    node: str | None = None
    report: str | None = None
    columns: list[str] | None = None
    limit: int | None = None


@router.post("/read")
async def read(body: ReadIn, db: AsyncSession = Depends(get_db)):
    """One source as an Arrow IPC stream. X-SFS-Truncated says the row cap
    (REPORTS_READ_ROW_CAP) or `limit` cut it."""
    from app.explore import live
    from app.explore.sources import QueryTimeout
    spec = body.model_dump(exclude_none=True)
    cap, timeout = settings.REPORTS_READ_ROW_CAP, settings.REPORTS_READ_TIMEOUT_S
    try:
        if body.connection:
            from app.api.explore import _engine
            eng, dialect = await _engine(db, body.connection)
            table = await run_in_threadpool(data_read.read_live, eng, dialect, spec, cap, timeout)
        else:
            table = await run_in_threadpool(data_read.read_cached, spec, cap, timeout)
    except data_read.SourceNotFound as exc:
        raise HTTPException(404, str(exc))
    except (data_read.BadSource, live.SourceError) as exc:
        raise HTTPException(400, str(exc))
    except QueryTimeout as exc:
        raise HTTPException(408, str(exc))
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(400, f"Could not read: {str(exc).strip().splitlines()[0][:500]}")
    data, truncated = data_read.to_ipc(table, cap, body.limit)
    return Response(data, media_type="application/vnd.apache.arrow.stream",
                    headers={"X-SFS-Truncated": "1" if truncated else "0", "X-SFS-Row-Cap": str(cap)})


@router.get("/sources")
async def sources(db: AsyncSession = Depends(get_db)):
    """What report code can read: connections (names and dialects only),
    persisted tables, node outputs and reports."""
    from app.api.explore import list_sources
    from app.services import report_service
    out = await list_sources(db)
    reports = await run_in_threadpool(report_service.list_reports)
    return {
        "connections": out["connections"],
        "persisted": out.get("persisted", []),
        "nodes": [{k: f[k] for k in ("project_id", "project", "flow", "node_id", "label", "rows", "columns")
                   if k in f} for f in out.get("frames", [])],
        "reports": [{"name": r["name"], "title": r["title"], "rows": r["rows"], "folder": r["folder"]}
                    for r in reports["reports"]],
    }
