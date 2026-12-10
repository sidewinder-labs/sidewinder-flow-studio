"""Managing the local persisted tables (right-click → Persist, target "local").

They live in one DuckDB file, persist.duckdb. A run replaces its table, so
tables don't grow run by run, but two things do:

- orphans: a table nothing writes any more (the node was renamed, its table
  name changed, Persist was turned off, or the node was deleted). SFS never
  drops one on its own (keeping the data is the point of Resume from
  persisted); it lists them and the user decides.
- the file: DuckDB reuses the space of dropped tables but never gives it back,
  so the file stays at its largest size. compact() copies the database into a
  fresh file, the only way to shrink it.

Tables persisted to a database connection are the user's and never appear here.

Who writes a table is worked out from the saved projects, the same way the
executor names tables (table_for), so several nodes, even in different
projects, can write one table.
"""
from __future__ import annotations

import logging
import os
import shutil
import time
from pathlib import Path

from app.core import report_store
from app.core.config import settings

log = logging.getLogger("sfs.persist")


class Busy(Exception):
    """Refused because a flow is running."""


# ── Who writes what ──────────────────────────────────────────────────────────

def table_for(node: dict) -> str | None:
    """The local persisted table a node writes, named as the executor names it,
    or None when the node doesn't persist locally."""
    data = node.get("data") or {}
    conf = data.get("persist") or {}
    if not conf.get("enabled") or conf.get("target", "local") != "local":
        return None
    return report_store.sanitize_table(conf.get("table_name") or data.get("label", node.get("type", "")))


def local_tables(flows: list[dict]) -> set[str]:
    """Names of the local persisted tables these flows write."""
    return {t for f in flows for n in f.get("nodes", []) if (t := table_for(n))}


def _projects() -> list[dict]:
    from app.services import project_service
    out = []
    for p in project_service.list_projects():
        project = project_service.get_project(p["id"])
        if project:
            out.append(project)
    return out


def writers() -> dict[str, list[dict]]:
    """table → every saved node that persists to it."""
    out: dict[str, list[dict]] = {}
    for p in _projects():
        for f in p.get("flows", []):
            for n in f.get("nodes", []):
                if t := table_for(n):
                    out.setdefault(t, []).append({
                        "project_id": p["id"], "project": p.get("name", ""),
                        "flow_id": f["id"], "flow": f.get("name", ""),
                        "node_id": n["id"], "label": (n.get("data") or {}).get("label") or n.get("type", ""),
                    })
    return out


def tables_being_written() -> set[str]:
    """Tables a flow that is running now persists to (as saved)."""
    from app.engine.active_runs import all_running
    running = set(all_running())
    if not running:
        return set()
    out = set()
    for p in _projects():
        out |= local_tables([f for f in p.get("flows", []) if (p["id"], f["id"]) in running])
    return out


def left_behind(project_id: str, incoming_flows: list[dict]) -> list[dict]:
    """Tables the saved version of the project writes and this save stops
    writing, that exist and that no other project writes: what a save would
    orphan. Each with the nodes that wrote it."""
    from app.services import project_service
    stored = (project_service.get_project(project_id) or {}).get("flows", [])
    before: dict[str, list[str]] = {}
    for f in stored:
        for n in f.get("nodes", []):
            if t := table_for(n):
                before.setdefault(t, []).append((n.get("data") or {}).get("label") or n.get("type", ""))
    gone = set(before) - local_tables(incoming_flows)
    if not gone:
        return []
    elsewhere = set()
    for p in _projects():
        if p["id"] != project_id:
            elsewhere |= local_tables(p.get("flows", []))
    return [{"table": t, "nodes": sorted(set(before[t]))}
            for t in sorted(gone - elsewhere) if report_store.has_persist(t)]


# ── The file ─────────────────────────────────────────────────────────────────

def _path() -> Path:
    return Path(settings.PERSIST_DB)


