"""sfs.read's backend: one source as Arrow, with Explore's guardrails."""
import pyarrow as pa
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import data as data_api
from app.core import frame_cache, report_store
from app.core.config import settings
from app.core.database import get_db


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "PROJECTS_DIR", str(tmp_path / "projects"))
    monkeypatch.setattr(settings, "FRAME_CACHE_DIR", str(tmp_path / "frames"))
    monkeypatch.setattr(settings, "REPORTS_DIR", str(tmp_path / "reports"))
    monkeypatch.setattr(settings, "PERSIST_DB", str(tmp_path / "reports" / "persist.duckdb"))
    app = FastAPI()
    app.include_router(data_api.router, prefix="/api/data")
    return TestClient(app)


def _arrow(resp) -> pa.Table:
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"] == "application/vnd.apache.arrow.stream"
    return pa.ipc.open_stream(resp.content).read_all()


def test_reads_a_persisted_table(client):
    report_store.persist_frame("Orders", pa.table({"id": [1, 2, 3], "amount": [5.0, 6.0, 7.0]}))
    t = _arrow(client.post("/api/data/read", json={"persisted": "orders"}))
    assert t.num_rows == 3 and t.column_names == ["id", "amount"]
    t = _arrow(client.post("/api/data/read", json={"persisted": "orders", "columns": ["amount"], "limit": 2}))
    assert t.column_names == ["amount"] and t.num_rows == 2


def test_reads_a_report_but_not_sfs_tables(client):
    report_store.publish_report("Sales", pa.table({"x": [1, 2]}), "dashboard")
    assert _arrow(client.post("/api/data/read", json={"report": "sales"})).num_rows == 2
    assert client.post("/api/data/read", json={"report": "_reports"}).status_code == 404


def test_reads_a_node_output_by_flow_and_node(client):
    client.app.dependency_overrides = {}
    from app.services import project_service
    p = project_service.create_project("P")
    project_service.save_project(p["id"], {"flows": [{"id": "f1", "name": "F", "nodes": [
        {"id": "n1", "type": "processor", "data": {"label": "N"}}], "edges": []}]})
    frame_cache.store_frame_arrow(p["id"], "n1", pa.table({"v": [10, 20]}))
    t = _arrow(client.post("/api/data/read", json={"flow": "f1", "node": "n1"}))
    assert t.column("v").to_pylist() == [10, 20]
    r = client.post("/api/data/read", json={"flow": "f1", "node": "never"})
    assert r.status_code == 404 and "persist the node" in r.json()["detail"]


def test_row_cap_cuts_and_says_so(client, monkeypatch):
    monkeypatch.setattr(settings, "REPORTS_READ_ROW_CAP", 5)
    report_store.persist_frame("big", pa.table({"i": list(range(20))}))
    r = client.post("/api/data/read", json={"persisted": "big"})
    assert _arrow(r).num_rows == 5 and r.headers["X-SFS-Truncated"] == "1"
    r = client.post("/api/data/read", json={"persisted": "big", "limit": 3})
    assert _arrow(r).num_rows == 3


def test_missing_and_unspecified_sources(client):
    assert client.post("/api/data/read", json={"persisted": "nope"}).status_code == 404
    assert client.post("/api/data/read", json={}).status_code == 400


def test_reads_a_connection_table_and_query(client, tmp_path, monkeypatch):
    import sqlalchemy as sa
    db = tmp_path / "src.sqlite"
    eng = sa.create_engine(f"sqlite:///{db}")
    with eng.begin() as c:
        c.exec_driver_sql("CREATE TABLE sales (region TEXT, amount REAL)")
        c.exec_driver_sql("INSERT INTO sales VALUES ('EU', 1.5), ('US', 2.5), ('EU', 3.0)")

    async def engine(_db, name):
        if name != "src":
            from fastapi import HTTPException
            raise HTTPException(404, f"Connection '{name}' not found")
        return eng, "sqlite"
    from app.api import explore
    monkeypatch.setattr(explore, "_engine", engine)

    async def no_db():
        yield None
    client.app.dependency_overrides[get_db] = no_db
    t = _arrow(client.post("/api/data/read", json={"connection": "src", "table": "sales"}))
    assert t.num_rows == 3
    t = _arrow(client.post("/api/data/read", json={
        "connection": "src", "sql": "SELECT region, SUM(amount) AS total FROM sales GROUP BY region"}))
    assert sorted(t.column("region").to_pylist()) == ["EU", "US"]
    r = client.post("/api/data/read", json={"connection": "src", "sql": "DELETE FROM sales"})
    assert r.status_code == 400 and "SELECT" in r.json()["detail"]
    assert client.post("/api/data/read", json={"connection": "nope", "table": "x"}).status_code == 404
