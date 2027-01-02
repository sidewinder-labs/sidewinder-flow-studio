"""Execute API."""
from starlette.concurrency import run_in_threadpool
from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from typing import Any

from app.auth.access import access, everything_for, refusal, set_access
from app.auth.permissions import needs
from app.core.database import get_db
from app.core.frame_cache import load_frame_head, get_frame_meta, clear_flow_cache
from app.services.connection_service import limit_maps, list_connections

router = APIRouter()


# All per-connection maps come from connection_maps(), which isolates failures:
# a connection with unusable credentials no longer breaks flows that don't use it.

async def _maps(db: AsyncSession) -> dict:
    from app.services.connection_service import connection_maps
    return connection_maps(await list_connections(db))


async def _build_connection_urls(db: AsyncSession) -> dict[str, str]:
    return (await _maps(db))["urls"]





class RunRequest(BaseModel):
    project_id: str
    flow_id: str
    # Send the full current flow state from the frontend so we always
    # run the live canvas — not a potentially stale on-disk version.
    flow_state: dict[str, Any]
    start_from_node: str | None = None
    resume_from_node: str | None = None   # load persisted checkpoint, run descendants


@router.post("/run")
async def run_flow(
    body: RunRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    # A report's code published from the viewer beats a stale copy in the editor
    from app.services.report_service import keep_viewer_code
    me = access()
    if me.can("projects.edit", project=body.project_id):
        body.flow_state = keep_viewer_code(body.project_id, [body.flow_state])[0]
        body.flow_state["id"] = body.flow_id
    else:
        # May run but not edit: what the browser sends isn't theirs to decide,
        # the saved flow runs, with the connections it uses
        from app.services import project_service
        saved = (project_service.get_project(body.project_id) or {}).get("flows", [])
        flow = next((f for f in saved if f["id"] == body.flow_id), None)
        if flow is None:
            raise HTTPException(404, "This flow hasn't been saved yet, so only people who can edit it can run it.")
        body.flow_state = flow
        set_access(everything_for(me.principal))
    # Anything that fails before the background task starts must come back as
    # a readable message — otherwise the UI just sees an opaque 500.
    try:
        maps = limit_maps(await _maps(db))
    except Exception as exc:
        raise HTTPException(status_code=500,
                            detail=f"Could not prepare the run: {type(exc).__name__}: {exc}")

    # Recorded in the run history, with a log of what each node did
    import uuid
    from app.services import run_service
    run_id = str(uuid.uuid4())
    background_tasks.add_task(run_service.run, body.project_id, body.flow_state, maps, run_id=run_id, actor=me.actor,
                              start_from_node=body.start_from_node, resume_from_node=body.resume_from_node)
    return {"status": "started", "flow_id": body.flow_id, "run_id": run_id}


class CancelRequest(BaseModel):
    project_id: str
    flow_id: str


@router.post("/cancel")
def cancel_run(body: CancelRequest):
    """Stop a running flow: nothing more starts, DuckDB queries are interrupted,
    fast_write and streamed reads stop at their next batch. A pandas or Polars
    call already running finishes first (Python can't kill a thread)."""
    from app.engine import active_runs
    return {"cancelled": active_runs.cancel(body.project_id, body.flow_id)}


@router.get("/state/{project_id}/{flow_id}")
def flow_state_list(project_id: str, flow_id: str):
    """The values the flow keeps between runs (set_state in node code)."""
    from app.engine import flow_state
    return {"state": flow_state.listing(project_id, flow_id)}


@router.delete("/state/{project_id}/{flow_id}")
def flow_state_clear(project_id: str, flow_id: str, key: str | None = None):
    """Forget one saved value, or all of them: the next run starts from its defaults
    (e.g. an incremental load reloads everything)."""
    from app.engine import flow_state
    return {"removed": flow_state.clear(project_id, flow_id, key)}


class FlushPersistRequest(BaseModel):
    table_name: str
    target: str = "local"   # "local" or a connection name


@router.post("/flush-persist")
@needs("projects.edit")
async def flush_persist(body: FlushPersistRequest, db: AsyncSession = Depends(get_db)):
    from app.core import report_store
    if body.target == "local":
        from app.services import persist_service
        if not access().sees(persist_service.projects_of(body.table_name), "projects.edit"):
            raise HTTPException(403, refusal("projects.edit"))
        await run_in_threadpool(report_store.drop_persist, body.table_name)
    else:
        import sqlalchemy as sa
        access().require("connections.use", connection=body.target)
        urls = await _build_connection_urls(db)
        url = urls.get(body.target)
        if not url:
            raise HTTPException(404, f"Connection '{body.target}' not found")
        eng = sa.create_engine(url)
        tbl = report_store.sanitize_table(body.table_name)
        with eng.begin() as conn:
            conn.execute(sa.text(f'DROP TABLE IF EXISTS "{tbl}"'))
    return {"flushed": body.table_name}


@router.post("/clear-cache")
def clear_cache(project_id: str, flow_id: str):
    clear_flow_cache(project_id)
    return {"status": "cleared"}


@router.get("/frame/{project_id}/{node_id}")
def inspect_frame(project_id: str, node_id: str, limit: int = 500):
    meta = get_frame_meta(project_id, node_id)
    if not meta:
        raise HTTPException(404, "No cached frame for this node")
    try:
        # Only the rows shown: loading a whole 30M-row frame to show 500 is slow.
        df = load_frame_head(project_id, node_id, limit)
    except FileNotFoundError:
        raise HTTPException(404, "Frame not found")

    import json
    schema = [{"name": c, "dtype": str(df[c].dtype)} for c in df.columns]
    rows = json.loads(df.to_json(orient="records", date_format="iso"))
    return {"schema": schema, "rows": rows, "total": meta["rows"], "meta": meta}


@router.get("/running")
def running(project_id: str):
    """Flows of the project executing now, in this backend process. After a
    restart the browser asks, so a run that died with the old process stops
    showing as running."""
    from app.engine.active_runs import running_flows
    return {"flow_ids": sorted(running_flows(project_id))}


@router.get("/estimate/{project_id}")
def estimate(project_id: str, node_ids: str):
    """What a pandas node with these inputs would load (the node panel shows
    it before running): rows and memory per input, and the room left now."""
    from app.core import memory, memory_guard
    from app.core.frame_cache import pandas_estimate
    inputs = []
    for nid in [n for n in node_ids.split(",") if n]:
        e = pandas_estimate(project_id, nid)
        if e:
            inputs.append({"node_id": nid, **e})
    free, why = memory_guard.room()
    return {"inputs": inputs, "rows": sum(i["rows"] for i in inputs),
            "load_bytes": sum(i["load_bytes"] for i in inputs),
            "room": free, "room_why": why, "budget": memory_guard.budget_bytes(),
            "total": memory.total_bytes()}
