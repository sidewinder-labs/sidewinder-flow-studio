"""Rights that differ by project and connection: what the guard and the code
behind it let through, with a small provider standing in for enterprise's."""
import inspect
import json

import pyarrow as pa
import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.auth import audit, providers
from app.auth.access import EVERY
from app.auth.guard import GUARD_ATTR
from app.auth.permissions import ALL, CATALOGUE
from app.auth.principal import Principal
from app.core import database, frame_cache, report_store
from app.core.config import settings
from app.services import flow_ops as fo

from test_auth_routes import _routes

VIEW = {p for p in CATALOGUE if p.endswith(".view") and p not in ("audit.view", "admin.view", "settings.view")} | {"data.query"}
RUN = VIEW | {"flows.run", "connections.use"}
EDIT = RUN | {"projects.edit", "variables.edit", "library.edit", "ai.use"}


class Roles(providers.AuthProvider):
    """X-User picks the person; roles are {name: {project or EVERY: permissions}}."""
    name, scoped = "roles", True
    roles: dict = {}
    closed: dict = {}                                            # connection → who may use it

    async def authenticate(self, conn):
        who = conn.headers.get("x-user")
        return Principal(id=f"id-{who}", name=who.title(), login=who) if who in self.roles else None

    def authorize(self, principal, permission, *, project=None, connection=None):
        mine = self.roles[principal.login]
        if connection and principal.login not in self.closed.get(connection, [principal.login]):
            return False
        if project is None:
            return any(permission in v for v in mine.values())
        return permission in mine.get(project, mine.get(EVERY, set()))


@pytest.fixture
def sfs(tmp_path, monkeypatch):
    import asyncio
    for k, v in {"PROJECTS_DIR": "projects", "FRAME_CACHE_DIR": "frames", "REPORTS_DIR": "reports",
                 "PERSIST_DB": "reports/persist.duckdb"}.items():
        monkeypatch.setattr(settings, k, str(tmp_path / v))
    monkeypatch.setattr(settings, "METADATA_DB_URL", f"sqlite+aiosqlite:///{tmp_path}/m.db")
    engine = create_async_engine(settings.METADATA_DB_URL)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "AsyncSessionLocal", async_sessionmaker(engine, expire_on_commit=False))
    asyncio.run(database.init_db())
    fo.reset_for_tests()
    from app.core.app_factory import create_app
    p = Roles()
    p.roles, p.closed = {"admin": {EVERY: ALL}}, {}
    monkeypatch.setattr(providers, "_plugin_provider", p)
    client = TestClient(create_app())

    class SFS:
        provider = p

        def __call__(self, who, method, path, **kw):
            return client.request(method, path, headers={"X-User": who}, **kw)
        ws = staticmethod(lambda who, path: client.websocket_connect(path, headers={"X-User": who}))

        def project(self, name, nodes=()):
            d = self("admin", "POST", "/api/projects/", json={"name": name}).json()
            f = d["flows"][0]
            f["nodes"] += list(nodes)
            assert self("admin", "PUT", f"/api/projects/{d['id']}", json={"flows": [f]}).status_code == 200
            return d["id"], f["id"]
    yield SFS()
    asyncio.run(engine.dispose())


def node(nid, code="df = pd.DataFrame({'x': [1]})", **data):
    return {"id": nid, "type": "processor", "position": {"x": 0, "y": 0}, "data": {"label": nid, "engine": "pandas", "code": code, **data}}


# ── Projects ─────────────────────────────────────────────────────────────────

