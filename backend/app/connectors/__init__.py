"""Database and storage connection types: one registry for every connector.

Each kind of connection SFS can open (PostgreSQL, ClickHouse, Azure Data
Lake…) is described once, by a `DatabaseType`, and registered here. Everything
that used to branch on a dialect name asks this registry instead:

    building the SQLAlchemy URL and connect_args   connection_service
    fast_read's paths (ConnectorX, a native Arrow reader, SQLAlchemy)
    fast_write's bulk loaders (COPY, native inserts, Stream Load…)
    Explore (SQLGlot dialect, statement timeouts, catalog queries, medians)
    the SQL and Ibis pushdown engines (SQLGlot dialect, Ibis backend)
    the connection editor (fields' hints, which types are installed)

The core types register through the same function as a plugin
(`api.register_connection_type(kind="sql" | "storage", …)`), so a connector
pack adds a database without any change here. Service types (TM1, Power BI:
fields and a test, no SQL) stay in app.engine.registry.CONNECTION_TYPES.

Every hook is optional. Without one a baseline applies: fast_read reads
through SQLAlchemy, fast_write uses batched inserts, Explore times out on the
client side. A new database needs only `url` to work everywhere.
"""
from __future__ import annotations

import importlib.util
import logging
from dataclasses import dataclass, field
from typing import Any, Callable

log = logging.getLogger("sfs.connectors")

KINDS = ("sql", "storage")


@dataclass
class ConnView:
    """What a URL or option builder sees of a saved connection: plain values,
    the password and secret options already decrypted."""
    host: str | None = None
    port: int | None = None
    database: str | None = None
    username: str | None = None
    password: str = ""
    extras: dict = field(default_factory=dict)


@dataclass(frozen=True)
class ExploreHooks:
    """How Explore runs safely on this database. All optional.

    timeout_set(conn, secs)      set a server-side statement timeout on the
                                 connection before the query
    timeout_reset(conn)          undo it afterwards (pooled connections)
    timeout_query(sql, secs)     a server-side timeout carried by the query
                                 itself (ClickHouse SETTINGS); tried first,
                                 the client-side timeout is the fallback
    timeout_markers              lower-case phrases of this database's own
                                 "statement timed out" error
    median(node)                 the SQLGlot expression for an exact median;
                                 MEDIAN_UNSUPPORTED if there is none
    row_estimates                one cheap catalog query returning
                                 (schema, table, rows) for every table
    schemas(engine, settings) / objects(engine, settings, schema, q, limit)
                                 a faster table browser than the SQLAlchemy
                                 inspector (PostgreSQL's catalog)
    array_results                results carry arrays as JSON text (decode)
    """
    timeout_set: Callable | None = None
    timeout_reset: Callable | None = None
    timeout_query: Callable | None = None
    timeout_markers: tuple[str, ...] = ()
    median: Any = None
    row_estimates: str | None = None
    schemas: Callable | None = None
    objects: Callable | None = None
    array_results: bool = False


MEDIAN_UNSUPPORTED = "unsupported"


@dataclass(frozen=True)
class DatabaseType:
    """One kind of connection. `dialect` is the name saved with connections
    and in flows: never rename it.

    kind            "sql" (a database SFS queries) or "storage" (files, Delta)
    url(view)       the SQLAlchemy URL (sql); for storage, a display URL
    connect_args(view)  options that don't belong in the URL (Trino auth)
    storage_options(view)  credentials for fsspec / delta-rs (storage)
    test(view)      a custom connection test → {"ok": bool, "error": str|None};
                    sql types default to SELECT 1
    requires        modules that must import for the type to be offered
    hints           placeholders for the editor: host, port, database,
                    extra, password
    sqlglot         SQLGlot dialect name (pushdown, Explore); None: neither
    ibis            Ibis backend scheme for the Ibis engine; None: no Ibis
    connectorx      ConnectorX URI scheme for fast_read; None: not readable by it
    arrow_reader(url)  a native Arrow reader for fast_read: an object with
                    arrow(query) → pyarrow.Table and stream(query) → batches
    reader_name     the path name fast_read reports for arrow_reader
    reader_note     a note fast_read adds when partitioning on that path
    bulk_write(job) a bulk loader for fast_write → rows written
    bulk_name       the loader's name, reported by fast_write
    write_options(view)  values the bulk loader needs that aren't in the URL
                    (StarRocks' HTTP port for Stream Load); job.options
    write_chunk_rows  rows per batch for fast_write
    """
    dialect: str
    label: str
    kind: str = "sql"
    url: Callable[[ConnView], str] | None = None
    connect_args: Callable[[ConnView], dict] | None = None
    storage_options: Callable[[ConnView], dict] | None = None
    test: Callable[[ConnView], dict] | None = None
    requires: tuple[str, ...] = ()
    hints: dict = field(default_factory=dict)
    description: str = ""
    sqlglot: str | None = None
    ibis: str | None = None
    connectorx: str | None = None
    arrow_reader: Callable | None = None
    reader_name: str = ""
    reader_note: str = ""
    bulk_write: Callable | None = None
    bulk_name: str = ""
    write_options: Callable[[ConnView], dict] | None = None
    write_chunk_rows: int = 50_000
    explore: ExploreHooks = field(default_factory=ExploreHooks)
    source: str = "builtin"

    def available(self) -> tuple[bool, str]:
        """Whether this SFS can open the type: its driver modules import."""
        missing = [m for m in self.requires if not _importable(m)]
        if missing:
            return False, f"needs {', '.join(missing)}, which isn't installed in this SFS"
        return True, ""

    def public(self) -> dict:
        ok, why = self.available()
        return {"dialect": self.dialect, "label": self.label, "kind": self.kind,
                "description": self.description, "hints": dict(self.hints),
                "sqlglot": self.sqlglot, "available": ok, "unavailable_reason": why,
                "fast_read": "connectorx" if self.connectorx else (self.reader_name or "sqlalchemy"),
                "bulk_write": self.bulk_name or "batched inserts", "source": self.source}


