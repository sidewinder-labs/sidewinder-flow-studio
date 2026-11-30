"""Writing Delta tables, locally or on object storage (ADLS; OneLake later).

    write(df, uri, storage_options, mode="append" | "replace", replace_where=…)

* Input is streamed: pandas, Polars (lazy too), Arrow and DuckDB relations
  arrive as Arrow batches (executor._arrow_batches), so memory stays around
  one batch.
* Every write is ONE Delta commit, atomic: readers see the table before or
  after it, never half-written, and a failed write changes nothing.
* replace_where replaces only some slices, e.g. the days just reloaded:
  rows deleted at the source disappear too, which a key-based MERGE would not
  do, and running it again replaces the same slices (safe to retry). With no
  input rows, the slices are deleted.
* When the table exists its schema is the truth: input columns are matched by
  name and cast to it, and a mismatch fails naming the column. A new table
  takes the input's schema; timezone-less timestamps are stored as UTC by
  default (timestamps="utc"), because the timestamp_ntz type they'd need isn't
  read by every reader (Fabric among them). The wall-clock values are kept.
"""
from __future__ import annotations

import datetime as _dt
import decimal
import itertools

import pyarrow as pa


class DeltaWriteError(ValueError):
    pass


# ── replace_where → a delta-rs predicate ─────────────────────────────────────

def _lit(v) -> str:
    if v is None:
        raise DeltaWriteError("replace_where: a value can't be None (use a separate predicate for IS NULL)")
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float, decimal.Decimal)):
        return str(v)
    if isinstance(v, _dt.datetime):
        return f"CAST('{v.isoformat(sep=' ')}' AS TIMESTAMP)"
    if isinstance(v, _dt.date):
        return f"CAST('{v.isoformat()}' AS DATE)"
    return "'" + str(v).replace("'", "''") + "'"


