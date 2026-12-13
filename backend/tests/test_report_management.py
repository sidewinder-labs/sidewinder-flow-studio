"""Managing reports: who publishes them, clashes, folders, listing orphans and
stale reports, dropping, compacting, and the save/delete offers to drop a
report left behind."""
import asyncio
import time

import duckdb
import pyarrow as pa
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import projects as projects_api
from app.api import reports as reports_api
from app.core import report_store
from app.core.config import settings
from app.engine import executor
from app.scheduler import scheduler
from app.services import report_service


def _flow(fid, nodes=()):
    trigger = {"id": f"{fid}-start", "type": "trigger", "position": {"x": 0, "y": 0},
               "data": {"label": "Start", "run_mode": "manual", "cron": "", "timezone": "UTC"}}
    return {"id": fid, "name": fid, "active": True, "nodes": [trigger, *nodes], "edges": []}


def _report(nid, name=None, **data):
    d = {"label": nid, **({"report_name": name} if name else {}), **data}
    return {"id": nid, "type": "report_out", "position": {"x": 0, "y": 0}, "data": d}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "PROJECTS_DIR", str(tmp_path / "projects"))
    monkeypatch.setattr(settings, "FRAME_CACHE_DIR", str(tmp_path / "frames"))
    monkeypatch.setattr(settings, "REPORTS_DIR", str(tmp_path / "reports"))
    monkeypatch.setattr(settings, "PERSIST_DB", str(tmp_path / "reports" / "persist.duckdb"))
    for job in scheduler._scheduler.get_jobs():
        job.remove()
    app = FastAPI()
    app.include_router(projects_api.router, prefix="/api/projects")
    app.include_router(reports_api.router, prefix="/api/reports")
    yield TestClient(app)
    for job in scheduler._scheduler.get_jobs():
        job.remove()


def _project(client, name, flows):
    pid = client.post("/api/projects/", json={"name": name}).json()["id"]
    assert client.put(f"/api/projects/{pid}", json={"flows": flows}).status_code == 200
    return pid


def _publish(name, rows=3, writer=None, meta=None):
    return report_store.publish_report(name, pa.table({"x": list(range(rows))}), "dashboard", "",
                                       writer, meta)


def _listed(client):
    return {r["name"]: r for r in client.get("/api/reports/").json()["reports"]}


def _run(monkeypatch, pid, flow):
    events = []

    async def broadcast(_flow_id, msg):
        events.append(msg)
    monkeypatch.setattr(executor.ws_manager, "broadcast", broadcast)
    flow = {**flow, "nodes": [*flow["nodes"], {"id": "p", "type": "processor", "data": {
        "label": "Numbers", "engine": "duckdb", "code": "SELECT i AS x FROM range(4) t(i)"}}],
        "edges": [{"id": "e0", "source": flow["nodes"][0]["id"], "target": "p"},
                  *[{"id": f"e{n['id']}", "source": "p", "target": n["id"]}
                    for n in flow["nodes"] if n["type"] == "report_out"]]}
    results = asyncio.run(executor.execute_flow(pid, flow, {}, {}))
    return {r["node_id"]: r for r in results}, events


# ── Publishing ───────────────────────────────────────────────────────────────

def test_a_run_records_its_writer_folder_and_meta(client, monkeypatch):
    pid = _project(client, "Finance", [])
    flow = _flow("f1", [_report("r1", "Monthly Sales", report_description="By region",
                                report_tags=["sales", " eu "])])
    results, events = _run(monkeypatch, pid, flow)
    assert results["r1"]["status"] == "ok" and not results["r1"].get("detail")
    r = _listed(client)["monthly_sales"]
    assert r["title"] == "Monthly Sales" and r["folder"] == "Finance"          # blank folder → project
    assert r["description"] == "By region" and r["tags"] == ["sales", "eu"]
    assert r["written_by"] == {"project_id": pid, "flow_id": "f1", "node_id": "r1"}
    ready = next(e for e in events if e["type"] == "report_ready")
    assert ready["report"] == "monthly_sales" and ready["warning"] is None


def test_two_nodes_with_one_name_are_told_they_clash(client, monkeypatch):
    pid = _project(client, "P", [])
    _run(monkeypatch, pid, _flow("f1", [_report("a", "Sales")]))
    results, events = _run(monkeypatch, pid, _flow("f2", [_report("b", "Sales")]))
    msg = results["b"]["detail"]
    assert "last published by" in msg and "overwrite each other" in msg
    assert next(e for e in events if e["type"] == "report_ready")["warning"] == msg
    # The same node again: no clash
    results, _ = _run(monkeypatch, pid, _flow("f2", [_report("b", "Sales")]))
    assert not results["b"].get("detail")