def test_an_editor_of_one_project_only_sees_what_else_they_were_given(sfs):
    (a, _), (b, _), (c, _) = sfs.project("A"), sfs.project("B"), sfs.project("C")
    sfs.provider.roles["eve"] = {a: EDIT, b: VIEW}
    assert {p["name"] for p in sfs("eve", "GET", "/api/projects/").json()} == {"A", "B"}
    assert sfs("eve", "GET", f"/api/projects/{a}/live").json()["access"] == {"edit": True, "run": True}
    assert sfs("eve", "GET", f"/api/projects/{b}/live").json()["access"] == {"edit": False, "run": False}
    for method, path, kw in [("GET", f"/api/projects/{c}", {}), ("GET", f"/api/projects/{c}/live", {}),
                             ("GET", f"/api/projects/{c}/export", {}), ("PUT", f"/api/projects/{b}", {"json": {"from_live": True}}),
                             ("POST", f"/api/projects/{b}/ops", {"json": {"ops": []}}), ("DELETE", f"/api/projects/{b}", {}),
                             ("POST", "/api/projects/", {"json": {"name": "New"}}),
                             ("POST", "/api/projects/from-example", {"json": {"example": "x"}}),
                             ("POST", "/api/projects/import", {"json": {"bundle": {}}}),
                             ("POST", "/api/projects/import", {"json": {"bundle": {}, "project_id": b}}),
                             ("GET", f"/api/execute/frame/{c}/n", {}), ("GET", f"/api/execute/running?project_id={c}", {}),
                             ("GET", f"/api/runs/?project_id={c}", {}), ("POST", "/api/execute/run", {"json": {
                                 "project_id": b, "flow_id": "f", "flow_state": {}}}),
                             ("POST", "/api/explore/query", {"json": {"source": {"kind": "frame", "project_id": c, "node_id": "n"}, "payload": {}}}),
                             ("POST", "/api/data/read", {"json": {"project": c, "node": "n"}}),
                             ("POST", "/api/agent/generate", {"json": {"project_id": b, "request": "x", "node_type": "processor"}})]:
        r = sfs("eve", method, path, **kw)
        assert r.status_code == 403, (method, path, r.status_code, r.text[:200])
    assert sfs("eve", "POST", f"/api/projects/{a}/ops", json={"ops": []}).status_code == 200


def test_shared_things_need_the_role_for_all_projects(sfs):
    a, _ = sfs.project("A")
    sfs.provider.roles["eve"] = {a: EDIT}
    var = {"scope": "global", "key": "k", "value": "v"}
    assert sfs("eve", "POST", "/api/metadata/variables", json=var).status_code == 403
    sfs.provider.roles["eve"] = {EVERY: EDIT}
    assert sfs("eve", "POST", "/api/metadata/variables", json=var).status_code < 300


def test_every_route_about_a_project_names_it_where_the_guard_looks(monkeypatch):
    """A route that took a project id under another name would skip per-project roles."""
    from app.core.app_factory import create_app
    odd = []
    for route, path, deps in _routes(create_app().routes):
        if not isinstance(route, APIRoute):
            continue
        area = next((getattr(d.dependency, GUARD_ATTR) for d in deps if hasattr(d.dependency, GUARD_ATTR)), None)
        for name, p in inspect.signature(route.endpoint).parameters.items():
            fields = getattr(p.annotation, "model_fields", {})
            for n in (name, *fields):
                if "project" in n and not (n == "project_id" or area == "data" and n == "project"):
                    odd.append(f"{path}: {n}")
    assert not odd


def test_edits_and_locks_carry_the_persons_name(sfs):
    a, f = sfs.project("A", [node("n1")])
    sfs.provider.roles.update(eve={EVERY: EDIT}, bob={EVERY: EDIT})
    where = {"flow_id": f, "node_id": "n1"}
    assert sfs("eve", "POST", f"/api/projects/{a}/lock", json=where).json() == {"ok": True}
    err = sfs("bob", "POST", f"/api/projects/{a}/lock", json=where).json()["error"]
    assert err["by"] == "user:eve" and "locked by eve" in err["message"]
    op = {"flow_id": f, "type": "node_updated", "payload": {"node_id": "n1", "set": {"label": "E"}}}
    assert sfs("eve", "POST", f"/api/projects/{a}/ops", json={"ops": [op]}).json()["results"][0]["op"]["actor"] == "user:eve"


