"""Projects API."""
from collections import Counter

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from app.auth import audit
from app.auth.access import EVERY, access, check_connections_named
from app.services.connection_service import connection_names
from app.core.database import get_db
from app.services import deletion, portability, project_service
from app.scheduler.scheduler import get_next_run, sync_schedules

router = APIRouter()


class ProjectCreate(BaseModel):
    name: str
    description: str = ""


class ProjectSave(BaseModel):
    # The flows to save; or from_live: save the working copy as the server has it
    flows: list[dict] = []
    from_live: bool = False
    name: str | None = None
    description: str | None = None
    # When this save removes flows: also drop their persisted tables
    drop_persisted: bool = False
    # Persisted tables this save stops writing (from /left-behind) to drop too
    drop_tables: list[str] = []
    # When this save removes flows: also drop their reports
    drop_flow_reports: bool = False
    # Reports this save stops publishing (from /left-behind) to drop too
    drop_reports: list[str] = []


@router.get("/")
def list_projects():
    a = access()
    return [p for p in project_service.list_projects() if not a.limited or a.can("projects.view", project=p["id"])]


@router.post("/", status_code=201)
def create_project(body: ProjectCreate):
    access().require("projects.edit", project=EVERY)
    return project_service.create_project(body.name, body.description)


class FromExample(BaseModel):
    example: str
    name: str | None = None


@router.post("/from-example", status_code=201)
def create_from_example(body: FromExample):
    access().require("projects.edit", project=EVERY)
    from app.engine.registry import get_example, load_plugins
    load_plugins()
    ex = get_example(body.example)
    if ex is None:
        raise HTTPException(404, f"No example named '{body.example}'")
    return project_service.create_project_from_flow(
        body.name or ex["name"], ex["description"], ex["flow"])


# ── Import (before /{pid}) ───────────────────────────────────────────────────

class ImportIn(BaseModel):
    bundle: dict
    # exported connection name → local connection name; missing or empty: unresolved
    connection_map: dict[str, str | None] = {}
    project_id: str | None = None             # import as flows of this project; else a new project


async def _connection_names(db: AsyncSession) -> list[str]:
    from app.services.connection_service import list_connections
    return [c.name for c in await list_connections(db)]


@router.post("/import/preview")
async def import_preview(body: ImportIn, db: AsyncSession = Depends(get_db)):
    try:
        return portability.preview_flows(body.bundle, await _connection_names(db))
    except portability.FormatError as exc:
        raise HTTPException(400, str(exc))


@router.post("/import", status_code=201)
async def import_bundle(body: ImportIn):
    if not body.project_id:
        access().require("projects.edit", project=EVERY)
    if access().limited:
        flows = [f for f in body.bundle.get("flows") or [] if isinstance(f, dict)]
        for name in {body.connection_map.get(n) or n for n in portability.connection_refs(flows)} & connection_names():
            access().require("connections.use", connection=name)
    try:
        project = portability.import_flows(body.bundle, body.connection_map, body.project_id)
    except portability.FormatError as exc:
        raise HTTPException(400, str(exc))
    except KeyError:
        raise HTTPException(404, "Project not found")
    sync_schedules(project["id"], project.get("flows", []))     # imported inactive: unschedules nothing new
    return project


# ── Trash (before /{pid}, which would match "trash") ────────────────────────

@router.get("/trash/")
def list_trash():
    a = access()
    return [p for p in project_service.list_trash() if not a.limited or a.can("projects.edit", project=p["id"])]


@router.post("/trash/{pid}/restore")
def restore_project(pid: str):
    try:
        project = project_service.restore_project(pid)
    except FileExistsError:
        raise HTTPException(409, "A project with this id already exists")
    if project is None:
        raise HTTPException(404, "Not in the trash")
    return project                              # flows come back inactive: nothing to schedule


@router.delete("/trash/{pid}", status_code=204)
def purge_project(pid: str):
    if not project_service.purge_project(pid):
        raise HTTPException(404, "Not in the trash")


@router.get("/{pid}/delete-preview")
def delete_preview(pid: str, flow_id: str | None = None):
    """What deleting the project, or one flow of it, would affect."""
    info = deletion.preview(pid, flow_id)
    if info is None:
        raise HTTPException(404, "Project not found")
    return info


@router.get("/{pid}/export")
def export_project(pid: str, request: Request, flow_id: str | None = None, custom_processors: bool = True):
    """The project, or one flow of it, as a portable .sfs.json bundle."""
    p = project_service.get_project(pid)
    if not p:
        raise HTTPException(404, "Project not found")
    try:
        return portability.export_flows(p, flow_id, include_custom=custom_processors,
                                        sfs_version=request.app.version)
    except KeyError:
        raise HTTPException(404, "Flow not found")


