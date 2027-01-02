"""The MCP tools, and serving them at /mcp.

A thin layer: tools check the caller's permission and call what the UI calls
(flow_ops, run_service, connection_service). Every answer has the data as
structured JSON, and as text: a one-line summary, then the same JSON for
clients that only read text."""
from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import math
import os
import uuid
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Annotated, Any, Literal

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ResourceError, ResourceNotFoundError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import Field

from app.mcp.endpoint import McpEndpoint
from app.mcp.instructions import INSTRUCTIONS, NAME
from app.mcp.writes import external_writes
from app.services import flow_ops, project_service, run_service

log = logging.getLogger("sfs.mcp")

MAX_PREVIEW_ROWS = 200
MAX_CELL_CHARS = 500
MAX_ERROR_CHARS = 3000
MAX_WAIT_S = 600
ENGINES = {"python": "pandas", "sql": "duckdb"}

FlowId = Annotated[str, Field(description="The flow's id, from list_flows or create_flow")]
NodeId = Annotated[str, Field(description="The node's id, from get_flow or add_node")]
Confirm = Annotated[bool, Field(description="Pass true only after the person agreed to this run")]


class Refused(Exception):
    """A tool's answer is an error the agent can act on."""

    def __init__(self, code: str, message: str, **extra):
        super().__init__(message)
        self.info = {"code": code, "message": message, **extra}


# ── Answers ──────────────────────────────────────────────────────────────────

def _ok(summary: str, data: dict) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=summary),
                                   TextContent(type="text", text=json.dumps(data, ensure_ascii=False, default=str))],
                          structured_content=json.loads(json.dumps(data, default=str)))


def _refusal(info: dict) -> CallToolResult:
    detail = {k: v for k, v in info.items() if k != "message"}
    return CallToolResult(is_error=True, structured_content=json.loads(json.dumps({"error": info}, default=str)),
                          content=[TextContent(type="text", text=info["message"]),
                                   TextContent(type="text", text=json.dumps(detail, ensure_ascii=False, default=str))])


async def _answer(ctx: Context, permission: str, work) -> CallToolResult:
    """Run a tool's work (a function of the actor) for a caller who may."""
    try:
        actor = await _caller(ctx, permission)
        out = work(actor)
        summary, data = await out if asyncio.iscoroutine(out) else out
        return _ok(summary, data)
    except Refused as exc:
        return _refusal(exc.info)
    except flow_ops.OpError as exc:
        return _refusal(exc.info)
    except Exception as exc:                                  # noqa: BLE001
        log.exception("An MCP tool failed")
        return _refusal({"code": "failed", "message": f"SFS couldn't do this: {type(exc).__name__}: {exc}"})


# ── Who is calling ───────────────────────────────────────────────────────────

async def _caller(ctx: Context, permission: str) -> str:
    """The actor for the operation log, agent:<client name>. Signed in as any
    request to SFS; each tool needs the permission its UI counterpart needs."""
    from app.auth.permissions import CATALOGUE
    from app.auth.providers import get_provider
    from app.auth.access import EVERY, Access, set_access
    from app.auth.permissions import SHARED
    provider = get_provider()
    principal = await provider.authenticate(ctx.request_context.request)
    if principal is None:
        raise Refused("signed_out", "This API token is no longer valid. Make a new one in SFS: Meta → Settings → Sign-in.")
    set_access(Access(principal, provider))                  # the tool checks the project it touches
    _permission.set(permission)
    if not provider.authorize(principal, permission, project=EVERY if permission in SHARED else None):
        raise Refused("forbidden", f"This account may not do that ({CATALOGUE[permission].lower()}).")
    params = ctx.session.client_params
    name = (params.client_info.name if params and params.client_info else "") or "agent"
    name = "".join(c if c.isalnum() or c in "-_. " else "-" for c in name)[:60].strip()
    return f"agent:{name}" + (f" ({principal.login})" if principal.login else "")


