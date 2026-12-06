"""The connection-type registry (app.connectors): built-in types, plugin
types with and without hooks, missing connectors, and the code paths that
used to branch on dialect names (fast_read, fast_write, Explore, Ibis)."""
import asyncio
import datetime as dt
import json
import re
from pathlib import Path

import httpx
import pandas as pd
import pyarrow as pa
import pytest
import sqlalchemy as sa

from app import connectors
from app.connectors import ConnView, DatabaseType, ExploreHooks, bulk
from app.engine import executor, fast_read

APP = Path(__file__).resolve().parents[1] / "app"


def test_no_hand_written_dialect_branches_are_left():
    """Everything that differs per database lives in its connection type: a
    branch on a dialect name elsewhere would bypass connector packs."""
    names = {t.dialect for t in connectors.all_types()} | {t.sqlglot for t in connectors.all_types() if t.sqlglot}
    pattern = re.compile(r"""dialect\s*(==|!=|in|not in)\s*\(?\s*["']([a-z_]+)["']""")
    found = []
    for f in APP.rglob("*.py"):
        if f.parts[-2] == "connectors":
            continue
        for i, line in enumerate(f.read_text().splitlines(), 1):
            for m in pattern.finditer(line):
                if m.group(2) in names:
                    found.append(f"{f.relative_to(APP)}:{i}: {line.strip()}")
    assert not found, "Move these into app/connectors/builtin.py hooks:\n" + "\n".join(found)


def test_the_core_registers_only_the_core_types():
    core = {t.dialect for t in connectors.all_types() if t.source == "builtin"}
    assert core == {"postgresql", "mysql", "sqlite", "mssql", "starrocks", "doris"}
    from app.connectors.moved import MOVED
    assert not core & set(MOVED)
    packs = {t.dialect: t.source for t in connectors.all_types() if t.dialect in MOVED}
    assert packs == {d: f"pack:{p}" for d, (p, _) in MOVED.items()}         # each where MOVED says


def test_a_moved_type_without_its_pack_names_the_pack():
    msg = connectors.missing_message("wh", "sfs_never_registered")
    assert "Install the connector that provides it" in msg
    saved = connectors.TYPES.pop("druid")
    try:
        msg = connectors.missing_message("lake", "druid")
        assert "needs the Apache Druid connector" in msg and "connector-druid" in msg
    finally:
        connectors.TYPES["druid"] = saved


def test_every_type_builds_its_url():
    v = ConnView(host="h", port=None, database="db", username="u", password="p@ss", extras={})
    urls = {t.dialect: t.url(v) for t in connectors.all_types() if t.url}
    assert urls["postgresql"] == "postgresql+psycopg://u:p%40ss@h/db"
    assert urls["clickhouse"] == "clickhouse+http://u:p%40ss@h:8123/db"
    assert urls["oracle"] == "oracle+oracledb://u:p%40ss@h:1521/?service_name=db"
    assert urls["starrocks"] == "mysql+pymysql://u:p%40ss@h:9030/db"
    assert urls["adls"] == "adls://h/db"
    assert all(sa.engine.make_url(u) for d, u in urls.items() if d != "adls")


def test_stream_load_options_stay_out_of_the_mysql_url():
    t = connectors.get("starrocks")
    v = ConnView(host="fe", database="db", username="u", password="p",
                 extras={"stream_load": "1", "http_port": "8040", "charset": "utf8mb4"})
    assert t.url(v) == "mysql+pymysql://u:p@fe:9030/db?charset=utf8mb4"
    assert t.write_options(v) == {"stream_load": True, "http_port": 8040, "host": "fe", "user": "u",
                                  "password": "p", "database": "db"}