def _importable(mod: str) -> bool:
    try:
        return importlib.util.find_spec(mod) is not None
    except (ImportError, ValueError):
        return False


TYPES: dict[str, DatabaseType] = {}
_builtins_loaded = False


def register(spec: DatabaseType) -> None:
    """Add a type. The built-in types always register first, so a plugin can't
    take over a built-in name by loading earlier."""
    if spec.source != "builtin":
        _ensure()
    if not spec.dialect or not spec.dialect.replace("_", "").isalnum() or spec.dialect != spec.dialect.lower():
        raise ValueError(f"Connection type '{spec.dialect}': dialect must be lower-case letters, digits or _")
    if spec.kind not in KINDS:
        raise ValueError(f"Connection type '{spec.dialect}': kind must be one of {', '.join(KINDS)}")
    if spec.kind == "sql" and spec.url is None:
        raise ValueError(f"Connection type '{spec.dialect}': a sql type needs url(view)")
    if spec.kind == "storage" and spec.storage_options is None:
        raise ValueError(f"Connection type '{spec.dialect}': a storage type needs storage_options(view)")
    if spec.dialect in TYPES:
        log.warning("Connection type '%s' already registered — ignoring duplicate", spec.dialect)
        return
    TYPES[spec.dialect] = spec
    log.info("Registered %s connection type '%s' (%s)", spec.kind, spec.dialect, spec.source)


def _ensure() -> None:
    global _builtins_loaded
    if not _builtins_loaded:
        _builtins_loaded = True
        from app.connectors import builtin
        builtin.register_all()


def get(dialect: str | None) -> DatabaseType | None:
    _ensure()
    return TYPES.get(dialect or "")


def all_types() -> list[DatabaseType]:
    _ensure()
    return list(TYPES.values())


def list_public() -> list[dict]:
    return [t.public() for t in all_types()]


def by_sqlglot(name: str | None) -> DatabaseType | None:
    """The type for a SQLGlot dialect (Explore works in SQLGlot names)."""
    for t in all_types():
        if t.sqlglot == name:
            return t
    return None


def sqlglot_dialect(dialect: str | None) -> str | None:
    """SQLGlot's name for an SFS dialect; an unknown name passes through
    (it may be a SQLGlot name already, e.g. duckdb)."""
    t = get(dialect)
    return t.sqlglot if t and t.sqlglot else dialect


def explore_hooks(sqlglot_name: str | None) -> ExploreHooks:
    t = by_sqlglot(sqlglot_name)
    return t.explore if t else ExploreHooks()


def timeout_markers() -> tuple[str, ...]:
    """Every registered database's timeout phrases. Matched whatever the
    dialect: a message only ever comes from the database that sent it."""
    out: list[str] = []
    for t in all_types():
        out += [m for m in t.explore.timeout_markers if m not in out]
    return tuple(out)


def missing_message(name: str, dialect: str) -> str:
    """Why a connection can't be used: its type isn't registered or installed."""
    t = TYPES.get(dialect)
    if t is not None:
        ok, why = t.available()
        if not ok:
            return f"Connection '{name}' is a {t.label} connection, which {why}."
    from app.connectors.moved import MOVED
    if dialect in MOVED:
        pack, label = MOVED[dialect]
        return (f"Connection '{name}' is a {label} connection, which needs the {label} connector. "
                f"Install it from the Plugins menu ({pack}).")
    return (f"Connection '{name}' uses '{dialect}', a connection type this SFS doesn't have. "
            "Install the connector that provides it from the Plugins menu.")
