"""The connection types shipped with SFS, registered like a plugin's.

Each entry keeps what used to be spread over connection_service (URL),
fast_read (ConnectorX scheme, the ClickHouse Arrow reader), fast_write (bulk
loaders), Explore (timeouts, medians, catalog queries) and the pushdown
engines (SQLGlot dialect, Ibis backend). Field conventions per type are in
each url builder's comment and in its editor hints.
"""
from __future__ import annotations

from urllib.parse import quote_plus, urlencode

from app.connectors import MEDIAN_UNSUPPORTED, ConnView, DatabaseType, ExploreHooks, register


# ── URL helpers ──────────────────────────────────────────────────────────────

def _clean(v: ConnView) -> dict:
    return {k: val for k, val in (v.extras or {}).items() if val not in (None, "")}


def _userinfo(v: ConnView) -> str:
    if not v.username:
        return ""
    return f"{quote_plus(v.username)}{':' + quote_plus(v.password) if v.password else ''}@"


def _hostinfo(v: ConnView, default_port: int | None = None) -> str:
    port = v.port or default_port
    return f"{v.host}:{port}" if port else (v.host or "")


def _q(params: dict) -> str:
    return f"?{urlencode(params)}" if params else ""


def _db(v: ConnView) -> str:
    return f"/{v.database}" if v.database else ""


def _generic(driver: str, default_port: int | None = None) -> callable:
    def url(v: ConnView) -> str:
        return f"{driver}://{_userinfo(v)}{_hostinfo(v, default_port)}{_db(v)}{_q(_clean(v))}"
    return url


def _snowflake(v: ConnView) -> str:
    # snowflake://user:pass@account/DB/SCHEMA?warehouse=WH&role=R
    extras = _clean(v)
    params = {k: extras.pop(k) for k in ("warehouse", "role") if k in extras}
    params.update(extras)
    return f"snowflake://{_userinfo(v)}{v.host}/{(v.database or '').strip('/')}{_q(params)}"


def _bigquery(v: ConnView) -> str:
    # bigquery://project/dataset?credentials_path=/path/key.json
    extras = _clean(v)
    params = {"credentials_path": extras.pop("credentials_path")} if extras.get("credentials_path") else {}
    params.update(extras)
    return f"bigquery://{v.host}{_db(v)}{_q(params)}"


def _clickhouse(v: ConnView) -> str:
    # HTTP interface: 8123, or 8443 with protocol=https
    extras = _clean(v)
    proto = extras.pop("protocol", None)
    params = {"protocol": "https"} if proto == "https" else {}
    params.update(extras)
    db = _db(v) or "/default"
    return f"clickhouse+http://{_userinfo(v)}{_hostinfo(v, 8443 if proto == 'https' else 8123)}{db}{_q(params)}"


def _mssql(v: ConnView) -> str:
    extras = _clean(v)
    params = {"driver": extras.pop("driver", "ODBC Driver 18 for SQL Server"),
              "TrustServerCertificate": extras.pop("TrustServerCertificate", "yes")}
    params.update(extras)
    return f"mssql+pyodbc://{_userinfo(v)}{_hostinfo(v, 1433)}{_db(v)}{_q(params)}"


def _oracle(v: ConnView) -> str:
    # thin-mode python-oracledb: database = service name
    params = {"service_name": v.database or ""}
    params.update(_clean(v))
    return f"oracle+oracledb://{_userinfo(v)}{_hostinfo(v, 1521)}/{_q(params)}"


STREAM_LOAD_KEYS = ("http_port", "stream_load")


def _mysql_protocol(v: ConnView) -> str:
    # StarRocks / Doris speak the MySQL protocol: host = FE, port = query port
    extras = {k: val for k, val in _clean(v).items() if k not in STREAM_LOAD_KEYS}
    return f"mysql+pymysql://{_userinfo(v)}{_hostinfo(v, 9030)}{_db(v)}{_q(extras)}"


def _stream_load_options(v: ConnView) -> dict:
    """For fast_write's Stream Load: the FE's HTTP port and whether to use it."""
    e = _clean(v)
    on = str(e.get("stream_load", "")).strip().lower() in ("1", "true", "yes", "on")
    return {"stream_load": on, "http_port": int(e.get("http_port") or 8030),
            "host": v.host, "user": v.username or "root", "password": v.password or "",
            "database": v.database or ""}


def _trino(v: ConnView) -> str:
    # trino://user@host:port/catalog/schema; scheme, verify and auth are connect_args
    extras = {k: val for k, val in _clean(v).items() if k not in ("http_scheme", "verify", "auth")}
    return f"trino://{_userinfo(v)}{_hostinfo(v, 8080)}{_db(v)}{_q(extras)}"


def _trino_args(v: ConnView) -> dict:
    extras = v.extras or {}
    args: dict = {}
    if extras.get("http_scheme"):
        args["http_scheme"] = extras["http_scheme"]
    if "verify" in extras:
        args["verify"] = str(extras["verify"]).strip().lower() not in ("false", "0", "no", "off")
    if v.username and v.password:
        try:
            from trino.auth import BasicAuthentication
            args["auth"] = BasicAuthentication(v.username, v.password)
            args.setdefault("http_scheme", "https")          # basic auth needs https
        except Exception:
            pass
    return args