def test_sqlglot_and_ibis_names_come_from_the_types():
    assert connectors.sqlglot_dialect("mssql") == "tsql" and connectors.sqlglot_dialect("duckdb") == "duckdb"
    assert executor.ibis_url("postgresql+psycopg://u:p@h/db", "postgresql") == "postgres://u:p@h/db"
    assert executor.ibis_url("clickhouse+http://h:8123/d", "clickhouse") == "clickhouse://h:8123/d"
    assert executor.ibis_url("sqlite:///x.db", "sqlite") == "sqlite:///x.db"         # no Ibis backend set
    assert fast_read.connectorx_uri("postgresql+psycopg://u:p@h:5432/db", "postgresql") == "postgresql://u:p@h:5432/db"
    assert fast_read.connectorx_uri("trino://u@h:8080/c", "trino") is None


def test_unavailable_types_are_reported_and_explained(monkeypatch):
    t = DatabaseType("nodriver", "No Driver DB", url=lambda v: "nodriver://x", requires=("sfs_no_such_module",))
    connectors.register(t)
    try:
        pub = {x["dialect"]: x for x in connectors.list_public()}
        assert pub["nodriver"]["available"] is False and "sfs_no_such_module" in pub["nodriver"]["unavailable_reason"]
        assert "No Driver DB connection" in connectors.missing_message("n", "nodriver")
        assert "Install the connector" in connectors.missing_message("n", "vertica")
    finally:
        connectors.TYPES.pop("nodriver")


def _conn(name, dialect, **kw):
    from app.models.connection import Connection
    return Connection(id=name, name=name, dialect=dialect, host=kw.get("host"), port=kw.get("port"),
                      database=kw.get("database"), username=kw.get("username"), password_enc=None,
                      extra_params=kw.get("extra_params"))


def test_a_connection_of_a_missing_type_only_fails_the_nodes_that_use_it():
    from app.services.connection_service import BROKEN_URL_PREFIX, connection_maps
    maps = connection_maps([_conn("old", "vertica", host="v"), _conn("lite", "sqlite", database="/tmp/x.db")])
    assert maps["urls"]["old"].startswith(BROKEN_URL_PREFIX) and "vertica" in maps["broken"]["old"]
    assert maps["urls"]["lite"] == "sqlite:////tmp/x.db" and "lite" not in maps["broken"]
    ctx = executor.build_exec_context(maps["urls"], {}, maps["storage"], maps["cargs"], maps["dialects"])
    with pytest.raises(ValueError, match="vertica"):
        ctx["get_engine"]("old")


def test_a_plugin_sql_type_works_everywhere_with_no_hooks(tmp_path, monkeypatch):
    """A connector registered with only a url: get_engine, fast_read (via
    SQLAlchemy), fast_write (batched inserts), all with no core change."""
    from app.engine.registry import RegistryAPI
    db = tmp_path / "plug.db"
    RegistryAPI("sfs-plugin-test").register_connection_type(
        dialect="plugdb", label="Plug DB", kind="sql", url=lambda v: f"sqlite:///{v.database}",
        hints={"database": "/path/to/file"})
    try:
        assert connectors.get("plugdb").source == "sfs-plugin-test"
        from app.services.connection_service import connection_maps
        maps = connection_maps([_conn("p", "plugdb", database=str(db))])
        ctx = executor.build_exec_context(maps["urls"], {}, maps["storage"], maps["cargs"], maps["dialects"])
        n = ctx["fast_write"](pd.DataFrame({"a": [1, 2, 3], "b": ["x", None, "z"]}), "p", "t")
        assert n == 3
        got = ctx["fast_read"]("p", table="t")
        assert got["b"].iloc[0] == "x" and pd.isna(got["b"].iloc[1]) and got["b"].iloc[2] == "z"
        info = fast_read.read(maps["urls"]["p"], "plugdb", table="t")[1]
        assert info["path"] == "sqlalchemy"
    finally:
        connectors.TYPES.pop("plugdb")


def test_plugins_cant_take_over_a_builtin_or_mix_kinds():
    from app.engine.registry import RegistryAPI
    api = RegistryAPI("evil")
    api.register_connection_type(dialect="postgresql", label="Mine", kind="sql", url=lambda v: "x://")
    assert connectors.get("postgresql").source == "builtin"
    with pytest.raises(ValueError, match="needs url"):
        api.register_connection_type(dialect="nourl", label="X", kind="sql")
    with pytest.raises(ValueError, match="apply to kind='sql'"):
        api.register_connection_type(dialect="svc", label="X", fields=[], url=lambda v: "")


