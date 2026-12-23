"""The operation log: every edit to a flow, its working copy, versions, locks
and what happens when the saved file changes another way."""
import json

import pytest

from app.core.config import settings
from app.services import flow_ops as fo
from app.services import project_service as ps


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "PROJECTS_DIR", str(tmp_path / "projects"))
    fo.reset_for_tests()
    events = []
    monkeypatch.setattr(fo.ws_manager, "publish", lambda ch, m: events.append((ch, m)))
    p = ps.create_project("P")
    p["events"] = events
    p["fid"] = p["flows"][0]["id"]
    return p


def node(nid="n1", code="df = 1", **data):
    return {"id": nid, "type": "processor", "position": {"x": 0, "y": 0},
            "data": {"label": nid, "engine": "pandas", "code": code, **data}}


def add(p, n, actor="user", **kw):
    return fo.apply(p["id"], [fo.op(p["fid"], "node_added", {"node": n})], actor, **kw)[0]


def update(p, nid, actor="user", expected=None, fields=None, unset=(), **data):
    return fo.apply(p["id"], [fo.op(p["fid"], "node_updated",
                    {"node_id": nid, "set": data, "unset": list(unset), "fields": fields or {}}, expected)], actor)[0]


def live_node(p, nid):
    flow = next(f for f in fo.snapshot(p["id"])["flows"] if f["id"] == p["fid"])
    return next((n for n in flow["nodes"] if n["id"] == nid), None)


def version(p, nid):
    return fo.snapshot(p["id"])["versions"][p["fid"]][nid]


# ── Operations ───────────────────────────────────────────────────────────────

def test_an_edit_changes_the_working_copy_not_the_saved_file(project):
    r = add(project, node())
    assert r["ok"] and r["op"]["type"] == "node_added" and r["op"]["actor"] == "user"
    assert live_node(project, "n1")["data"]["code"] == "df = 1"
    assert all(n["id"] != "n1" for n in ps.get_project(project["id"])["flows"][0]["nodes"])
    assert fo.snapshot(project["id"])["unsaved"] is True


def test_every_op_is_logged_in_order_and_published(project):
    add(project, node())
    update(project, "n1", code="df = 2")
    ops = fo.history(project["id"], project["fid"])
    assert [o["type"] for o in ops] == ["node_added", "node_updated"]
    assert ops[1]["seq"] == ops[0]["seq"] + 1 and ops[1]["before"]["set"] == {"code": "df = 1"}
    published = [m["op"] for ch, m in project["events"] if m["type"] == "flow_op"]
    assert [o["seq"] for o in published] == [o["seq"] for o in ops]
    assert project["events"][0][0] == f"project:{project['id']}"


def test_an_edit_that_changes_nothing_is_not_an_operation(project):
    add(project, node())
    r = update(project, "n1", code="df = 1")
    assert r["ok"] and r["op"] is None
    assert len(fo.history(project["id"], project["fid"])) == 1


def test_flows_edges_and_removing_a_node_with_its_edges(project):
    pid = project["id"]
    new = {"id": "f2", "name": "Second", "active": True, "imports": "", "nodes": [node("a"), node("b")], "edges": []}
    assert fo.apply(pid, [fo.op("f2", "flow_added", {"flow": new})], "user")[0]["ok"]
    fo.apply(pid, [fo.op("f2", "edge_added", {"edge": {"id": "e1", "source": "a", "target": "b"}}),
                   fo.op("f2", "flow_updated", {"set": {"name": "Renamed"}})], "user")
    f2 = next(f for f in fo.snapshot(pid)["flows"] if f["id"] == "f2")
    assert f2["name"] == "Renamed" and len(f2["edges"]) == 1
    fo.apply(pid, [fo.op("f2", "node_removed", {"node_id": "a"})], "user")
    f2 = next(f for f in fo.snapshot(pid)["flows"] if f["id"] == "f2")
    assert [n["id"] for n in f2["nodes"]] == ["b"] and f2["edges"] == []
    fo.apply(pid, [fo.op("f2", "flow_removed", {})], "user")
    assert all(f["id"] != "f2" for f in fo.snapshot(pid)["flows"])