# ── Flows as agents see them ─────────────────────────────────────────────────

_permission: contextvars.ContextVar[str] = contextvars.ContextVar("sfs_mcp_permission", default="projects.view")


def _projects(permission: str = "projects.view") -> list[dict]:
    """The projects the caller may do this in."""
    from app.auth.access import access
    return [p for p in project_service.list_projects() if access().can(permission, project=p["id"])]


def _find(flow_id: str) -> tuple[dict, dict]:
    """(project, flow) from the working copies, if the caller may do there
    what the tool does."""
    from app.auth.access import access, refusal
    for p in _projects():
        for f in flow_ops.live_flows(p["id"]):
            if f["id"] == flow_id:
                if not access().can(_permission.get(), project=p["id"]):
                    raise Refused("forbidden", refusal(_permission.get(), project=p["id"]))
                return p, f
    raise Refused("not_found", f"There is no flow '{flow_id}'. Call list_flows for the flows and their ids.")


def _node(flow: dict, node_id: str) -> dict:
    n = next((n for n in flow["nodes"] if n["id"] == node_id), None)
    if n is None:
        raise Refused("not_found", f"There is no node '{node_id}' in this flow. Call get_flow for its nodes.")
    return n


def _title(n: dict) -> str:
    d = n.get("data") or {}
    return d.get("label") or d.get("text") or n["id"]


def _inputs(flow: dict, node_id: str) -> list[dict]:
    """Which variable or table each connected node is, as the executor names them."""
    from app.engine.executor import parents_of
    titles = {n["id"]: _title(n) for n in flow["nodes"]}
    return [{"name": "df" if i == 0 else f"df{i + 1}", "from_node": p, "title": titles.get(p, p)}
            for i, p in enumerate(parents_of(node_id, flow["edges"]))]


def _describe(project: dict, flow: dict) -> dict:
    snap = flow_ops.snapshot(project["id"])
    versions = snap["versions"].get(flow["id"], {})
    locked = {k["node_id"]: k["by"] for k in snap["locks"] if k["flow_id"] == flow["id"]}
    nodes = []
    for n in flow["nodes"]:
        d = n.get("data") or {}
        engine = (d.get("engine") or "pandas") if n["type"] == "processor" else None
        nodes.append({
            "id": n["id"], "title": _title(n),
            "kind": {"pandas": "python", "duckdb": "sql"}.get(engine, engine) if engine else n["type"],
            **({"engine": engine} if engine else {}), **({"code": d["code"]} if "code" in d else {}),
            "version": versions.get(n["id"], 1), "locked_by": locked.get(n["id"]),
            "inputs": _inputs(flow, n["id"]), "output": run_service.output_state(project["id"], flow, n["id"]),
            "position": n.get("position"),
        })
    return {"id": flow["id"], "name": flow.get("name"), "project_id": project["id"], "project": project["name"],
            "unsaved_changes": snap["unsaved"], "scheduled_when_saved": bool(flow.get("active")) and any(
                n["type"] == "trigger" and (n.get("data") or {}).get("run_mode") == "schedule" for n in flow["nodes"]),
            "imports": flow.get("imports") or "", "shared_functions": flow.get("shared_functions") or "",
            "nodes": nodes,
            "edges": [{"from_node": e["source"], "to_node": e["target"]} for e in flow["edges"]]}


def _apply(pid: str, items: list[dict], actor: str) -> list[dict]:
    results = flow_ops.apply(pid, items, actor)
    for r in results:
        if not r["ok"]:
            raise Refused(**r["error"])
    return results


async def _last_runs(flow_ids: list[str] | None = None) -> dict[str, dict]:
    from sqlalchemy import select

    from app.core.database import AsyncSessionLocal
    from app.models.run_history import RunHistory
    out: dict[str, dict] = {}
    async with AsyncSessionLocal() as db:
        q = select(RunHistory).order_by(RunHistory.started_at.desc()).limit(500)
        if flow_ids:
            q = q.where(RunHistory.flow_id.in_(flow_ids))
        for r in (await db.execute(q)).scalars():
            out.setdefault(r.flow_id, {"run_id": r.id, "status": r.status, "trigger": r.trigger,
                                       "started_at": r.started_at.isoformat() if r.started_at else None,
                                       "duration_ms": r.duration_ms})
    return out