def test_a_plugin_arrow_reader_is_used_by_fast_read(tmp_path):
    """The native-reader hook: fast_read takes the type's reader, by name."""
    calls = []

    class Reader:
        def __init__(self, url):
            calls.append(url)

        def arrow(self, q):
            return pa.table({"q": [q]})

        def stream(self, q):
            yield from self.arrow(q).to_batches()
    connectors.register(DatabaseType("arrowdb", "Arrow DB", url=lambda v: "sqlite://", arrow_reader=Reader,
                                     reader_name="arrowdb-native", source="test"))
    try:
        t, info = fast_read.read("sqlite://", "arrowdb", sql="SELECT 1")
        assert info["path"] == "arrowdb-native" and t.column("q").to_pylist() == ["SELECT 1"] and calls
        out = tmp_path / "f.arrow"
        info = fast_read.read_to_ipc(str(out), "sqlite://", "arrowdb", sql="SELECT 2")
        assert info["streamed"] and pa.ipc.open_file(str(out)).read_all().column("q").to_pylist() == ["SELECT 2"]
    finally:
        connectors.TYPES.pop("arrowdb")


def test_explore_hooks_drive_timeouts_for_plugin_types():
    from types import SimpleNamespace

    from app.explore import live
    log = []

    class C:
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def exec_driver_sql(self, sql):
            log.append(sql)
            return SimpleNamespace(keys=lambda: ["x"], fetchall=lambda: [(1,)])
    eng = SimpleNamespace(connect=lambda: C())
    connectors.register(DatabaseType("hookdb", "Hook DB", url=lambda v: "x://", sqlglot="hooksql", source="test",
                                     explore=ExploreHooks(timeout_set=lambda c, s: c.exec_driver_sql(f"TIMEOUT {s}"),
                                                          timeout_reset=lambda c: c.exec_driver_sql("RESET"),
                                                          timeout_markers=("hookdb gave up",))))
    try:
        assert live._execute(eng, "hooksql", "SELECT 1", 7) == [{"x": 1}]
        assert log == ["TIMEOUT 7", "SELECT 1", "RESET"]
        assert "hookdb gave up" in connectors.timeout_markers()
    finally:
        connectors.TYPES.pop("hookdb")


# ── Delta (storage) ──────────────────────────────────────────────────────────

def test_write_delta_appends_replaces_slices_and_deletes_empty_ones(tmp_path):
    DeltaTable = pytest.importorskip("deltalake", reason="Delta needs the deltalake extra").DeltaTable
    ctx = executor.build_exec_context({}, {})
    p = str(tmp_path / "loans")
    d1, d2 = dt.date(2026, 11, 1), dt.date(2026, 11, 2)
    df = pd.DataFrame({"project": ["a", "a", "b"], "dt": [d1, d2, d1], "amount": [1.0, 2.0, 3.0],
                       "ts": pd.to_datetime(["2026-11-01 10:00"] * 3)})
    assert ctx["write_delta"](df, p) == 3
    schema = DeltaTable(p).schema().to_arrow()
    assert str(pa.schema(schema).field("ts").type) == "timestamp[us, tz=UTC]"        # naive → UTC, clock kept
    fix = pd.DataFrame({"project": ["a"], "dt": [d1], "amount": [10.0], "ts": pd.to_datetime(["2026-11-01 11:00"])})
    assert ctx["write_delta"](fix, p, replace_where={("project", "dt"): [("a", d1)]}) == 1
    got = DeltaTable(p).to_pandas().sort_values(["project", "dt"])
    assert got["amount"].tolist() == [10.0, 2.0, 3.0]
    assert ctx["write_delta"](fix.head(0), p, replace_where={"project": "b"}) == 0       # empty at source
    assert sorted(DeltaTable(p).to_pandas()["project"]) == ["a", "a"]
    versions = DeltaTable(p).version()
    with pytest.raises(ValueError, match="outside replace_where"):
        ctx["write_delta"](fix.assign(project="z"), p, replace_where={"project": "a"})
    with pytest.raises(ValueError, match="aren't in the Delta table"):
        ctx["write_delta"](pd.DataFrame({"zzz": [1]}), p)
    assert DeltaTable(p).version() == versions                                          # failures change nothing
    assert ctx["write_delta"](df.iloc[:1], p, mode="replace") == 1
    assert len(DeltaTable(p).to_pandas()) == 1
    m = ctx["delta_maintenance"](p, vacuum_hours=0, dry_run=True)
    assert "compact" in m and m["vacuum"]["dry_run"] is True