def test_folder_set_in_meta_survives_a_run_with_a_blank_folder(client, monkeypatch):
    pid = _project(client, "P", [])
    _run(monkeypatch, pid, _flow("f1", [_report("r", "Kpis")]))
    assert client.patch("/api/reports/kpis", json={"folder": "Board/Monthly", "description": "Top"}).status_code == 200
    _run(monkeypatch, pid, _flow("f1", [_report("r", "Kpis")]))
    r = _listed(client)["kpis"]
    assert r["folder"] == "Board/Monthly" and r["description"] == "Top"
    # A folder set on the node wins
    _run(monkeypatch, pid, _flow("f1", [_report("r", "Kpis", report_folder="Ops")]))
    assert _listed(client)["kpis"]["folder"] == "Ops"
    assert client.patch("/api/reports/nope", json={"folder": "x"}).status_code == 404


def test_created_at_is_kept_across_publishes(client):
    _publish("r")
    first = _listed(client)["r"]
    time.sleep(0.01)
    _publish("r")
    again = _listed(client)["r"]
    assert again["created_at"] == first["created_at"] and again["updated_at"] > first["updated_at"]


def test_an_old_reports_file_gains_the_new_columns(client, tmp_path):
    db = tmp_path / "reports" / "reports.duckdb"
    db.parent.mkdir(parents=True)
    with duckdb.connect(str(db)) as con:                        # as 2.5 wrote it
        con.execute("CREATE TABLE _reports (name VARCHAR PRIMARY KEY, kind VARCHAR, code VARCHAR, "
                    "row_count BIGINT, updated_at DOUBLE)")
        con.execute("CREATE TABLE old AS SELECT 1 AS x")
        con.execute("INSERT INTO _reports VALUES ('old', 'explore', '', 1, ?)", [time.time()])
    r = _listed(client)["old"]
    assert r["orphaned"] and r["legacy"] and r["written_by"] is None and r["title"] == "old"
    res = _publish("old", writer={"project_id": "p", "flow_id": "f", "node_id": "n"})
    assert res["clash"] is None                                 # no writer recorded before: no clash


# ── Listing, dropping, compacting ────────────────────────────────────────────

def test_listing_marks_orphans_clashes_and_stale(client, monkeypatch):
    _project(client, "A", [_flow("f1", [_report("r1", "Shared"), _report("r2", "Mine")])])
    _project(client, "B", [_flow("f2", [_report("r3", "Shared")])])
    for n in ("shared", "mine", "lost"):
        _publish(n)
    monkeypatch.setattr(settings, "REPORTS_STALE_DAYS", 0)
    out = client.get("/api/reports/").json()
    r = {x["name"]: x for x in out["reports"]}
    assert r["lost"]["orphaned"] and not r["mine"]["orphaned"]
    assert r["shared"]["clash"] and len(r["shared"]["writers"]) == 2 and not r["mine"]["clash"]
    assert r["mine"]["stale"] and out["stale_days"] == 0
    assert out["file_bytes"] > 0


def test_drop_removes_the_table_and_its_row(client, tmp_path):
    _publish("a")
    _publish("b")
    res = client.post("/api/reports/drop", json={"reports": ["a", "nope"]}).json()
    assert res["dropped"] == ["a"] and res["refused"][0]["report"] == "nope"
    assert set(_listed(client)) == {"b"}
    with duckdb.connect(str(tmp_path / "reports" / "reports.duckdb"), read_only=True) as con:
        assert not con.execute("SELECT 1 FROM duckdb_tables() WHERE table_name = 'a'").fetchone()


def test_compact_gives_space_back_and_keeps_every_report(client):
    for i in range(5):
        _publish(f"r{i}", rows=200_000)
    client.post("/api/reports/drop", json={"reports": ["r0", "r1", "r2", "r3"]})
    before = client.get("/api/reports/").json()
    res = client.post("/api/reports/compact").json()
    assert res["after_bytes"] < res["before_bytes"] == before["file_bytes"]
    assert set(_listed(client)) == {"r4"}
    with duckdb.connect(str(report_store.reports_db_path()), read_only=True) as con:
        assert con.execute('SELECT count(*) FROM "r4"').fetchone()[0] == 200_000


def test_compact_survives_a_stop_between_copy_and_swap(client):
    _publish("keep", rows=10)

    def crash():
        raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        report_service.compact(_between_copy_and_swap=crash)
    report_service.cleanup_leftovers()
    assert set(_listed(client)) == {"keep"}


# ── Save and delete ──────────────────────────────────────────────────────────

def test_save_offers_and_drops_a_report_left_behind(client):
    flows = [_flow("f1", [_report("r1", "Old name")])]
    pid = _project(client, "P", flows)
    _publish("old_name")
    renamed = [_flow("f1", [_report("r1", "New name")])]
    left = client.post(f"/api/projects/{pid}/left-behind", json={"flows": renamed}).json()
    assert left["reports"] == [{"report": "old_name", "nodes": ["r1"]}] and left["tables"] == []
    res = client.put(f"/api/projects/{pid}", json={"flows": renamed, "drop_reports": ["old_name", "other"]}).json()
    assert res["reports_dropped"] == ["old_name"]
    assert "old_name" not in _listed(client)