# ── Runs ─────────────────────────────────────────────────────────────────────

_running: dict[str, asyncio.Task] = {}                        # run id → its task, until it ends


def _run_report(flow: dict, run: dict) -> dict:
    titles = {n["id"]: _title(n) for n in flow["nodes"]}
    nodes = []
    for r in run["results"]:
        detail, nid = r.get("detail"), r.get("node_id")
        nodes.append({"node_id": nid, "title": titles.get(nid, nid), "status": r.get("status"),
                      "rows_in": r.get("rows_in"), "rows_out": r.get("rows_out"),
                      "duration_ms": r.get("duration_ms"),
                      **({"error": _tail(detail)} if detail else {}),
                      **({"printed": _tail(run["output"][nid])} if run["output"].get(nid) else {})})
    return {"run_id": run["run_id"], "status": run["status"], "duration_ms": run["duration_ms"],
            **({"error": _tail(run["error"])} if run["error"] else {}), "nodes": nodes}


def _tail(text: str) -> str:
    """The end of a long text: a traceback's last lines are the useful ones."""
    return text if len(text) <= MAX_ERROR_CHARS else "[…] " + text[-MAX_ERROR_CHARS:]


def _runnable(flow_id: str) -> tuple[dict, dict]:
    """(project, flow) to run: the working copy for people who can edit it, else
    the saved flow, with the connections it uses."""
    from app.auth.access import access, everything_for, set_access
    p, f = _find(flow_id)
    me = access()
    if me.can("projects.edit", project=p["id"]):
        return p, f
    saved = (project_service.get_project(p["id"]) or {}).get("flows", [])
    f = next((x for x in saved if x["id"] == flow_id), None)
    if f is None:
        raise Refused("forbidden", "This flow hasn't been saved yet, so only people who can edit it can run it.")
    set_access(everything_for(me.principal))
    return p, f


async def _run(actor: str, project: dict, flow: dict, wait_s: float, only: set[str] | None,
               extra: dict) -> tuple[str, dict]:
    from app.engine import active_runs
    if flow["id"] in active_runs.running_flows(project["id"]):
        raise Refused("busy", "This flow is running already. Wait for it to finish; get_run_log shows how it went.")
    run_id = str(uuid.uuid4())
    maps = await run_service.connection_maps()
    task = asyncio.create_task(run_service.run(project["id"], flow, maps, actor=actor, run_id=run_id, only_nodes=only))
    _running[run_id] = task
    task.add_done_callback(lambda _t: _running.pop(run_id, None))
    done, _ = await asyncio.wait({task}, timeout=max(1, min(wait_s, MAX_WAIT_S)))
    if not done:
        return (f"Still running after {wait_s:g} s. It carries on: call get_run_log with this run_id for the result.",
                {"run_id": run_id, "status": "running", **extra})
    rep = _run_report(flow, task.result())
    n = len(rep["nodes"])
    failed = next((x for x in rep["nodes"] if x["status"] == "error"), None)
    summary = f"Run {rep['status']}: {n} node{'' if n == 1 else 's'} in {rep['duration_ms']} ms."
    if failed:
        summary += f" '{failed['title']}' failed: {failed['error'].strip().splitlines()[-1][:300]}"
    return summary, {**rep, **extra}


def _need_confirm(flow: dict, nodes: set[str], confirm: bool, always: bool) -> None:
    if confirm:
        return
    writes = external_writes(flow, nodes)
    if not writes and not always:
        return
    what = "; ".join(f"'{w['title']}' {w['what']}" for w in writes)
    raise Refused("confirm_required",
                  ("This run writes outside SFS: " + what + "." if writes else
                   "Running the whole flow needs the person's agreement (nothing in it was seen to write outside SFS).")
                  + " Ask them, then call again with confirm=true.", writes=writes)


