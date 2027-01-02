"""A project's working copy: what everyone who has it open sees and edits
(app.services.flow_ops, docs/mcp/ARCHITECTURE.md). Mounted with the projects
routes. Saving is still PUT /api/projects/{id}."""
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.auth.access import access
from app.scheduler.scheduler import get_next_run
from app.services import flow_ops, project_service

router = APIRouter()


def _me() -> str:
    """Whose edits these are in the operation log and locks."""
    return access().actor


def _project(pid: str) -> dict:
    p = project_service.get_project(pid)
    if p is None:
        raise HTTPException(404, "Project not found")
    return p


@router.get("/{pid}/live")
def live(pid: str):
    """The project with its working copy instead of the saved flows."""
    p = _project(pid)
    snap = flow_ops.snapshot(pid)
    for f in snap["flows"]:
        f["next_run"] = get_next_run(f["id"])
    a = access()
    # What this person may do here (the same everywhere unless roles differ by project)
    return {**p, **snap, "access": {"edit": a.can("projects.edit", project=pid), "run": a.can("flows.run", project=pid)}}


class OpIn(BaseModel):
    flow_id: str
    type: str
    payload: dict = {}
    expected_version: int | None = None


class OpsIn(BaseModel):
    ops: list[OpIn] = Field(max_length=500)
    client: str = ""                      # the tab, so it recognises its own operations
    since: int | None = None              # the last operation this client has


@router.post("/{pid}/ops")
def post_ops(pid: str, body: OpsIn):
    """Apply edits from the browser. `ops` in the answer is everything after
    `since`, others' included, or null when the client must reload."""
    _project(pid)
    results = flow_ops.apply(pid, [o.model_dump() for o in body.ops], _me(), client=body.client)
    return {"results": results, "ops": flow_ops.since(pid, body.since) if body.since is not None else None}


@router.get("/{pid}/ops")
def get_ops(pid: str, flow_id: str | None = None, limit: int = 100):
    """The operation log: who changed what, oldest first."""
    _project(pid)
    return {"ops": flow_ops.history(pid, flow_id, max(1, min(limit, 1000)))}


@router.post("/{pid}/discard")
def discard(pid: str):
    """Drop every change since the last save."""
    _project(pid)
    flow_ops.discard(pid, _me())
    flow_ops.ws_manager.publish(flow_ops.channel(pid), {"type": "project_saved", "unsaved": False})
    return live(pid)


class LockIn(BaseModel):
    flow_id: str
    node_id: str


@router.post("/{pid}/lock")
def lock(pid: str, body: LockIn):
    """The person is typing in this node: keep agents off it (renewed while
    they type, ends on its own)."""
    _project(pid)
    return flow_ops.lock(pid, body.flow_id, body.node_id, _me())


@router.post("/{pid}/unlock")
def unlock(pid: str, body: LockIn, force: bool = False):
    """Let go of a node; with force, take it from an agent."""
    _project(pid)
    if force:
        flow_ops.force_unlock(pid, body.flow_id, body.node_id, _me())
    else:
        flow_ops.unlock(pid, body.flow_id, body.node_id, _me())
    return {"ok": True}
