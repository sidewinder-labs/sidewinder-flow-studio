"""The MCP tools, as an agent uses them, and both ways to reach them."""
import asyncio
import json
import os
import socket
import sys
import time

import pytest
import pytest_asyncio
from mcp import Client, MCPError, StdioServerParameters, stdio_client
from mcp.types import Implementation
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core import database
from app.core.config import settings
from app.mcp import server as mcp_server
from app.mcp.writes import external_writes
from app.services import flow_ops as fo
from app.services import project_service as ps

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def home(tmp_path, monkeypatch):
    """An empty SFS: its own projects, frames and metadata database."""
    monkeypatch.setattr(settings, "PROJECTS_DIR", str(tmp_path / "projects"))
    monkeypatch.setattr(settings, "FRAME_CACHE_DIR", str(tmp_path / "frames"))
    monkeypatch.setattr(settings, "REPORTS_DIR", str(tmp_path / "reports"))
    monkeypatch.setattr(settings, "PERSIST_DB", str(tmp_path / "reports" / "persist.duckdb"))
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/meta.db")
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "AsyncSessionLocal", async_sessionmaker(engine, expire_on_commit=False))
    await database.init_db()
    fo.reset_for_tests()
    yield tmp_path
    await engine.dispose()


class Agent:
    """A client that unwraps answers: data for a success, the error otherwise."""

    def __init__(self, client):
        self.client = client

    async def __call__(self, tool, **args):
        r = await self.client.call_tool(tool, args)
        assert r.content and r.content[0].type == "text" and r.content[0].text
        assert not r.is_error, r.content[0].text
        assert json.loads(r.content[1].text) == r.structured_content
        return r.structured_content

    async def refused(self, tool, **args):
        r = await self.client.call_tool(tool, args)
        assert r.is_error, r.structured_content
        return r.structured_content["error"]


@pytest_asyncio.fixture
async def agent(home):
    # In a task of its own: pytest ends a fixture in another task than it
    # started it in, which the client doesn't allow
    ready, done = asyncio.get_running_loop().create_future(), asyncio.Event()

    async def hold():
        async with Client(mcp_server.build(), client_info=Implementation(name="claude-code", version="1")) as c:
            ready.set_result(Agent(c))
            await done.wait()
    task = asyncio.create_task(hold())
    yield await ready
    done.set()
    await task


async def _flow(agent):
    return (await agent("create_flow", name="Sales"))["flow_id"]


SOURCE = "df = pd.DataFrame({'region': ['EU', 'US', 'EU'], 'amount': [10, 20, 5]})"


# ── Building ─────────────────────────────────────────────────────────────────

async def test_the_tool_set_is_the_specified_one(agent):
    tools = {t.name: t for t in (await agent.client.list_tools()).tools}
    assert set(tools) == {"list_flows", "get_flow", "create_flow", "add_node", "edit_cell", "connect", "disconnect",
                          "remove_node", "run_node", "run_flow", "preview_output", "get_run_log", "list_connectors"}
    assert "confirm" in tools["run_flow"].description and "ask the person" in tools["run_flow"].description.lower()
    assert all("ctx" not in t.input_schema["properties"] for t in tools.values())
    assert tools["get_flow"].annotations.read_only_hint and tools["remove_node"].annotations.destructive_hint