def _compact_path() -> Path:
    p = _path()
    return p.with_name(p.stem + ".compact" + p.suffix)          # persist.compact.duckdb


def _bak_path() -> Path:
    p = _path()
    return p.with_name(p.name + ".bak")                           # persist.duckdb.bak


def _on_disk(p: Path) -> int:
    """The file plus its write-ahead log, if any."""
    wal = p.with_name(p.name + ".wal")
    return sum(x.stat().st_size for x in (p, wal) if x.exists())


def _table_bytes(con, table: str) -> int:
    """Blocks the table's columns occupy × block size. An estimate: small tables
    can share a block, and it leaves out the catalog."""
    q = table.replace("'", "''")
    (blocks,) = con.execute(f"""
        SELECT count(DISTINCT b) FROM (
            SELECT block_id AS b FROM pragma_storage_info('{q}') WHERE block_id >= 0
            UNION ALL
            SELECT unnest(additional_block_ids) FROM pragma_storage_info('{q}'))""").fetchone()
    (block_size,) = con.execute("SELECT block_size FROM pragma_database_size()").fetchone()
    return int(blocks or 0) * int(block_size)


def list_tables() -> dict:
    """Every local persisted table: rows, columns, estimated size, last
    written, writers (orphaned when none), and the file's size on disk against
    what the data uses (the difference is what compact() would reclaim)."""
    import duckdb
    path = _path()
    out = {"file_bytes": 0, "used_bytes": 0, "reclaimable_bytes": 0, "tables": []}
    who = writers()
    with report_store.PERSIST_LOCK:
        if not path.exists():
            return out
        con = duckdb.connect(str(path), read_only=True)
        try:
            meta = {}
            if con.execute("SELECT 1 FROM duckdb_tables() WHERE table_name = ?", [report_store.META_TABLE]).fetchone():
                meta = {r[0]: r[1:] for r in con.execute(
                    f"SELECT table_name, written_at, project_id, flow_id, node_id FROM {report_store.META_TABLE}").fetchall()}
            rows = con.execute("SELECT table_name, estimated_size, column_count FROM duckdb_tables() WHERE "
                               + report_store.user_tables_sql() + " ORDER BY table_name").fetchall()
            for name, n, cols in rows:
                m = meta.get(name)
                out["tables"].append({
                    "name": name, "rows": n, "columns": cols, "size_bytes": _table_bytes(con, name),
                    "written_at": m[0] if m else None,
                    "written_by": {"project_id": m[1], "flow_id": m[2], "node_id": m[3]} if m and m[1] else None,
                    "writers": who.get(name, []), "orphaned": not who.get(name),
                })
            used, block = con.execute("SELECT used_blocks, block_size FROM pragma_database_size()").fetchone()
        finally:
            con.close()
        out["file_bytes"] = _on_disk(path)
    out["used_bytes"] = int(used) * int(block)
    out["reclaimable_bytes"] = max(0, out["file_bytes"] - out["used_bytes"])
    return out


def drop(tables: list[str]) -> dict:
    """Drop local persisted tables and their metadata. A table a running flow
    writes is refused, as is one that doesn't exist."""
    import duckdb
    busy = tables_being_written()
    dropped, refused = [], []
    with report_store.PERSIST_LOCK:
        existing = set()
        if _path().exists():
            con = duckdb.connect(str(_path()), read_only=True)
            try:
                existing = {r[0] for r in con.execute(
                    "SELECT table_name FROM duckdb_tables() WHERE " + report_store.user_tables_sql()).fetchall()}
            finally:
                con.close()
        for t in dict.fromkeys(tables):
            if t not in existing:
                refused.append({"table": t, "reason": "No such persisted table"})
            elif t in busy:
                refused.append({"table": t, "reason": "A running flow writes it. Wait for the run to finish."})
            else:
                report_store.drop_persist(t)
                dropped.append(t)
                log.info("Dropped persisted table %s", t)
    return {"dropped": dropped, "refused": refused}