def test_a_report_another_project_publishes_is_not_offered(client):
    pid = _project(client, "A", [_flow("f1", [_report("r1", "Shared")])])
    _project(client, "B", [_flow("f2", [_report("r2", "Shared")])])
    _publish("shared")
    left = client.post(f"/api/projects/{pid}/left-behind", json={"flows": [_flow("f1")]}).json()
    assert left["reports"] == []
    assert client.get(f"/api/projects/{pid}/delete-preview").json()["reports"] == []


def test_removing_a_flow_or_project_drops_its_reports_when_asked(client):
    pid = _project(client, "P", [_flow("f1", [_report("r1", "One")]), _flow("f2", [_report("r2", "Two")])])
    _publish("one")
    _publish("two")
    assert client.get(f"/api/projects/{pid}/delete-preview", params={"flow_id": "f1"}).json()["reports"] == ["one"]
    client.put(f"/api/projects/{pid}", json={"flows": [_flow("f2", [_report("r2", "Two")])],
                                            "drop_flow_reports": True})
    assert set(_listed(client)) == {"two"}
    res = client.delete(f"/api/projects/{pid}", params={"drop_reports": True}).json()
    assert res["dropped_reports"] == ["two"] and _listed(client) == {}


def test_deleting_without_asking_keeps_reports(client):
    pid = _project(client, "P", [_flow("f1", [_report("r1", "One")])])
    _publish("one")
    client.delete(f"/api/projects/{pid}")
    assert _listed(client)["one"]["orphaned"]


# ── Drafts from the viewer ───────────────────────────────────────────────────

def test_a_draft_changes_nothing_until_published(client, monkeypatch):
    pid = _project(client, "P", [_flow("f1", [_report("r1", "Sales", code="st.write(df)")])])
    _run(monkeypatch, pid, client.get(f"/api/projects/{pid}").json()["flows"][0])
    d = client.put("/api/reports/drafts/sales", json={"code": "st.dataframe(df)", "note": "fix width"}).json()
    assert d["base_code"] == "st.write(df)" and d["kind"] == "dashboard"
    assert [x["name"] for x in client.get("/api/reports/drafts").json()["drafts"]] == ["sales"]
    with duckdb.connect(str(report_store.reports_db_path()), read_only=True) as con:
        assert con.execute("SELECT code FROM _reports WHERE name = 'sales'").fetchone()[0] == "st.write(df)"

    out = client.post("/api/reports/drafts/sales/publish").json()
    assert out["created"] is False and [n["node_id"] for n in out["nodes_updated"]] == ["r1"]
    with duckdb.connect(str(report_store.reports_db_path()), read_only=True) as con:
        assert con.execute("SELECT code FROM _reports WHERE name = 'sales'").fetchone()[0] == "st.dataframe(df)"
    node = client.get(f"/api/projects/{pid}").json()["flows"][0]["nodes"][1]
    assert node["data"]["code"] == "st.dataframe(df)"          # the next run keeps the fix
    assert client.get("/api/reports/drafts").json()["drafts"] == []


def test_a_stale_editor_does_not_undo_a_published_fix(client, monkeypatch):
    stale = [_flow("f1", [_report("r1", "Sales", code="old()")])]
    pid = _project(client, "P", stale)
    _publish("sales", writer={"project_id": pid, "flow_id": "f1", "node_id": "r1"})
    client.put("/api/reports/drafts/sales", json={"code": "new()"})
    client.post("/api/reports/drafts/sales/publish")
    # The editor still had the old code: saving keeps the fix
    saved = client.put(f"/api/projects/{pid}", json={"flows": stale}).json()
    assert saved["flows"][0]["nodes"][1]["data"]["code"] == "new()"
    # A real edit in the editor wins
    edited = [_flow("f1", [_report("r1", "Sales", code="mine()")])]
    saved = client.put(f"/api/projects/{pid}", json={"flows": edited}).json()
    assert saved["flows"][0]["nodes"][1]["data"]["code"] == "mine()"


def test_a_new_live_report_from_a_draft(client):
    client.put("/api/reports/drafts/Revenue Live", json={"code": "st.write(sfs.read(persisted='x'))",
                                                         "folder": "Finance", "title": "Revenue (live)"})
    assert client.post("/api/reports/drafts/revenue_live/publish").json()["created"] is True
    r = _listed(client)["revenue_live"]
    assert r["kind"] == "live" and not r["orphaned"] and r["folder"] == "Finance" and r["title"] == "Revenue (live)"
    assert client.delete("/api/reports/drafts/revenue_live").status_code == 404
    client.put("/api/reports/drafts/revenue_live", json={"code": "x"})
    assert client.delete("/api/reports/drafts/revenue_live").status_code == 200