async def test_read_filter_aggregate_builds_and_runs(agent, home):
    csv = home / "sales.csv"
    csv.write_text("region,amount\nEU,10\nUS,20\nEU,5\nUS,-3\n")
    fid = await _flow(agent)
    read = await agent("add_node", flow_id=fid, kind="sql", title="Read CSV",
                       code=f"SELECT * FROM read_csv_auto('{csv}')")
    keep = await agent("add_node", flow_id=fid, kind="python", title="Keep positive", code="df = df[df.amount > 0]")
    total = await agent("add_node", flow_id=fid, kind="sql", title="Total",
                        code="SELECT region, sum(amount) AS total FROM df GROUP BY region ORDER BY region")
    assert (await agent("connect", flow_id=fid, from_node=read["node_id"], to_node=keep["node_id"]))["inputs"] \
        == [{"name": "df", "from_node": read["node_id"], "title": "Read CSV"}]
    await agent("connect", flow_id=fid, from_node=keep["node_id"], to_node=total["node_id"])

    run = await agent("run_node", flow_id=fid, node_id=total["node_id"])
    assert run["status"] == "ok" and [n["rows_out"] for n in run["nodes"]] == [4, 3, 2]
    out = await agent("preview_output", flow_id=fid, node_id=total["node_id"])
    assert out["rows"] == [["EU", 15], ["US", 20]] and not out["truncated"] and not out["outdated"]
    again = await agent("run_node", flow_id=fid, node_id=total["node_id"])
    assert len(again["nodes"]) == 1 and len(again["reused_nodes"]) == 2

    assert (await agent.refused("run_flow", flow_id=fid))["code"] == "confirm_required"
    assert (await agent("run_flow", flow_id=fid, confirm=True))["status"] == "ok"
    flow = await agent("get_flow", flow_id=fid)
    assert flow["last_run"]["trigger"] == "agent" and flow["unsaved_changes"] is True
    assert {o["actor"] for o in fo.history(flow["project_id"], fid)} == {"agent:claude-code"}


async def test_inputs_keep_the_order_they_were_connected_in(agent):
    fid = await _flow(agent)
    a, b, j = [(await agent("add_node", flow_id=fid, kind="python", title=t, code="df = df"))["node_id"] for t in "abj"]
    await agent("connect", flow_id=fid, from_node=b, to_node=j)
    inputs = (await agent("connect", flow_id=fid, from_node=a, to_node=j))["inputs"]
    assert [(i["name"], i["from_node"]) for i in inputs] == [("df", b), ("df2", a)]
    left = (await agent("disconnect", flow_id=fid, from_node=b, to_node=j))["inputs"]
    assert [(i["name"], i["from_node"]) for i in left] == [("df", a)]
    assert (await agent.refused("disconnect", flow_id=fid, from_node=b, to_node=j))["code"] == "not_found"


async def test_loops_and_the_start_node_are_refused(agent):
    f = await agent("create_flow", name="L")
    fid = f["flow_id"]
    a, b = [(await agent("add_node", flow_id=fid, kind="python", title=t, code="df = df"))["node_id"] for t in "ab"]
    await agent("connect", flow_id=fid, from_node=a, to_node=b)
    assert "loop" in (await agent.refused("connect", flow_id=fid, from_node=b, to_node=a))["message"]
    assert (await agent.refused("connect", flow_id=fid, from_node=a, to_node=a))["code"] == "invalid"
    assert (await agent.refused("connect", flow_id=fid, from_node=a, to_node=f["start_node_id"]))["code"] == "invalid"
    assert (await agent.refused("edit_cell", flow_id=fid, node_id=f["start_node_id"], code="x",
                                expected_version=1))["code"] == "invalid"


async def test_new_nodes_do_not_land_on_each_other(agent):
    fid = await _flow(agent)
    spots = [(await agent("add_node", flow_id=fid, kind="python", title=str(i), code=""))["position"] for i in range(3)]
    assert len({s["x"] for s in spots}) == 3
    at = await agent("add_node", flow_id=fid, kind="sql", title="here", code="", position={"x": 5, "y": 6})
    assert at["position"] == {"x": 5, "y": 6}


async def test_unknown_ids_say_what_to_call(agent):
    assert "list_flows" in (await agent.refused("get_flow", flow_id="nope"))["message"]
    fid = await _flow(agent)
    for tool, args in {"edit_cell": {"code": "", "expected_version": 1}, "remove_node": {}, "run_node": {},
                       "preview_output": {}}.items():
        assert (await agent.refused(tool, flow_id=fid, node_id="n9", **args))["code"] == "not_found"