def _replace(src: Path, dst: Path, tries: int = 20) -> None:
    """os.replace, retried: on Windows a reader (Explore) holding the file
    briefly blocks it."""
    for i in range(tries):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i == tries - 1:
                raise
            time.sleep(0.25)


def _counts(con, db: str) -> dict[str, int]:
    names = [r[0] for r in con.execute(
        "SELECT table_name FROM duckdb_tables() WHERE database_name = ?", [db]).fetchall()]
    return {t: con.execute(f'SELECT count(*) FROM {db}."{t}"').fetchone()[0] for t in names}


def compact(*, _between_copy_and_swap=None) -> dict:
    """Copy persist.duckdb into a fresh file and swap it in, which gives back
    the space of dropped tables. Refused while a flow runs; a run that comes to
    persist meanwhile waits for it. The original stays intact until the copy
    is verified (same tables, same row counts); a stop at any point leaves a
    usable file (cleanup_leftovers() finishes or undoes a half-done swap)."""
    import duckdb
    from app.engine.active_runs import any_running
    path, new, bak = _path(), _compact_path(), _bak_path()
    if any_running():
        raise Busy("A flow is running. Compact when no flow is running.")
    with report_store.PERSIST_LOCK:
        if any_running():                         # started while we waited for the lock
            raise Busy("A flow is running. Compact when no flow is running.")
        if not path.exists():
            return {"before_bytes": 0, "after_bytes": 0}
        before = _on_disk(path)
        con = duckdb.connect(str(path), read_only=True)
        try:
            used, block = con.execute("SELECT used_blocks, block_size FROM pragma_database_size()").fetchone()
        finally:
            con.close()
        need, free = int(used) * int(block), shutil.disk_usage(path.parent).free
        if free < need * 1.1 + 16 * 2**20:
            raise OSError(f"Not enough free disk space to compact: it needs about {need / 2**20:.0f} MB "
                          f"next to the data folder and {free / 2**20:.0f} MB is free.")
        for leftover in (new, new.with_name(new.name + ".wal")):
            leftover.unlink(missing_ok=True)
        con = duckdb.connect()
        try:
            con.execute("ATTACH ? AS old (READ_ONLY)", [str(path)])
            con.execute("ATTACH ? AS new", [str(new)])
            con.execute("COPY FROM DATABASE old TO new")
            if _counts(con, "old") != _counts(con, "new"):
                raise RuntimeError("The compacted copy doesn't match the original; nothing was changed.")
            con.execute("DETACH new")
            con.execute("DETACH old")
        except BaseException:
            con.close()
            new.unlink(missing_ok=True)
            raise
        con.close()
        if _between_copy_and_swap:                # tests: a stop here must leave the original usable
            _between_copy_and_swap()
        _replace(path, bak)
        try:
            _replace(new, path)
        except BaseException:
            _replace(bak, path)                   # put the original back
            raise
        bak.unlink(missing_ok=True)
        after = _on_disk(path)
    log.info("Compacted persisted data: %d → %d bytes", before, after)
    return {"before_bytes": before, "after_bytes": after}


def cleanup_leftovers() -> None:
    """At startup: finish or undo a compaction that stopped halfway. If the
    swap left no persist.duckdb, the original (.bak) goes back; the leftover
    files are deleted only once persist.duckdb opens."""
    import duckdb
    path, new, bak = _path(), _compact_path(), _bak_path()
    if not path.exists() and bak.exists():
        os.replace(bak, path)
        log.warning("Restored persisted data after an interrupted compaction")
    if not path.exists():
        return
    try:
        duckdb.connect(str(path), read_only=True).close()
    except Exception as exc:                      # keep everything for a person to look at
        log.error("persist.duckdb doesn't open (%s); leaving compaction leftovers in place", exc)
        return
    for leftover in (new, new.with_name(new.name + ".wal"), bak):
        if leftover.exists():
            leftover.unlink()
            log.info("Removed %s left by an interrupted compaction", leftover.name)
