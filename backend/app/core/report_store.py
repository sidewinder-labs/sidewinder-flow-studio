"""
Report & persist store.

Two DuckDB-file-backed facilities:

1. REPORTS — Report nodes publish their input frame (plus optional
   Streamlit code) into reports.duckdb. The optional Streamlit viewer app
   mounts the same directory and reads it (single-writer / many-readers:
   the viewer connects read_only).

2. PERSIST — right-click "Persist" on a processor checkpoints its output to
   persist.duckdb (or a remote DB via the executor). "Resume from persisted"
   hydrates the frame cache from here so heavy upstream queries can be skipped
   across runs — even across days/restarts.
"""
from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path

import pyarrow as pa

from app.core.config import settings


def _connect_rw(path: str, retries: int = 8, delay: float = 0.5):
    """Open a read-write DuckDB connection, retrying briefly if a reader
    (report viewer) or OneDrive sync momentarily holds the file (Windows)."""
    import duckdb
    last: Exception | None = None
    for _ in range(retries):
        try:
            return duckdb.connect(path)
        except Exception as e:
            last = e
            time.sleep(delay)
    raise IOError(
        f"Could not open {path} for writing after {retries} attempts. "
        f"A report viewer may be holding it open, or the file is inside a "
        f"synced folder (OneDrive/Dropbox) — consider moving REPORTS_DIR "
        f"outside synced directories. Last error: {last}"
    )


def sanitize_table(name: str) -> str:
    """Make a safe DuckDB/SQL table name from a node label or report name."""
    s = re.sub(r"[^A-Za-z0-9_]+", "_", name.strip()).strip("_").lower()
    if not s:
        s = "unnamed"
    if s[0].isdigit():
        s = "t_" + s
    return s[:63]


def _reports_db() -> str:
    d = Path(settings.REPORTS_DIR)
    d.mkdir(parents=True, exist_ok=True)
    return str(d / "reports.duckdb")


def _persist_db() -> str:
    p = Path(settings.PERSIST_DB)
    p.parent.mkdir(parents=True, exist_ok=True)
    return str(p)


# ── Reports ───────────────────────────────────────────────────────────────────
#
# One table per report plus a row in _reports. Every write to reports.duckdb in
# this process goes through REPORTS_LOCK, and so does compaction
# (app.services.report_service), which swaps the file. The viewer reads it from
# another process, read-only and briefly.

REPORTS_LOCK = threading.RLock()
REPORTS_META = "_reports"               # read by the viewer (reports-app/render.py)

# Columns added after 2.5; existing files gain them, old rows hold NULL.
_REPORT_COLUMNS = {
    "title": "VARCHAR",                 # the name as typed (the table name is sanitised)
    "folder": "VARCHAR",                # viewer menu section; blank on the node = the project's name
    "description": "VARCHAR",
    "tags": "VARCHAR[]",
    "project_id": "VARCHAR",            # the writer, as _sfs_persist_meta records it
    "flow_id": "VARCHAR",
    "node_id": "VARCHAR",
    "created_at": "DOUBLE",             # first publish; updated_at is the last
    "status": "VARCHAR",                # 'published'; 'draft' reserved for draft reports
}


def reports_db_path() -> Path:
    return Path(_reports_db())


def ensure_reports_table(con) -> None:
    con.execute(f"""CREATE TABLE IF NOT EXISTS {REPORTS_META} (
        name VARCHAR PRIMARY KEY, kind VARCHAR, code VARCHAR,
        row_count BIGINT, updated_at DOUBLE)""")
    have = {r[0] for r in con.execute(
        "SELECT column_name FROM duckdb_columns() WHERE table_name = ?", [REPORTS_META]).fetchall()}
    for col, typ in _REPORT_COLUMNS.items():
        if col not in have:
            con.execute(f"ALTER TABLE {REPORTS_META} ADD COLUMN {col} {typ}")


