"""Starting runs by hand: from the UI (Run) and from agents (the MCP server).
Scheduled runs have their own path (app.scheduler), with retries and alerts."""
from __future__ import annotations

import json
import logging
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import delete, select

from app.core.ws_manager import ws_manager
from app.services import run_output

log = logging.getLogger("sfs.runs")

KEEP_LOGS = 50                        # run logs kept per flow


async def connection_maps() -> dict:
    """Per-connection maps for a run. A connection with unusable credentials
    only breaks the nodes that use it."""
    from app.core.database import AsyncSessionLocal
    from app.services import connection_service as cs
    async with AsyncSessionLocal() as db:
        return cs.limit_maps(cs.connection_maps(await cs.list_connections(db)))


async def run(project_id: str, flow: dict, maps: dict, *, actor: str = "user", run_id: str | None = None,
              start_from_node: str | None = None, resume_from_node: str | None = None,
              only_nodes: set[str] | None = None) -> dict:
    """Run a flow and record it. Returns {run_id, status, error, duration_ms,
    results, output}. Failures are in the result, never raised."""
    from app.auth import audit
    from app.auth.access import access
    from app.core.database import AsyncSessionLocal
    from app.engine.executor import execute_flow
    from app.models.run_history import RunHistory
    from app.models.run_log import RunLog

    run_id = run_id or str(uuid.uuid4())
    me = access().principal
    agent = actor.removeprefix("agent:") if actor.startswith("agent:") else None
    by = f"{agent} for {me.name}" if agent and me.login else agent or me.name
    async with AsyncSessionLocal() as db:
        db.add(RunHistory(id=run_id, project_id=project_id, flow_id=flow["id"], flow_name=flow.get("name"),
                          trigger="agent" if agent else "manual", status="running",
                          started_by=by[:255], started_by_id=me.id))
        await db.commit()
    await ws_manager.broadcast(flow["id"], {"type": "run_started", "actor": actor, "run_id": run_id})

    t0, results, err = time.perf_counter(), [], None
    with run_output.capturing() as output:
        try:
            results = await execute_flow(
                project_id=project_id, flow=flow, connection_urls=maps["urls"], variables={},
                start_from_node=start_from_node, resume_from_node=resume_from_node, only_nodes=only_nodes,
                storage_options=maps["storage"], connection_dialects=maps["dialects"],
                connection_cargs=maps["cargs"], connection_write_options=maps["write_opts"])
        except Exception as e:                                # noqa: BLE001 — recorded, shown in run history
            err = str(e) or type(e).__name__

    statuses = [r.get("status") for r in results]
    status = ("error" if err or "error" in statuses else "cancelled" if "cancelled" in statuses
              else "stopped" if "stopped" in statuses else "ok")
    error = err or next((r.get("detail") for r in results if r.get("status") in ("error", "cancelled")), None)
    duration = round((time.perf_counter() - t0) * 1000)
    async with AsyncSessionLocal() as db:
        row = await db.get(RunHistory, run_id)
        if row:
            row.status, row.error, row.duration_ms = status, error, duration
            row.finished_at = datetime.now(UTC)
            row.nodes_ok, row.nodes_error = statuses.count("ok"), statuses.count("error")
        db.add(RunLog(run_id=run_id, flow_id=flow["id"], actor=actor,
                      results=json.dumps(results, default=str), output=json.dumps(output)))
        await db.commit()
        old = (await db.execute(select(RunLog.run_id).where(RunLog.flow_id == flow["id"])
                                .order_by(RunLog.created_at.desc()).offset(KEEP_LOGS))).scalars().all()
        if old:
            await db.execute(delete(RunLog).where(RunLog.run_id.in_(old)))
            await db.commit()
    audit.event("run.finished", principal=me, ok=status in ("ok", "stopped"), project=project_id,
                target=flow.get("name") or flow["id"],
                detail={"status": status, "run_id": run_id, "flow_id": flow["id"], **({"agent": agent} if agent else {})})
    return {"run_id": run_id, "status": status, "error": error, "duration_ms": duration,
            "results": results, "output": output}


def nodes_to_run(project_id: str, flow: dict, node_id: str) -> tuple[set[str], list[str]]:
    """What running one node takes: the node, and the upstream nodes whose
    stored output is missing or older than their last change. Returns (nodes to
    run, upstream nodes whose stored output is reused)."""
    from app.core.frame_cache import frame_path, has_frame
    from app.engine.executor import parents_of
    from app.services import flow_ops
    changed = flow_ops.changed_at(project_id, flow["id"])
    stale: dict[str, bool] = {}

    def is_stale(nid: str, path: tuple = ()) -> bool:
        if nid in path:
            raise ValueError("The flow has a cycle.")
        if nid not in stale:
            up = [is_stale(p, (*path, nid)) for p in parents_of(nid, flow.get("edges", []))]
            stale[nid] = any(up) or not has_frame(project_id, nid) \
                or Path(frame_path(project_id, nid)).stat().st_mtime < changed.get(nid, 0)
        return stale[nid]

    is_stale(node_id)
    run_these = {n for n, s in stale.items() if s} | {node_id}
    return run_these, sorted(set(stale) - run_these)


def output_state(project_id: str, flow: dict, node_id: str) -> str:
    """'none', 'current' or 'outdated' (the node or something before it
    changed since)."""
    from app.core.frame_cache import has_frame
    if not has_frame(project_id, node_id):
        return "none"
    from app.core.frame_cache import frame_path
    from app.engine.executor import parents_of
    from app.services import flow_ops
    changed, seen, todo = flow_ops.changed_at(project_id, flow["id"]), set(), [node_id]
    made = Path(frame_path(project_id, node_id)).stat().st_mtime
    while todo:
        n = todo.pop()
        if n in seen:
            continue
        seen.add(n)
        if changed.get(n, 0) > made:
            return "outdated"
        todo += parents_of(n, flow.get("edges", []))
    return "current"