def test_websockets_follow_project_roles(sfs):
    (a, fa), (b, fb) = sfs.project("A"), sfs.project("B")
    sfs.provider.roles["eve"] = {a: VIEW}
    for path in (f"/ws/project/{a}", f"/ws/flow/{fa}"):
        with sfs.ws("eve", path) as ws:
            ws.send_text("ping")
            assert ws.receive_json() == {"type": "pong"}
    for path in (f"/ws/project/{b}", f"/ws/flow/{fb}"):
        with sfs.ws("eve", path) as ws:
            assert ws.receive()["code"] == 4401


# ── Running ──────────────────────────────────────────────────────────────────

def test_someone_who_may_only_run_runs_the_saved_flow_whatever_they_send(sfs):
    a, f = sfs.project("A", [node("n1", "df = pd.DataFrame({'x': ['saved']})")])
    sfs.provider.roles.update(olga={EVERY: RUN}, eve={EVERY: EDIT})
    evil = {"id": f, "nodes": [node("n1", "df = pd.DataFrame({'x': ['injected']})")], "edges": []}
    body = {"project_id": a, "flow_id": f, "flow_state": evil}
    assert sfs("olga", "POST", "/api/execute/run", json=body).status_code == 200
    assert frame_cache.load_frame(a, "n1")["x"].tolist() == ["saved"]
    assert sfs("eve", "POST", "/api/execute/run", json=body).status_code == 200
    assert frame_cache.load_frame(a, "n1")["x"].tolist() == ["injected"]
    runs = sfs("eve", "GET", "/api/runs/").json()
    assert [r["started_by"] for r in runs] == ["Eve", "Olga"]
    sfs.provider.roles["zed"] = {"elsewhere": VIEW}
    assert sfs("zed", "GET", "/api/runs/").json() == []


# ── Connections ──────────────────────────────────────────────────────────────

def test_a_closed_connection(sfs, tmp_path):
    a, f = sfs.project("A", [node("n1")])
    sfs.provider.roles.update(eve={EVERY: EDIT}, olga={EVERY: RUN})
    for name in ("open", "payroll"):
        r = sfs("admin", "POST", "/api/connections/", json={"name": name, "dialect": "sqlite", "database": str(tmp_path / f"{name}.sqlite")})
        assert r.status_code == 201, r.text
    sfs.provider.closed = {"payroll": ["admin"]}
    cid = next(c["id"] for c in sfs("admin", "GET", "/api/connections/").json() if c["name"] == "payroll")
    assert [c["name"] for c in sfs("eve", "GET", "/api/connections/").json()] == ["open"]
    assert [c["name"] for c in sfs("eve", "GET", "/api/explore/sources").json()["connections"]] == ["open"]
    for method, path, kw in [("POST", f"/api/connections/{cid}/test", {}), ("GET", "/api/explore/schemas?connection=payroll", {}),
                             ("POST", "/api/data/read", {"json": {"connection": "payroll", "sql": "SELECT 1"}}),
                             ("POST", "/api/execute/flush-persist", {"json": {"table_name": "t", "target": "payroll"}})]:
        r = sfs("eve", method, path, **kw)
        assert r.status_code == 403 and "payroll" in r.json()["detail"], (path, r.text)

    # In a run of their own edit, only the node that asks for it fails
    use = node("n2", "get_engine('payroll')\ndf = pd.DataFrame({'x': [1]})")
    flow = sfs("admin", "GET", f"/api/projects/{a}").json()["flows"][0]
    edited = {**flow, "nodes": [*flow["nodes"], use]}
    sfs("eve", "POST", "/api/execute/run", json={"project_id": a, "flow_id": f, "flow_state": edited})
    run = sfs("eve", "GET", "/api/runs/").json()[0]
    assert run["status"] == "error" and "don't have access to the connection 'payroll'" in run["error"]

    # Saving it is refused, so a schedule or an operator can't use it for them
    r = sfs("eve", "PUT", f"/api/projects/{a}", json={"flows": [edited]})
    assert r.status_code == 403 and "payroll" in r.json()["detail"]
    assert sfs("admin", "PUT", f"/api/projects/{a}", json={"flows": [edited]}).status_code == 200
    assert sfs("eve", "PUT", f"/api/projects/{a}", json={"flows": [edited]}).status_code == 200      # it was there already

    # Someone who may only run uses the saved flow's connections
    sfs("olga", "POST", "/api/execute/run", json={"project_id": a, "flow_id": f, "flow_state": {}})
    assert sfs("olga", "GET", "/api/runs/").json()[0]["status"] == "ok"


