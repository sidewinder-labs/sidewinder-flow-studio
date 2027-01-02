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
            for meta in (REPORTS_META, DRAFTS):
                if con.execute("SELECT 1 FROM duckdb_tables() WHERE table_name = ?", [meta]).fetchall():
                    con.execute(f"DELETE FROM {meta} WHERE name = ?", [tbl])
        finally:
            con.close()


# ── Drafts ────────────────────────────────────────────────────────────────────
#
# A change made in the report viewer (by a person or the assistant) waits as a
# draft until someone publishes it: a new code for an existing report, or a
# new live report (code + SFS sources read with sfs.read, no flow). The viewer
# previews drafts; publishing replaces the report's code.

DRAFTS = "_report_drafts"


def _ensure_drafts(con) -> None:
    con.execute(f"""CREATE TABLE IF NOT EXISTS {DRAFTS} (
        name VARCHAR PRIMARY KEY, kind VARCHAR, title VARCHAR, code VARCHAR, folder VARCHAR,
        description VARCHAR, tags VARCHAR[], note VARCHAR, author VARCHAR, created_at DOUBLE,
        base_code VARCHAR)""")


def _rows_as_dicts(cur) -> list[dict]:
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def write_draft(name: str, code: str, *, title: str | None = None, folder: str | None = None,
                description: str | None = None, tags: list[str] | None = None, note: str | None = None,
                author: str | None = None) -> dict:
    """Create or replace the draft of a report. A name with no report makes a
    new live report when published."""
    tbl = sanitize_table(name)
    with REPORTS_LOCK:
        con = _connect_rw(_reports_db())
        try:
            ensure_reports_table(con)
            _ensure_drafts(con)
            cur = next(iter(con.execute(f"SELECT kind, code, title, folder, description, tags FROM {REPORTS_META} "
                                        "WHERE name = ?", [tbl]).fetchall()), None)
            kind = cur[0] if cur else "live"
            con.execute(f"INSERT OR REPLACE INTO {DRAFTS} VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", [
                tbl, kind, title or (cur[2] if cur else None) or name, code,
                folder if folder is not None else (cur[3] if cur else None),
                description if description is not None else (cur[4] if cur else None),
                tags if tags is not None else (cur[5] if cur else None),
                note, author, time.time(), cur[1] if cur else None])
        finally:
            con.close()
    return get_draft(tbl)


def list_drafts() -> list[dict]:
    import duckdb
    with REPORTS_LOCK:
        if not reports_db_path().exists():
            return []
        con = duckdb.connect(_reports_db(), read_only=True)
        try:
            if not con.execute("SELECT 1 FROM duckdb_tables() WHERE table_name = ?", [DRAFTS]).fetchall():
                return []
            return _rows_as_dicts(con.execute(f"SELECT * FROM {DRAFTS} ORDER BY created_at DESC"))
        finally:
            con.close()


def get_draft(name: str) -> dict | None:
    tbl = sanitize_table(name)
    return next((d for d in list_drafts() if d["name"] == tbl), None)


def discard_draft(name: str) -> bool:
    tbl = sanitize_table(name)
    with REPORTS_LOCK:
        if get_draft(tbl) is None:
            return False
        con = _connect_rw(_reports_db())
        try:
            con.execute(f"DELETE FROM {DRAFTS} WHERE name = ?", [tbl])
        finally:
            con.close()
    return True


def apply_draft(name: str) -> dict | None:
    """Publish a draft into _reports and remove it. Returns the draft as it
    was (with "created": True for a new live report), or None."""
    tbl = sanitize_table(name)
    with REPORTS_LOCK:
        d = get_draft(tbl)
        if d is None:
            return None
        con = _connect_rw(_reports_db())
        try:
            ensure_reports_table(con)
            exists = bool(con.execute(f"SELECT 1 FROM {REPORTS_META} WHERE name = ?", [tbl]).fetchall())
            if exists:
                con.execute(f"""UPDATE {REPORTS_META} SET code = ?, title = ?, folder = ?, description = ?,
                                tags = ? WHERE name = ?""",
                            [d["code"], d["title"], d["folder"], d["description"], d["tags"], tbl])
            else:
                now = time.time()
                con.execute(f"""INSERT INTO {REPORTS_META} (name, kind, code, row_count, updated_at, title,
                                folder, description, tags, created_at, status)
                                VALUES (?, 'live', ?, 0, ?, ?, ?, ?, ?, ?, 'published')""",
                            [tbl, d["code"], now, d["title"], d["folder"], d["description"], d["tags"], now])
            con.execute(f"DELETE FROM {DRAFTS} WHERE name = ?", [tbl])
        finally:
            con.close()
    return {**d, "created": not exists}


def report_writers() -> dict[str, str]:
    """report → the project that published it last, where known."""
    import duckdb
    with REPORTS_LOCK:
        if not reports_db_path().exists():
            return {}
        con = duckdb.connect(_reports_db(), read_only=True)
        try:
            return dict(con.execute(f"SELECT name, project_id FROM {REPORTS_META} WHERE project_id IS NOT NULL").fetchall())
        except (duckdb.CatalogException, duckdb.BinderException):       # none, or from before 2.6
            return {}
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


def persist_writers() -> dict[str, str]:
    """table → the project that wrote it last, where known."""
    import duckdb
    with PERSIST_LOCK:
        if not Path(_persist_db()).exists():
            return {}
        con = duckdb.connect(_persist_db(), read_only=True)
        try:
            return dict(con.execute(f"SELECT table_name, project_id FROM {META_TABLE} "
                                    "WHERE project_id IS NOT NULL").fetchall())
        except duckdb.CatalogException:                  # no metadata yet
            return {}
        finally:
            con.close()


def user_tables_sql() -> str:
    """duckdb_tables() filter for the persisted tables themselves (not SFS's own)."""
    return "table_name NOT LIKE '\\_sfs\\_%' ESCAPE '\\'"
