"""Reading SFS data for report code (sfs.read in the report viewer).

One source per call, returned as an Arrow table:

    connection + table   a [schema.]table on an SFS connection, read in the database
    connection + sql     one read query, in the connection's own dialect
    persisted            a local persisted table (persist.duckdb)
                         (with sql: one DuckDB query over it, named data; also for
                         node and report)
    flow + node          a node's output from its last run (cached frame; gone when
                         the cache is cleared — reports should prefer persisted)
    report               another report's published table

Built on Explore's sources, with the same guardrails: credentials stay in the
connection service, a SQL source must be a single read query, a row cap and a
timeout (REPORTS_READ_ROW_CAP, REPORTS_READ_TIMEOUT_S; higher than Explore's,
whose cap is for charts). `columns` and `limit` are pushed into the query.
"""
from __future__ import annotations

import logging
import threading
from pathlib import Path

import pyarrow as pa

from app.core.config import settings
from app.explore import compiler

log = logging.getLogger("sfs.data")


class SourceNotFound(FileNotFoundError):
    pass


class BadSource(ValueError):
    pass


def _ident(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _select(columns: list[str] | None, limit: int | None, cap: int, sql: str | None = None) -> str:
    n = min(limit or cap, cap)
    if sql:                                   # DuckDB SQL over the source, named data
        return f"SELECT * FROM ({sql}) AS sfs_q LIMIT {n + 1}"
    cols = ", ".join(_ident(c) for c in columns) if columns else "*"
    return f'SELECT {cols} FROM {_ident(compiler.RELATION)} LIMIT {n + 1}'


def _duckdb_read(setup, columns, limit, cap, timeout, sql: str | None = None) -> pa.Table:
    """Run on an in-memory DuckDB where setup(con) defines RELATION (and
    `data`, for sql), interrupting the read after `timeout` s."""
    import duckdb
    from app.explore.sources import QueryTimeout
    con = duckdb.connect()
    try:
        setup(con)
        if sql:
            con.execute(f"CREATE VIEW data AS SELECT * FROM {_ident(compiler.RELATION)}")
        timer = threading.Timer(timeout, con.interrupt)
        timer.start()
        try:
            from app.core.duckdb_arrow import query_to_arrow
            return query_to_arrow(con, _select(columns, limit, cap, sql))
        except duckdb.InterruptException:
            raise QueryTimeout(f"Read stopped after {timeout:g} s: filter or aggregate in the source")
        finally:
            timer.cancel()
    finally:
        con.close()


def _attached(path: Path, alias: str, table: str):
    def setup(con):
        con.execute(f"ATTACH ? AS {alias} (READ_ONLY)", [str(path)])
        con.execute(f"CREATE VIEW {_ident(compiler.RELATION)} AS SELECT * FROM {alias}.{_ident(table)}")
    return setup


def _table_exists(path: Path, db: str, table: str) -> bool:
    import duckdb
    con = duckdb.connect()
    try:
        con.execute(f"ATTACH ? AS {db} (READ_ONLY)", [str(path)])
        return bool(con.execute("SELECT 1 FROM duckdb_tables() WHERE database_name = ? AND table_name = ?",
                                [db, table]).fetchall())
    finally:
        con.close()


def read_cached(spec: dict, cap: int, timeout: float) -> pa.Table:
    """persisted / flow+node / report sources (DuckDB, read-only)."""
    from app.auth.access import access
    from app.core import report_store
    from app.services import persist_service, report_service
    columns, limit = spec.get("columns"), spec.get("limit")
    sql = spec.get("sql")
    if sql:                                   # one read query over the source, in DuckDB's SQL
        from app.explore import live
        try:
            sql = live.check_read_query(sql, "duckdb")
        except live.SourceError as exc:
            raise BadSource(str(exc))
    if spec.get("persisted"):
        tbl = report_store.sanitize_table(spec["persisted"])
        path = Path(settings.PERSIST_DB)
        with report_store.PERSIST_LOCK:          # compaction swaps the file
            if not path.exists() or not _table_exists(path, "p", tbl) or not access().sees(persist_service.projects_of(tbl)):
                raise SourceNotFound(f"No persisted table '{tbl}'")
            return _duckdb_read(_attached(path, "p", tbl), columns, limit, cap, timeout, sql)
    if spec.get("report"):
        tbl = report_store.sanitize_table(spec["report"])
        path = report_store.reports_db_path()
        with report_store.REPORTS_LOCK:
            if not path.exists() or tbl.startswith("_") or not _table_exists(path, "r", tbl) \
                    or not access().sees(report_service.projects_of(tbl)):
                raise SourceNotFound(f"No report '{tbl}'")
            return _duckdb_read(_attached(path, "r", tbl), columns, limit, cap, timeout, sql)
    if spec.get("node"):
        from app.core.frame_cache import frame_path, has_frame
        from app.engine.executor import _duckdb_scan
        project_id = spec.get("project") or _project_of(spec.get("flow"), spec["node"])
        if not project_id or not has_frame(project_id, spec["node"]) or not access().can("data.view", project=project_id):
            raise SourceNotFound("This node has no output yet: run its flow. (Node outputs are a cache; "
                                 "persist the node for data that lasts.)")
        scan = _duckdb_scan(frame_path(project_id, spec["node"]))
        return _duckdb_read(lambda con: con.register(compiler.RELATION, scan), columns, limit, cap, timeout, sql)
    raise BadSource("Say what to read: connection (with table or sql), persisted, node or report")


def _project_of(flow_id: str | None, node_id: str) -> str | None:
    """The project a node belongs to (node ids are unique enough within a flow)."""
    from app.services import project_service
    for p in project_service.list_projects():
        for f in (project_service.get_project(p["id"]) or {}).get("flows", []):
            if flow_id and f["id"] != flow_id:
                continue
            if any(n["id"] == node_id for n in f.get("nodes", [])):
                return p["id"]
    return None


def read_live(engine, dialect: str, spec: dict, cap: int, timeout: float) -> pa.Table:
    """connection + table / sql, run in the connection's database."""
    from app.explore import live
    kind = "sql" if spec.get("sql") else "table"
    try:
        relation = live.relation_sql(kind, dialect, table=spec.get("table"), sql=spec.get("sql"))
    except live.SourceError as exc:
        raise BadSource(str(exc))
    n = min(spec.get("limit") or cap, cap)
    cols = ", ".join(_ident(c) for c in spec["columns"]) if spec.get("columns") else "*"
    sql = live.live_sql(f"SELECT {cols} FROM {_ident(compiler.RELATION)}", relation, dialect, n)
    rows = live._execute(engine, dialect, sql, timeout)
    return pa.Table.from_pylist(rows) if rows else pa.table({})


def to_ipc(table: pa.Table, cap: int, limit: int | None) -> tuple[bytes, bool]:
    """Arrow IPC stream bytes, cut to the cap; and whether rows were cut."""
    n = min(limit or cap, cap)
    truncated = table.num_rows > n
    if truncated:
        table = table.slice(0, n)
    sink = pa.BufferOutputStream()
    with pa.ipc.new_stream(sink, table.schema) as w:
        w.write_table(table)
    return sink.getvalue().to_pybytes(), truncated
