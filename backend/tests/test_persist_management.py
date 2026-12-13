"""Managing persisted data: listing with writers and orphans, dropping,
compacting, and the save-time offer to drop a table a save leaves behind."""
import os
import threading
import time

import pyarrow as pa
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import persist as persist_api
from app.api import projects as projects_api
from app.core import report_store
from app.core.config import settings
from app.engine.active_runs import tracking
from app.scheduler import scheduler
from app.services import persist_service


def _flow(fid, nodes=()):
    trigger = {"id": f"{fid}-start", "type": "trigger", "position": {"x": 0, "y": 0},
               "data": {"label": "Start", "run_mode": "manual", "cron": "", "timezone": "UTC"}}
    return {"id": fid, "name": fid, "active": True, "nodes": [trigger, *nodes], "edges": []}


def _node(nid, *, label=None, table=None, enabled=True, target="local"):
    data = {"label": label or nid, "engine": "pandas", "code": ""}
    data["persist"] = {"enabled": enabled, "target": target, **({"table_name": table} if table else {})}
    return {"id": nid, "type": "processor", "position": {"x": 0, "y": 0}, "data": data}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "PROJECTS_DIR", str(tmp_path / "projects"))
    monkeypatch.setattr(settings, "FRAME_CACHE_DIR", str(tmp_path / "frames"))
    monkeypatch.setattr(settings, "PERSIST_DB", str(tmp_path / "persist.duckdb"))
    for job in scheduler._scheduler.get_jobs():
        job.remove()
    app = FastAPI()
    app.include_router(projects_api.router, prefix="/api/projects")
    app.include_router(persist_api.router, prefix="/api/persist")
    yield TestClient(app)
    for job in scheduler._scheduler.get_jobs():
        job.remove()


def _project(client, name, flows):
    pid = client.post("/api/projects/", json={"name": name}).json()["id"]
    assert client.put(f"/api/projects/{pid}", json={"flows": flows}).status_code == 200
    return pid


def _persist(table, rows=3, **writer):
    report_store.persist_frame(table, pa.table({"x": list(range(rows))}), writer or None)


def _listed(client):
    return {t["name"]: t for t in client.get("/api/persist/tables").json()["tables"]}


def test_list_shows_rows_writers_and_orphans(client):
    # One table written by two projects, one by a node named after its label,
    # one nothing writes, and one persisted to a connection (never listed)
    a = _project(client, "A", [_flow("fa", [_node("n1", table="shared"), _node("n2", label="Daily sales")])])
    b = _project(client, "B", [_flow("fb", [_node("n3", table="shared"), _node("n4", table="remote", target="wh")])])
    _persist("shared", 5, project_id=a, flow_id="fa", node_id="n1")
    _persist("daily_sales", 2)
    _persist("forgotten", 1)

    got = _listed(client)
    assert set(got) == {"shared", "daily_sales", "forgotten"}            # no metadata table, no "remote"
    assert got["shared"]["rows"] == 5 and got["shared"]["columns"] == 1
    assert {w["project_id"] for w in got["shared"]["writers"]} == {a, b}
    assert got["shared"]["written_by"] == {"project_id": a, "flow_id": "fa", "node_id": "n1"}
    assert got["shared"]["written_at"] > time.time() - 60
    assert got["daily_sales"]["writers"][0]["label"] == "Daily sales" and not got["daily_sales"]["orphaned"]
    assert got["forgotten"]["orphaned"] and got["forgotten"]["writers"] == []
    assert all(t["size_bytes"] >= 0 for t in got.values())   # a few tiny rows can take no block of their own
    body = client.get("/api/persist/tables").json()
    assert body["file_bytes"] >= body["used_bytes"] > 0


def test_renaming_a_node_leaves_its_table_orphaned(client):
    pid = _project(client, "A", [_flow("f", [_node("n1", label="Daily sales")])])
    _persist("daily_sales")
    assert not _listed(client)["daily_sales"]["orphaned"]
    client.put(f"/api/projects/{pid}", json={"flows": [_flow("f", [_node("n1", label="Weekly sales")])]})
    assert _listed(client)["daily_sales"]["orphaned"]


def test_an_empty_installation_lists_nothing(client):
    assert client.get("/api/persist/tables").json() == {
        "file_bytes": 0, "used_bytes": 0, "reclaimable_bytes": 0, "tables": []}


def test_drop_refuses_a_table_a_running_flow_writes(client):
    pid = _project(client, "A", [_flow("f", [_node("n1", table="busy")])])
    _persist("busy"); _persist("orphan")
    with tracking(pid, "f"):
        r = client.post("/api/persist/drop", json={"tables": ["busy", "orphan", "nope"]}).json()
    assert r["dropped"] == ["orphan"]
    assert {x["table"]: x["reason"] for x in r["refused"]}.keys() == {"busy", "nope"}
    assert set(_listed(client)) == {"busy"}
    import duckdb
    con = duckdb.connect(settings.PERSIST_DB, read_only=True)
    try:                                                     # its metadata went with it
        assert con.execute(f"SELECT table_name FROM {report_store.META_TABLE}").fetchall() == [("busy",)]
    finally:
        con.close()