def _databricks(v: ConnView) -> str:
    # host = workspace host, password = access token; extras: http_path (required), catalog, schema
    extras = _clean(v)
    params = {k: extras.pop(k) for k in ("http_path", "catalog", "schema") if extras.get(k)}
    params.update(extras)
    return f"databricks://token:{v.password or ''}@{v.host}{_q(params)}"


# ── Azure Data Lake (storage) ────────────────────────────────────────────────

def _adls_url(v: ConnView) -> str:
    return f"adls://{v.host}/{v.database or ''}"


def _adls_options(v: ConnView) -> dict:
    """host = storage account, password = account key, database = default
    container; extras may hold sas_token or tenant_id/client_id/client_secret."""
    opts: dict = {"account_name": v.host}
    if v.password:
        opts["account_key"] = v.password
    for k in ("sas_token", "tenant_id", "client_id", "client_secret"):
        if (v.extras or {}).get(k):
            opts[k] = v.extras[k]
    return opts


def _adls_test(v: ConnView) -> dict:
    try:
        import adlfs
        adlfs.AzureBlobFileSystem(**_adls_options(v)).ls(v.database or "")
        return {"ok": True, "error": None}
    except ImportError:
        return {"ok": False, "error": "Azure Data Lake support (adlfs) isn't installed. It is in the Docker image "
                                      "when SFS_EXTRAS includes adls or all-connectors; the desktop app doesn't include it."}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# ── Explore hooks ────────────────────────────────────────────────────────────

def _exec(sql_fn):
    return lambda c, secs: c.exec_driver_sql(sql_fn(secs))


def _redshift_reset(c) -> None:
    # A timed-out query leaves the transaction aborted: roll back first, and
    # never let cleanup hide the original error.
    try:
        c.rollback()
        c.exec_driver_sql("RESET statement_timeout")
    except Exception:
        pass


def _pg_schemas(engine, s):
    from app.explore import catalog
    return catalog._pg_schemas(engine, s)


def _pg_objects(engine, s, schema, q, limit):
    from app.explore import catalog
    return catalog._pg_objects(engine, s, schema, q, limit)


def _ch_median(n):
    # median() is a sampled estimate; quantileExactInclusive matches DuckDB's exact median
    from sqlglot import exp
    return exp.ParameterizedAgg(this="quantileExactInclusive", expressions=[exp.Literal.number(0.5)], params=[n.this])


def _trino_median(n):
    # Trino has no exact percentile aggregate
    from sqlglot import exp
    return exp.Anonymous(this="approx_percentile", expressions=[n.this, exp.Literal.number(0.5)])


PG_TIMEOUT = ("canceling statement due to statement timeout",)
POSTGRES = ExploreHooks(
    timeout_set=_exec(lambda s: f"SET LOCAL statement_timeout = {s * 1000}"),   # ends with the transaction
    timeout_markers=PG_TIMEOUT,
    row_estimates=("SELECT n.nspname, c.relname, c.reltuples::bigint FROM pg_class c "
                   "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE c.relkind IN ('r','m','p')"),
    schemas=_pg_schemas, objects=_pg_objects)
REDSHIFT = ExploreHooks(
    timeout_set=_exec(lambda s: f"SET statement_timeout = {s * 1000}"), timeout_reset=_redshift_reset,
    timeout_markers=PG_TIMEOUT, row_estimates='SELECT "schema", "table", tbl_rows FROM svv_table_info')
MYSQL = ExploreHooks(
    timeout_set=_exec(lambda s: f"SET SESSION max_execution_time = {s * 1000}"),
    timeout_markers=("maximum statement execution time exceeded",), median=MEDIAN_UNSUPPORTED,
    row_estimates="SELECT table_schema, table_name, table_rows FROM information_schema.tables")
MYSQL_LIKE = ExploreHooks(median=MEDIAN_UNSUPPORTED)        # StarRocks, Doris: no session timeout set
TSQL = ExploreHooks(median=MEDIAN_UNSUPPORTED)
CLICKHOUSE = ExploreHooks(
    timeout_query=lambda sql, secs: f"{sql}\nSETTINGS max_execution_time = {secs}",
    timeout_markers=("timeout_exceeded",), median=_ch_median,
    row_estimates="SELECT database, name, total_rows FROM system.tables", array_results=True)
SNOWFLAKE = ExploreHooks(
    timeout_set=_exec(lambda s: f"ALTER SESSION SET STATEMENT_TIMEOUT_IN_SECONDS = {s}"),
    timeout_markers=("reached its statement or warehouse timeout",))
TRINO = ExploreHooks(
    timeout_set=_exec(lambda s: f"SET SESSION query_max_execution_time = '{s}s'"),
    timeout_markers=("exceeded_time_limit", "exceeded maximum time limit"), median=_trino_median)