# ── The server ───────────────────────────────────────────────────────────────

_READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)
_EDIT = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
_REMOVE = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)
_RUN = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=True)


def build(version: str = "") -> MCPServer:
    mcp = MCPServer("sfs", title=NAME, instructions=INSTRUCTIONS, version=version, log_level="WARNING")

    @mcp.tool(annotations=_READ)
    async def list_flows(ctx: Context) -> CallToolResult:
        """List every flow in SFS: id, name, project, number of nodes and how its last run went."""
        async def work(_):
            last, flows = await _last_runs(), []
            for p in _projects():
                for f in flow_ops.live_flows(p["id"]):
                    flows.append({"id": f["id"], "name": f.get("name"), "project_id": p["id"], "project": p["name"],
                                  "nodes": len(f["nodes"]), "last_run": last.get(f["id"])})
            return f"{len(flows)} flow{'' if len(flows) == 1 else 's'}.", {"flows": flows}
        return await _answer(ctx, "projects.view", work)

    @mcp.tool(annotations=_READ)
    async def get_flow(flow_id: FlowId, ctx: Context) -> CallToolResult:
        """Read a flow: its nodes (code, version, which input is df / df2, whether the output is current, who has
        it locked), its edges, shared code and last run. Read it before editing: edit_cell needs the versions."""
        async def work(_):
            p, f = _find(flow_id)
            d = {**_describe(p, f), "last_run": (await _last_runs([flow_id])).get(flow_id)}
            return f"'{d['name']}' in project '{d['project']}': {len(d['nodes'])} nodes, {len(d['edges'])} edges.", d
        return await _answer(ctx, "projects.view", work)

    @mcp.tool(annotations=_EDIT)
    async def create_flow(
        name: Annotated[str, Field(min_length=1, max_length=200)], ctx: Context,
        project: Annotated[str | None, Field(description="An existing project's name or id. Default: the project a "
                                             "person has open, or the only one")] = None,
    ) -> CallToolResult:
        """Create a flow with only its Start node, in an existing project (a first project is made if there is none)."""
        def work(actor):
            p = _pick_project(project)
            fid = str(uuid.uuid4())
            flow = {"id": fid, "name": name.strip(), "active": True,
                    "imports": "import pandas as pd\nimport sqlalchemy as sa\n", "edges": [],
                    "nodes": [{"id": str(uuid.uuid4()), "type": "trigger", "position": {"x": 80, "y": 200},
                               "data": {"label": "Start", "run_mode": "manual", "cron": "", "timezone": "UTC"}}]}
            _apply(p["id"], [flow_ops.op(fid, "flow_added", {"flow": flow})], actor)
            return (f"Created '{flow['name']}' in project '{p['name']}'.",
                    {"flow_id": fid, "name": flow["name"], "project_id": p["id"], "project": p["name"],
                     "start_node_id": flow["nodes"][0]["id"]})
        return await _answer(ctx, "projects.edit", work)

    @mcp.tool(annotations=_EDIT)
    async def add_node(
        flow_id: FlowId, kind: Annotated[Literal["python", "sql"], Field(description="python: pandas, leaves its "
                                         "result in df. sql: a DuckDB query over df, df2…")],
        title: Annotated[str, Field(min_length=1, max_length=200)], code: str, ctx: Context,
        position: Annotated[dict[str, float] | None, Field(description='{"x", "y"} on the canvas; placed to the '
                                                           "right of the others if left out")] = None,
    ) -> CallToolResult:
        """Add a cell. Connect it afterwards; a cell that reads its own data needs no input."""
        def work(actor):
            p, f = _find(flow_id)
            nid = "n-" + uuid.uuid4().hex[:10]
            pos = ({"x": position.get("x", 0), "y": position.get("y", 0)} if position else _free_spot(f))
            r = _apply(p["id"], [flow_ops.op(flow_id, "node_added", {"node": {
                "id": nid, "type": "processor", "position": pos,
                "data": {"label": title, "engine": ENGINES[kind], "code": code}}})], actor)[0]
            return f"Added '{title}' ({nid}).", {"node_id": nid, "version": r["op"]["version"], "position": pos}
        return await _answer(ctx, "projects.edit", work)

    @mcp.tool(annotations=_EDIT)
    async def edit_cell(
        flow_id: FlowId, node_id: NodeId, code: Annotated[str, Field(description="The whole new code of the cell")],
        expected_version: Annotated[int, Field(description="The node's version you based this on (get_flow, or your "
                                               "last change to it)")], ctx: Context,
    ) -> CallToolResult:
        """Replace a cell's code. Refused as "stale" when the node changed since expected_version (the answer has the
        current code) and as "locked" while a person is editing it."""
        def work(actor):
            p, f = _find(flow_id)
            n = _node(f, node_id)
            if n["type"] != "processor":
                raise Refused("invalid", f"'{_title(n)}' is a {n['type']} node, not a code cell. The person can "
                                         "change it in SFS.")
            r = _apply(p["id"], [flow_ops.op(flow_id, "node_updated", {"node_id": node_id, "set": {"code": code}},
                                             expected_version)], actor)[0]
            v = r["op"]["version"] if r["op"] else expected_version
            return (f"Changed '{_title(n)}' (now version {v})." if r["op"] else "The cell has that code already."), \
                {"node_id": node_id, "version": v}
        return await _answer(ctx, "projects.edit", work)

    @mcp.tool(annotations=_EDIT)
    async def connect(flow_id: FlowId, from_node: NodeId, to_node: NodeId, ctx: Context) -> CallToolResult:
        """Send from_node's table to to_node. The answer says which name each of to_node's inputs has (df, df2…)."""
        def work(actor):
            from app.engine.executor import descendants_of
            p, f = _find(flow_id)
            a, b = _node(f, from_node), _node(f, to_node)
            if not any(e["source"] == from_node and e["target"] == to_node for e in f["edges"]):
                if b["type"] in ("trigger", "annotation") or a["type"] == "annotation":
                    raise Refused("invalid", "Notes can't be connected, and nothing goes into the Start node.")
                if a["type"] == "router":
                    raise Refused("invalid", "A Router has one output per branch: the person connects it in SFS.")
                if from_node == to_node or from_node in descendants_of(to_node, f["edges"]):
                    raise Refused("invalid", "That would make a loop: data already flows from "
                                             f"'{_title(b)}' to '{_title(a)}'.")
                from app.engine.executor import input_order
                last = max((input_order(e)[0] for e in f["edges"] if e["target"] == to_node), default=0)
                _apply(p["id"], [flow_ops.op(flow_id, "edge_added", {"edge": {
                    "id": f"e-{uuid.uuid4().hex[:12]}", "source": from_node, "target": to_node,
                    "type": "default", "data": {"order": last + 1}}})], actor)
                _, f = _find(flow_id)
            inputs = _inputs(f, to_node)
            return (f"'{_title(a)}' → '{_title(b)}'. Inputs of '{_title(b)}': "
                    + ", ".join(f"{i['name']} = {i['title']}" for i in inputs) + "."), {"inputs": inputs}
        return await _answer(ctx, "projects.edit", work)

    @mcp.tool(annotations=_EDIT)
    async def disconnect(flow_id: FlowId, from_node: NodeId, to_node: NodeId, ctx: Context) -> CallToolResult:
        """Remove the connection between two nodes. The answer lists to_node's remaining inputs and their names."""
        def work(actor):
            p, f = _find(flow_id)
            gone = [e["id"] for e in f["edges"] if e["source"] == from_node and e["target"] == to_node]
            if not gone:
                raise Refused("not_found", "Those two nodes aren't connected in that direction.")
            _apply(p["id"], [flow_ops.op(flow_id, "edge_removed", {"edge_id": i}) for i in gone], actor)
            _, f = _find(flow_id)
            return "Disconnected.", {"inputs": _inputs(f, to_node)}
        return await _answer(ctx, "projects.edit", work)

    @mcp.tool(annotations=_REMOVE)
    async def remove_node(flow_id: FlowId, node_id: NodeId, ctx: Context) -> CallToolResult:
        """Delete a node and its connections. Refused while a person is editing it."""
        def work(actor):
            p, f = _find(flow_id)
            n = _node(f, node_id)
            _apply(p["id"], [flow_ops.op(flow_id, "node_removed", {"node_id": node_id})], actor)
            return f"Removed '{_title(n)}'.", {"node_id": node_id, "removed": True}
        return await _answer(ctx, "projects.edit", work)

    @mcp.tool(annotations=_RUN)
    async def run_node(
        flow_id: FlowId, node_id: NodeId, ctx: Context, confirm: Confirm = False,
        wait_seconds: Annotated[float, Field(ge=1, le=MAX_WAIT_S, description="How long to wait for it")] = 120,
    ) -> CallToolResult:
        """Run one cell, plus whatever before it has no current output; the rest is reused. Returns status, rows, time
        and errors. If any of it writes outside SFS (database, file, web service, report) it is refused until you ask
        the person and pass confirm=true."""
        async def work(actor):
            p, f = _runnable(flow_id)
            _node(f, node_id)
            run_these, reused = run_service.nodes_to_run(p["id"], f, node_id)
            _need_confirm(f, run_these, confirm, always=False)
            return await _run(actor, p, f, wait_seconds, run_these, {"reused_nodes": reused})
        return await _answer(ctx, "flows.run", work)

    @mcp.tool(annotations=_RUN)
    async def run_flow(
        flow_id: FlowId, ctx: Context, confirm: Confirm = False,
        wait_seconds: Annotated[float, Field(ge=1, le=MAX_WAIT_S, description="How long to wait for it")] = 120,
    ) -> CallToolResult:
        """Run the whole flow, writes to databases and files included. Always needs confirm=true: ask the person first.
        Without it, the answer lists what the flow writes, and nothing runs."""
        async def work(actor):
            p, f = _runnable(flow_id)
            _need_confirm(f, {n["id"] for n in f["nodes"]}, confirm, always=True)
            return await _run(actor, p, f, wait_seconds, None, {})
        return await _answer(ctx, "flows.run", work)

    @mcp.tool(annotations=_READ)
    async def preview_output(
        flow_id: FlowId, node_id: NodeId, ctx: Context,
        limit: Annotated[int, Field(ge=1, le=MAX_PREVIEW_ROWS, description="Rows to return")] = 50,
    ) -> CallToolResult:
        """Columns, types and the first rows of a node's output from its last run. Long values are cut."""
        async def work(_):
            p, f = _find(flow_id)
            n = _node(f, node_id)
            state = run_service.output_state(p["id"], f, node_id)
            if state == "none":
                raise Refused("no_output", f"'{_title(n)}' has no output yet: run it with run_node.")
            d = await asyncio.to_thread(_preview, p["id"], node_id, limit)
            d = {**d, "outdated": state == "outdated"}
            return (f"{d['total_rows']} rows × {len(d['columns'])} columns; showing {len(d['rows'])}."
                    + (" Outdated: the node or something before it changed since. Run it again." if d["outdated"] else "")), d
        return await _answer(ctx, "data.view", work)

    @mcp.tool(annotations=_READ)
    async def get_run_log(
        flow_id: FlowId, ctx: Context,
        run_id: Annotated[str | None, Field(description="Default: the flow's latest run")] = None,
    ) -> CallToolResult:
        """What a run did, node by node: status, rows, errors and what the code printed."""
        async def work(_):
            _, f = _find(flow_id)
            return await _run_log(f, run_id)
        return await _answer(ctx, "runs.view", work)

    @mcp.tool(annotations=_READ)
    async def list_connectors(ctx: Context) -> CallToolResult:
        """The saved connections cells can read from and write to, by name and type. Never includes credentials."""
        async def work(_):
            from app import connectors
            from app.auth.access import access
            from app.core.database import AsyncSessionLocal
            from app.services.connection_service import list_connections
            async with AsyncSessionLocal() as db:
                rows = [c for c in await list_connections(db) if access().can("connections.use", connection=c.name)]
            out = []
            for c in rows:
                t = connectors.get(c.dialect)
                kind = t.kind if t else "unavailable"
                use = {"sql": f'fast_read("{c.name}", table="…"), fast_write(df, "{c.name}", "schema.table")',
                       "storage": f'read_delta("path", storage_conn="{c.name}")'}.get(kind)
                out.append({"name": c.name, "type": c.dialect, "kind": kind, **({"use": use} if use else {}),
                            **({} if t else {"note": "Its connector isn't installed in this SFS."})})
            return f"{len(out)} connection{'' if len(out) == 1 else 's'}.", {"connections": out}
        return await _answer(ctx, "connections.view", work)

    @mcp.resource("sfs://flows/{flow_id}", name="flow", title="A flow", mime_type="application/json")
    async def flow_resource(flow_id: str, ctx: Context) -> str:
        """The flow as JSON, as get_flow returns it."""
        return await _resource(ctx, lambda: _describe(*_find(flow_id)))

    @mcp.resource("sfs://flows/{flow_id}/ops", name="flow-operations", title="Recent changes to a flow",
                  mime_type="application/json")
    async def ops_resource(flow_id: str, ctx: Context) -> str:
        """The latest 100 operations on the flow: who changed what, oldest first."""
        return await _resource(ctx, lambda: {"ops": [flow_ops.public(o) for o in flow_ops.history(
            _find(flow_id)[0]["id"], flow_id)]})

    return mcp