def publish_report(name: str, table: pa.Table, kind: str, code: str = "",
                   writer: dict | None = None, meta: dict | None = None) -> dict:
    """Write the frame as a table and register it. Returns {"table", "clash"}:
    clash names the node that published this report before when it was a
    different one (two Report nodes with the same name overwrite each other).

    writer: project_id, flow_id, node_id. meta: title, folder, description,
    tags; a value given here (set on the node) replaces the stored one, a
    missing or blank one keeps it (set in Meta → Reports). default_folder (the
    project's name) applies only when there's no folder at all."""
    tbl = sanitize_table(name)
    w, m = writer or {}, {k: v for k, v in (meta or {}).items() if v not in (None, "", [])}
    with REPORTS_LOCK:
        con = _connect_rw(_reports_db())
        try:
            ensure_reports_table(con)
            prev = next(iter(con.execute(
                f"SELECT project_id, flow_id, node_id, created_at FROM {REPORTS_META} WHERE name = ?",
                [tbl]).fetchall()), None)
            clash = None
            if prev and prev[2] and w.get("node_id") and (prev[1], prev[2]) != (w.get("flow_id"), w.get("node_id")):
                clash = {"project_id": prev[0], "flow_id": prev[1], "node_id": prev[2]}
            con.register("_incoming", table)
            con.execute(f'CREATE OR REPLACE TABLE "{tbl}" AS SELECT * FROM _incoming')
            con.unregister("_incoming")
            now = time.time()
            con.execute(f"""
                INSERT INTO {REPORTS_META} (name, kind, code, row_count, updated_at, title, folder, description,
                                            tags, project_id, flow_id, node_id, created_at, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'published')
                ON CONFLICT (name) DO UPDATE SET
                    kind = excluded.kind, code = excluded.code, row_count = excluded.row_count,
                    updated_at = excluded.updated_at,
                    title = coalesce(excluded.title, {REPORTS_META}.title),
                    folder = coalesce(?, {REPORTS_META}.folder, ?),
                    description = coalesce(excluded.description, {REPORTS_META}.description),
                    tags = coalesce(excluded.tags, {REPORTS_META}.tags),
                    project_id = excluded.project_id, flow_id = excluded.flow_id, node_id = excluded.node_id,
                    created_at = coalesce({REPORTS_META}.created_at, excluded.created_at),
                    status = 'published'""",
                [tbl, kind, code or "", table.num_rows, now, m.get("title") or name,
                 m.get("folder") or m.get("default_folder"),
                 m.get("description"), m.get("tags"), w.get("project_id"), w.get("flow_id"), w.get("node_id"),
                 prev[3] if prev and prev[3] else now, m.get("folder"), m.get("default_folder")])
        finally:
            con.close()
    return {"table": tbl, "clash": clash}


def update_report_meta(name: str, fields: dict) -> bool:
    """Change title, folder, description or tags of a report (Meta → Reports).
    False when there's no such report."""
    allowed = {k: v for k, v in fields.items() if k in ("title", "folder", "description", "tags")}
    with REPORTS_LOCK:
        if not reports_db_path().exists():
            return False
        con = _connect_rw(_reports_db())
        try:
            ensure_reports_table(con)
            if not con.execute(f"SELECT 1 FROM {REPORTS_META} WHERE name = ?", [name]).fetchall():
                return False
            for k, v in allowed.items():
                con.execute(f"UPDATE {REPORTS_META} SET {k} = ? WHERE name = ?", [v if v != "" else None, name])
            return True
        finally:
            con.close()


def drop_report(name: str) -> None:
    """Drop a report's table and its row in _reports."""
    tbl = sanitize_table(name)
    with REPORTS_LOCK:
        if not reports_db_path().exists():
            return
        con = _connect_rw(_reports_db())
        try:
            con.execute(f'DROP TABLE IF EXISTS "{tbl}"')
            if con.execute("SELECT 1 FROM duckdb_tables() WHERE table_name = ?", [REPORTS_META]).fetchall():
                con.execute(f"DELETE FROM {REPORTS_META} WHERE name = ?", [tbl])
        finally:
            con.close()


