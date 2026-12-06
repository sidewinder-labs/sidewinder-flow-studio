"""The connection types built into SFS, registered like a plugin's.

The core is PostgreSQL, MySQL/MariaDB (and StarRocks/Doris, which speak the
MySQL protocol), SQL Server and SQLite. Every other database is a connector
pack from the Plugins menu (plugins/sfs-plugin-connector-*), registered
through the same api.register_connection_type; app.connectors.moved says
which pack took over each type that used to be built in.

Each entry keeps what used to be spread over connection_service (URL),
fast_read (ConnectorX scheme), fast_write (bulk loaders), Explore (timeouts,
medians, catalog queries) and the pushdown engines (SQLGlot dialect, Ibis
backend). Field conventions per type are in each url builder's comment and
in its editor hints.
"""
from __future__ import annotations

from app.connectors import MEDIAN_UNSUPPORTED, ConnView, DatabaseType, ExploreHooks, register
from app.connectors.urls import database_path, generic, hostinfo, options, query, userinfo


def _mssql(v: ConnView) -> str:
    extras = options(v)
    params = {"driver": extras.pop("driver", "ODBC Driver 18 for SQL Server"),
              "TrustServerCertificate": extras.pop("TrustServerCertificate", "yes")}
    params.update(extras)
    return f"mssql+pyodbc://{userinfo(v)}{hostinfo(v, 1433)}{database_path(v)}{query(params)}"


STREAM_LOAD_KEYS = ("http_port", "stream_load")


def _mysql_protocol(v: ConnView) -> str:
    # StarRocks / Doris speak the MySQL protocol: host = FE, port = query port
    extras = {k: val for k, val in options(v).items() if k not in STREAM_LOAD_KEYS}
    return f"mysql+pymysql://{userinfo(v)}{hostinfo(v, 9030)}{database_path(v)}{query(extras)}"


def _stream_load_options(v: ConnView) -> dict:
    """For fast_write's Stream Load: the FE's HTTP port and whether to use it."""
    e = options(v)
    on = str(e.get("stream_load", "")).strip().lower() in ("1", "true", "yes", "on")
    return {"stream_load": on, "http_port": int(e.get("http_port") or 8030),
            "host": v.host, "user": v.username or "root", "password": v.password or "",
            "database": v.database or ""}


# ── Explore hooks ────────────────────────────────────────────────────────────

def _exec(sql_fn):
    return lambda c, secs: c.exec_driver_sql(sql_fn(secs))


def _pg_schemas(engine, s):
    from app.explore import catalog
    return catalog._pg_schemas(engine, s)


def _pg_objects(engine, s, schema, q, limit):
    from app.explore import catalog
    return catalog._pg_objects(engine, s, schema, q, limit)


PG_TIMEOUT = ("canceling statement due to statement timeout",)
POSTGRES = ExploreHooks(
    timeout_set=_exec(lambda s: f"SET LOCAL statement_timeout = {s * 1000}"),   # ends with the transaction
    timeout_markers=PG_TIMEOUT,
    row_estimates=("SELECT n.nspname, c.relname, c.reltuples::bigint FROM pg_class c "
                   "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE c.relkind IN ('r','m','p')"),
    schemas=_pg_schemas, objects=_pg_objects)
MYSQL = ExploreHooks(
    timeout_set=_exec(lambda s: f"SET SESSION max_execution_time = {s * 1000}"),
    timeout_markers=("maximum statement execution time exceeded",), median=MEDIAN_UNSUPPORTED,
    row_estimates="SELECT table_schema, table_name, table_rows FROM information_schema.tables")
MYSQL_LIKE = ExploreHooks(median=MEDIAN_UNSUPPORTED)        # StarRocks, Doris: no session timeout set
TSQL = ExploreHooks(median=MEDIAN_UNSUPPORTED)


# ── fast_write loaders (app.connectors.bulk) ─────────────────────────────────

def _bulk(name: str):
    def run(job):
        from app.connectors import bulk
        return getattr(bulk, name)(job)
    return run


def register_all() -> None:
    H = lambda host="", port="", database="", extra="", password="": {           # noqa: E731
        "host": host, "port": port, "database": database, "extra": extra, "password": password}
    for spec in (
        DatabaseType("postgresql", "PostgreSQL", url=generic("postgresql+psycopg"), requires=("psycopg",),
                     hints=H("localhost", "5432", "mydb"), sqlglot="postgres", ibis="postgres",
                     connectorx="postgresql", bulk_write=_bulk("postgres_copy"), bulk_name="COPY",
                     write_chunk_rows=200_000, explore=POSTGRES),
        DatabaseType("mysql", "MySQL / MariaDB", url=generic("mysql+pymysql"), requires=("pymysql",),
                     hints=H("localhost", "3306", "mydb", "local_infile=1 (fast_write with LOAD DATA)"),
                     sqlglot="mysql", ibis="mysql", connectorx="mysql", bulk_write=_bulk("mysql_load"),
                     bulk_name="LOAD DATA or batched inserts", explore=MYSQL),
        DatabaseType("sqlite", "SQLite", url=generic("sqlite"), hints=H("", "", "/path/to.db"),
                     sqlglot="sqlite", connectorx="sqlite"),
        DatabaseType("mssql", "SQL Server", url=_mssql, requires=("pyodbc",),
                     hints=H("server.domain", "1433", "mydb", "driver=ODBC Driver 18 for SQL Server"),
                     sqlglot="tsql", ibis="mssql", connectorx="mssql", bulk_write=_bulk("mssql_fast"),
                     bulk_name="fast_executemany", explore=TSQL),
        DatabaseType("starrocks", "StarRocks", url=_mysql_protocol, requires=("pymysql",),
                     hints=H("fe-host", "9030", "mydb", "stream_load=1&http_port=8030 (fast_write with Stream Load)"),
                     sqlglot="starrocks", bulk_write=_bulk("stream_load"), bulk_name="Stream Load or batched inserts",
                     write_options=_stream_load_options,
                     explore=MYSQL_LIKE),
        DatabaseType("doris", "Apache Doris", url=_mysql_protocol, requires=("pymysql",),
                     hints=H("fe-host", "9030", "mydb", "stream_load=1&http_port=8030 (fast_write with Stream Load)"),
                     sqlglot="doris", bulk_write=_bulk("stream_load"), bulk_name="Stream Load or batched inserts",
                     write_options=_stream_load_options,
                     explore=MYSQL_LIKE),
    ):
        register(spec)