async def test_which_project_a_new_flow_goes_to(agent, monkeypatch):
    p1, p2 = ps.create_project("One"), ps.create_project("Two")
    assert {p["name"] for p in (await agent.refused("create_flow", name="F"))["projects"]} == {"One", "Two"}
    assert (await agent("create_flow", name="F", project="Two"))["project_id"] == p2["id"]
    monkeypatch.setattr(fo.ws_manager, "open_channels", lambda prefix="": [f"project:{p1['id']}"])
    assert (await agent("create_flow", name="F"))["project"] == "One"          # the one a person has open
    assert (await agent.refused("create_flow", name="F", project="Three"))["code"] == "not_found"
    assert {f["project"] for f in (await agent("list_flows"))["flows"]} == {"One", "Two"}


# ── Editing with a person ────────────────────────────────────────────────────

async def test_a_stale_edit_gets_the_current_code_and_can_recover(agent):
    fid = await _flow(agent)
    n = await agent("add_node", flow_id=fid, kind="python", title="Calc", code="df = 1")
    pid = (await agent("get_flow", flow_id=fid))["project_id"]
    fo.force_unlock(pid, fid, n["node_id"], "user")
    fo.apply(pid, [fo.op(fid, "node_updated", {"node_id": n["node_id"], "set": {"code": "df = 'user'"}})], "user")
    err = await agent.refused("edit_cell", flow_id=fid, node_id=n["node_id"], code="df = 2",
                              expected_version=n["version"])
    assert err["code"] == "stale" and err["node"]["data"]["code"] == "df = 'user'"
    ok = await agent("edit_cell", flow_id=fid, node_id=n["node_id"], code="df = 2", expected_version=err["version"])
    assert ok["version"] == err["version"] + 1


async def test_a_node_the_user_is_editing_is_locked(agent):
    fid = await _flow(agent)
    n = await agent("add_node", flow_id=fid, kind="python", title="Calc", code="df = 1")
    pid = (await agent("get_flow", flow_id=fid))["project_id"]
    fo.force_unlock(pid, fid, n["node_id"], "user")
    fo.lock(pid, fid, n["node_id"], "user")
    for tool, args in {"edit_cell": {"code": "x", "expected_version": 2}, "remove_node": {}}.items():
        err = await agent.refused(tool, flow_id=fid, node_id=n["node_id"], **args)
        assert err["code"] == "locked" and "is locked by user" in err["message"]
    assert (await agent("get_flow", flow_id=fid))["nodes"][-1]["locked_by"] in ("user", None)
    fo.unlock(pid, fid, n["node_id"], "user")
    assert (await agent("remove_node", flow_id=fid, node_id=n["node_id"]))["removed"]


# ── Running ──────────────────────────────────────────────────────────────────

async def test_a_failing_cell_reports_the_error_and_what_it_printed(agent):
    fid = await _flow(agent)
    n = await agent("add_node", flow_id=fid, kind="python", title="Bad", code="print('before')\ndf = missing_name")
    run = await agent("run_node", flow_id=fid, node_id=n["node_id"])
    assert run["status"] == "error" and "missing_name" in run["nodes"][0]["error"]
    log = await agent("get_run_log", flow_id=fid)
    assert log["run_id"] == run["run_id"] and log["nodes"][0]["printed"] == "before\n"
    assert (await agent.refused("get_run_log", flow_id=fid, run_id="nope"))["code"] == "not_found"


async def test_writing_outside_sfs_needs_the_persons_agreement(agent, home):
    fid = await _flow(agent)
    out = home / "out.csv"
    n = await agent("add_node", flow_id=fid, kind="python", title="Export",
                    code=f"{SOURCE}\ndf.to_csv(r'{out}')")
    err = await agent.refused("run_node", flow_id=fid, node_id=n["node_id"])
    assert err["code"] == "confirm_required" and err["writes"][0]["title"] == "Export" and not out.exists()
    assert (await agent("run_node", flow_id=fid, node_id=n["node_id"], confirm=True))["status"] == "ok"
    assert out.exists()


async def test_a_long_run_returns_and_can_be_followed(agent):
    fid = await _flow(agent)
    n = await agent("add_node", flow_id=fid, kind="python", title="Slow", code=f"import time; time.sleep(1.6)\n{SOURCE}")
    r = await agent("run_node", flow_id=fid, node_id=n["node_id"], wait_seconds=1)
    assert r["status"] == "running"
    assert (await agent("get_run_log", flow_id=fid))["status"] == "running"
    assert (await agent.refused("run_node", flow_id=fid, node_id=n["node_id"]))["code"] == "busy"
    for _ in range(50):
        await asyncio.sleep(0.1)
        log = await agent("get_run_log", flow_id=fid, run_id=r["run_id"])
        if log["status"] != "running":
            break
    assert log["status"] == "ok"