def _big(table, rows=400_000):
    import duckdb
    con = duckdb.connect(settings.PERSIST_DB)
    try:
        con.execute(f'CREATE OR REPLACE TABLE "{table}" AS SELECT range AS i, md5(range::VARCHAR) AS s FROM range({rows})')
    finally:
        con.close()


def test_compact_shrinks_the_file_and_keeps_every_row(client):
    # DuckDB gives back free space at the end of the file by itself; space
    # freed before a table that stays is what only compacting reclaims
    _big("big")
    _persist("keep", 1000)
    assert _listed(client)["big"]["size_bytes"] > 5 * 2**20      # 400,000 rows of hashes: several MB
    assert client.post("/api/persist/drop", json={"tables": ["big"]}).json()["dropped"] == ["big"]
    listed = client.get("/api/persist/tables").json()
    assert listed["reclaimable_bytes"] > 0                      # dropped, but the file kept its size

    r = client.post("/api/persist/compact")
    assert r.status_code == 200, r.text
    before, after = r.json()["before_bytes"], r.json()["after_bytes"]
    assert after < before / 3
    assert os.path.getsize(settings.PERSIST_DB) == after
    assert report_store.load_persist("keep").num_rows == 1000
    assert _listed(client)["keep"]["written_at"] is not None     # metadata survived
    assert not persist_service._compact_path().exists() and not persist_service._bak_path().exists()


def test_compact_refuses_while_a_flow_runs(client):
    _persist("t")
    with tracking("p", "f"):
        r = client.post("/api/persist/compact")
    assert r.status_code == 409 and "running" in r.json()["detail"]


def test_a_persist_during_compaction_waits_for_it(client):
    _persist("t", 10)
    _big("big", 100_000)
    order = []

    def writer():
        _persist("late", 7)
        order.append("write")

    def pause():                       # compaction holds the file: start a write now
        t.start()
        time.sleep(0.5)
        order.append("swap")

    t = threading.Thread(target=writer)
    persist_service.compact(_between_copy_and_swap=pause)
    t.join(10)
    assert order == ["swap", "write"]
    assert report_store.load_persist("late").num_rows == 7 and report_store.load_persist("t").num_rows == 10


def test_a_compaction_stopped_before_the_swap_leaves_the_original(client):
    _persist("t", 10)

    def crash():
        raise KeyboardInterrupt("power cut")
    with pytest.raises(KeyboardInterrupt):
        persist_service.compact(_between_copy_and_swap=crash)
    assert persist_service._compact_path().exists()             # the copy is left behind
    assert report_store.load_persist("t").num_rows == 10         # the original is untouched
    persist_service.cleanup_leftovers()                          # next start tidies up
    assert not persist_service._compact_path().exists()
    assert report_store.load_persist("t").num_rows == 10


def test_startup_restores_the_original_if_the_swap_stopped_halfway(client):
    _persist("t", 10)
    os.replace(settings.PERSIST_DB, persist_service._bak_path())   # original moved aside, copy not in yet
    persist_service.cleanup_leftovers()
    assert report_store.load_persist("t").num_rows == 10
    assert not persist_service._bak_path().exists()


def test_save_offers_to_drop_a_table_it_leaves_behind(client):
    pid = _project(client, "A", [_flow("f", [_node("n1", table="sales"), _node("n2", table="stock")])])
    other = _project(client, "B", [_flow("g", [_node("m1", table="stock")])])
    _persist("sales"); _persist("stock")
    off = [_flow("f", [_node("n1", table="sales", enabled=False), _node("n2", table="stock", enabled=False)])]

    # stock is still written by project B, so only sales is offered
    assert client.post(f"/api/projects/{pid}/left-behind", json={"flows": off}).json() == {
        "tables": [{"table": "sales", "nodes": ["n1"]}], "reports": []}

    # Unticked: saved, the table stays and shows as orphaned
    assert client.put(f"/api/projects/{pid}", json={"flows": off}).status_code == 200
    assert _listed(client)["sales"]["orphaned"]

    # Ticked: the table goes; a table the save doesn't leave behind is never dropped
    client.put(f"/api/projects/{pid}", json={"flows": [_flow("f", [_node("n1", table="sales")])]})
    r = client.put(f"/api/projects/{pid}", json={"flows": off, "drop_tables": ["sales", "stock"]}).json()
    assert r["persist_dropped"] == ["sales"]
    assert set(_listed(client)) == {"stock"} and other


def test_deleting_a_node_and_changing_a_table_name_are_offered_too(client):
    pid = _project(client, "A", [_flow("f", [_node("n1", table="old_name"), _node("n2", table="gone")])])
    _persist("old_name"); _persist("gone")
    renamed = [_flow("f", [_node("n1", table="new_name")])]                 # n2 deleted, n1 renamed
    got = client.post(f"/api/projects/{pid}/left-behind", json={"flows": renamed}).json()["tables"]
    assert [t["table"] for t in got] == ["gone", "old_name"]
