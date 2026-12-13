"""Compacting a DuckDB file SFS owns (persist.duckdb, reports.duckdb).

DuckDB reuses the space of dropped or replaced tables but never gives it back,
so a file stays at its largest size. VACUUM doesn't shrink it; the only way is
to copy the database into a fresh file and swap it in. compact_file() does
that safely: the original stays intact until the copy is verified (same tables,
same row counts), and a stop at any point leaves a usable file
(cleanup_leftovers() at startup finishes or undoes a half-done swap).

The caller holds the file's lock (so nothing in this process writes during the
copy) and refuses while a flow runs.
"""
from __future__ import annotations

import logging
import os
import shutil
import time
from pathlib import Path

log = logging.getLogger("sfs.compact")


def compact_path(p: Path) -> Path:
    return p.with_name(p.stem + ".compact" + p.suffix)            # x.compact.duckdb


def bak_path(p: Path) -> Path:
    return p.with_name(p.name + ".bak")                            # x.duckdb.bak


def on_disk(p: Path) -> int:
    """The file plus its write-ahead log, if any."""
    wal = p.with_name(p.name + ".wal")
    return sum(x.stat().st_size for x in (p, wal) if x.exists())


def used_bytes(p: Path) -> int:
    import duckdb
    con = duckdb.connect(str(p), read_only=True)
    try:
        used, block = con.execute("SELECT used_blocks, block_size FROM pragma_database_size()").fetchone()
    finally:
        con.close()
    return int(used) * int(block)


def replace(src: Path, dst: Path, tries: int = 20) -> None:
    """os.replace, retried: on Windows a reader holding the file briefly blocks it."""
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


def compact_file(path: Path, *, what: str = "data", _between_copy_and_swap=None) -> dict:
    """Copy `path` into a fresh file and swap it in. Returns before/after sizes."""
    import duckdb
    new, bak = compact_path(path), bak_path(path)
    if not path.exists():
        return {"before_bytes": 0, "after_bytes": 0}
    before = on_disk(path)
    need, free = used_bytes(path), shutil.disk_usage(path.parent).free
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
    if _between_copy_and_swap:                    # tests: a stop here must leave the original usable
        _between_copy_and_swap()
    replace(path, bak)
    try:
        replace(new, path)
    except BaseException:
        replace(bak, path)                        # put the original back
        raise
    bak.unlink(missing_ok=True)
    after = on_disk(path)
    log.info("Compacted %s: %d → %d bytes", what, before, after)
    return {"before_bytes": before, "after_bytes": after}


def cleanup_leftovers(path: Path, what: str = "data") -> None:
    """At startup: finish or undo a compaction that stopped halfway. If the
    swap left no file, the original (.bak) goes back; the leftover files are
    deleted only once the file opens."""
    import duckdb
    new, bak = compact_path(path), bak_path(path)
    if not path.exists() and bak.exists():
        os.replace(bak, path)
        log.warning("Restored %s after an interrupted compaction", what)
    if not path.exists():
        return
    try:
        duckdb.connect(str(path), read_only=True).close()
    except Exception as exc:                      # keep everything for a person to look at
        log.error("%s doesn't open (%s); leaving compaction leftovers in place", path.name, exc)
        return
    for leftover in (new, new.with_name(new.name + ".wal"), bak):
        if leftover.exists():
            leftover.unlink()
            log.info("Removed %s left by an interrupted compaction", leftover.name)