async def _resource(ctx: Context, read) -> str:
    try:
        await _caller(ctx, "projects.view")
        return json.dumps(read(), ensure_ascii=False, default=str)
    except Refused as exc:
        raise (ResourceNotFoundError if exc.info["code"] == "not_found" else ResourceError)(str(exc)) from None


def _pick_project(wanted: str | None) -> dict:
    from app.auth.access import EVERY, access
    projects = _projects("projects.edit")
    if wanted:
        found = [p for p in projects if wanted in (p["id"], p["name"])]
        if len(found) != 1:
            raise Refused("not_found" if not found else "ambiguous",
                          f"{'No' if not found else 'More than one'} project is called '{wanted}'.",
                          projects=[{"id": p["id"], "name": p["name"]} for p in projects])
        return found[0]
    if not projects:
        if not access().can("projects.edit", project=EVERY):
            raise Refused("forbidden", "This account can't edit any project, or create one.")
        # Its default empty flow stays: a project always has one
        return project_service.create_project("My project")
    if len(projects) > 1:
        open_now = {c.removeprefix("project:") for c in flow_ops.ws_manager.open_channels("project:")}
        projects = [p for p in projects if p["id"] in open_now]
        if len(projects) != 1:
            raise Refused("ambiguous", "Say which project: more than one exists and not exactly one is open.",
                          projects=[{"id": p["id"], "name": p["name"]} for p in _projects("projects.edit")])
    return projects[0]