# ── fast_read: ClickHouse's own Arrow output ─────────────────────────────────

def _ch_reader(url: str):
    from app.engine.fast_read import ClickHouseArrow
    return ClickHouseArrow(url)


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
        DatabaseType("postgresql", "PostgreSQL", url=_generic("postgresql+psycopg"), requires=("psycopg",),
                     hints=H("localhost", "5432", "mydb"), sqlglot="postgres", ibis="postgres",
                     connectorx="postgresql", bulk_write=_bulk("postgres_copy"), bulk_name="COPY",
                     write_chunk_rows=200_000, explore=POSTGRES),
        DatabaseType("mysql", "MySQL / MariaDB", url=_generic("mysql+pymysql"), requires=("pymysql",),
                     hints=H("localhost", "3306", "mydb", "local_infile=1 (fast_write with LOAD DATA)"),
                     sqlglot="mysql", ibis="mysql", connectorx="mysql", bulk_write=_bulk("mysql_load"),
                     bulk_name="LOAD DATA or batched inserts", explore=MYSQL),
        DatabaseType("sqlite", "SQLite", url=_generic("sqlite"), hints=H("", "", "/path/to.db"),
                     sqlglot="sqlite", connectorx="sqlite"),
        DatabaseType("mssql", "SQL Server", url=_mssql, requires=("pyodbc",),
                     hints=H("server.domain", "1433", "mydb", "driver=ODBC Driver 18 for SQL Server"),
                     sqlglot="tsql", ibis="mssql", connectorx="mssql", bulk_write=_bulk("mssql_fast"),
                     bulk_name="fast_executemany", explore=TSQL),
        DatabaseType("oracle", "Oracle", url=_oracle, requires=("oracledb",),
                     hints=H("host.domain", "1521", "SERVICE_NAME"), sqlglot="oracle", ibis="oracle",
                     connectorx="oracle", bulk_write=_bulk("oracle_array"), bulk_name="array binding"),
        DatabaseType("druid", "Apache Druid", url=_generic("druid"), requires=("pydruid",),
                     hints=H("broker-host", "8082", "druid/v2/sql"), sqlglot="druid"),
        DatabaseType("snowflake", "Snowflake", url=_snowflake, requires=("snowflake.sqlalchemy",),
                     hints=H("xy12345.eu-central-1 (account)", "", "DB/SCHEMA", "warehouse=COMPUTE_WH&role=ANALYST"),
                     sqlglot="snowflake", ibis="snowflake", explore=SNOWFLAKE),
        DatabaseType("bigquery", "BigQuery", url=_bigquery, requires=("sqlalchemy_bigquery",),
                     hints=H("gcp-project-id", "", "dataset", "credentials_path=/path/service-account.json"),
                     sqlglot="bigquery", ibis="bigquery"),
        DatabaseType("clickhouse", "ClickHouse", url=_clickhouse, requires=("clickhouse_sqlalchemy",),
                     hints=H("ch-host", "8123", "default", "protocol=https (for port 8443)"),
                     sqlglot="clickhouse", ibis="clickhouse", arrow_reader=_ch_reader, reader_name="clickhouse-arrow",
                     reader_note=("ClickHouse already reads on all cores: partitioning helps only on a column "
                                  "in the table's ORDER BY; otherwise each slice scans the whole table."),
                     bulk_write=_bulk("clickhouse_insert"), bulk_name="ArrowStream insert",
                     write_chunk_rows=100_000, explore=CLICKHOUSE),
        DatabaseType("redshift", "Amazon Redshift", url=_generic("redshift+psycopg2", 5439),
                     requires=("sqlalchemy_redshift", "psycopg2"),
                     hints=H("cluster.xxxx.region.redshift.amazonaws.com", "5439", "dev"),
                     sqlglot="redshift", ibis="postgres", connectorx="redshift", explore=REDSHIFT),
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
        DatabaseType("trino", "Trino", url=_trino, connect_args=_trino_args, requires=("trino",),
                     hints=H("coordinator-host", "8080", "catalog/schema", "http_scheme=https (for TLS)"),
                     sqlglot="trino", ibis="trino", explore=TRINO),
        DatabaseType("databricks", "Databricks", url=_databricks, requires=("databricks.sqlalchemy",),
                     hints=H("dbc-xxxx.cloud.databricks.com", "", "",
                             "http_path=/sql/1.0/warehouses/xxx&catalog=main&schema=default", "access token"),
                     sqlglot="databricks", ibis="databricks"),
        DatabaseType("adls", "Azure Data Lake", kind="storage", url=_adls_url, storage_options=_adls_options,
                     write_options=lambda v: {"account": v.host, "container": v.database},
                     test=_adls_test, requires=("adlfs",),
                     hints=H("storageaccountname", "", "container",
                             "sas_token=... or client_id/client_secret/tenant_id", "account key"),
                     description="Storage, not SQL: read and write files and Delta tables with get_storage(), "
                                 "read_delta() and fast_write()."),
    ):
        register(spec)