def has_report(name: str) -> bool:
    import duckdb
    tbl = sanitize_table(name)
    with REPORTS_LOCK:
        if not reports_db_path().exists():
            return False
        con = duckdb.connect(_reports_db(), read_only=True)
        try:
            return bool(con.execute(f"SELECT 1 FROM {REPORTS_META} WHERE name = ?", [tbl]).fetchall())
        except Exception:
            return False
        finally:
            con.close()


# ── Persist (checkpoints) ─────────────────────────────────────────────────────
#
# Every read and write of persist.duckdb in this process goes through
# PERSIST_LOCK, and so does compaction (app.services.persist_service), which
# swaps the file: a run that persists while compaction runs waits for it.
# Explore attaches the file read-only on its own, briefly.

PERSIST_LOCK = threading.RLock()
META_TABLE = "_sfs_persist_meta"        # sanitize_table never yields a leading "_"


def _write_meta(con, tbl: str, rows: int, writer: dict | None) -> None:
    con.execute(f"""CREATE TABLE IF NOT EXISTS {META_TABLE} (
        table_name VARCHAR PRIMARY KEY, written_at DOUBLE, project_id VARCHAR,
        flow_id VARCHAR, node_id VARCHAR, row_count BIGINT)""")
    w = writer or {}
    con.execute(f"INSERT OR REPLACE INTO {META_TABLE} VALUES (?, ?, ?, ?, ?, ?)",
                [tbl, time.time(), w.get("project_id"), w.get("flow_id"), w.get("node_id"), rows])


def persist_frame(table_name: str, table: pa.Table, writer: dict | None = None) -> int:
    """Write the table, replacing it, and record when and by which node
    (writer: project_id, flow_id, node_id) in the metadata table."""
    tbl = sanitize_table(table_name)
    with PERSIST_LOCK:
        con = _connect_rw(_persist_db())
        try:
            con.register("_incoming", table)
            con.execute(f'CREATE OR REPLACE TABLE "{tbl}" AS SELECT * FROM _incoming')
            _write_meta(con, tbl, table.num_rows, writer)
        finally:
            con.close()
    return table.num_rows


def load_persist(table_name: str) -> pa.Table:
    import duckdb
    tbl = sanitize_table(table_name)
    with PERSIST_LOCK:
        con = duckdb.connect(_persist_db(), read_only=True)
        try:
            from app.core.duckdb_arrow import query_to_arrow
            return query_to_arrow(con, f'SELECT * FROM "{tbl}"')
        finally:
            con.close()


def has_persist(table_name: str) -> bool:
    import duckdb
    tbl = sanitize_table(table_name)
    with PERSIST_LOCK:
        if not Path(_persist_db()).exists():
            return False
        con = duckdb.connect(_persist_db(), read_only=True)
        try:
            r = con.execute(
                "SELECT 1 FROM information_schema.tables WHERE table_name = ?", [tbl]
            ).fetchone()
            return r is not None
        except Exception:
            return False
        finally:
            con.close()


def drop_persist(table_name: str) -> None:
    tbl = sanitize_table(table_name)
    with PERSIST_LOCK:
        con = _connect_rw(_persist_db())
        try:
            con.execute(f'DROP TABLE IF EXISTS "{tbl}"')
            if con.execute("SELECT 1 FROM duckdb_tables() WHERE table_name = ?", [META_TABLE]).fetchone():
                con.execute(f"DELETE FROM {META_TABLE} WHERE table_name = ?", [tbl])
        finally:
            con.close()


def user_tables_sql() -> str:
    """duckdb_tables() filter for the persisted tables themselves (not SFS's own)."""
    return "table_name NOT LIKE '\\_sfs\\_%' ESCAPE '\\'"