def _free_spot(flow: dict) -> dict:
    at = [n["position"] for n in flow["nodes"] if n.get("position") and n["type"] != "annotation"]
    if not at:
        return {"x": 80, "y": 200}
    right = max(at, key=lambda q: q["x"])
    return {"x": right["x"] + 320, "y": right["y"]}


def _preview(project_id: str, node_id: str, limit: int) -> dict:
    import pyarrow as pa

    from app.core.frame_cache import frame_path

    def cell(v: Any):
        if v is None or isinstance(v, (bool, int)):
            return v
        if isinstance(v, float):
            return v if math.isfinite(v) else None
        if isinstance(v, Decimal) and v.is_finite() and len(v.as_tuple().digits) <= 15:
            return int(v) if v == v.to_integral_value() else float(v)    # exact enough as a number
        s = str(v)
        if len(s) > MAX_CELL_CHARS:
            cut[0] = True
            return s[:MAX_CELL_CHARS] + "…"
        return s

    cut = [False]
    with pa.memory_map(frame_path(project_id, node_id), "rb") as src:
        r = pa.ipc.open_file(src)
        batches, have, total = [], 0, 0
        for i in range(r.num_record_batches):
            b = r.get_batch(i)
            total += b.num_rows
            if have < limit:
                batches.append(b.slice(0, limit - have))
                have += batches[-1].num_rows
        # Positional, so two columns with one name both come through
        cols = [[cell(v) for b in batches for v in b.column(c).to_pylist()] for c in range(len(r.schema))]
        columns = [{"name": x.name, "type": str(x.type)} for x in r.schema]
    return {"columns": columns, "rows": [list(row) for row in zip(*cols)], "total_rows": total,
            "truncated": total > have or cut[0], "values_cut": cut[0]}