# ── Persisted tables and reports ─────────────────────────────────────────────

def test_persisted_tables_and_reports_follow_the_projects_that_write_them(sfs):
    (a, fa), (b, fb) = sfs.project("A"), sfs.project("B")
    for pid, fid, name in ((a, fa, "ta"), (b, fb, "tb"), (None, None, "nobody")):
        w = {"project_id": pid, "flow_id": fid, "node_id": "n"} if pid else None
        report_store.persist_frame(name, pa.table({"x": [1]}), w)
        report_store.publish_report(f"r{name}", pa.table({"x": [1]}), "dashboard", "", w)
    sfs.provider.roles.update(eve={a: EDIT, b: VIEW}, val={b: VIEW}, all={EVERY: VIEW})

    def tables(who):
        return {t["name"] for t in sfs(who, "GET", "/api/persist/tables").json()["tables"]}

    def reports(who):
        return {r["name"] for r in sfs(who, "GET", "/api/reports/").json()["reports"]}
    assert (tables("eve"), tables("val"), tables("all")) == ({"ta", "tb"}, {"tb"}, {"ta", "tb", "nobody"})
    assert (reports("eve"), reports("val"), reports("all")) == ({"rta", "rtb"}, {"rtb"}, {"rta", "rtb", "rnobody"})
    assert {p["table"] for p in sfs("val", "GET", "/api/explore/sources").json()["persisted"]} == {"tb"}
    v = sfs("val", "GET", "/api/reports/visible").json()
    assert v == {"all": False, "names": ["rtb"], "hidden": ["rta"], "others": False, "edit": False}

    for body in ({"persisted": "ta"}, {"report": "rta"}):
        assert sfs("val", "POST", "/api/data/read", json=body).status_code == 404       # not even that it exists
        assert sfs("eve", "POST", "/api/data/read", json=body).status_code == 200
    q = {"source": {"kind": "persist", "table": "ta"}, "payload": {}}
    assert sfs("val", "POST", "/api/explore/query", json=q).status_code == 404
    assert sfs("eve", "POST", "/api/persist/drop", json={"tables": ["ta", "tb"]}).status_code == 403
    assert sfs("eve", "POST", "/api/persist/drop", json={"tables": ["ta"]}).json()["dropped"] == ["ta"]
    for method, path, kw in [("POST", "/api/reports/drop", {"json": {"reports": ["rtb"]}}),
                             ("PATCH", "/api/reports/rtb", {"json": {"title": "x"}}),
                             ("PUT", "/api/reports/drafts/rtb", {"json": {"code": "x"}}),
                             ("PUT", "/api/reports/drafts/brand_new", {"json": {"code": "x"}})]:
        assert sfs("eve", method, path, **kw).status_code == 403, path
    assert sfs("eve", "PATCH", "/api/reports/rta", json={"title": "x"}).status_code == 200