async def test_previews_are_capped(agent):
    fid = await _flow(agent)
    n = await agent("add_node", flow_id=fid, kind="python", title="Big",
                    code="df = pd.DataFrame({'t': ['x' * 5000] * 300, 'f': [float('nan')] * 300})")
    assert (await agent.refused("preview_output", flow_id=fid, node_id=n["node_id"]))["code"] == "no_output"
    await agent("run_node", flow_id=fid, node_id=n["node_id"])
    out = await agent("preview_output", flow_id=fid, node_id=n["node_id"], limit=200)
    assert len(out["rows"]) == 200 and out["total_rows"] == 300 and out["truncated"] and out["values_cut"]
    assert len(out["rows"][0][0]) == 501 and out["rows"][0][1] is None
    r = await agent.client.call_tool("preview_output", {"flow_id": fid, "node_id": n["node_id"], "limit": 9999})
    assert r.is_error


async def test_connections_come_without_credentials(agent):
    from app.services.connection_service import create_connection
    async with database.AsyncSessionLocal() as db:
        await create_connection(db, {"name": "Sales PG", "dialect": "postgresql", "host": "secret-host", "port": 5432,
                                     "database": "d", "username": "bob", "password": "hunter2"})
    r = await agent.client.call_tool("list_connectors", {})
    assert r.structured_content["connections"][0]["name"] == "Sales PG"
    text = json.dumps(r.model_dump(mode="json"))
    assert "hunter2" not in text and "bob" not in text and "secret-host" not in text


async def test_resources(agent):
    fid = await _flow(agent)
    await agent("add_node", flow_id=fid, kind="python", title="A", code=SOURCE)
    flow = json.loads((await agent.client.read_resource(f"sfs://flows/{fid}")).contents[0].text)
    assert [n["title"] for n in flow["nodes"]][-1] == "A" or "A" in [n["title"] for n in flow["nodes"]]
    ops = json.loads((await agent.client.read_resource(f"sfs://flows/{fid}/ops")).contents[0].text)["ops"]
    assert [o["type"] for o in ops] == ["flow_added", "node_added"] and "before" not in ops[1]
    with pytest.raises(MCPError):
        await agent.client.read_resource("sfs://flows/nope")


@pytest.mark.parametrize("data,writes", [
    ({"code": "df = df[df.x > 1]"}, False),
    ({"code": "# fast_write(df, 'pg', 't')\ndf = df"}, False),
    ({"code": "fast_write(df, 'pg', 't')"}, True),
    ({"code": "s = df.to_csv()\ndf = df"}, False),
    ({"code": "df.to_parquet('/x')"}, True),
    ({"code": "open('/x', 'w').write('a')"}, True),
    ({"code": "open('/x').read()"}, False),
    ({"code": "publish(df)"}, True),
    ({"engine": "duckdb", "code": "SELECT created, updated_at FROM df -- drop nothing"}, False),
    ({"engine": "duckdb", "code": "COPY df TO '/x.csv'"}, True),
    ({"engine": "sql", "target_connection": "wh", "code": "INSERT INTO t SELECT 1"}, True),
    ({"engine": "tm1", "code": ""}, True),
    ({"code": "", "persist": {"enabled": True, "target": "local"}}, False),
    ({"code": "", "persist": {"enabled": True, "target": "wh"}}, True),
])
async def test_what_counts_as_writing_outside(data, writes):
    flow = {"shared_functions": "def publish(d):\n    fast_write(d, 'pg', 't')\n\ndef tidy(d):\n    return d\n",
            "nodes": [{"id": "n", "type": "processor", "data": data}]}
    assert bool(external_writes(flow, {"n"})) is writes
    assert external_writes(flow, set()) == []


# ── HTTP and stdio, against a real server ────────────────────────────────────

