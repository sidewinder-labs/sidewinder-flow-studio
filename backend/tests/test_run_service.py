"""Runs started by hand: recorded node by node, with what they printed, and
running one node with only the upstream work it needs."""
import asyncio
import json
import os
import sys

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core import database, frame_cache
from app.core.config import settings
from app.services import flow_ops as fo
from app.services import project_service as ps
from app.services import run_service as rs

MAPS = {"urls": {}, "storage": {}, "dialects": {}, "cargs": {}, "write_opts": {}}


@pytest.fixture
def flow(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "PROJECTS_DIR", str(tmp_path / "projects"))
    monkeypatch.setattr(settings, "FRAME_CACHE_DIR", str(tmp_path / "frames"))
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/meta.db")
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "AsyncSessionLocal", async_sessionmaker(engine, expire_on_commit=False))
    asyncio.run(database.init_db())
    fo.reset_for_tests()
    p = ps.create_project("P")
    pid, fid = p["id"], p["flows"][0]["id"]
    codes = {"a": "print('making a')\ndf = pd.DataFrame({'x': [1, 2, 3]})",
             "b": "print('rows', len(df))\ndf = df[df.x > 1]", "c": "df = df.assign(y=df.x * 2)"}
    fo.apply(pid, [fo.op(fid, "node_added", {"node": {"id": n, "type": "processor", "data": {
        "label": n.upper(), "engine": "pandas", "code": c}}}) for n, c in codes.items()], "user")
    fo.apply(pid, [fo.op(fid, "edge_added", {"edge": {"id": f"{s}{t}", "source": s, "target": t}})
                   for s, t in ("ab", "bc")], "user")
    yield pid, fid
    asyncio.run(engine.dispose())


def live(pid, fid):
    return next(f for f in fo.live_flows(pid) if f["id"] == fid)


def run(pid, fid, **kw):
    return asyncio.run(rs.run(pid, live(pid, fid), MAPS, **kw))


def test_a_run_is_recorded_with_its_nodes_and_output(flow):
    pid, fid = flow
    out = run(pid, fid, actor="agent:claude")
    assert out["status"] == "ok" and out["output"] == {"a": "making a\n", "b": "rows 3\n"}

    async def rows():
        from app.models.run_history import RunHistory
        from app.models.run_log import RunLog
        async with database.AsyncSessionLocal() as db:
            return await db.get(RunHistory, out["run_id"]), await db.get(RunLog, out["run_id"])
    hist, log = asyncio.run(rows())
    assert hist.status == "ok" and hist.trigger == "agent" and hist.nodes_error == 0
    assert log.actor == "agent:claude" and {r["node_id"] for r in json.loads(log.results)} >= {"a", "b", "c"}
    assert not type(sys.stdout).__name__ == "_Proxy"


def test_a_failing_node_is_reported(flow):
    pid, fid = flow
    fo.apply(pid, [fo.op(fid, "node_updated", {"node_id": "b", "set": {"code": "df = df['nope']"}})], "user")
    out = run(pid, fid)
    assert out["status"] == "error" and "nope" in out["error"]


def test_running_one_node_runs_only_what_is_missing_or_changed(flow):
    pid, fid = flow
    assert rs.nodes_to_run(pid, live(pid, fid), "b") == ({"a", "b"}, [])       # nothing has run
    out = run(pid, fid, only_nodes={"a", "b"})
    assert {r["node_id"] for r in out["results"]} == {"a", "b"}
    assert not frame_cache.has_frame(pid, "c")
    assert rs.nodes_to_run(pid, live(pid, fid), "c") == ({"c"}, ["a", "b"])
    run(pid, fid, only_nodes={"c"})
    assert rs.output_state(pid, live(pid, fid), "c") == "current"
    fo.apply(pid, [fo.op(fid, "node_updated", {"node_id": "a", "set": {"code": "df = pd.DataFrame({'x': [9]})"}})],
             "user")
    assert rs.output_state(pid, live(pid, fid), "c") == "outdated"
    assert rs.nodes_to_run(pid, live(pid, fid), "c") == ({"a", "b", "c"}, [])


def test_a_moved_node_does_not_need_to_run_again(flow):
    pid, fid = flow
    run(pid, fid)
    old = frame_cache.frame_path(pid, "a")
    before = os.stat(old).st_mtime
    fo.apply(pid, [fo.op(fid, "node_updated", {"node_id": "a", "fields": {"position": {"x": 9, "y": 9}}})], "user")
    assert rs.nodes_to_run(pid, live(pid, fid), "c")[0] == {"c"} and os.stat(old).st_mtime == before