async def _run_log(flow: dict, run_id: str | None) -> tuple[str, dict]:
    from sqlalchemy import select

    from app.core.database import AsyncSessionLocal
    from app.models.run_history import RunHistory
    from app.models.run_log import RunLog
    async with AsyncSessionLocal() as db:
        q = select(RunHistory).where(RunHistory.flow_id == flow["id"]).order_by(RunHistory.started_at.desc()).limit(1)
        if run_id:
            q = q.where(RunHistory.id == run_id)
        row = (await db.execute(q)).scalars().first()
        if row is None:
            raise Refused("not_found", "This flow has no such run." if run_id else "This flow hasn't run yet.")
        logged = await db.get(RunLog, row.id)
    base = {"run_id": row.id, "trigger": row.trigger, "started_at": row.started_at.isoformat() if row.started_at else None}
    if row.status == "running":
        return "This run is still going.", {**base, "status": "running"}
    rep = _run_report(flow, {"run_id": row.id, "status": row.status, "error": row.error, "duration_ms": row.duration_ms,
                             "results": json.loads(logged.results or "[]") if logged else [],
                             "output": json.loads(logged.output or "{}") if logged else {}})
    if not logged:
        rep["note"] = "Only the summary is kept for this run (scheduled runs and older ones have no node log)."
    return f"Run {row.status}.", {**base, **rep}


# ── HTTP ─────────────────────────────────────────────────────────────────────

def _transport_security() -> TransportSecuritySettings:
    """Where sign-in is on, the token protects /mcp and SFS answers under any
    name. Where it's off (the desktop app), only this machine's names are
    answered, so a web page can't reach SFS through a name it controls."""
    from app.auth.providers import get_provider
    if get_provider().sign_in_required:
        return TransportSecuritySettings(enable_dns_rebinding_protection=False)
    extra = [h.strip() for h in os.getenv("SFS_MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]
    hosts = ["localhost", "127.0.0.1", "[::1]", *extra]
    return TransportSecuritySettings(allowed_hosts=[x for h in hosts for x in (h, f"{h}:*")],
                                     allowed_origins=[f"{s}://{h}{p}" for h in hosts for s in ("http", "https")
                                                      for p in ("", ":*")])


@asynccontextmanager
async def serving(endpoint: McpEndpoint, version: str):
    """Serve /mcp while the block runs (the app's lifespan)."""
    mcp = build(version)
    endpoint.inner = mcp.streamable_http_app(streamable_http_path="/mcp", transport_security=_transport_security())
    async with mcp.session_manager.run():
        try:
            yield
        finally:
            endpoint.inner = None