@router.get("/{pid}")
def get_project(pid: str):
    p = project_service.get_project(pid)
    if not p:
        raise HTTPException(404, "Project not found")
    # Attach next_run info per flow
    for flow in p.get("flows", []):
        flow["next_run"] = get_next_run(flow["id"])
    return p


class LeftBehindIn(BaseModel):
    flows: list[dict]


@router.post("/{pid}/left-behind")
def left_behind(pid: str, body: LeftBehindIn):
    """Persisted tables and reports this save would stop writing and nothing
    else writes (Persist turned off, a table or report name changed, the node
    renamed or deleted), so the editor can offer to drop them. Nothing is
    changed."""
    from app.services import persist_service, report_service
    return {"tables": persist_service.left_behind(pid, body.flows),
            "reports": report_service.left_behind(pid, body.flows)}


@router.put("/{pid}")
def save_project(pid: str, body: ProjectSave):
    from app.services import flow_ops
    if body.from_live:
        if flow_ops.snapshot(pid) is None:
            raise HTTPException(404, "Project not found")
        body.flows = flow_ops.live_flows(pid)
    elif "flows" not in body.model_fields_set:
        raise HTTPException(422, "Send the flows to save, or from_live")
    # A report's code published from the viewer beats a stale copy in the editor
    from app.services import report_service as _rs
    body.flows = _rs.keep_viewer_code(pid, body.flows)
    stored = (project_service.get_project(pid) or {}).get("flows", [])
    check_connections_named(stored, body.flows)
    changes = Counter(o["type"] for o in flow_ops.diff(stored, [project_service.canonical_flow(f) for f in body.flows]))
    audit.note(project_name=body.name, changes=dict(changes))
    # Flows missing from the save are being deleted, however the client removed them.
    going, staying = deletion.removed_flows(pid, body.flows)
    try:
        deletion.check_removal(pid, going)
    except deletion.Busy as exc:
        raise HTTPException(409, str(exc))
    tables = deletion.tables_to_drop(pid, going, staying) if going and body.drop_persisted else []
    # Only tables this save really leaves behind, decided before it's saved
    extra = []
    if body.drop_tables:
        from app.services import persist_service
        allowed = {t["table"] for t in persist_service.left_behind(pid, body.flows)}
        extra = [t for t in body.drop_tables if t in allowed and t not in tables]
    from app.services import report_service
    reports = report_service.droppable(pid, going, staying) if going and body.drop_flow_reports else []
    extra_reports = []
    if body.drop_reports:
        allowed_r = {r["report"] for r in report_service.left_behind(pid, body.flows)}
        extra_reports = [r for r in body.drop_reports if r in allowed_r and r not in reports]

    # A function renamed or removed in the flow drops its library provenance
    from app.services.function_library import prune
    for flow in body.flows:
        if flow.get("function_provenance"):
            flow["function_provenance"] = prune(flow.get("shared_functions", ""), flow["function_provenance"])
    # The tables' writers are still running the version being replaced: drop
    # (or refuse) before the save, so the check sees what is running.
    dropped = {}
    if extra:
        from app.services import persist_service
        dropped = persist_service.drop(extra)
    dropped_r = report_service.drop(extra_reports) if extra_reports else {}
    result = project_service.save_project(
        pid, body.model_dump(exclude_none=True, exclude={"drop_persisted", "drop_tables",
                                                         "drop_flow_reports", "drop_reports", "from_live"}))
    if not result:
        raise HTTPException(404, "Project not found")
    if going:
        deletion.remove_flows(pid, going, result.get("flows", []), tables, reports)
    sync_schedules(pid, result.get("flows", []))
    # Merge the new file into the working copy now, so open tabs hear about it
    unsaved = (flow_ops.snapshot(pid) or {}).get("unsaved", False)
    flow_ops.ws_manager.publish(flow_ops.channel(pid), {"type": "project_saved", "unsaved": unsaved})
    result = {**result, "unsaved": unsaved}
    if dropped:
        result = {**result, "persist_dropped": dropped["dropped"], "persist_refused": dropped["refused"]}
    if dropped_r:
        result = {**result, "reports_dropped": dropped_r["dropped"], "reports_refused": dropped_r["refused"]}
    return result


@router.delete("/{pid}")
def delete_project(pid: str, drop_persisted: bool = False, drop_reports: bool = False):
    """Move the project to the trash, unschedule its flows and delete its
    cached frames; drop its persisted tables and reports only when asked."""
    try:
        result = deletion.delete_project(pid, drop_persisted, drop_reports)
    except deletion.Busy as exc:
        raise HTTPException(409, str(exc))
    if result is None:
        raise HTTPException(404, "Project not found")
    return result
