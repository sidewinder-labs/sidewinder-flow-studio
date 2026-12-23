"""The working copy over HTTP and WebSocket: two clients on one project."""
import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.services import flow_ops as fo


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "PROJECTS_DIR", str(tmp_path / "projects"))
    monkeypatch.setattr(settings, "FRAME_CACHE_DIR", str(tmp_path / "frames"))
    monkeypatch.setattr(settings, "REPORTS_DIR", str(tmp_path / "reports"))
    monkeypatch.setattr(settings, "PERSIST_DB", str(tmp_path / "reports" / "persist.duckdb"))
    fo.reset_for_tests()
    from app.core.app_factory import create_app
    return TestClient(create_app())                       # no `with`: no scheduler or plugins needed


@pytest.fixture
def project(client):
    p = client.post("/api/projects/", json={"name": "P"}).json()
    return p["id"], p["flows"][0]["id"]


NODE = {"id": "n1", "type": "processor", "position": {"x": 0, "y": 0}, "data": {"label": "A", "code": "df = 1"}}


def _ops(client, pid, *ops, tab="tab-a", **kw):
    r = client.post(f"/api/projects/{pid}/ops", json={"client": tab, "ops": list(ops), **kw})
    assert r.status_code == 200, r.text
    return r.json()


def _add(fid):
    return {"flow_id": fid, "type": "node_added", "payload": {"node": NODE}}


def test_an_edit_in_one_tab_reaches_the_other(client, project):
    pid, fid = project
    with client.websocket_connect(f"/ws/project/{pid}") as tab_b:
        _ops(client, pid, _add(fid))
        msg = tab_b.receive_json()
        assert msg["type"] == "flow_op" and msg["op"]["payload"]["node"]["id"] == "n1"
        assert msg["op"]["client"] == "tab-a" and "before" not in msg["op"]


def test_the_answer_catches_the_client_up(client, project):
    pid, fid = project
    seq = client.get(f"/api/projects/{pid}/live").json()["seq"]
    _ops(client, pid, _add(fid), tab="tab-b")
    r = _ops(client, pid, {"flow_id": fid, "type": "flow_updated", "payload": {"set": {"name": "X"}}}, since=seq)
    assert [o["client"] for o in r["ops"]] == ["tab-b", "tab-a"]


def test_save_commits_the_working_copy(client, project):
    pid, fid = project
    _ops(client, pid, _add(fid))
    assert len(client.get(f"/api/projects/{pid}").json()["flows"][0]["nodes"]) == 1
    with client.websocket_connect(f"/ws/project/{pid}") as ws:
        r = client.put(f"/api/projects/{pid}", json={"from_live": True}).json()
        assert r["unsaved"] is False and len(r["flows"][0]["nodes"]) == 2
        assert ws.receive_json() == {"type": "project_saved", "unsaved": False}
    assert client.get(f"/api/projects/{pid}/live").json()["unsaved"] is False


def test_saving_flows_the_old_way_still_works_and_reaches_open_tabs(client, project):
    pid, fid = project
    flow = client.get(f"/api/projects/{pid}").json()["flows"][0]
    flow["nodes"].append(NODE)
    client.get(f"/api/projects/{pid}/live")
    with client.websocket_connect(f"/ws/project/{pid}") as ws:
        assert client.put(f"/api/projects/{pid}", json={"flows": [flow]}).status_code == 200
        assert ws.receive_json()["op"]["type"] == "node_added"
    assert client.put(f"/api/projects/{pid}", json={}).status_code == 422       # never "save nothing"


def test_discard_and_locks(client, project):
    pid, fid = project
    _ops(client, pid, _add(fid))
    where = {"flow_id": fid, "node_id": "n1"}
    assert client.post(f"/api/projects/{pid}/lock", json=where).json() == {"ok": True}
    assert client.get(f"/api/projects/{pid}/live").json()["locks"][0]["by"] == "user"
    client.post(f"/api/projects/{pid}/unlock", json=where)
    assert client.get(f"/api/projects/{pid}/live").json()["locks"] == []
    fo.apply(pid, [fo.op(fid, "node_updated", {"node_id": "n1", "set": {"code": "agent"}})], "agent:x")
    assert client.post(f"/api/projects/{pid}/lock", json=where).json()["error"]["code"] == "locked"
    client.post(f"/api/projects/{pid}/unlock?force=true", json=where)
    assert client.post(f"/api/projects/{pid}/lock", json=where).json() == {"ok": True}
    r = client.post(f"/api/projects/{pid}/discard").json()
    assert r["unsaved"] is False and len(r["flows"][0]["nodes"]) == 1


def test_unknown_project_is_404(client):
    assert client.get("/api/projects/nope/live").status_code == 404
    assert client.post("/api/projects/nope/ops", json={"ops": []}).status_code == 404
