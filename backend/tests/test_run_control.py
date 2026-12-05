"""Per-flow state (get_state / set_state), retries that run only what failed,
the Stop button (cancel), and Ibis create_table."""
import asyncio
import datetime as dt
import decimal
import threading
import time

import pandas as pd
import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import Base
from app.engine import active_runs, executor, flow_state


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A frame cache, a state table of its own, and a log of broadcasts."""
    monkeypatch.setattr(settings, "FRAME_CACHE_DIR", str(tmp_path / "frames"))
    eng = sa.create_engine(f"sqlite:///{tmp_path / 'meta.db'}")
    from app.models import flow_state as _m  # noqa: F401
    Base.metadata.create_all(eng, tables=[Base.metadata.tables["flow_state"]])
    monkeypatch.setattr(flow_state, "_session", lambda: Session(eng))
    events = []

    async def broadcast(flow_id, msg):
        events.append(msg)
    monkeypatch.setattr(executor.ws_manager, "broadcast", broadcast)
    return events


def node(i, code, engine="pandas", **data):
    return {"id": i, "type": "processor", "data": {"label": i, "engine": engine, "code": code, **data}}


def flow(*nodes, edges=()):
    return {"id": "f1", "nodes": [{"id": "s", "type": "trigger", "data": {"label": "Start"}}, *nodes],
            "edges": [{"id": f"e{i}", "source": a, "target": b} for i, (a, b) in enumerate(edges)]}


def run(f, **kw):
    return {r["node_id"]: r for r in asyncio.run(executor.execute_flow("p", f, {}, {}, **kw))}


# ── state ────────────────────────────────────────────────────────────────────

def test_state_is_kept_between_successful_runs_with_its_types(env):
    code = ("n = get_state('n', 0)\n"
            "set_state('n', n + 1)\n"
            "set_state('since', datetime.datetime(2026, 11, 1, 8, 30))\n"
            "set_state('day', datetime.date(2026, 11, 1))\n"
            "set_state('amount', decimal.Decimal('1.10'))\n"
            "df = pd.DataFrame({'n': [n], 'since_type': [type(get_state('since')).__name__]})")
    f = flow(node("a", code, imports=""), edges=[("s", "a")])
    f["imports"] = "import datetime, decimal"
    for want in (0, 1, 2):
        assert run(f)["a"]["status"] == "ok"
    from app.core.frame_cache import load_frame
    out = load_frame("p", "a")
    assert out["n"].tolist() == [2] and out["since_type"].tolist() == ["datetime"]
    rs = flow_state.RunState(flow_state.load("p", "f1"))
    assert rs.get("n") == 3 and rs.get("day") == dt.date(2026, 11, 1)
    assert rs.get("since") == dt.datetime(2026, 11, 1, 8, 30) and rs.get("amount") == decimal.Decimal("1.10")


def test_a_failed_run_leaves_the_state_as_it_was(env):
    ok = flow(node("a", "set_state('wm', 1)\ndf = pd.DataFrame({'x': [1]})"), edges=[("s", "a")])
    run(ok)
    bad = flow(node("a", "set_state('wm', 2)\ndf = pd.DataFrame({'x': [1]})"),
               node("b", "raise RuntimeError('load failed')"), edges=[("s", "a"), ("a", "b")])
    assert run(bad)["b"]["status"] == "error"
    assert flow_state.load("p", "f1") == {"wm": 1}


def test_set_state_none_deletes_and_bad_values_fail_the_node(env):
    run(flow(node("a", "set_state('x', 5)\nset_state('y', 6)"), edges=[("s", "a")]))
    run(flow(node("a", "set_state('x', None)"), edges=[("s", "a")]))
    assert flow_state.load("p", "f1") == {"y": 6}
    r = run(flow(node("a", "set_state('x', object())"), edges=[("s", "a")]))
    assert r["a"]["status"] == "error" and "can't store a object" in r["a"]["detail"]
    assert flow_state.listing("p", "f1")[0]["key"] == "y"
    assert flow_state.clear("p", "f1") == 1 and flow_state.load("p", "f1") == {}


def test_state_helpers_are_described_for_node_code():
    ctx = executor.build_exec_context({}, {})
    assert ctx["get_state"]("missing", 7) == 7
    ctx["set_state"]("k", [1, 2])
    assert ctx["get_state"]("k") == [1, 2]


# ── retries run only what failed ─────────────────────────────────────────────

def test_a_retry_skips_what_succeeded_and_keeps_its_state(env, tmp_path):
    marker = tmp_path / "loads"
    marker.write_text("")
    load = (f"open(r'{marker}', 'a').write('L')\n"
            "set_state('wm', 42)\n"
            "df = pd.DataFrame({'x': [1, 2]})")
    flaky = (f"if open(r'{marker}').read().count('L') < 2 and not __import__('os').path.exists(r'{marker}.ok'):\n"
             f"    open(r'{marker}.ok', 'w').close()\n"
             "    raise RuntimeError('warehouse busy')\n"
             "df = df.assign(y=df.x * 10)")
    f = flow(node("load", load), node("publish", flaky), edges=[("s", "load"), ("load", "publish")])
    first = asyncio.run(executor.execute_flow("p", f, {}, {}))
    by = {r["node_id"]: r for r in first}
    assert by["publish"]["status"] == "error" and by["load"]["state"] == {"wm": "42"}
    assert flow_state.load("p", "f1") == {}                       # failed attempt saves nothing
    second = {r["node_id"]: r for r in asyncio.run(executor.execute_flow("p", f, {}, {}, retry_of=first))}
    assert "load" not in second and second["publish"]["status"] == "ok"
    assert marker.read_text() == "L"                              # the load ran once
    assert flow_state.load("p", "f1") == {"wm": 42}              # its set_state still counted


def test_a_retry_keeps_the_branches_a_router_ruled_out(env, tmp_path):
    router = {"id": "r", "type": "router", "data": {"label": "Route", "branches": [
        {"label": "big", "expr": "len(df) > 100"}], "default_label": "small"}}
    f = flow(node("a", "df = pd.DataFrame({'x': [1]})"), router,
             node("big", "df = df"), node("small", "raise RuntimeError('boom')"),
             edges=[("s", "a"), ("a", "r")])
    f["edges"] += [{"id": "rb", "source": "r", "target": "big", "sourceHandle": "big"},
                   {"id": "rs", "source": "r", "target": "small", "sourceHandle": "small"}]
    first = asyncio.run(executor.execute_flow("p", f, {}, {}))
    by = {r["node_id"]: r for r in first}
    assert by["r"]["status"] == "ok" and by["r"]["blocks"] == ["big"] and by["small"]["status"] == "error"
    second = {r["node_id"]: r for r in asyncio.run(executor.execute_flow("p", f, {}, {}, retry_of=first))}
    assert set(second) == {"small"}                               # "big" stays ruled out


def test_the_scheduler_retries_only_the_failed_part(env, monkeypatch):
    """The real retry loop: attempt 2 gets attempt 1's results; a Stop isn't retried."""
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    import app.core.database as database
    import app.services.project_service as projects
    from app.scheduler import scheduler
    f = {"id": "f1", "name": "F", "nodes": [{"id": "t", "type": "trigger",
                                             "data": {"retries": 2, "retry_backoff_sec": 1}}], "edges": []}
    monkeypatch.setattr(projects, "get_project", lambda pid: {"flows": [f]})

    @asynccontextmanager
    async def no_db():
        yield SimpleNamespace(execute=lambda q: _done(SimpleNamespace(
            scalars=lambda: SimpleNamespace(all=lambda: []))))
    monkeypatch.setattr(database, "AsyncSessionLocal", no_db)
    recorded = []

    async def record(status, *a, **k):
        recorded.append(status)
    monkeypatch.setattr(scheduler, "_record", record)

    async def no_wait(s):
        pass
    monkeypatch.setattr(scheduler.asyncio, "sleep", no_wait)
    calls = []
    script = [[{"node_id": "a", "status": "ok", "state": {"wm": "1"}}, {"node_id": "b", "status": "error", "detail": "x"}],
              [{"node_id": "b", "status": "error", "detail": "x"}],
              [{"node_id": "b", "status": "ok"}]]

    async def fake(**kw):
        calls.append(kw.get("retry_of"))
        return script[len(calls) - 1]
    monkeypatch.setattr(executor, "execute_flow", fake)
    asyncio.run(scheduler._run_scheduled("p", "f1"))
    assert calls[0] is None
    assert [r["node_id"] for r in calls[1]] == ["a", "b"]
    assert {r["node_id"]: r["status"] for r in calls[2]} == {"a": "ok", "b": "error"}   # "a" carried forward
    assert recorded == ["running", "error", "running", "error", "running", "ok"]

    calls.clear(); recorded.clear()
    script[:] = [[{"node_id": "b", "status": "cancelled", "detail": active_runs.CANCEL_MESSAGE}]]
    asyncio.run(scheduler._run_scheduled("p", "f1"))
    assert len(calls) == 1 and recorded == ["running", "cancelled"]                      # Stop isn't retried
    assert scheduler._trigger_config({"nodes": [{"type": "trigger", "data": {"retry_mode": "all"}}]})[
        "retry_mode"] == "all"


async def _done(v):
    return v


# ── Stop ─────────────────────────────────────────────────────────────────────

def test_stop_ends_the_run_at_the_next_node(env, tmp_path):
    started = threading.Event()
    gate = tmp_path / "go"
    slow = (f"import time, os\n"
            f"open(r'{tmp_path / 'started'}', 'w').close()\n"
            f"while not os.path.exists(r'{gate}'): time.sleep(0.02)\n"
            "df = pd.DataFrame({'x': [1]})")
    f = flow(node("a", slow), node("b", "df = df"), node("c", "set_state('ran', True)"),
             edges=[("s", "a"), ("a", "b"), ("b", "c")])

    def stopper():
        while not (tmp_path / "started").exists():
            time.sleep(0.02)
        assert active_runs.cancel("p", "f1") is True
        gate.write_text("")                     # the running pandas call returns on its own
    t = threading.Thread(target=stopper)
    t.start()
    results = asyncio.run(executor.execute_flow("p", f, {}, {}))
    t.join()
    statuses = {r["node_id"]: r["status"] for r in results}
    assert "b" not in statuses and "c" not in statuses           # nothing more started
    assert any(s == "cancelled" for s in statuses.values())
    assert flow_state.load("p", "f1") == {}                       # a stopped run saves no state
    assert env[-1]["type"] == "flow_complete" and env[-1]["cancelled"] is True
    assert active_runs.cancel("p", "f1") is False                 # not running any more


def test_stop_interrupts_a_running_duckdb_query(env, tmp_path):
    slow_sql = "SELECT sum(hash(a.range * b.range)) AS n FROM range(200000) a, range(200000) b"   # minutes
    f = flow(node("q", slow_sql, engine="duckdb"), edges=[("s", "q")])

    def stopper():
        for _ in range(200):
            if active_runs.running_flows("p"):
                time.sleep(0.5)
                active_runs.cancel("p", "f1")
                return
            time.sleep(0.02)
    t = threading.Thread(target=stopper)
    t.start()
    t0 = time.perf_counter()
    results = asyncio.run(executor.execute_flow("p", f, {}, {}))
    t.join()
    assert time.perf_counter() - t0 < 20
    q = next(r for r in results if r["node_id"] == "q")
    assert q["status"] == "cancelled" and q["detail"] == active_runs.CANCEL_MESSAGE


def test_stop_reaches_fast_write_between_batches(env, tmp_path):
    url = f"sqlite:///{tmp_path / 'w.db'}"
    ctx = executor.build_exec_context({"w": url}, {}, {}, {}, {"w": "sqlite"})
    big = pd.DataFrame({"x": range(10_000)})
    with active_runs.tracking("p", "f1"):
        active_runs.cancel("p", "f1")
        with pytest.raises(active_runs.RunCancelled):
            ctx["fast_write"](big, "w", "t", chunk_rows=1000)


# ── Ibis create_table ────────────────────────────────────────────────────────

def test_ibis_materialises_inside_the_database(tmp_path):
    ibis = pytest.importorskip("ibis")
    url = f"duckdb://{tmp_path / 'w.duckdb'}"
    try:
        ibis.connect(url).disconnect()
    except ImportError as exc:
        pytest.skip(f"Ibis' DuckDB backend isn't usable here: {exc}")
    code = "df = ibis.memtable({'x': [1, 2, 3, 4]}).filter(lambda t: t.x > 1)"
    out = executor.exec_ibis_processor(code, url, None, {}, "", create_table="big_x")
    assert out.to_dict("records") == [{"table": "big_x", "rows": 3}]
    with pytest.raises(ValueError, match="already exists"):
        executor.exec_ibis_processor(code, url, None, {}, "", create_table="big_x")
    out = executor.exec_ibis_processor(code.replace("> 1", "> 3"), url, None, {}, "",
                                       create_table="big_x", overwrite=True)
    assert out["rows"].tolist() == [1]