@pytest.fixture
def running(tmp_path, monkeypatch):
    """SFS on a free port, with sign-in on. Yields (url, API token)."""
    import subprocess
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {**os.environ, "SFS_AUTH": "password", "SFS_PASSWORD": "a long password", "HOST": "127.0.0.1",
           "PORT": str(port), "PROJECTS_DIR": str(tmp_path / "p"), "FRAME_CACHE_DIR": str(tmp_path / "f"),
           "REPORTS_DIR": str(tmp_path / "r"), "PERSIST_DB": str(tmp_path / "r" / "persist.duckdb"),
           "METADATA_DB_URL": f"sqlite+aiosqlite:///{tmp_path}/m.db", "SFS_AUTO_INSTALL_CONNECTORS": "0",
           "SFS_ENV_FILE": str(tmp_path / "none.env")}
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    log = (tmp_path / "server.log").open("w")
    proc = subprocess.Popen([sys.executable, "main.py"], cwd=root, env=env, stdout=log, stderr=log)
    import httpx
    url = f"http://127.0.0.1:{port}"
    try:
        for _ in range(150):
            try:
                if httpx.get(f"{url}/api/health").status_code == 200:
                    break
            except httpx.TransportError:
                time.sleep(0.2)
        else:
            raise RuntimeError((tmp_path / "server.log").read_text()[-3000:])
        with httpx.Client(base_url=url) as c:
            assert c.post("/api/auth/login", json={"password": "a long password"}).status_code == 200
            token = c.post("/api/auth/tokens", json={"name": "agent"}).json()["token"]
        yield url, token
    finally:
        proc.terminate()
        proc.wait(10)
        log.close()


async def test_http_needs_a_token_and_a_person_sees_each_change(running):
    import httpx2
    import websockets
    from mcp.client.streamable_http import streamable_http_client
    url, token = running
    async with httpx2.AsyncClient() as c:
        r = await c.post(f"{url}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert r.status_code == 401 and "API token" in r.json()["detail"]
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx2.AsyncClient(headers=headers) as http, \
            Client(streamable_http_client(f"{url}/mcp", http_client=http)) as c:
        agent = Agent(c)
        flow = await agent("create_flow", name="Live")
        ws_url = url.replace("http", "ws") + f"/ws/project/{flow['project_id']}"
        async with websockets.connect(ws_url, additional_headers=headers) as ws:
            t0 = time.perf_counter()
            await agent("add_node", flow_id=flow["flow_id"], kind="python", title="Seen live", code=SOURCE)
            msg = json.loads(await ws.recv())
            assert msg["op"]["payload"]["node"]["data"]["label"] == "Seen live" and time.perf_counter() - t0 < 1


async def test_stdio_has_the_same_tools_and_names_the_agent(running):
    url, token = running
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    params = StdioServerParameters(command=sys.executable, args=["-m", "app.cli", "mcp", "--url", url], cwd=root,
                                   env={**os.environ, "SFS_API_TOKEN": token})
    async with Client(stdio_client(params), client_info=Implementation(name="my-agent", version="1")) as c:
        assert {t.name for t in (await c.list_tools()).tools} >= {"run_flow", "add_node"}
        agent = Agent(c)
        flow = await agent("create_flow", name="Over stdio")
        ops = json.loads((await c.read_resource(f"sfs://flows/{flow['flow_id']}/ops")).contents[0].text)["ops"]
        assert ops[0]["actor"] == "agent:my-agent"
        assert (await agent.refused("get_flow", flow_id="nope"))["code"] == "not_found"


async def test_stdio_says_when_sfs_is_not_there_or_refuses(running):
    url, _ = running
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for target, hint in ((url, "SFS_API_TOKEN"), ("http://127.0.0.1:9", "SFS_URL")):
        env = {k: v for k, v in os.environ.items() if k != "SFS_API_TOKEN"}
        params = StdioServerParameters(command=sys.executable, args=["-m", "app.cli", "mcp", "--url", target],
                                       cwd=root, env=env)
        async with Client(stdio_client(params)) as c:
            with pytest.raises(MCPError, match=hint):
                await c.list_tools()