def test_write_delta_streams_polars_lazy_and_casts_to_the_table(tmp_path):
    import polars as pl
    DeltaTable = pytest.importorskip("deltalake", reason="Delta needs the deltalake extra").DeltaTable
    ctx = executor.build_exec_context({}, {})
    p = str(tmp_path / "t")
    ctx["write_delta"](pd.DataFrame({"id": pd.array([1], dtype="int64"), "v": [0.5]}), p)
    lazy = pl.LazyFrame({"v": [1.5, 2.5], "id": [2, 3]}).with_columns(pl.col("id").cast(pl.Int32))
    assert ctx["write_delta"](lazy, p) == 2
    got = DeltaTable(p).to_pandas().sort_values("id")
    assert got["id"].tolist() == [1, 2, 3] and str(got["id"].dtype) == "int64"


def test_replace_where_predicates_quote_values():
    from app.connectors.delta import predicate
    assert predicate({"name": "O'Brien"}) == '"name" = \'O\'\'Brien\''
    assert predicate({"dt": [dt.date(2026, 1, 2), dt.date(2026, 1, 1)]}) == \
        "\"dt\" IN (CAST('2026-01-01' AS DATE), CAST('2026-01-02' AS DATE))"
    assert predicate({("p", "n"): [("a", 1)]}) == "((\"p\" = 'a' AND \"n\" = 1))"
    assert predicate("dt >= '2026-01-01'") == "dt >= '2026-01-01'"


def test_fast_write_on_a_storage_connection_writes_delta(tmp_path, monkeypatch):
    DeltaTable = pytest.importorskip("deltalake", reason="Delta needs the deltalake extra").DeltaTable
    ctx = executor.build_exec_context({"lake": "adls://acct/c"}, {}, {"lake": {"account_name": "acct"}}, {},
                                      {"lake": "adls"},
                                      {"lake": {"account": "acct", "container": "c"}})
    target = (tmp_path / "gold").as_uri()                # a full URI is used as it is
    assert ctx["fast_write"](pd.DataFrame({"a": [1, 2]}), "lake", target) == 2
    assert len(DeltaTable(target).to_pandas()) == 2
    with pytest.raises(ValueError, match="storage connection"):
        ctx["get_engine"]("lake")
    # A path without a scheme resolves inside the connection's container
    seen = {}
    monkeypatch.setattr("app.connectors.delta.write", lambda df, uri, *a, **k: seen.setdefault("uri", uri) and 0)
    ctx["write_delta"](pd.DataFrame({"a": [1]}), "gold/loans", "lake")
    assert seen["uri"] == "abfss://c@acct.dfs.core.windows.net/gold/loans"


def test_replace_where_on_a_database_is_refused(tmp_path):
    url = f"sqlite:///{tmp_path / 'x.db'}"
    ctx = executor.build_exec_context({"x": url}, {}, {}, {}, {"x": "sqlite"})
    with pytest.raises(ValueError, match="replace_where is for Delta"):
        ctx["fast_write"](pd.DataFrame({"a": [1]}), "x", "t", replace_where={"a": 1})


# ── StarRocks / Doris Stream Load (simulated FE and BE) ──────────────────────