def test_bad_operations_are_refused_and_leave_nothing_behind(project):
    add(project, node())
    cases = [
        (fo.op(project["fid"], "node_updated", {"node_id": "nope", "set": {"code": "x"}}), "not_found"),
        (fo.op("nope", "node_added", {"node": node("z")}), "not_found"),
        (fo.op(project["fid"], "node_added", {"node": node("n1")}), "exists"),
        (fo.op(project["fid"], "edge_added", {"edge": {"id": "e", "source": "n1", "target": "ghost"}}), "invalid"),
        (fo.op(project["fid"], "explode", {}), "invalid"),
    ]
    for item, code in cases:
        r = fo.apply(project["id"], [item], "user")[0]
        assert not r["ok"] and r["error"]["code"] == code, (item, r)
    assert len(fo.history(project["id"], project["fid"])) == 1


# ── Versions ─────────────────────────────────────────────────────────────────

def test_content_raises_the_version_and_moving_does_not(project):
    add(project, node())
    v = version(project, "n1")
    update(project, "n1", fields={"position": {"x": 50, "y": 60}})
    assert version(project, "n1") == v and live_node(project, "n1")["position"] == {"x": 50, "y": 60}
    update(project, "n1", code="df = 2")
    assert version(project, "n1") == v + 1


def test_a_stale_agent_edit_is_refused_with_the_current_node(project):
    add(project, node())
    v = version(project, "n1")
    update(project, "n1", label="Renamed by the user")
    r = update(project, "n1", actor="agent:claude", expected=v, code="df = 3")
    assert r["error"]["code"] == "stale" and r["error"]["version"] == v + 1
    assert r["error"]["node"]["data"]["label"] == "Renamed by the user"
    assert live_node(project, "n1")["data"]["code"] == "df = 1"
    assert update(project, "n1", actor="agent:claude", expected=v + 1, code="df = 3")["ok"]


def test_two_tabs_only_clash_on_the_same_field(project):
    add(project, node())
    v = version(project, "n1")
    assert update(project, "n1", expected=v, label="Tab A")["ok"]
    assert update(project, "n1", expected=v, code="tab B")["ok"]              # another field: both land
    r = update(project, "n1", expected=v, label="Tab B")
    assert r["error"]["code"] == "stale"


# ── Locks ────────────────────────────────────────────────────────────────────

