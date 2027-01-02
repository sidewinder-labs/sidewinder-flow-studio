"""
Sidewinder Flow Studio (SFS) — DAG Executor

Node types:
  trigger    — entry point (manual or scheduled), no data input
  processor  — arbitrary Python cell, receives `df` emits `df`
  stop       — halts flow (hard) or passes through (tap), caches frame
  table_out  — renders DataFrame as table, flow continues
  chart_out  — renders chart, flow continues
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import time
import traceback
import os
import logging
from collections import defaultdict, deque

log_ = logging.getLogger("sfs.engine")
from typing import Any

import pandas as pd
import pyarrow as pa
import sqlalchemy as sa

from app.core.frame_cache import (store_frame, load_frame, has_frame, load_frame_arrow,
                                  store_frame_arrow, frame_path, frame_dest_path, get_frame_meta)
from app.engine.registry import (
    EngineSpec, EngineContext, register_engine, get_engine_spec,
)
from app.core.ws_manager import ws_manager
from app.connectors.bulk import _pg_type, _qident  # noqa: F401 — re-exported


# ── DAG utilities ─────────────────────────────────────────────────────────────

def topological_sort(nodes: list[dict], edges: list[dict]) -> list[str]:
    ids = [n["id"] for n in nodes]
    in_deg = {i: 0 for i in ids}
    adj: dict[str, list[str]] = defaultdict(list)
    for e in edges:
        adj[e["source"]].append(e["target"])
        in_deg[e["target"]] = in_deg.get(e["target"], 0) + 1

    queue = deque(i for i in ids if in_deg[i] == 0)
    order: list[str] = []
    while queue:
        nid = queue.popleft()
        order.append(nid)
        for nb in adj[nid]:
            in_deg[nb] -= 1
            if in_deg[nb] == 0:
                queue.append(nb)

    if len(order) != len(nodes):
        raise ValueError("Flow contains a cycle.")
    return order


def input_order(edge: dict) -> tuple[int, str]:
    """Sort key for a node's incoming edges: the order they were connected in,
    stored as data.order. Edges from before it was stored come first, by id,
    which is the order their saved flows always ran in. The canvas uses the
    same rule (frontend/src/live/inputs.ts)."""
    order = (edge.get("data") or {}).get("order")
    return (order if type(order) is int else 0, str(edge.get("id", "")))


def parents_of(node_id: str, edges: list[dict]) -> list[str]:
    """The nodes connected into `node_id`, in input order: df, df2, df3…"""
    return [e["source"] for e in sorted((e for e in edges if e["target"] == node_id), key=input_order)]


def _parallel_enabled() -> bool:
    """Opt-in concurrent execution of independent branches.

    Off by default: the sequential path is the long-standing, well-tested
    behaviour. Enable with SFS_PARALLEL_BRANCHES=1 to use multiple cores when a
    flow fans out into branches that do not depend on each other.
    """
    return os.environ.get("SFS_PARALLEL_BRANCHES", "").strip().lower() in ("1", "true", "yes", "on")


def _dependency_layers(order: list[str], edges: list[dict]) -> list[list[str]]:
    """Group nodes into layers where every node depends only on earlier layers.

    A node's layer is one past the deepest layer of any parent (longest-path
    layering), computed from the edges themselves rather than from the order of
    `order` — so it stays correct even if that order is not strictly
    topological. Nodes sharing a layer have no path between them, which is what
    makes running them concurrently safe.
    """
    in_scope = set(order)
    children: dict[str, list[str]] = defaultdict(list)
    indeg: dict[str, int] = {n: 0 for n in order}
    for e in edges:
        src, tgt = e.get("source"), e.get("target")
        if src in in_scope and tgt in in_scope:
            children[src].append(tgt)
            indeg[tgt] += 1

    depth: dict[str, int] = {n: 0 for n in order}
    queue = deque([n for n in order if indeg[n] == 0])
    seen = 0
    while queue:
        n = queue.popleft()
        seen += 1
        for c in children[n]:
            depth[c] = max(depth[c], depth[n] + 1)
            indeg[c] -= 1
            if indeg[c] == 0:
                queue.append(c)

    if seen != len(order):
        # A cycle would leave nodes unprocessed; fall back to running
        # everything sequentially rather than risk a wrong schedule.
        return [[n] for n in order]

    layers: list[list[str]] = []
    for n in order:                      # order preserved within each layer
        d = depth[n]
        while len(layers) <= d:
            layers.append([])
        layers[d].append(n)
    return [l for l in layers if l]


def descendants_from(starts, edges: list[dict]) -> set[str]:
    """All nodes reachable from any of `starts`, including the starts."""
    adj: dict[str, list[str]] = defaultdict(list)
    for e in edges:
        adj[e["source"]].append(e["target"])
    seen: set[str] = set()
    stack = list(starts)
    while stack:
        n = stack.pop()
        if n in seen:
            continue
        seen.add(n)
        stack.extend(adj[n])
    return seen


def descendants_of(node_id: str, edges: list[dict]) -> set[str]:
    """All nodes reachable downstream from node_id (its sub-tree)."""
    adj: dict[str, list[str]] = defaultdict(list)
    for e in edges:
        adj[e["source"]].append(e["target"])
    seen: set[str] = set()
    stack = list(adj[node_id])
    while stack:
        n = stack.pop()
        if n in seen:
            continue
        seen.add(n)
        stack.extend(adj[n])
    return seen


# ── Execution context ─────────────────────────────────────────────────────────

def build_exec_context(
    connections: dict[str, str],
    variables: dict[str, str],
    storage: dict[str, dict] | None = None,
    connect_args: dict[str, dict] | None = None,
    dialects: dict[str, str] | None = None,
    write_options: dict[str, dict] | None = None,
    state=None,
) -> dict:
    from app import connectors
    from app.engine.flow_state import RunState
    run_state = state if state is not None else RunState()
    storage = storage or {}
    connect_args = connect_args or {}
    dialects = dialects or {}
    write_options = write_options or {}

    def _kind(conn_name: str) -> str | None:
        t = connectors.get(dialects.get(conn_name))
        return t.kind if t else None

    def get_engine(conn_name: str):
        """A SQLAlchemy engine for one of your saved connections.

        Where connections are limited to some people, a run of your own edits can
        use only those open to you.

        Use it for anything SQLAlchemy can do: run statements, inspect tables,
        or pass it to pandas. For reading large tables, fast_read is much faster.

        Args:
            conn_name: the connection's name, as in Meta → Connections.

        Returns:
            sqlalchemy.Engine

        Example:
            with get_engine("warehouse").begin() as c:
                c.exec_driver_sql("TRUNCATE TABLE staging.orders")
        """
        url = connections.get(conn_name)
        if not url:
            raise ValueError(f"Connection '{conn_name}' not found. Available: {list(connections)}")
        if url.startswith(_BROKEN):
            raise ValueError(url[len(_BROKEN):])
        if _kind(conn_name) == "storage":
            raise ValueError(
                f"'{conn_name}' is a storage connection — it has no SQL engine. "
                f"Use get_storage('{conn_name}') with abfs:// paths, e.g. "
                f"pd.read_parquet('abfs://container/path.parquet', storage_options=get_storage('{conn_name}')), "
                f"or read_delta() / fast_write() for Delta tables."
            )
        ca = connect_args.get(conn_name) or {}
        return sa.create_engine(url, connect_args=ca) if ca else sa.create_engine(url)

    def get_state(key: str, default=None):
        """A value this flow saved in an earlier run, e.g. an incremental load's watermark.

        Values come from the last run that succeeded, plus any set_state of
        this run. Dates, datetimes and decimals come back as the same types.

        Args:
            key: the value's name.
            default: returned when nothing is saved under key yet.

        Returns:
            the saved value, or default

        Example:
            since = get_state("watermark", datetime(2000, 1, 1))
        """
        return run_state.get(key, default)

    def set_state(key: str, value) -> None:
        """Keep a value for the next run of this flow (None deletes it).

        Saved when the run ends, and only if no node failed and the run wasn't
        stopped, so a failed run's retry starts from the old value. For
        watermarks and small settings (up to 1 MB): numbers, text, lists,
        dicts, dates, datetimes, decimals.

        Args:
            key: the value's name.
            value: what to keep.

        Example:
            set_state("watermark", df["updated_at"].max())
        """
        run_state.set(key, value)

    def get_storage(conn_name: str) -> dict:
        """The storage options for an Azure Data Lake connection.

        ADLS is storage, not SQL: pass these options to pandas or Polars when
        reading or writing abfs:// paths.

        Args:
            conn_name: the ADLS connection's name.

        Returns:
            dict of storage_options

        Example:
            df = pd.read_parquet("abfs://raw/sales.parquet", storage_options=get_storage("lake"))
        """
        opts = storage.get(conn_name)
        if not opts:
            raise ValueError(
                f"Storage connection '{conn_name}' not found. Available: {list(storage)}"
            )
        return opts

    def read_delta(path: str, storage_conn: str | None = None, **kwargs):
        """Read a Delta Lake table into a pandas DataFrame, without a query engine.

        Args:
            path: a local path or an object-store URI (s3://, gs://, abfs://).
            storage_conn: optional storage connection name, for cloud credentials.
            **kwargs: passed to DeltaTable.to_pandas (e.g. columns=[...]).

        Returns:
            pandas.DataFrame

        Example:
            df = read_delta("abfs://lake/sales", storage_conn="lake")
        """
        from deltalake import DeltaTable
        opts = get_storage(storage_conn) if storage_conn else None
        dt = DeltaTable(_delta_uri(path, storage_conn), storage_options=opts)
        return dt.to_pandas(**kwargs)

    def _delta_uri(path: str, storage_conn: str | None) -> str:
        """A path inside a storage connection's default container → its full URI."""
        if not storage_conn or "://" in path:
            return path
        o = write_options.get(storage_conn) or {}
        if o.get("base_uri"):                           # e.g. a OneLake lakehouse root
            rel = path.strip("/")
            folder = o.get("default_folder")
            if folder and rel.split("/", 1)[0] not in ("Tables", "Files"):
                rel = f"{folder}/{rel}"
            return f"{o['base_uri'].rstrip('/')}/{rel}"
        if o.get("account") and o.get("container"):
            return f"abfss://{o['container']}@{o['account']}.dfs.core.windows.net/{path.lstrip('/')}"
        return path

    def write_delta(df, path: str, storage_conn: str | None = None, mode: str = "append",
                    replace_where=None, partition_by: list[str] | None = None,
                    timestamps: str = "utc") -> int:
        """Write a Delta Lake table, locally or on a storage connection, in one atomic commit.

        Args:
            df: pandas, Polars (also lazy, streamed), Arrow or a DuckDB relation.
            path: a local folder, an object-store URI (abfss://, s3://…), or a
                path inside storage_conn's default container.
            storage_conn: optional storage connection name, for credentials.
            mode: "append" (default) or "replace" (the whole table).
            replace_where: replace only these slices, e.g. {"dt": [d1, d2]} or
                {("project", "dt"): [("a", d1)]}; rows deleted at the source go too.
                Empty input deletes the slices. Safe to run again.
            partition_by: partition columns, used when the table is created.
            timestamps: "utc" (default) stores timezone-less timestamps as UTC,
                keeping the clock values; "keep" leaves them timezone-less.

        Returns:
            int: the number of rows written

        Example:
            write_delta(df, "gold/loans", "lake", replace_where={"dt": days})
        """
        from app.connectors import delta
        opts = get_storage(storage_conn) if storage_conn else None
        return delta.write(df, _delta_uri(path, storage_conn), opts, mode=mode, replace_where=replace_where,
                           partition_by=partition_by, timestamps=timestamps)

    def delta_maintenance(path: str, storage_conn: str | None = None, compact: bool = True,
                          vacuum_hours: float | None = None, dry_run: bool = False) -> dict:
        """Compact a Delta table's small files, and optionally vacuum old ones.

        Frequent slice replacements leave many small files; compacting merges
        them. vacuum_hours deletes files no longer referenced and older than
        that (time travel before it stops working). delta-rs can't write
        V-Order: for that, run OPTIMIZE … VORDER in Fabric.

        Args:
            path: as for write_delta.
            storage_conn: optional storage connection name.
            compact: merge small files (default True).
            vacuum_hours: also delete unreferenced files older than this.
            dry_run: with vacuum, only count what would be deleted.

        Returns:
            dict: the metrics delta-rs reports

        Example:
            delta_maintenance("gold/loans", "lake", vacuum_hours=168)
        """
        from app.connectors import delta
        opts = get_storage(storage_conn) if storage_conn else None
        return delta.maintenance(_delta_uri(path, storage_conn), opts, compact=compact,
                                 vacuum_hours=vacuum_hours, dry_run=dry_run)

    def read_iceberg(table: str, catalog_name: str | None = None, **catalog_props):
        """Read an Apache Iceberg table into a pandas DataFrame, without a query engine.

        Args:
            table: "namespace.table".
            catalog_name: a catalog named in ~/.pyiceberg.yaml, or None.
            **catalog_props: catalog settings, e.g. uri=..., type="rest".

        Returns:
            pandas.DataFrame

        Example:
            df = read_iceberg("sales.orders", uri="http://rest-catalog:8181", type="rest")
        """
        from pyiceberg.catalog import load_catalog
        cat = load_catalog(catalog_name, **catalog_props) if catalog_props else load_catalog(catalog_name)
        return cat.load_table(table).scan().to_arrow().to_pandas()

    def list_files(folder: str, pattern: str = "*", regex: str | None = None) -> list[str]:
        """List the files in a folder that match a pattern.

        Args:
            folder: the folder. In Docker it must be mounted into the container.
            pattern: a glob, e.g. "export_*.csv" (default: every file).
            regex: an optional regular expression the file name must also match.

        Returns:
            list[str] of absolute paths, sorted

        Example:
            paths = list_files("/data/imports", "export_*.csv", regex=r"\\d{4}-\\d{2}-\\d{2}")
        """
        import glob as _glob, os as _os, re as _re
        paths = sorted(_glob.glob(_os.path.join(folder, pattern)))
        if regex:
            rx = _re.compile(regex)
            paths = [p for p in paths if rx.search(_os.path.basename(p))]
        return paths

    def read_files(folder: str, pattern: str = "*", regex: str | None = None,
                   reader=None, add_source_col: str | None = "_source_file", **read_kwargs):
        """Load every matching file in a folder into one pandas DataFrame.

        The format comes from each file's extension (csv, parquet, json, xlsx)
        unless you pass a reader. A column names the file each row came from.

        Args:
            folder: the folder. In Docker it must be mounted into the container.
            pattern: a glob, e.g. "export_*.csv".
            regex: an optional regular expression the file name must also match.
            reader: a function to read one file, e.g. pd.read_csv (optional).
            add_source_col: name of the file-name column, or None for none.
            **read_kwargs: passed to the reader, e.g. sep=";".

        Returns:
            pandas.DataFrame

        Example:
            df = read_files("/data/imports", "export_*.csv", sep=";")
        """
        import os as _os
        paths = list_files(folder, pattern, regex)
        if not paths:
            raise FileNotFoundError(f"No files matched {folder}/{pattern}" + (f" regex={regex}" if regex else ""))

        def _auto(path):
            ext = _os.path.splitext(path)[1].lower()
            if reader is not None:            return reader(path, **read_kwargs)
            if ext in (".parquet", ".pq"):    return pd.read_parquet(path, **read_kwargs)
            if ext in (".json",):             return pd.read_json(path, **read_kwargs)
            if ext in (".xlsx", ".xls"):      return pd.read_excel(path, **read_kwargs)
            return pd.read_csv(path, **read_kwargs)  # default

        frames = []
        for p in paths:
            part = _auto(p)
            if add_source_col:
                part[add_source_col] = _os.path.basename(p)
            frames.append(part)
        return pd.concat(frames, ignore_index=True)

    def _fast_read_arrow(connection_name: str, *, table: str | None = None,
                         tables: list[str] | None = None, sql: str | None = None,
                         schema: str | None = None, partition_on: str | None = None,
                         partitions: int | None = None, source_col: str | None = "_source_table"):
        """fast_read returning (pyarrow.Table, info); see app/engine/fast_read.py."""
        from app.engine import fast_read as _fr
        if connection_name not in connections:
            raise ValueError(f"Connection '{connection_name}' not found. Available: {list(connections)}")
        return _fr.read(connections[connection_name], dialects.get(connection_name, ""),
                        connect_args.get(connection_name) or None,
                        table=table, tables=tables, sql=sql, schema=schema,
                        partition_on=partition_on, partitions=partitions, source_col=source_col)

    def _fast_read_ipc(connection_name: str, out_path: str, **kwargs) -> dict:
        """fast_read streamed into an Arrow IPC file (the Database read node)."""
        from app.engine import fast_read as _fr
        if connection_name not in connections:
            raise ValueError(f"Connection '{connection_name}' not found. Available: {list(connections)}")
        return _fr.read_to_ipc(out_path, connections[connection_name], dialects.get(connection_name, ""),
                               connect_args.get(connection_name) or None, **kwargs)

    def fast_read(connection_name: str, *, table: str | None = None,
                  tables: list[str] | None = None, sql: str | None = None,
                  schema: str | None = None, partition_on: str | None = None,
                  partitions: int | None = None):
        """Read from a database connection, fast, into this engine's DataFrame.

        Reads straight into Arrow (ConnectorX, or ClickHouse returning Arrow) and
        returns a pandas DataFrame in a pandas node and a Polars DataFrame in a
        Polars node, so the same line works in both. Much faster than pd.read_sql.

        Args:
            connection_name: the connection's name.
            table: one table, e.g. "public.orders".
            tables: several tables, stacked, with a _source_table column.
            sql: a SELECT query.
            schema: prefixed to table names that have none.
            partition_on: a numeric column; the read is split into parallel slices.
            partitions: how many slices (default 4).

        Returns:
            pandas.DataFrame, or polars.DataFrame in a Polars node

        Example:
            df = fast_read("warehouse", sql="SELECT * FROM orders WHERE paid", partition_on="id", partitions=8)
        """
        arrow, _ = _fast_read_arrow(connection_name, table=table, tables=tables, sql=sql,
                                    schema=schema, partition_on=partition_on, partitions=partitions)
        return arrow.to_pandas()

    def read_tables(connection_name: str, table_names: list[str],
                    schema: str | None = None, add_source_col: str | None = "_source_table"):
        """Load several tables from one connection and stack them into one pandas DataFrame.

        Built on fast_read; prefer fast_read(conn, tables=[...]) in new code.

        Args:
            connection_name: the connection's name.
            table_names: the tables to read.
            schema: prefixed to the table names (optional).
            add_source_col: name of the column holding each row's table, or None.

        Returns:
            pandas.DataFrame

        Example:
            df = read_tables("warehouse", ["daily_a", "daily_b"], schema="sales")
        """
        arrow, _ = _fast_read_arrow(connection_name, tables=list(table_names), schema=schema,
                                    source_col=add_source_col)
        return arrow.to_pandas()

    def fast_write(df, connection_name: str, table: str,
                   mode: str = "append", **kwargs) -> int:
        """Bulk-load a DataFrame into a table, with the database's own fast loader.

        PostgreSQL COPY, ClickHouse native insert, SQL Server fast_executemany,
        MySQL LOAD DATA (with local_infile on), StarRocks/Doris Stream Load
        (stream_load=1 in the connection's options), Oracle array binding,
        Iceberg via pyiceberg, Delta on a storage connection (see write_delta);
        batched inserts for anything else. Far faster than df.to_sql. Accepts
        pandas, Polars (also lazy), Arrow and DuckDB relations. Creates the
        table if it is missing.

        Data is sent in batches as it is read: a Polars LazyFrame (e.g.
        pl.scan_csv) streams from its source to the database without ever
        being loaded whole, so loads larger than memory work. Where the
        database has transactions (PostgreSQL, SQL Server, MySQL/MariaDB with
        InnoDB, Oracle, SQLite), each load is one, so a failure leaves the table
        as it was. ClickHouse, StarRocks, Doris and Iceberg have none: a failure
        there can leave part of the rows, so load a staging table and swap it in.
        A Delta write is one atomic commit.

        Args:
            df: the data to write.
            connection_name: the target connection's name.
            table: the table, e.g. "public.orders".
            mode: "append" (default) or "replace" (empties the table first).
            recreate: True drops and recreates the table (replace keeps its definition).
            chunk_rows: rows per batch (default 200k PostgreSQL, 100k ClickHouse, 50k others).
            replace_where: Delta only — replace these slices (see write_delta).

        Returns:
            int: the number of rows written

        Example:
            fast_write(df, "warehouse", "public.orders", mode="replace")
        """
        dialect = dialects.get(connection_name, "")
        # ── Iceberg via pyiceberg (direct catalog write) ───────────────────
        # Straight to the Iceberg catalog (REST/Hive/Glue), NOT through a Trino
        # connection, which queries Iceberg but can't bulk-load it. Whole frame:
        # every pyiceberg write is a snapshot commit, so batching would mean one
        # commit per batch.
        if dialect == "iceberg" or kwargs.get("iceberg_catalog"):
            if not kwargs.get("iceberg_catalog") and not kwargs.get("catalog_props"):
                raise ValueError(
                    "fast_write to Iceberg needs a pyiceberg catalog. Pass "
                    "iceberg_catalog='name' and/or catalog_props={'uri': ..., 'type': 'rest'/'glue'/'hive', ...}. "
                    "A Trino connection can't bulk-load Iceberg — it only queries it."
                )
            from pyiceberg.catalog import load_catalog
            cat_name = kwargs.get("iceberg_catalog")
            cat_props = kwargs.get("catalog_props", {})
            cat = load_catalog(cat_name, **cat_props) if cat_props else load_catalog(cat_name)
            tbl = cat.load_table(table)
            arrow_tbl = pa.Table.from_pandas(_to_pandas(df), preserve_index=False)
            if mode == "replace":
                tbl.overwrite(arrow_tbl)
            else:
                tbl.append(arrow_tbl)
            return arrow_tbl.num_rows

        spec = connectors.get(dialect)
        if spec is None:
            if connection_name not in connections:
                raise ValueError(f"Connection '{connection_name}' not found. Available: {list(connections)}")
            raise ValueError(connectors.missing_message(connection_name, dialect))
        # ── Storage connection: a Delta table ──────────────────────────────
        if spec.kind == "storage":
            return write_delta(df, table, connection_name, mode=mode,
                               replace_where=kwargs.get("replace_where"), partition_by=kwargs.get("partition_by"),
                               timestamps=kwargs.get("timestamps", "utc"))
        if kwargs.get("replace_where") is not None:
            raise ValueError("replace_where is for Delta tables (a storage connection); "
                             "for a database, delete the slices first, then append.")

        from app.connectors import bulk
        schema, name = _split_table(table)
        # Input is read in batches (see _arrow_batches): a Polars LazyFrame or a
        # DuckDB relation streams from its source, so memory stays around one batch.
        chunk = int(kwargs.get("chunk_rows") or os.environ.get("SFS_WRITE_CHUNK_ROWS") or spec.write_chunk_rows)
        arrow_schema, batches = _arrow_batches(df, chunk)
        job = bulk.WriteJob(connection=connection_name, dialect=dialect, table=table, schema=schema, name=name,
                            mode=mode, recreate=bool(kwargs.get("recreate")), arrow_schema=arrow_schema,
                            batches=batches, get_engine=lambda: get_engine(connection_name),
                            options=write_options.get(connection_name) or {}, kwargs=kwargs)
        return bulk.write(job, spec.bulk_write)

    ctx_out = {
        "__builtins__": __builtins__,
        "pd": pd,
        "sa": sa,
        "get_engine": get_engine,
        "get_storage": get_storage,
        "read_delta": read_delta,
        "write_delta": write_delta,
        "delta_maintenance": delta_maintenance,
        "read_iceberg": read_iceberg,
        "list_files": list_files,
        "read_files": read_files,
        "read_tables": read_tables,
        "fast_read": fast_read,
        "_fast_read_arrow": _fast_read_arrow,
        "_fast_read_ipc": _fast_read_ipc,
        "fast_write": fast_write,
        "vars": variables,
        "get_state": get_state,
        "set_state": set_state,
    }
    # Helpers added by plugins (api.register_helper); built-in names win.
    from app.engine.registry import HELPERS
    for name, h in HELPERS.items():
        ctx_out.setdefault(name, h["func"])
    return ctx_out


# ── Table serialisation ───────────────────────────────────────────────────────

def df_to_table_payload(df: pd.DataFrame, max_rows: int = 500) -> dict:
    """
    Safely convert a DataFrame to a JSON-serialisable payload.
    Handles PyArrow-backed dtypes and other exotic column types gracefully.
    """
    # Convert to plain Python/numpy-backed DataFrame first to avoid
    # serialisation failures with PyArrow extension types
    try:
        df_plain = df.head(max_rows).copy()
        # Convert any Arrow-backed columns to their numpy equivalents
        for col in df_plain.columns:
            try:
                dtype_str = str(df_plain[col].dtype)
                if '[pyarrow]' in dtype_str or 'ArrowDtype' in dtype_str:
                    df_plain[col] = df_plain[col].to_numpy(dtype=object, na_value=None)
            except Exception:
                df_plain[col] = df_plain[col].astype(str)

        schema = [{"name": c, "dtype": str(df[c].dtype)} for c in df.columns]
        rows = json.loads(df_plain.to_json(orient="records", date_format="iso", default_handler=str))
        return {"schema": schema, "rows": rows, "total": len(df)}
    except Exception as exc:
        # Absolute fallback — return schema only, no rows
        try:
            schema = [{"name": c, "dtype": str(df[c].dtype)} for c in df.columns]
        except Exception:
            schema = []
        return {"schema": schema, "rows": [], "total": len(df), "serialisation_error": str(exc)}


# ── Chart rendering ───────────────────────────────────────────────────────────

def render_chart(df: pd.DataFrame, code: str, ctx: dict,
                 df_extra: list[pd.DataFrame] | None = None) -> dict:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    # Several inputs, as for processors: first parent → df, others → df2, df3, …
    local: dict[str, Any] = {**ctx, "df": df.copy(), "result": None}
    for i, extra in enumerate(df_extra or [], start=2):
        local[f"df{i}"] = extra.copy()
    local["dfs"] = [local["df"]] + [local[f"df{i}"] for i in range(2, 2 + len(df_extra or []))]
    exec(code, local)  # noqa: S102

    result = local.get("result")

    try:
        import plotly.graph_objects as go
        if isinstance(result, go.Figure):
            return {"chart_type": "plotly", "payload": result.to_json()}
    except ImportError:
        pass

    if isinstance(result, dict):
        return {"chart_type": "echarts", "payload": json.dumps(result)}

    fig = plt.gcf()
    if fig.get_axes():
        buf = io.BytesIO()
        fig.savefig(buf, format="png", bbox_inches="tight", dpi=150)
        buf.seek(0)
        plt.close(fig)
        return {"chart_type": "png", "payload": base64.b64encode(buf.read()).decode()}

    raise ValueError("Chart node: set `result` to a plotly Figure, echarts dict, or use matplotlib.")



# ── fast_write helpers ────────────────────────────────────────────────────────

def _split_table(table: str) -> tuple[str | None, str]:
    """'public.sales' → ('public', 'sales');  'sales' → (None, 'sales')."""
    t = table.strip()
    if "." in t:
        schema, name = t.rsplit(".", 1)
        return schema.strip('"'), name.strip('"')
    return None, t.strip('"')




def _frame_kind(df) -> str:
    mod = type(df).__module__
    if mod.startswith("polars"):
        return "polars_lazy" if type(df).__name__ == "LazyFrame" else "polars"
    if mod.startswith("pyarrow"):
        return "arrow"
    return "pandas"


def _to_arrow_table(df):
    """Normalise pandas / Polars (eager or lazy) / Arrow input to a pyarrow
    Table. Polars LazyFrames are collected with the streaming engine."""
    kind = _frame_kind(df)
    if kind == "arrow":
        return df
    if kind == "polars_lazy":
        try:
            df = df.collect(engine="streaming")
        except TypeError:
            df = df.collect()
        return df.to_arrow()
    if kind == "polars":
        return df.to_arrow()
    return pa.Table.from_pandas(df, preserve_index=False)


def _arrow_batches(df, chunk_rows: int):
    """Normalise input to (schema, iterator of RecordBatches) WITHOUT
    materialising it: a Polars LazyFrame runs on the streaming engine batch by
    batch, a DuckDB relation or any Arrow stream is read as it is produced.
    Memory stays around one batch however large the data is (in-memory input
    such as a pandas DataFrame is only sliced, never copied whole).

    Every batch is at most `chunk_rows` rows and has exactly `schema`."""
    import itertools
    chunk_rows = max(1, int(chunk_rows))
    kind = _frame_kind(df)
    empty_schema = None
    if kind == "arrow":
        if isinstance(df, pa.RecordBatch):
            df = pa.Table.from_batches([df])
        if isinstance(df, pa.RecordBatchReader):
            schema, it = df.schema, iter(df)
        else:
            schema, it = df.schema, iter(df.to_batches(max_chunksize=chunk_rows))
    elif kind == "polars_lazy":
        if hasattr(df, "collect_batches"):               # polars ≥ 1.33: streaming
            it = (b for d in df.collect_batches(chunk_size=chunk_rows) for b in d.to_arrow().to_batches())
            schema = None
            empty_schema = lambda: df.head(0).collect().to_arrow().schema  # noqa: E731
        else:
            return _arrow_batches(_to_arrow_table(df), chunk_rows)
    elif kind == "polars":
        return _arrow_batches(df.to_arrow(), chunk_rows)
    elif isinstance(df, pd.DataFrame):
        schema = pa.Schema.from_pandas(df, preserve_index=False)
        it = (pa.RecordBatch.from_pandas(df.iloc[i:i + chunk_rows], schema=schema, preserve_index=False)
              for i in range(0, len(df), chunk_rows))
    elif hasattr(df, "__arrow_c_stream__"):              # DuckDB relation, other Arrow producers
        r = pa.RecordBatchReader.from_stream(df)
        schema, it = r.schema, iter(r)
    else:
        return _arrow_batches(_to_arrow_table(df), chunk_rows)

    if schema is None:                                   # take it from the first batch
        first = next(it, None)
        if first is None:
            return empty_schema(), iter(())
        schema, it = first.schema, itertools.chain([first], it)

    from app.core.memory_guard import check as _budget_check

    def batches():
        for b in it:
            _budget_check()                              # memory budget: stop between batches
            if b.schema != schema:                       # keep every batch on one schema
                b = b.cast(schema)
            for off in range(0, b.num_rows, chunk_rows):
                yield b.slice(off, chunk_rows)
    return schema, batches()


def _to_pandas(df) -> pd.DataFrame:
    kind = _frame_kind(df)
    if kind == "pandas":
        return df
    return _to_arrow_table(df).to_pandas()










# ── Data profiling ────────────────────────────────────────────────────────────

def profile_dataframe(df: pd.DataFrame, top_n: int = 5, hist_bins: int = 10) -> pd.DataFrame:
    """
    Per-column profile: dtype, null/distinct counts, most common values, and
    numeric stats (min/max/mean/median/std) with a compact text histogram for
    continuous columns. Returns a tidy DataFrame (one row per column).
    """
    import numpy as np

    n = len(df)
    rows = []
    for col in df.columns:
        s = df[col]
        non_null = s.dropna()
        nulls = int(s.isna().sum())
        distinct = int(non_null.nunique())

        try:
            vc = non_null.value_counts().head(top_n)
            top_vals = ", ".join(f"{k}={v}" for k, v in vc.items())
        except Exception:
            top_vals = ""

        rec = {
            "column": col,
            "dtype": str(s.dtype),
            "count": int(non_null.shape[0]),
            "nulls": nulls,
            "null_pct": round(100 * nulls / n, 2) if n else 0.0,
            "distinct": distinct,
            "distinct_pct": round(100 * distinct / n, 2) if n else 0.0,
            "top_values": top_vals,
        }

        if pd.api.types.is_numeric_dtype(s) and non_null.shape[0] > 0:
            rec["min"] = round(float(non_null.min()), 4)
            rec["max"] = round(float(non_null.max()), 4)
            rec["mean"] = round(float(non_null.mean()), 4)
            rec["median"] = round(float(non_null.median()), 4)
            rec["std"] = round(float(non_null.std()), 4) if non_null.shape[0] > 1 else 0.0
            try:
                counts, _ = np.histogram(non_null.astype(float), bins=hist_bins)
                blocks = "▁▂▃▄▅▆▇█"
                mx = counts.max() or 1
                rec["histogram"] = "".join(
                    blocks[min(len(blocks) - 1, int((c / mx) * (len(blocks) - 1)))] for c in counts
                )
            except Exception:
                rec["histogram"] = ""
        else:
            rec["min"] = rec["max"] = rec["mean"] = rec["median"] = rec["std"] = None
            rec["histogram"] = ""

        rows.append(rec)

    return pd.DataFrame(rows)


# ── Processor execution ───────────────────────────────────────────────────────

def exec_processor(
    code: str,
    df_in: pd.DataFrame | None,
    ctx: dict,
    imports_code: str,
    df_extra: list[pd.DataFrame] | None = None,
) -> pd.DataFrame:
    local: dict[str, Any] = {**ctx, "df": df_in.copy() if df_in is not None else pd.DataFrame()}
    # Additional upstream inputs (joins/unions): df2, df3, … plus `dfs` list
    extras = df_extra or []
    for i, d in enumerate(extras, start=2):
        local[f"df{i}"] = d.copy()
    local["dfs"] = [local["df"]] + [local[f"df{i}"] for i in range(2, 2 + len(extras))]
    if imports_code.strip():
        exec(imports_code, local)  # noqa: S102
    exec(code, local)              # noqa: S102
    result = local.get("df")
    if not isinstance(result, pd.DataFrame):
        raise ValueError("Processor must leave a DataFrame in variable `df`.")
    return result


def exec_duckdb_processor(sql: str, frame_paths: list[str] | None = None,
                          memory_limit: str | None = None, output_path: str | None = None):
    """
    DuckDB engine: run SQL over the upstream frames.

    The upstream frames are attached from their cached Arrow IPC files rather
    than being loaded into RAM first. DuckDB then decides what to read: it
    projects only the columns the query touches, pushes filters down, keeps
    things in memory when they fit, and spills to disk when they don't. That is
    what lets a DuckDB node work on a frame larger than available memory.

    First upstream is table `df`, additional upstreams are `df2`, `df3`, …
    With NO upstream, the node is a SOURCE: write any SQL DuckDB understands,
    e.g. read_csv_auto('/data/*.csv') or read_parquet(...).

    With `output_path`, the result is streamed to that file batch by batch
    (it never has to fit in memory) and _SUNK is returned; otherwise a
    pyarrow Table.
    """
    import duckdb  # lazy — backend still starts if duckdb isn't installed

    from app.core import memory_guard
    con = duckdb.connect()  # in-memory database, per-node execution
    memory_guard.register_duckdb(con)                # interrupted if the memory budget trips
    attached = []
    try:
        # Memory ceiling + spill location. Without an explicit limit DuckDB
        # would take ~80% of RAM; by default it gets half the memory budget,
        # so it spills to disk before the budget stops the run.
        limit = (memory_limit or os.environ.get("SFS_DUCKDB_MEMORY_LIMIT")
                 or memory_guard.duckdb_default_limit())
        if limit:
            try:
                con.execute(f"SET memory_limit='{limit}'")
            except Exception as exc:
                log_.warning("Could not set duckdb memory_limit=%s: %s", limit, exc)
        spill = os.environ.get("SFS_DUCKDB_TEMP_DIR")
        if spill:
            try:
                con.execute(f"SET temp_directory='{spill}'")
            except Exception:
                pass

        for i, path in enumerate(frame_paths or []):
            # A trigger (or any upstream that produced nothing) leaves a
            # zero-column frame. DuckDB refuses to register those, and there is
            # nothing to query anyway — skip it, so a DuckDB node straight after
            # a trigger works as a SOURCE (read_csv_auto, read_parquet, …).
            if _ipc_num_columns(path) == 0:
                continue
            name = "df" if i == 0 else f"df{i + 1}"
            attached.append(name)
            con.register(name, _duckdb_scan(path))

        try:
            if output_path:
                from app.core.duckdb_arrow import query_to_ipc
                n = query_to_ipc(con, sql, output_path)    # streamed to the cache file
                return pa.table({}) if n is None else _SUNK
            from app.core.duckdb_arrow import query_to_arrow
            return query_to_arrow(con, sql)
        except Exception as exc:
            # Interrupted by the memory guard: DuckDB raises InterruptException,
            # or an OSError when the interrupt reaches a streaming Arrow reader.
            if memory_guard.exceeded() and not isinstance(exc, memory_guard.MemoryBudgetExceeded):
                raise memory_guard.MemoryBudgetExceeded(memory_guard.exceeded()) from exc
            from app.engine import active_runs
            run = active_runs.current()
            if run and active_runs.is_cancelled(*run) and not isinstance(exc, active_runs.RunCancelled):
                raise active_runs.RunCancelled(active_runs.CANCEL_MESSAGE) from exc
            raise
    finally:
        memory_guard.unregister_duckdb(con)
        con.close()


def _ipc_num_columns(path: str) -> int:
    """Column count of a cached Arrow IPC file, reading only its footer.
    Returns -1 if it can't be determined (callers then proceed as normal)."""
    try:
        with pa.ipc.open_file(path) as r:
            return len(r.schema.names)
    except Exception:
        return -1


def _duckdb_scan(path: str):
    """Attach a cached Arrow IPC file to DuckDB without loading it into RAM.

    Preference order:
      1. pyarrow Dataset  — lazy scan with column projection and filter
         pushdown; DuckDB reads only what the query needs.
      2. memory-mapped IPC — the OS pages data in on demand and can evict it,
         so the frame is not copied onto the heap.
      3. plain read       — last resort, loads the table (previous behaviour).
    """
    try:
        import pyarrow.dataset as ds
        return ds.dataset(path, format="ipc")
    except Exception:
        pass
    try:
        with pa.memory_map(path, "rb") as source:
            return pa.ipc.open_file(source).read_all()
    except Exception:
        pass
    with pa.ipc.open_file(path) as r:
        return r.read_all()



def exec_sql_processor(code: str, target_url: str, target_dialect: str, read_dialect: str | None):
    """
    SQL pushdown engine: statements execute IN the target warehouse.
    SQLGlot transpiles from the dialect you wrote (read_dialect) to the target.
    SELECT/CTE results are fetched into a frame; commands (COPY INTO, CREATE,
    LOAD, MERGE, …) are executed and return an empty frame — pure orchestration.
    """
    import sqlglot
    from sqlglot import exp

    from app.connectors import sqlglot_dialect
    write = sqlglot_dialect(target_dialect)
    read  = sqlglot_dialect(read_dialect) if read_dialect else write

    try:
        statements = sqlglot.parse(code, read=read)
    except Exception:
        statements = None  # vendor commands sqlglot can't parse — run raw

    eng = sa.create_engine(target_url)
    df_result = pd.DataFrame()
    try:
        if statements:
            with eng.begin() as conn:
                for stmt in statements:
                    if stmt is None:
                        continue
                    sql_out = stmt.sql(dialect=write) if read != write else stmt.sql(dialect=write)
                    if isinstance(stmt, (exp.Select, exp.Union, exp.With)):
                        df_result = pd.read_sql(sa.text(sql_out), conn)
                    else:
                        conn.execute(sa.text(sql_out))
        else:
            # Unparseable vendor command(s) — execute raw, no transpilation
            with eng.begin() as conn:
                for raw in [c.strip() for c in code.split(";") if c.strip()]:
                    conn.execute(sa.text(raw))
    finally:
        eng.dispose()
    return df_result


def ibis_url(target_url: str, dialect: str | None) -> str:
    """ibis.connect() speaks SQLAlchemy-style URLs, but with the Ibis backend's
    scheme instead of SQLAlchemy's dialect+driver (postgresql+psycopg → postgres)."""
    from app import connectors
    spec = connectors.get(dialect)
    if spec is None or not spec.ibis:
        return target_url
    rest = target_url.split("://", 1)[1] if "://" in target_url else target_url
    return f"{spec.ibis}://{rest}"


def exec_ibis_processor(code: str, target_url: str, df_in: pd.DataFrame | None, ctx: dict, imports_code: str,
                        dialect: str | None = None, create_table: str | None = None,
                        overwrite: bool = False) -> pd.DataFrame:
    """
    Ibis pushdown engine: pandas-like Python that compiles to warehouse SQL.
    Injected: `ibis`, `con` (backend for the target connection), `df` (upstream
    frame as an ibis memtable, if any). Leave the result expression in `df`;
    it executes in the warehouse and returns as pandas.

    With create_table, the result is materialised as that table inside the same
    database (CREATE TABLE … AS, no data leaves the warehouse) and the node's
    output is one row: the table and its row count.
    """
    import ibis

    con = ibis.connect(ibis_url(target_url, dialect))

    local: dict[str, Any] = {**ctx, "ibis": ibis, "con": con}
    if df_in is not None and len(df_in):
        local["df"] = ibis.memtable(df_in)
    if imports_code.strip():
        exec(imports_code, local)  # noqa: S102
    exec(code, local)              # noqa: S102

    result = local.get("df")
    if result is None:
        raise ValueError("Ibis processor must leave an ibis expression (or table) in `df`.")
    if create_table:
        name = create_table.strip()
        database = None
        if "." in name:                                # schema.table
            database, name = name.rsplit(".", 1)
        if isinstance(result, pd.DataFrame):
            result = ibis.memtable(result)
        if overwrite:
            # Dropped here, not with Ibis' overwrite=True: Ibis 12 builds its DROP for
            # an older SQLGlot, and SQLGlot 30 renders it without the table name.
            # Not atomic: if the CREATE then fails, the old table is already gone.
            import sqlglot as sg
            import sqlglot.expressions as sge
            quoted = getattr(getattr(con, "compiler", None), "quoted", True)
            drop = sge.Drop(kind="TABLE", exists=True, tables=[sg.table(name, db=database, quoted=quoted)])
            con.raw_sql(drop.sql(con.dialect))
        try:
            table = con.create_table(name, result, database=database)
        except Exception as exc:
            if not overwrite and "exist" in str(exc).lower():
                raise ValueError(f"Table '{create_table}' already exists. Turn on 'Replace if it exists' "
                                 "to rebuild it.") from exc
            raise
        rows = int(table.count().execute())
        return pd.DataFrame({"table": [create_table.strip()], "rows": [rows]})
    if isinstance(result, pd.DataFrame):
        return result
    return result.to_pandas()      # executes in the warehouse


def exec_polars_processor(code: str, paths: list[str], ctx: dict, imports_code: str,
                          output_path: str | None = None):
    """
    Polars engine: `df` is a LazyFrame scanned from the upstream Arrow IPC file —
    no data loads until the plan collects. Leave the result in `df` (LazyFrame or
    DataFrame); LazyFrames are collected with the streaming engine when available,
    so larger-than-RAM plans can spill. Returns a pyarrow Table.
    """
    import polars as pl  # lazy — backend still starts if polars isn't installed

    local: dict[str, Any] = {**ctx, "pl": pl}
    if "_fast_read_arrow" in ctx:
        # The same fast_read line works in pandas and Polars nodes: here it
        # returns a Polars DataFrame.
        def fast_read(connection_name: str, **kwargs):
            return pl.from_arrow(ctx["_fast_read_arrow"](connection_name, **kwargs)[0])
        fast_read.__doc__ = ctx["fast_read"].__doc__
        local["fast_read"] = fast_read
    local["df"] = pl.scan_ipc(paths[0]) if paths else pl.LazyFrame()
    for i, pth in enumerate(paths[1:], start=2):
        local[f"df{i}"] = pl.scan_ipc(pth)
    local["dfs"] = [local["df"]] + [local[f"df{i}"] for i in range(2, len(paths) + 1)]

    if imports_code.strip():
        exec(imports_code, local)  # noqa: S102
    exec(code, local)              # noqa: S102

    result = local.get("df")
    if isinstance(result, pl.LazyFrame):
        # Preferred: stream the result straight to the cache file so the output
        # never has to fit in memory. Falls back to a streaming collect.
        if output_path:
            try:
                result.sink_ipc(output_path)
                return _SUNK
            except Exception as exc:
                log_.info("polars sink_ipc unavailable (%s) — collecting instead", exc)
        try:
            result = result.collect(engine="streaming")   # polars >= 1.x
        except TypeError:
            result = result.collect()
    if not isinstance(result, pl.DataFrame):
        raise ValueError("Polars processor must leave a pl.DataFrame or pl.LazyFrame in `df`.")
    return result.to_arrow()


_BROKEN = "sfs-broken://"   # mirrors connection_service.BROKEN_URL_PREFIX


class _Sunk:
    """Sentinel: the engine already wrote its output to the cache file."""
    __slots__ = ()


_SUNK = _Sunk()


# ── Built-in engine registrations ─────────────────────────────────────────────
# Each engine is described declaratively and dispatched through the registry,
# so plugins can add engines without modifying this file.

def _run_pandas(ec: "EngineContext"):
    if not ec.code.strip():
        return ec.df_in if ec.df_in is not None else pd.DataFrame()
    return exec_processor(ec.code, ec.df_in, ec.exec_globals, ec.preamble, ec.df_extra)


def _run_duckdb(ec: "EngineContext"):
    if not ec.code.strip():
        # Pass-through when there is a real upstream frame; nothing otherwise.
        if ec.frame_paths and _ipc_num_columns(ec.frame_paths[0]) != 0:
            with pa.ipc.open_file(ec.frame_paths[0]) as r:
                return r.read_all()
        return pa.table({})
    return exec_duckdb_processor(
        ec.code, ec.frame_paths,
        memory_limit=(ec.params or {}).get("memory_limit"),
        output_path=ec.output_path,
    )


def _run_polars(ec: "EngineContext"):
    if not ec.code.strip():
        return (pa.ipc.open_file(ec.frame_paths[0]).read_all()
                if ec.frame_paths else pa.table({}))
    return exec_polars_processor(ec.code, ec.frame_paths, ec.exec_globals,
                                 ec.preamble, output_path=ec.output_path)


def _run_sql(ec: "EngineContext"):
    return exec_sql_processor(
        ec.code, ec.target_url, ec.target_dialect or "postgresql",
        ec.node_data.get("sql_read_dialect") or None,
    )


def _run_ibis(ec: "EngineContext"):
    return exec_ibis_processor(ec.code, ec.target_url, ec.df_in,
                               ec.exec_globals, ec.preamble, ec.target_dialect,
                               create_table=(ec.params.get("create_table") or "").strip() or None,
                               overwrite=bool(ec.params.get("overwrite")))


def _register_builtin_engines() -> None:
    register_engine(EngineSpec(
        name="pandas", label="pandas", description="Python · full flexibility",
        run=_run_pandas, input_mode="pandas", output_mode="pandas",
        language="python", tier="free",
    ))
    register_engine(EngineSpec(
        name="polars", label="Polars", description="Lazy · streaming · fast",
        run=_run_polars, input_mode="paths", output_mode="arrow",
        language="python", tier="free", requires=("polars",),
    ))
    register_engine(EngineSpec(
        name="duckdb", label="DuckDB", description="SQL · streams from disk · spills",
        run=_run_duckdb, input_mode="paths", output_mode="arrow",
        language="sql", tier="free", requires=("duckdb",),
        params=(
            {"key": "memory_limit", "label": "Memory limit", "type": "string",
             "help": "e.g. 4GB. Blank uses DuckDB's default (~80% of RAM). "
                     "Above this DuckDB spills to disk instead of failing."},
        ),
    ))
    register_engine(EngineSpec(
        name="sql", label="SQL ⚡", description="Pushdown · SQLGlot · warehouse",
        run=_run_sql, input_mode="none", output_mode="pandas",
        language="sql", tier="free", requires=("sqlglot",),
        needs_target_connection=True,
    ))
    register_engine(EngineSpec(
        name="ibis", label="Ibis ⚡", description="Pushdown · pandas-like · warehouse",
        run=_run_ibis, input_mode="pandas", output_mode="pandas",
        language="python", tier="free", requires=("ibis",),
        needs_target_connection=True,
        params=(
            {"key": "create_table", "label": "Create table (optional)", "type": "string",
             "help": "schema.table: build the result as a table inside the same database, without "
                     "pulling the rows into SFS. The output is then the table name and its row count."},
            {"key": "overwrite", "label": "Replace if it exists", "type": "boolean", "default": False},
        ),
    ))

    register_engine(EngineSpec(
        name="fast_read", label="Database read",
        description="No code · table, tables or SQL · parallel",
        run=_run_fast_read, input_mode="none", output_mode="arrow",
        language="sql", tier="free",
        hint="Pick a connection and what to read. The output is Arrow, so any engine can follow, DuckDB included.",
        params=FAST_READ_PARAMS, to_code=_fast_read_code,
    ))


FAST_READ_PARAMS = (
    {"key": "connection", "label": "Connection", "type": "connection", "required": True},
    {"key": "mode", "label": "Read", "type": "select", "default": "table",
     "options": [{"value": "table", "label": "A table"},
                 {"value": "tables", "label": "Several tables (stacked)"},
                 {"value": "sql", "label": "A SQL query"}]},
    {"key": "source", "label": "Table, tables or SQL", "type": "text", "required": True,
     "help": "A table name (schema.table), names separated by commas, or a SELECT query."},
    {"key": "schema", "label": "Schema", "type": "string",
     "help": "Optional; prefixed to table names that have none."},
    {"key": "partition_on", "label": "Partition on", "type": "string",
     "help": "Optional numeric column. Splits the read into parallel slices of its range."},
    {"key": "partitions", "label": "Partitions", "type": "number", "default": 4},
)


def _fast_read_args(p: dict) -> dict:
    mode, source = p.get("mode") or "table", (p.get("source") or "").strip()
    if mode not in ("table", "tables", "sql"):
        raise ValueError(f"Database read: unknown mode '{mode}'")
    kwargs: dict = {mode: [t.strip() for t in source.split(",") if t.strip()] if mode == "tables" else source}
    if p.get("schema") and mode != "sql":
        kwargs["schema"] = p["schema"].strip()
    if p.get("partition_on"):
        kwargs["partition_on"] = p["partition_on"].strip()
        kwargs["partitions"] = int(p.get("partitions") or 4)
    return kwargs


def _run_fast_read(ec: "EngineContext"):
    # Streamed to the node's cache file batch by batch: a result larger than
    # memory still loads.
    if ec.output_path:
        ec.exec_globals["_fast_read_ipc"](ec.params["connection"], ec.output_path, **_fast_read_args(ec.params))
        return _SUNK
    arrow, _ = ec.exec_globals["_fast_read_arrow"](ec.params["connection"], **_fast_read_args(ec.params))
    return arrow


def _fast_read_code(params: dict, inputs: list) -> str:
    """View as Python: the same read as one fast_read() line."""
    args = ", ".join(f"{k}={v!r}" for k, v in _fast_read_args(params).items())
    return (f"# Same read as the Database read node; works unchanged in a Polars node.\n"
            f"df = fast_read({params.get('connection')!r}, {args})\n")


_register_builtin_engines()


# ── Main async executor ───────────────────────────────────────────────────────

async def execute_flow(project_id: str, flow: dict, *args, **kwargs) -> list[dict]:
    """Run a flow (see _execute_flow), registered as live while it runs so
    deleting its project or flow can be refused meanwhile."""
    from app.engine.active_runs import tracking
    with tracking(project_id, flow["id"]):
        return await _execute_flow(project_id, flow, *args, **kwargs)


async def _execute_flow(
    project_id: str,
    flow: dict,
    connection_urls: dict[str, str],
    variables: dict[str, str],
    start_from_node: str | None = None,
    resume_from_node: str | None = None,
    storage_options: dict[str, dict] | None = None,
    connection_dialects: dict[str, str] | None = None,
    connection_cargs: dict[str, dict] | None = None,
    connection_write_options: dict[str, dict] | None = None,
    retry_of: list[dict] | None = None,
    only_nodes: set[str] | None = None,
) -> list[dict]:
    """only_nodes: run just these; the rest is skipped and its cached output
    is used as input. retry_of: the results of the previous attempt of this run. Only what
    didn't succeed runs again: nodes that succeeded are skipped (their cached
    output feeds the rest), and the branches their Routers and Stops ruled
    out stay blocked."""
    flow_id    = flow["id"]
    nodes      = flow.get("nodes", [])
    edges      = flow.get("edges", [])
    imports_code = flow.get("imports", "")
    shared_functions = flow.get("shared_functions", "")
    # Shared helpers are prepended to imports so they're defined in every node's scope
    preamble_code = (imports_code + "\n" + shared_functions) if shared_functions else imports_code

    if not nodes:
        return []

    try:
        order = topological_sort(nodes, edges)
    except ValueError as e:
        await ws_manager.broadcast(flow_id, {"type": "flow_error", "detail": str(e)})
        return []

    node_map = {n["id"]: n for n in nodes}
    from app.engine import flow_state as _fs
    run_state = _fs.RunState(await asyncio.to_thread(_fs.load, project_id, flow_id))
    ctx      = build_exec_context(connection_urls, variables, storage_options, connection_cargs, connection_dialects,
                                  connection_write_options, state=run_state)
    results: list[dict] = []
    flow_start = time.perf_counter()
    # Per-branch blocking: a hard stop blocks only its own descendants,
    # NOT sibling branches. Using a global flag would wrongly halt the whole flow.
    blocked: set[str] = set()
    any_hard_stop = False

    # When running "from here", scope execution to start_from_node + its descendants.
    # Everything else is skipped (their cached frames are reused as inputs).
    run_scope: set[str] | None = None
    if only_nodes is not None:
        run_scope = set(only_nodes)
    elif start_from_node:
        run_scope = {start_from_node} | descendants_of(start_from_node, edges)
    elif retry_of:
        done = {r["node_id"] for r in retry_of if r.get("status") in ("ok", "stopped")}
        run_scope = set(node_map) - done
        for r in retry_of:
            if r["node_id"] in done:
                blocked.update(r.get("blocks") or ())
                run_state.carry(r.get("state") or {})       # their set_state calls still count

    # "Resume from persisted": hydrate the node's frame from its persist table,
    # then run ONLY its descendants — the heavy node itself is skipped entirely.
    if resume_from_node and resume_from_node in node_map:
        from app.core import report_store
        rnode = node_map[resume_from_node]
        pconf = rnode.get("data", {}).get("persist") or {}
        tname = pconf.get("table_name") or report_store.sanitize_table(
            rnode.get("data", {}).get("label", resume_from_node)
        )
        try:
            if pconf.get("target", "local") == "local":
                table = await asyncio.to_thread(report_store.load_persist, tname)
            else:
                url = connection_urls.get(pconf["target"])
                if not url:
                    raise ValueError(f"Connection '{pconf.get('target')}' not found")
                eng = sa.create_engine(url)
                table = pa.Table.from_pandas(pd.read_sql_table(tname, eng))
            store_frame_arrow(project_id, resume_from_node, table)
            await ws_manager.broadcast(flow_id, {
                "type": "node_complete",
                "node_id": resume_from_node,
                "label": rnode.get("data", {}).get("label", "persisted"),
                "rows_in": table.num_rows, "rows_out": table.num_rows,
                "duration_ms": 0, "from_persist": True,
            })
            run_scope = descendants_of(resume_from_node, edges)
        except Exception as e:
            await ws_manager.broadcast(flow_id, {
                "type": "node_error", "node_id": resume_from_node,
                "label": rnode.get("data", {}).get("label", "persisted"),
                "detail": f"Could not load persisted table '{tname}': {e}",
                "duration_ms": 0,
            })
            await ws_manager.broadcast(flow_id, {"type": "flow_complete", "duration_ms": 0, "stopped": False})
            return []

    # The per-node work, extracted so it can be driven either sequentially
    # or — when SFS_PARALLEL_BRANCHES is enabled — concurrently across nodes
    # that sit in the same dependency layer and therefore cannot affect each
    # other. State it mutates (results, blocked, frames) is shared by closure.
    async def _execute_one(node_id):
        nonlocal any_hard_stop
        # Skip nodes that are downstream of a hard stop (blocked branch)
        if node_id in blocked:
            await ws_manager.broadcast(flow_id, {
                "type": "node_blocked",
                "node_id": node_id,
                "label": node_map[node_id].get("data", {}).get("label", node_id),
            })
            return

        node      = node_map[node_id]
        node_type = node["type"]
        data      = node.get("data", {})
        label     = data.get("label", node_type)

        from app.engine import active_runs as _ar
        if _ar.is_cancelled(project_id, flow_id):        # Stop: nothing more starts
            await ws_manager.broadcast(flow_id, {"type": "node_blocked", "node_id": node_id, "label": label})
            return

        # Annotation/text nodes are documentation only — never execute.
        # AI notes (ai_start/ai_step/ai_end) are design-time specs; they only
        # run after "Build with AI" converts them into processors.
        if node_type in ("annotation", "ai_start", "ai_step", "ai_end"):
            return

        # "Run from here" scoping: only execute the start node and its descendants.
        # Nodes outside the scope are skipped — their cached frames feed the scope.
        if run_scope is not None and node_id not in run_scope:
            return

        await ws_manager.broadcast(flow_id, {
            "type": "node_start",
            "node_id": node_id,
            "label": label,
            "ts": int(time.time() * 1000),
        })

        t0 = time.perf_counter()
        _ar.node_started(project_id, flow_id, label)
        _state_token = _fs.current_node.set(node_id)   # named in run history if SFS dies here

        try:
            parent_ids = parents_of(node_id, edges)
            df_in: pd.DataFrame | None = None

            # Engine per node — 'pandas' (default) or 'duckdb'.
            # DuckDB nodes take the Arrow zero-copy path: never load pandas.
            engine = data.get("engine", "pandas") if node_type == "processor" else "pandas"
            spec = get_engine_spec(engine)
            # An engine whose package isn't installed fails with a clear message
            if node_type == "processor":
                ok, why = spec.available()
                if not ok:
                    raise ValueError(
                        f"Engine '{spec.label}' is unavailable: {why}. "
                        f"Install the required extra, or switch this node to another engine."
                    )

            # Multi-input support: a processor can have several upstream nodes
            # (for joins/unions). First parent → `df`, others → `df2`, `df3`, …
            arrow_in = None
            arrow_extra: list = []
            df_extra: list[pd.DataFrame] = []
            polars_paths: list[str] = []

            # pandas loads every input whole: refuse up front if they can't fit,
            # rather than finding out halfway through loading them.
            if spec.input_mode == "pandas" and parent_ids:
                from app.core import memory_guard as _mg
                from app.core.frame_cache import pandas_estimate
                ests = [e for e in (pandas_estimate(project_id, p) for p in parent_ids) if e]
                if ests:
                    _mg.check_pandas_load(sum(e["load_bytes"] for e in ests), sum(e["rows"] for e in ests), label)

            for i, pid in enumerate(parent_ids):
                if not has_frame(project_id, pid):
                    raise ValueError(
                        f"No cached data for upstream node. "
                        f"Run the full flow once before using 'Run from here'."
                    )
                mode = spec.input_mode
                if mode == "arrow":
                    t = load_frame_arrow(project_id, pid)
                    if i == 0: arrow_in = t
                    else:      arrow_extra.append(t)
                elif mode == "paths":
                    # Lazy: collect file paths only — the engine defers all IO
                    polars_paths.append(frame_path(project_id, pid))
                elif mode == "none":
                    pass  # pushdown: upstream frames are not shipped to the warehouse
                else:      # "pandas"
                    d = load_frame(project_id, pid)
                    if i == 0: df_in = d
                    else:      df_extra.append(d)

            if spec.input_mode == "arrow":
                rows_in = (arrow_in.num_rows if arrow_in is not None else 0) + sum(t.num_rows for t in arrow_extra)
            elif spec.input_mode == "none":
                rows_in = 0
            elif spec.input_mode == "paths":
                import polars as pl  # lazy dep
                rows_in = sum(
                    pl.scan_ipc(pth).select(pl.len()).collect().item()
                    for pth in polars_paths
                ) if polars_paths else 0
            else:
                rows_in = (len(df_in) if df_in is not None else 0) + sum(len(d) for d in df_extra)

            # ── Trigger ───────────────────────────────────────────────────────
            if node_type == "trigger":
                df_out   = pd.DataFrame()
                rows_out = 0
                store_frame(project_id, node_id, df_out)
                duration_ms = round((time.perf_counter() - t0) * 1000)
                await ws_manager.broadcast(flow_id, {
                    "type": "node_complete",
                    "node_id": node_id, "label": label,
                    "rows_in": 0, "rows_out": 0, "duration_ms": duration_ms,
                })
                results.append({
                    "node_id": node_id, "node_type": node_type,
                    "status": "ok", "rows_in": 0, "rows_out": 0, "duration_ms": duration_ms,
                })
                return

            # ── Processor ─────────────────────────────────────────────────────
            elif node_type == "processor":
                code = data.get("code", "")

                # Pushdown engines need a target connection resolved up front
                target_url = target_dialect = None
                if spec.needs_target_connection:
                    target = data.get("target_connection") or ""
                    target_url = connection_urls.get(target)
                    if target_url and target_url.startswith(_BROKEN):
                        raise ValueError(target_url[len(_BROKEN):])
                    if not target_url:
                        raise ValueError(
                            f"Engine '{spec.label}' needs a target connection — pick one in "
                            f"the node properties. Available: {list(connection_urls)}"
                        )
                    target_dialect = (connection_dialects or {}).get(target, "postgresql")

                # Declared params (if the engine has any) with defaults applied;
                # fail early with a clear message rather than deep inside run().
                engine_params = spec.resolve_params(data)
                missing = spec.missing_required(engine_params)
                if missing:
                    raise ValueError(
                        f"Engine '{spec.label}' needs: {', '.join(missing)} — "
                        f"fill these in the node properties."
                    )

                ec = EngineContext(
                    code=code, node_data=data, params=engine_params,
                    output_path=frame_dest_path(project_id, node_id),
                    exec_globals=ctx, preamble=preamble_code,
                    df_in=df_in, df_extra=df_extra,
                    arrow_in=arrow_in, arrow_extra=arrow_extra,
                    frame_paths=polars_paths,
                    target_url=target_url, target_dialect=target_dialect,
                )
                # Engines are blocking CPU work. Running them in a worker
                # thread keeps the event loop (and the live node updates)
                # responsive, and lets independent nodes genuinely overlap —
                # pandas, DuckDB, Polars and Arrow all release the GIL for the
                # heavy parts.
                from app.engine import fast_read as _fr
                from app.core.memory_guard import check as _budget_check
                _budget_check()                    # memory budget tripped: don't start more work
                _reads_token = _fr.begin_node()
                try:
                    result = await asyncio.to_thread(spec.run, ec)
                finally:
                    reads = _fr.end_node(_reads_token)

                # The engine may have streamed its result straight to the cache
                # file (e.g. polars sink_ipc) — nothing left to write.
                # Count rows from the batch headers; the data itself is only
                # loaded if a Persist below needs it.
                if isinstance(result, _Sunk):
                    out_table = None
                    rows_out = get_frame_meta(project_id, node_id)["rows"]
                # Store according to the engine's declared output type
                elif spec.output_mode == "arrow":
                    out_table = result
                    rows_out = out_table.num_rows
                    store_frame_arrow(project_id, node_id, out_table)
                else:
                    df_out = result
                    rows_out = len(df_out)
                    store_frame(project_id, node_id, df_out)

                # ── Persist checkpoint (right-click → Persist) ────────────────
                pconf = data.get("persist") or {}
                if pconf.get("enabled"):
                    from app.core import report_store
                    if spec.output_mode == "arrow" and out_table is None:
                        out_table = load_frame_arrow(project_id, node_id)
                    tname = pconf.get("table_name") or report_store.sanitize_table(label)
                    ptarget = pconf.get("target", "local")
                    out_arrow = out_table if spec.output_mode == "arrow" else pa.Table.from_pandas(df_out)
                    if ptarget == "local":
                        # Off the event loop: it waits while persisted data is compacted
                        await asyncio.to_thread(report_store.persist_frame, tname, out_arrow,
                                                {"project_id": project_id, "flow_id": flow_id, "node_id": node_id})
                    else:
                        url = connection_urls.get(ptarget)
                        if not url:
                            raise ValueError(f"Persist connection '{ptarget}' not found")
                        peng = sa.create_engine(url)
                        pdf = out_table.to_pandas() if spec.output_mode == "arrow" else df_out
                        pdf.to_sql(tname, peng, if_exists="replace", index=False)
                    await ws_manager.broadcast(flow_id, {
                        "type": "node_persisted",
                        "node_id": node_id, "label": label,
                        "table": tname, "target": ptarget,
                        "rows": rows_out, "ts": int(time.time() * 1000),
                    })

                duration_ms = round((time.perf_counter() - t0) * 1000)
                await ws_manager.broadcast(flow_id, {
                    "type": "node_complete",
                    "node_id": node_id, "label": label,
                    "rows_in": rows_in, "rows_out": rows_out, "duration_ms": duration_ms,
                    **({"reads": reads} if reads else {}),
                })
                results.append({
                    "node_id": node_id, "node_type": node_type,
                    "status": "ok", "rows_in": rows_in, "rows_out": rows_out,
                    "duration_ms": duration_ms,
                    **({"reads": reads} if reads else {}),
                })
                return

            # ── Stop / Tap ────────────────────────────────────────────────────
            # ── Router (conditional branching) ────────────────────────────────
            elif node_type == "router":
                df_out   = df_in if df_in is not None else pd.DataFrame()
                rows_out = len(df_out)
                branches = data.get("branches") or []
                default_label = data.get("default_label") or "else"

                # Evaluate each branch's expression in order; first truthy wins.
                # Expressions see the frame as `df` plus the injected context
                # (pd, vars, helpers), so `len(df) > 0` or
                # `df.amount.sum() > 1000` both work.
                chosen, errors = None, []
                eval_scope = {**ctx, "df": df_out}
                for br in branches:
                    lbl = (br.get("label") or "").strip()
                    expr = (br.get("expr") or "").strip()
                    if not lbl or not expr:
                        continue
                    try:
                        if bool(eval(expr, eval_scope)):  # noqa: S307
                            chosen = lbl
                            break
                    except Exception as exc:
                        errors.append(f"{lbl}: {type(exc).__name__}: {exc}")
                if chosen is None:
                    chosen = default_label

                store_frame(project_id, node_id, df_out)

                # Block every branch that was not selected. A node is only
                # blocked if it is unreachable via the chosen branch, so a
                # downstream node both branches feed into still runs.
                taken, not_taken = [], []
                for e in edges:
                    if e.get("source") != node_id:
                        continue
                    handle = e.get("sourceHandle") or default_label
                    (taken if handle == chosen else not_taken).append(e.get("target"))
                ruled_out: set[str] = set()
                if not_taken:
                    keep = descendants_from(taken, edges)
                    ruled_out = descendants_from(not_taken, edges) - keep
                    blocked.update(ruled_out)

                duration_ms = round((time.perf_counter() - t0) * 1000)
                await ws_manager.broadcast(flow_id, {
                    "type": "node_routed",
                    "node_id": node_id, "label": label,
                    "chosen": chosen, "row_count": rows_out,
                    "errors": errors, "duration_ms": duration_ms,
                })
                results.append({
                    "node_id": node_id, "node_type": node_type, "status": "ok",
                    "rows_in": rows_in, "rows_out": rows_out,
                    "duration_ms": duration_ms, "chosen_branch": chosen,
                    "detail": "; ".join(errors) if errors else None,
                    "blocks": sorted(ruled_out),       # a retry keeps these branches blocked
                })
                return

            elif node_type == "stop":
                mode     = data.get("mode", "hard")
                import logging
                logging.getLogger("flowstudio").info(
                    f"STOP node {node_id[:8]} mode={mode!r} "
                    f"{'→ blocking ' + str(descendants_of(node_id, edges)) if mode == 'hard' else '→ pass-through'}"
                )
                df_out   = df_in if df_in is not None else pd.DataFrame()
                rows_out = len(df_out)

                # Always store the frame so downstream nodes can load it
                # AND so the inspect panel can read it
                store_frame(project_id, node_id, df_out)

                # Build table payload separately — catch serialisation errors
                try:
                    table_payload = df_to_table_payload(df_out, max_rows=200)
                except Exception as exc:
                    table_payload = {"schema": [], "rows": [], "total": rows_out,
                                     "serialisation_error": str(exc)}

                duration_ms = round((time.perf_counter() - t0) * 1000)

                await ws_manager.broadcast(flow_id, {
                    "type": "node_stopped",
                    "node_id": node_id, "label": label,
                    "row_count": rows_out,   # integer count — distinct from table_payload["rows"]
                    "duration_ms": duration_ms,
                    "mode": mode,
                    **table_payload,
                })

                results.append({
                    "node_id": node_id, "node_type": node_type,
                    "status": "stopped" if mode == "hard" else "ok",
                    "rows_in": rows_in, "rows_out": rows_out,
                    "duration_ms": duration_ms,
                    "blocks": sorted(descendants_of(node_id, edges)) if mode == "hard" else [],
                })

                if mode == "hard":
                    # Block only this stop's downstream descendants — sibling
                    # branches continue to run normally.
                    blocked.update(descendants_of(node_id, edges))
                    any_hard_stop = True
                # For tap mode: frame is stored, flow continues to next node
                return

            # ── Profile output ────────────────────────────────────────────────
            elif node_type == "profile_out":
                df_in_prof = df_in if df_in is not None else pd.DataFrame()
                rows_in = len(df_in_prof)
                try:
                    df_out = profile_dataframe(
                        df_in_prof,
                        top_n=int(data.get("top_n", 5)),
                        hist_bins=int(data.get("hist_bins", 10)),
                    )
                except Exception as exc:
                    df_out = pd.DataFrame([{"error": str(exc)}])
                rows_out = len(df_out)
                store_frame(project_id, node_id, df_out)

                try:
                    table_payload = df_to_table_payload(df_out, max_rows=500)
                except Exception as exc:
                    table_payload = {"schema": [], "rows": [], "total": rows_out,
                                     "serialisation_error": str(exc)}

                duration_ms = round((time.perf_counter() - t0) * 1000)
                await ws_manager.broadcast(flow_id, {
                    "type": "table_ready",
                    "node_id": node_id, "label": label,
                    "duration_ms": duration_ms,
                    **table_payload,
                })
                results.append({
                    "node_id": node_id, "node_type": node_type,
                    "status": "ok", "rows_in": rows_in, "rows_out": rows_out,
                    "duration_ms": duration_ms,
                })
                return

            # ── Table output ──────────────────────────────────────────────────
            elif node_type == "table_out":
                df_out   = df_in if df_in is not None else pd.DataFrame()
                rows_out = len(df_out)
                store_frame(project_id, node_id, df_out)

                try:
                    table_payload = df_to_table_payload(df_out, max_rows=500)
                except Exception as exc:
                    table_payload = {"schema": [], "rows": [], "total": rows_out,
                                     "serialisation_error": str(exc)}

                duration_ms = round((time.perf_counter() - t0) * 1000)
                await ws_manager.broadcast(flow_id, {
                    "type": "table_ready",
                    "node_id": node_id, "label": label,
                    "duration_ms": duration_ms,
                    **table_payload,
                })
                results.append({
                    "node_id": node_id, "node_type": node_type,
                    "status": "ok", "rows_in": rows_in, "rows_out": rows_out,
                    "duration_ms": duration_ms,
                })
                return

            # ── Chart output ──────────────────────────────────────────────────
            elif node_type == "chart_out":
                df_out   = df_in if df_in is not None else pd.DataFrame()
                rows_out = len(df_out)
                code     = data.get("code", "")
                chart_result = render_chart(df_out, code, ctx, df_extra)
                duration_ms  = round((time.perf_counter() - t0) * 1000)
                await ws_manager.broadcast(flow_id, {
                    "type": "chart_ready",
                    "node_id": node_id, "label": label,
                    "duration_ms": duration_ms,
                    **chart_result,
                })
                results.append({
                    "node_id": node_id, "node_type": node_type,
                    "status": "ok", "rows_in": rows_in, "rows_out": rows_out,
                    "duration_ms": duration_ms,
                })
                return

            # ── Explore (opened in the in-app Explore view) ────────────────────
            # The node's cached frame is the Explore source; nothing is published.
            elif node_type == "explore_out":
                df_out   = df_in if df_in is not None else pd.DataFrame()
                rows_out = store_frame(project_id, node_id, df_out)
                duration_ms = round((time.perf_counter() - t0) * 1000)
                await ws_manager.broadcast(flow_id, {
                    "type": "explore_ready",
                    "node_id": node_id, "label": label,
                    "rows": rows_out, "duration_ms": duration_ms,
                })
                results.append({
                    "node_id": node_id, "node_type": node_type,
                    "status": "ok", "rows_in": rows_in, "rows_out": rows_out,
                    "duration_ms": duration_ms,
                })
                return

            # ── Report (publish to the Streamlit viewer) ──────────────────────
            elif node_type == "report_out":
                from app.core import report_store
                df_out   = df_in if df_in is not None else pd.DataFrame()
                rows_out = len(df_out)
                store_frame(project_id, node_id, df_out)

                from app.services import report_service
                kind = "dashboard"
                report_name = data.get("report_name") or label
                code = data.get("code", "")

                published = await asyncio.to_thread(
                    report_store.publish_report,
                    report_name, pa.Table.from_pandas(df_out), kind, code,
                    {"project_id": project_id, "flow_id": flow_id, "node_id": node_id},
                    report_service.node_meta(data, project_id, report_name),
                )
                tbl = published["table"]
                warning = report_service.clash_message(tbl, published["clash"])

                from app.core.config import settings as _s
                duration_ms = round((time.perf_counter() - t0) * 1000)
                await ws_manager.broadcast(flow_id, {
                    "type": "report_ready",
                    "node_id": node_id, "label": label,
                    "report": tbl, "kind": kind, "rows": rows_out,
                    # None when REPORTS_URL is blank: the browser works it out
                    "url": f"{_s.REPORTS_URL.rstrip('/')}/?report={tbl}" if _s.REPORTS_URL else None,
                    "duration_ms": duration_ms, "warning": warning,
                })
                results.append({
                    "node_id": node_id, "node_type": node_type,
                    "status": "ok", "rows_in": rows_in, "rows_out": rows_out,
                    "duration_ms": duration_ms, "detail": warning,
                })
                return

            else:
                # Unknown node type — pass frame through
                df_out = df_in if df_in is not None else pd.DataFrame()
                store_frame(project_id, node_id, df_out)
                return

        except Exception as exc:
            # A memory-budget stop surfaces as whatever the interrupted library
            # raised (DuckDB via pyarrow: OSError "Interrupted!"): show the
            # reason, not that library's traceback.
            from app.core import memory_guard as _mg
            duration_ms = round((time.perf_counter() - t0) * 1000)
            if isinstance(exc, _ar.RunCancelled) or _ar.is_cancelled(project_id, flow_id):
                # Stopped by the user: whatever the interrupted library raised
                await ws_manager.broadcast(flow_id, {
                    "type": "node_error", "node_id": node_id, "label": label,
                    "detail": _ar.CANCEL_MESSAGE, "duration_ms": duration_ms,
                })
                results.append({"node_id": node_id, "node_type": node_type, "status": "cancelled",
                                "detail": _ar.CANCEL_MESSAGE, "duration_ms": duration_ms})
                blocked.update(descendants_of(node_id, edges))
                return
            if isinstance(exc, _mg.MemoryBudgetExceeded):
                tb = str(exc)
            else:
                tb = _mg.exceeded() or traceback.format_exc()
            await ws_manager.broadcast(flow_id, {
                "type": "node_error",
                "node_id": node_id, "label": label,
                "detail": tb, "duration_ms": duration_ms,
            })
            results.append({
                "node_id": node_id, "node_type": node_type,
                "status": "error", "detail": tb, "duration_ms": duration_ms,
            })
            # On error, block only this node's descendants (no frame to pass them).
            # Sibling branches continue — matches the hard-stop behaviour.
            blocked.update(descendants_of(node_id, edges))
            return
        finally:
            _fs.current_node.reset(_state_token)
            _ar.node_finished(project_id, flow_id, label)


    # ── Drive the graph ───────────────────────────────────────────────────
    # Sequential by default. With SFS_PARALLEL_BRANCHES=1 the nodes are run
    # layer by layer: every node in a layer has all its dependencies already
    # satisfied and shares no edge with its peers, so running them together
    # is safe. Blocking decisions (stop / router) only ever affect later
    # layers, which are scheduled after the current one finishes.
    if _parallel_enabled():
        for layer in _dependency_layers(order, edges):
            if len(layer) == 1:
                await _execute_one(layer[0])
            else:
                await asyncio.gather(*(_execute_one(n) for n in layer))
    else:
        for node_id in order:
            await _execute_one(node_id)

    for r in results:                                        # a retry carries these forward
        if r.get("node_id") in run_state.by_node:
            r["state"] = run_state.by_node[r["node_id"]]
    from app.engine import active_runs as _ar
    cancelled = _ar.is_cancelled(project_id, flow_id)
    if cancelled and not any(r.get("status") == "cancelled" for r in results):
        results.append({"node_id": "", "node_type": "run", "status": "cancelled", "detail": _ar.CANCEL_MESSAGE})
    failed = cancelled or any(r.get("status") in ("error", "cancelled") for r in results)
    if run_state.changes and not failed:
        try:
            await asyncio.to_thread(_fs.save, project_id, flow_id, run_state.changes)
        except Exception as exc:                          # the run itself succeeded: say so, loudly
            await ws_manager.broadcast(flow_id, {"type": "flow_error",
                                                 "detail": f"The flow's state (set_state) couldn't be saved: {exc}"})

    total_ms = round((time.perf_counter() - flow_start) * 1000)
    await ws_manager.broadcast(flow_id, {
        "type": "flow_complete",
        "duration_ms": total_ms,
        "stopped": any_hard_stop,
        "cancelled": cancelled,
    })

    return results


def run_flow_sync(project_id: str, flow_id: str):
    """Entry point for APScheduler (synchronous wrapper)."""
    from app.services.project_service import get_project
    from app.services.connection_service import build_url

    project = get_project(project_id)
    if not project:
        return
    flow = next((f for f in project["flows"] if f["id"] == flow_id), None)
    if not flow or not flow.get("active"):
        return

    import sqlalchemy as sa_sync
    from app.core.config import settings
    engine = sa_sync.create_engine(
        settings.METADATA_DB_URL.replace("sqlite+aiosqlite", "sqlite")
    )
    connection_urls = {}
    with engine.connect() as conn:
        rows = conn.execute(sa_sync.text("SELECT name, dialect, host, port, database, username, password_enc FROM connections")).fetchall()
    for row in rows:
        class _MockConn:
            def __init__(self, r):
                self.name = r[0]; self.dialect = r[1]; self.host = r[2]
                self.port = r[3]; self.database = r[4]; self.username = r[5]
                self.password_enc = r[6]
        from app.services.connection_service import build_url as bu
        mc = _MockConn(row)
        connection_urls[mc.name] = bu(mc)

    asyncio.run(execute_flow(project_id, flow, connection_urls, {}))