# ── MCP ──────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_agents_have_the_rights_of_the_person_whose_token_they_use(sfs, monkeypatch):
    from mcp import Client

    from app.mcp import server
    (a, fa), (b, fb) = sfs.project("A", [node("n1")]), sfs.project("B", [node("n1")])
    sfs.provider.roles["eve"] = {a: EDIT, b: RUN}

    async def eve(_conn):
        return Principal(id="id-eve", name="Eve", login="eve")
    monkeypatch.setattr(sfs.provider, "authenticate", eve)
    c_id, _ = None, None
    async with Client(server.build()) as c:
        async def call(tool, **args):
            r = await c.call_tool(tool, args)
            return r.structured_content["error"]["code"] if r.is_error else r.structured_content
        assert {f["project"] for f in (await call("list_flows"))["flows"]} == {"A", "B"}
        add = {"kind": "python", "title": "T", "code": "df = pd.DataFrame({'x': [1]})"}
        assert (await call("add_node", flow_id=fa, **add))["node_id"]
        assert await call("add_node", flow_id=fb, **add) == "forbidden"
        assert (await call("create_flow", name="New"))["project"] == "A"          # the only one she can edit
        # In B she may run, and runs what was saved, not unsaved edits
        fo.apply(b, [fo.op(fb, "node_updated", {"node_id": "n1", "set": {"code": "df = pd.DataFrame({'x': ['unsaved']})"}})], "user")
        assert (await call("run_flow", flow_id=fb, confirm=True))["status"] == "ok"
        assert frame_cache.load_frame(b, "n1")["x"].tolist() == [1]
        del sfs.provider.roles["eve"][b]
        assert await call("get_flow", flow_id=fb) == "not_found"
    assert any(o["actor"] == "agent:mcp (eve)" for o in fo.history(a, fa)), {o["actor"] for o in fo.history(a, fa)}


# ── Audit events ─────────────────────────────────────────────────────────────

def test_changes_refusals_and_runs_become_events_without_contents(sfs):
    events = []
    a, f = sfs.project("A", [node("n1", "SECRET_CODE = 1\ndf = pd.DataFrame()")])
    sfs.provider.roles["val"] = {EVERY: VIEW}
    audit.add_sink(events.append)
    try:
        sfs("admin", "POST", "/api/connections/", json={"name": "pg", "dialect": "postgresql", "password": "hunter2"})
        sfs("val", "DELETE", f"/api/projects/{a}")
        sfs("admin", "POST", f"/api/projects/{a}/ops", json={"ops": []})                    # quiet
        sfs("admin", "GET", "/api/projects/")
        flow = sfs("admin", "GET", f"/api/projects/{a}").json()["flows"][0]
        flow["nodes"].append(node("n2"))
        sfs("admin", "PUT", f"/api/projects/{a}", json={"flows": [flow]})
        sfs("admin", "POST", "/api/execute/run", json={"project_id": a, "flow_id": f, "flow_state": flow})
    finally:
        audit.remove_sink(events.append)
        audit._sinks.clear()
    got = {(e["action"], e["who"]["login"], e["ok"]) for e in events}
    assert got == {("connections.create_connection", "admin", True), ("projects.delete_project", "val", False),
                   ("projects.save_project", "admin", True), ("execute.run_flow", "admin", True), ("run.finished", "admin", True)}
    saved = next(e for e in events if e["action"] == "projects.save_project")
    assert saved["project"] == a and saved["detail"]["changes"] == {"node_added": 1}
    text = json.dumps(events)
    assert "hunter2" not in text and "SECRET_CODE" not in text


def test_quiet_events_name_real_routes():
    from app.core.app_factory import create_app
    import os
    os.environ["SFS_DESKTOP"] = "1"
    try:
        routes = list(_routes(create_app().routes))
    finally:
        del os.environ["SFS_DESKTOP"]
    names = {f"{getattr(d.dependency, GUARD_ATTR)}.{r.endpoint.__name__}" for r, _, deps in routes for d in deps
             if hasattr(d.dependency, GUARD_ATTR)}
    assert audit.QUIET <= names, audit.QUIET - names