class FakeStarRocks:
    """An FE that redirects to a BE (the credentials must follow) and a BE that loads."""

    def __init__(self, fail=None):
        self.loads, self.fail = [], fail

    def handler(self, req: httpx.Request) -> httpx.Response:
        assert req.headers["authorization"].startswith("Basic ")
        if req.url.host == "fe":
            return httpx.Response(307, headers={"location": f"http://be:8040{req.url.path}"})
        body = json.loads(req.content)
        assert req.headers["format"] == "json" and req.headers["strip_outer_array"] == "true"
        if self.fail:
            return httpx.Response(200, json={"Status": "Fail", "Message": self.fail, "ErrorURL": "http://be/err"})
        self.loads.append((req.url.path, req.headers["label"], body))
        return httpx.Response(200, json={"Status": "Success", "NumberLoadedRows": len(body)})


def _job(batches, schema, **kw):
    import itertools
    executed = []

    class Conn:
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def exec_driver_sql(self, sql): executed.append(sql)

    class Eng:
        def begin(self): return Conn()
    job = bulk.WriteJob(connection="sr", dialect="starrocks", table="db.orders", schema="db", name="orders",
                        mode=kw.get("mode", "append"), recreate=False, arrow_schema=schema,
                        batches=iter(batches), get_engine=lambda: Eng(),
                        options={"stream_load": True, "http_port": 8030, "host": "fe", "user": "u",
                                 "password": "p", "database": "db"})
    return job, executed


def test_stream_load_follows_the_be_redirect_with_credentials(monkeypatch):
    monkeypatch.setattr(bulk, "_prepare", lambda job: job.get_engine())
    schema = pa.schema([("id", pa.int64()), ("day", pa.date32()), ("note", pa.string())])
    b1 = pa.record_batch([pa.array([1, 2]), pa.array([dt.date(2026, 1, 1)] * 2), pa.array(["a", None])], schema=schema)
    b2 = pa.record_batch([pa.array([3]), pa.array([dt.date(2026, 1, 2)]), pa.array(["c"])], schema=schema)
    fake = FakeStarRocks()
    job, executed = _job([b1, b2], schema, mode="replace")
    n = bulk.stream_load(job, http=httpx.Client(transport=httpx.MockTransport(fake.handler)))
    assert n == 3 and executed == ["TRUNCATE TABLE db.orders"] and job.notes == ["Stream Load"]
    assert [l[0] for l in fake.loads] == ["/api/db/orders/_stream_load"] * 2
    assert fake.loads[0][2] == [{"id": 1, "day": "2026-01-01", "note": "a"}, {"id": 2, "day": "2026-01-01", "note": None}]
    assert len({l[1] for l in fake.loads}) == 2                      # a label per load


def test_stream_load_failures_name_the_cause(monkeypatch):
    monkeypatch.setattr(bulk, "_prepare", lambda job: job.get_engine())
    schema = pa.schema([("id", pa.int64())])
    job, _ = _job([pa.record_batch([pa.array([1])], schema=schema)], schema)
    fake = FakeStarRocks(fail="too many filtered rows")
    with pytest.raises(RuntimeError, match="too many filtered rows.*http://be/err"):
        bulk.stream_load(job, http=httpx.Client(transport=httpx.MockTransport(fake.handler)))


def test_stream_load_is_opt_in(monkeypatch):
    monkeypatch.setattr(bulk, "mysql_insert", lambda job, eng=None: 7)
    schema = pa.schema([("id", pa.int64())])
    job, _ = _job([], schema)
    job.options["stream_load"] = False
    assert bulk.stream_load(job) == 7 and "stream_load=1" in job.notes[0]


# ── MySQL LOAD DATA: field formatting (the load itself: test_mysql_load_data) ─

def test_mysql_load_data_fields():
    v = bulk._mysql_value
    assert [v(None), v("NULL"), v('say "hi"'), v(True), v(1.5), v(float("nan"))] == \
        ["NULL", '"NULL"', '"say ""hi"""', "1", "1.5", "NULL"]
    aware = dt.datetime(2026, 1, 1, 12, 0, tzinfo=dt.timezone(dt.timedelta(hours=2)))
    assert v(aware) == "2026-01-01 10:00:00" and v(dt.date(2026, 1, 1)) == "2026-01-01"