def _col(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def predicate(replace_where) -> str:
    """{col: value | [values]} (AND of columns), {(c1, c2): [(v1, v2), …]}
    for slices of several columns, or a SQL string used as it is."""
    if isinstance(replace_where, str):
        if not replace_where.strip():
            raise DeltaWriteError("replace_where is empty")
        return replace_where
    if not isinstance(replace_where, dict) or not replace_where:
        raise DeltaWriteError("replace_where must be a dict such as {'dt': [...]} or a SQL predicate string")
    parts = []
    for key, values in replace_where.items():
        if isinstance(key, tuple):
            rows = list(values)
            if not rows:
                raise DeltaWriteError(f"replace_where: no slices given for {key}")
            ors = []
            for row in rows:
                if len(row) != len(key):
                    raise DeltaWriteError(f"replace_where: {row!r} doesn't match the columns {key}")
                ors.append("(" + " AND ".join(f"{_col(c)} = {_lit(v)}" for c, v in zip(key, row)) + ")")
            parts.append("(" + " OR ".join(ors) + ")")
        else:
            vals = list(values) if isinstance(values, (list, tuple, set, frozenset)) else [values]
            if not vals:
                raise DeltaWriteError(f"replace_where: no values given for '{key}'")
            parts.append(f"{_col(key)} = {_lit(vals[0])}" if len(vals) == 1
                         else f"{_col(key)} IN ({', '.join(_lit(v) for v in sorted(vals, key=str))})")
    return " AND ".join(parts)


# ── schema ───────────────────────────────────────────────────────────────────

def _utc_timestamps(schema: pa.Schema) -> pa.Schema:
    fields = [pa.field(f.name, pa.timestamp(f.type.unit, tz="UTC"), f.nullable)
              if pa.types.is_timestamp(f.type) and f.type.tz is None else f for f in schema]
    return pa.schema(fields)


def _target_schema(existing: pa.Schema | None, incoming: pa.Schema, timestamps: str) -> pa.Schema:
    if existing is None:
        return _utc_timestamps(incoming) if timestamps == "utc" else incoming
    have, want = set(incoming.names), set(existing.names)
    extra, missing = sorted(have - want), sorted(want - have)
    if extra:
        raise DeltaWriteError(f"Column(s) {', '.join(extra)} aren't in the Delta table "
                              f"(it has {', '.join(existing.names)}). Drop them, or write a new table.")
    if missing:
        nullable = [m for m in missing if existing.field(m).nullable]
        if len(nullable) != len(missing):
            raise DeltaWriteError(f"Column(s) {', '.join(m for m in missing if m not in nullable)} are missing "
                                  "from the input and the Delta table doesn't allow nulls in them.")
    return existing


def _conform(batch: pa.RecordBatch, schema: pa.Schema) -> pa.RecordBatch:
    """Columns in the table's order and types; missing nullable ones as nulls."""
    cols = []
    for f in schema:
        if f.name in batch.schema.names:
            a = batch.column(batch.schema.get_field_index(f.name))
            if a.type != f.type:
                try:
                    if pa.types.is_timestamp(f.type) and pa.types.is_timestamp(a.type) and a.type.tz is None:
                        a = a.cast(pa.timestamp(a.type.unit, tz=f.type.tz)) if f.type.tz else a
                    a = a.cast(f.type)
                except (pa.ArrowInvalid, pa.ArrowNotImplementedError) as e:
                    raise DeltaWriteError(f"Column '{f.name}' is {a.type} in the input but {f.type} "
                                          f"in the Delta table: {e}") from None
            cols.append(a)
        else:
            cols.append(pa.nulls(batch.num_rows, f.type))
    return pa.RecordBatch.from_arrays(cols, schema=schema)


def _open(uri: str, storage_options):
    from deltalake import DeltaTable
    try:
        from deltalake.exceptions import TableNotFoundError
    except ImportError:                                    # very old deltalake
        TableNotFoundError = Exception                     # noqa: N806
    try:
        return DeltaTable(uri, storage_options=storage_options or None)
    except TableNotFoundError:
        return None


def _arrow_schema(dt) -> pa.Schema:
    s = dt.schema()
    if hasattr(s, "to_arrow"):                             # deltalake ≥ 1.0 (arro3 schema)
        return pa.schema(s.to_arrow())
    return s.to_pyarrow()


def write(df, uri: str, storage_options: dict | None = None, *, mode: str = "append",
          replace_where=None, partition_by=None, timestamps: str = "utc", chunk_rows: int = 100_000) -> int:
    """Write df to the Delta table at uri (see the module doc). Returns rows written."""
    from deltalake import write_deltalake

    from app.engine.executor import _arrow_batches
    if mode not in ("append", "replace"):
        raise DeltaWriteError(f"mode must be 'append' or 'replace' (got '{mode}')")
    if timestamps not in ("utc", "keep"):
        raise DeltaWriteError("timestamps must be 'utc' or 'keep'")
    pred = predicate(replace_where) if replace_where is not None else None
    dt = _open(uri, storage_options)
    existing = _arrow_schema(dt) if dt is not None else None
    in_schema, batches = _arrow_batches(df, chunk_rows)
    schema = _target_schema(existing, in_schema, timestamps)

    count = {"n": 0}

    def conformed():
        for b in batches:
            count["n"] += b.num_rows
            yield _conform(b, schema)

    it = conformed()
    first = next(it, None)
    if first is None:
        if pred and dt is not None:
            dt.delete(pred)                                # the slices are now empty at the source
            return 0
        if mode == "replace" and dt is not None:
            dt.delete()
            return 0
        if dt is not None:
            return 0
    reader = pa.RecordBatchReader.from_batches(schema, itertools.chain([first] if first is not None else [], it))
    kw = {"storage_options": storage_options or None}
    try:
        if dt is None:
            write_deltalake(uri, reader, mode="append", partition_by=partition_by or None, **kw)
        elif pred:
            write_deltalake(uri, reader, mode="overwrite", predicate=pred, **kw)
        else:
            write_deltalake(uri, reader, mode="overwrite" if mode == "replace" else "append", **kw)
    except Exception as exc:
        if pred and "failed validation check" in str(exc):
            raise DeltaWriteError(f"Some input rows are outside replace_where ({pred}): every row written must "
                                  "belong to the slices being replaced. Nothing was written.") from None
        raise
    return count["n"]


def maintenance(uri: str, storage_options: dict | None = None, *, compact: bool = True,
                vacuum_hours: float | None = None, dry_run: bool = False) -> dict:
    """Merge the small files frequent writes leave (compact), and optionally
    delete files no longer referenced and older than vacuum_hours (vacuum).
    delta-rs can't write V-Order: for that, run OPTIMIZE … VORDER in Fabric."""
    dt = _open(uri, storage_options)
    if dt is None:
        raise DeltaWriteError(f"No Delta table at {uri}")
    out: dict = {"version_before": dt.version()}
    if compact:
        out["compact"] = dt.optimize.compact()
    if vacuum_hours is not None:
        removed = dt.vacuum(retention_hours=int(vacuum_hours), dry_run=dry_run, enforce_retention_duration=False)
        out["vacuum"] = {"files": len(removed), "dry_run": dry_run}
    out["version_after"] = dt.version()
    return out