def test_an_agents_edit_locks_the_node_for_the_user_until_it_times_out(project, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(fo, "_now", lambda: clock[0])
    add(project, node())
    assert update(project, "n1", actor="agent:claude", code="df = 2")["ok"]
    r = update(project, "n1", code="df = 'mine'")
    assert r["error"]["code"] == "locked" and r["error"]["by"] == "agent:claude"
    assert "claude" in r["error"]["message"]
    assert update(project, "n1", fields={"position": {"x": 1, "y": 1}})["ok"]   # moving isn't editing
    clock[0] += fo.AGENT_LOCK_S + 1
    assert update(project, "n1", code="df = 'mine'")["ok"]


def test_a_users_lock_refuses_agents_but_not_their_other_tab(project):
    add(project, node())
    assert fo.lock(project["id"], project["fid"], "n1", "user")["ok"]
    r = update(project, "n1", actor="agent:claude", code="x")
    assert r["error"]["code"] == "locked" and "locked by user" in r["error"]["message"]
    r = fo.apply(project["id"], [fo.op(project["fid"], "node_removed", {"node_id": "n1"})], "agent:claude")[0]
    assert r["error"]["code"] == "locked"
    assert update(project, "n1", code="from the other tab")["ok"]
    fo.unlock(project["id"], project["fid"], "n1", "user")
    assert update(project, "n1", actor="agent:claude", code="x")["ok"]


def test_agent_and_user_edit_different_nodes_at_once(project):
    add(project, node("a"))
    add(project, node("b"))
    fo.lock(project["id"], project["fid"], "a", "user")
    assert update(project, "a", code="user")["ok"]
    assert update(project, "b", actor="agent:claude", code="agent")["ok"]


def test_force_unlock_cancels_the_edit_the_agent_was_preparing(project):
    add(project, node(), actor="agent:claude")
    seen = version(project, "n1")
    fo.force_unlock(project["id"], project["fid"], "n1", "user")
    assert fo.locks(project["id"]) == []
    r = update(project, "n1", actor="agent:claude", expected=seen, code="late")
    assert r["error"]["code"] == "stale"
    assert update(project, "n1", expected=seen, code="user takes over")["ok"]


def test_bookkeeping_after_a_run_is_allowed_on_a_locked_node(project):
    add(project, node(persist={"enabled": True, "target": "local"}), actor="agent:claude")
    r = update(project, "n1", persist={"enabled": True, "target": "local", "last_persisted": 5})
    assert r["ok"]


# ── Save, discard, and the file changing another way ─────────────────────────

def test_saving_the_working_copy_leaves_nothing_unsaved(project):
    add(project, node())
    ps.save_project(project["id"], {"flows": fo.live_flows(project["id"])})
    assert fo.snapshot(project["id"])["unsaved"] is False
    assert live_node(project, "n1")


def test_discard_goes_back_to_the_saved_file_as_operations(project):
    add(project, node())
    project["events"].clear()
    fo.discard(project["id"], "user")
    assert live_node(project, "n1") is None and fo.snapshot(project["id"])["unsaved"] is False
    assert [m["op"]["type"] for _, m in project["events"] if m["type"] == "flow_op"] == ["node_removed"]


def test_a_change_to_the_file_merges_into_unsaved_work(project):
    add(project, node("a", code="old"))
    ps.save_project(project["id"], {"flows": fo.live_flows(project["id"])})
    fo.snapshot(project["id"])
    add(project, node("b"))                                      # unsaved
    update(project, "a", label="Unsaved label")
    saved = ps.get_project(project["id"])                        # e.g. a report's code published elsewhere
    next(n for n in saved["flows"][0]["nodes"] if n["id"] == "a")["data"]["code"] = "published"
    ps.save_project(project["id"], {"flows": saved["flows"]})
    a = live_node(project, "a")
    assert a["data"]["code"] == "published" and a["data"]["label"] == "Unsaved label"
    assert live_node(project, "b") is not None
    assert fo.history(project["id"], project["fid"])[-1]["actor"] == "system"


def test_an_agents_change_made_during_a_save_is_kept(project):
    flows = fo.live_flows(project["id"])
    add(project, node("late"), actor="agent:claude")
    ps.save_project(project["id"], {"flows": flows})
    assert live_node(project, "late") is not None and fo.snapshot(project["id"])["unsaved"] is True


# ── On disk ──────────────────────────────────────────────────────────────────

def test_the_working_copy_survives_a_restart(project):
    add(project, node())
    v, seq = version(project, "n1"), fo.snapshot(project["id"])["seq"]
    fo.reset_for_tests()
    s = fo.snapshot(project["id"])
    assert s["seq"] == seq and version(project, "n1") == v and s["unsaved"]
    assert add(project, node("n2"))["op"]["seq"] == seq + 1


def test_a_crash_between_log_and_snapshot_replays_the_log(project):
    add(project, node())
    snap = fo._state_path(project["id"])
    before = snap.read_text()
    update(project, "n1", code="logged, not in the snapshot")
    snap.write_text(before)
    with fo._log_path(project["id"]).open("a") as f:
        f.write('{"seq": 99, "half a li')                         # torn last line
    fo.reset_for_tests()
    assert live_node(project, "n1")["data"]["code"] == "logged, not in the snapshot"


def test_a_project_from_before_the_log_opens_unchanged(project):
    before = ps._path(project["id"]).read_text()
    s = fo.snapshot(project["id"])
    assert s["seq"] == 0 and not s["unsaved"] and s["flows"] == ps.get_project(project["id"])["flows"]
    assert ps._path(project["id"]).read_text() == before


def test_the_log_is_kept_to_a_bounded_length(project, monkeypatch):
    monkeypatch.setattr(fo, "KEEP_OPS", 5)
    add(project, node())
    for i in range(30):
        update(project, "n1", code=f"df = {i}")
    lines = fo._log_path(project["id"]).read_text().splitlines()
    assert len(lines) <= 10 and json.loads(lines[-1])["payload"]["set"]["code"] == "df = 29"


def test_purging_a_project_removes_its_log(project):
    add(project, node())
    ps.delete_project(project["id"])
    assert fo.snapshot(project["id"]) is None
    ps.purge_project(project["id"])
    assert not fo._log_path(project["id"]).exists() and not fo._state_path(project["id"]).exists()


def test_catching_up_or_being_told_to_reload(project):
    seq = fo.snapshot(project["id"])["seq"]
    add(project, node())
    update(project, "n1", code="df = 2")
    assert [o["type"] for o in fo.since(project["id"], seq)] == ["node_added", "node_updated"]
    assert fo.since(project["id"], seq + 2) == []
    fo.reset_for_tests()                                         # a restart: nothing recent to give
    assert fo.since(project["id"], seq) is None and fo.since(project["id"], seq + 99) is None
