"""fast_write's loaders: one per database where it has a faster path than
batched INSERTs, and the batched-insert baseline every SQL type gets.

A loader takes a WriteJob and returns the number of rows written. It is a
type's `bulk_write` hook (app.connectors.builtin), so a connector pack brings
its own the same way. Input always arrives as Arrow batches of one schema
(executor._arrow_batches), so memory stays around one batch.
"""
from __future__ import annotations

import itertools
import logging
import os
import tempfile
import uuid
from dataclasses import dataclass, field
from typing import Callable, Iterator

import pyarrow as pa

log = logging.getLogger("sfs.fast_write")


@dataclass
class WriteJob:
    connection: str
    dialect: str
    table: str                              # as given: "schema.name" or "name"
    schema: str | None
    name: str
    mode: str                               # "append" | "replace"
    recreate: bool
    arrow_schema: pa.Schema
    batches: Iterator[pa.RecordBatch]
    get_engine: Callable[[], object]
    options: dict = field(default_factory=dict)      # the type's write_options(view)
    kwargs: dict = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)   # why a faster path wasn't used


# ── identifiers and types for auto-created tables ────────────────────────────

def _qident(*parts) -> str:
    return ".".join('"' + p.replace('"', '""') + '"' for p in parts if p)


def _ch_ident(*parts) -> str:
    """Backtick-quoted ClickHouse identifier, e.g. `db`.`table`."""
    return ".".join("`" + p.replace("`", "``") + "`" for p in parts if p)


def _pg_type(t) -> str:
    """Arrow type → PostgreSQL column type for auto-created tables."""
    import pyarrow.types as at
    if at.is_dictionary(t):
        t = t.value_type
    if at.is_boolean(t):                    return "BOOLEAN"
    if at.is_int8(t) or at.is_int16(t) or at.is_uint8(t): return "SMALLINT"
    if at.is_int32(t) or at.is_uint16(t):   return "INTEGER"
    if at.is_integer(t):                    return "BIGINT"
    if at.is_float16(t) or at.is_float32(t): return "REAL"
    if at.is_floating(t):                   return "DOUBLE PRECISION"
    if at.is_decimal(t):                    return f"NUMERIC({t.precision},{t.scale})"
    if at.is_date(t):                       return "DATE"
    if at.is_timestamp(t):
        return "TIMESTAMPTZ" if t.tz else "TIMESTAMP"
    if at.is_time(t):                       return "TIME"
    if at.is_binary(t) or at.is_large_binary(t): return "BYTEA"
    return "TEXT"


def _ch_type(t) -> str:
    """Arrow type → ClickHouse column type for auto-created tables (all Nullable)."""
    import pyarrow.types as at
    if at.is_dictionary(t):
        t = t.value_type
    if at.is_boolean(t):     inner = "Bool"
    elif at.is_int8(t):      inner = "Int8"
    elif at.is_int16(t):     inner = "Int16"
    elif at.is_int32(t):     inner = "Int32"
    elif at.is_uint8(t):     inner = "UInt8"
    elif at.is_uint16(t):    inner = "UInt16"
    elif at.is_uint32(t):    inner = "UInt32"
    elif at.is_uint64(t):    inner = "UInt64"
    elif at.is_integer(t):   inner = "Int64"
    elif at.is_float32(t) or at.is_float16(t): inner = "Float32"
    elif at.is_floating(t):  inner = "Float64"
    elif at.is_decimal(t):   inner = f"Decimal({t.precision}, {t.scale})"
    elif at.is_date(t):      inner = "Date32"
    elif at.is_timestamp(t):
        prec = {"s": 0, "ms": 3, "us": 6, "ns": 9}[t.unit]
        inner = f"DateTime64({prec}, '{t.tz}')" if t.tz else f"DateTime64({prec})"
    else:                    inner = "String"
    return f"Nullable({inner})"


def _pg_table_exists(cur, schema: str | None, name: str) -> bool:
    cur.execute("SELECT 1 FROM information_schema.tables WHERE table_schema = %s AND table_name = %s",
                (schema or "public", name))
    return cur.fetchone() is not None


def _rows(batch) -> list[tuple]:
    return list(zip(*(col.to_pylist() for col in batch.columns)))


# ── PostgreSQL: streaming COPY ───────────────────────────────────────────────

def postgres_copy(job: WriteJob) -> int:
    """Each batch becomes CSV and goes to COPY as it arrives. A missing table is
    created from the frame's schema; replace truncates (keeping the table's
    definition) unless recreate. One transaction: a failure leaves the table as
    it was."""
    import io
    import pyarrow.csv as pacsv
    target = _qident(job.schema, job.name)
    collist = ", ".join(_qident(c) for c in job.arrow_schema.names)
    raw = job.get_engine().raw_connection()
    n = 0
    try:
        cur = raw.cursor()
        if job.recreate:
            cur.execute(f"DROP TABLE IF EXISTS {target}")
        created = False
        if not _pg_table_exists(cur, job.schema, job.name):
            if job.schema:
                cur.execute(f"CREATE SCHEMA IF NOT EXISTS {_qident(job.schema)}")
            cur.execute(f"CREATE TABLE {target} ("
                        + ", ".join(f"{_qident(f.name)} {_pg_type(f.type)}" for f in job.arrow_schema) + ")")
            created = True
        if job.mode == "replace" and not created:
            cur.execute(f"TRUNCATE TABLE {target}")
        # CSV: unquoted empty = NULL, quoted "" = empty string; Arrow and PostgreSQL agree
        opts = pacsv.WriteOptions(include_header=False)
        with cur.copy(f"COPY {target} ({collist}) FROM STDIN WITH (FORMAT CSV)") as cp:
            for batch in job.batches:
                buf = io.BytesIO()
                pacsv.write_csv(batch, buf, write_options=opts)
                cp.write(buf.getvalue())
                n += batch.num_rows
        raw.commit()
    except Exception:
        raw.rollback()
        raise
    finally:
        raw.close()
    return n


# ── ClickHouse: ArrowStream over HTTP, one body per batch ────────────────────

def clickhouse_insert(job: WriteJob) -> int:
    """Columnar, straight from Arrow: going through pandas would turn nullable
    integers into Float64. pandas can't create ClickHouse tables (they need an
    ENGINE), so a missing one is created here. No transaction: a failure can
    leave part of the rows."""
    import httpx
    eng = job.get_engine()
    target = _ch_ident(job.schema, job.name)
    with eng.begin() as c:
        if job.recreate:
            c.exec_driver_sql(f"DROP TABLE IF EXISTS {target}")
        if not int(c.exec_driver_sql(f"EXISTS TABLE {target}").scalar() or 0):
            if job.schema:
                c.exec_driver_sql(f"CREATE DATABASE IF NOT EXISTS {_ch_ident(job.schema)}")
            cols = ", ".join(f"{_ch_ident(f.name)} {_ch_type(f.type)}" for f in job.arrow_schema)
            c.exec_driver_sql(f"CREATE TABLE {target} ({cols}) ENGINE = MergeTree ORDER BY tuple()")
        elif job.mode == "replace":
            c.exec_driver_sql(f"TRUNCATE TABLE {target}")
    # Over HTTP, executemany can't send row dicts: post ArrowStream bodies instead
    u = eng.url
    proto = "https" if u.query.get("protocol") == "https" else "http"
    base = f"{proto}://{u.host}:{u.port or (8443 if proto == 'https' else 8123)}/"
    collist = ", ".join(_ch_ident(c) for c in job.arrow_schema.names)
    params = {"query": f"INSERT INTO {target} ({collist}) FORMAT ArrowStream", "database": u.database or "default"}
    n = 0
    with httpx.Client(auth=(u.username or "default", u.password or ""), timeout=600) as http:
        for batch in job.batches:
            sink = pa.BufferOutputStream()
            with pa.ipc.new_stream(sink, job.arrow_schema) as w:
                w.write_batch(batch)
            r = http.post(base, params=params, content=sink.getvalue().to_pybytes())
            if r.status_code != 200:
                raise RuntimeError(f"ClickHouse insert into {job.table} failed: {r.text[:500]}")
            n += batch.num_rows
    return n


# ── Row-based loaders ────────────────────────────────────────────────────────

def _prepare(job: WriteJob):
    """Recreate if asked and create a missing table (pandas DDL from the first
    batch). Returns the engine; job.batches still yields every batch."""
    import sqlalchemy as sa
    first = next(job.batches, None)
    first_pd = (first if first is not None else job.arrow_schema.empty_table()).to_pandas()
    job.batches = itertools.chain([first] if first is not None else [], job.batches)
    eng = job.get_engine()
    insp = sa.inspect(eng)
    if job.recreate and insp.has_table(job.name, schema=job.schema):
        with eng.begin() as c:
            c.exec_driver_sql(f"DROP TABLE {job.table}")
        insp = sa.inspect(eng)
    if not insp.has_table(job.name, schema=job.schema):
        first_pd.head(0).to_sql(job.name, eng, schema=job.schema, if_exists="fail", index=False)
    return eng


def _executemany(job: WriteJob, eng, sql: str, setup=None) -> int:
    """All batches through the driver's executemany, in one transaction."""
    if job.mode == "replace":
        with eng.begin() as c:
            c.exec_driver_sql(f"TRUNCATE TABLE {job.table}")
    n = 0
    raw = eng.raw_connection()
    try:
        cur = raw.cursor()
        if setup:
            setup(cur)
        for batch in job.batches:
            cur.executemany(sql, _rows(batch))
            n += batch.num_rows
        raw.commit()
    except Exception:
        raw.rollback()
        raise
    finally:
        raw.close()
    return n


def mssql_fast(job: WriteJob) -> int:
    """pyodbc fast_executemany: one flag turns executemany into a bulk insert."""
    eng = _prepare(job)
    cols = job.arrow_schema.names

    def fast(cur):
        cur.fast_executemany = True
    return _executemany(job, eng, f"INSERT INTO {job.table} ({', '.join(f'[{c}]' for c in cols)}) "
                                  f"VALUES ({', '.join(['?'] * len(cols))})", fast)


def mysql_insert(job: WriteJob, eng=None) -> int:
    """pymysql collapses an executemany INSERT into multi-row inserts."""
    eng = eng or _prepare(job)
    cols = job.arrow_schema.names
    return _executemany(job, eng, f"INSERT INTO {job.table} ({', '.join(f'`{c}`' for c in cols)}) "
                                  f"VALUES ({', '.join(['%s'] * len(cols))})")


def oracle_array(job: WriteJob) -> int:
    """python-oracledb array binding: a native bulk insert."""
    eng = _prepare(job)
    cols = job.arrow_schema.names
    return _executemany(job, eng, f"INSERT INTO {job.table} ({', '.join(chr(34) + c.upper() + chr(34) for c in cols)}) "
                                  f"VALUES ({', '.join(f':{i + 1}' for i in range(len(cols)))})")


def batched_inserts(job: WriteJob) -> int:
    """The baseline for any SQL type: batched multi-row to_sql, one transaction.
    replace empties the table with DELETE inside it (DDL such as DROP commits
    at once on some drivers, e.g. SQLite)."""
    eng = _prepare(job)
    n = 0
    with eng.begin() as conn:
        if job.mode == "replace":
            conn.exec_driver_sql(f"DELETE FROM {job.table}")
        for batch in job.batches:
            batch.to_pandas().to_sql(job.name, conn, schema=job.schema, if_exists="append", index=False,
                                     method="multi", chunksize=job.kwargs.get("chunksize", 1000))
            n += batch.num_rows
    return n


# ── MySQL / MariaDB: LOAD DATA LOCAL INFILE ──────────────────────────────────
# The fastest MySQL load. It needs local_infile allowed on both sides: the
# server's global setting, and local_infile=1 in the connection's extra
# options (the client side). Without either, batched inserts, with a note.
# LOCAL makes MySQL treat bad rows as warnings and skip them, so every load is
# checked: any warning, or fewer rows than sent, rolls the whole load back.

def _mysql_value(v) -> str:
    """One field for LOAD DATA with FIELDS ESCAPED BY '' ENCLOSED BY '"':
    NULL unquoted is NULL, so every string is quoted (a "NULL" string stays a string)."""
    import datetime as _dt
    import decimal
    import math
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, float):
        return "NULL" if math.isnan(v) else repr(v)
    if isinstance(v, (int, decimal.Decimal)):
        return str(v)
    if isinstance(v, _dt.datetime):
        if v.tzinfo is not None:
            v = v.astimezone(_dt.timezone.utc).replace(tzinfo=None)
        return v.isoformat(sep=" ")
    if isinstance(v, (_dt.date, _dt.time)):
        return v.isoformat()
    return '"' + str(v).replace('"', '""') + '"'


def _local_infile_ready(eng) -> str | None:
    """None when LOAD DATA LOCAL can be used, else why not."""
    if str(eng.url.query.get("local_infile", "")).strip().lower() not in ("1", "true", "yes", "on"):
        return "set local_infile=1 in the connection's extra options to load with LOAD DATA"
    try:
        with eng.connect() as c:
            on = c.exec_driver_sql("SELECT @@GLOBAL.local_infile").scalar()
    except Exception as exc:
        return f"the server's local_infile setting couldn't be read ({str(exc).splitlines()[0][:120]})"
    if not int(on or 0):
        return "the server has local_infile off (SET GLOBAL local_infile = 1 allows LOAD DATA)"
    return None


def mysql_load(job: WriteJob) -> int:
    eng = _prepare(job)
    if any(pa.types.is_binary(f.type) or pa.types.is_large_binary(f.type) for f in job.arrow_schema):
        job.notes.append("binary columns: batched inserts instead of LOAD DATA")
        return mysql_insert(job, eng)
    why = _local_infile_ready(eng)
    if why:
        job.notes.append(why)
        return mysql_insert(job, eng)
    if job.mode == "replace":
        with eng.begin() as c:
            c.exec_driver_sql(f"TRUNCATE TABLE {job.table}")
    cols = ", ".join(f"`{c}`" for c in job.arrow_schema.names)
    sql = (f"LOAD DATA LOCAL INFILE %s INTO TABLE {job.table} CHARACTER SET utf8mb4 "
           "FIELDS TERMINATED BY ',' OPTIONALLY ENCLOSED BY '\"' ESCAPED BY '' "
           f"LINES TERMINATED BY '\\n' ({cols})")
    n = 0
    raw = eng.raw_connection()
    fd, path = tempfile.mkstemp(prefix="sfs-load-", suffix=".csv")
    os.close(fd)
    try:
        cur = raw.cursor()
        for batch in job.batches:
            with open(path, "w", encoding="utf-8", newline="") as f:
                for row in _rows(batch):
                    f.write(",".join(_mysql_value(v) for v in row) + "\n")
            cur.execute(sql, (path,))
            # With LOCAL, MySQL turns duplicate keys and values it can't store into
            # warnings and skips or truncates them: fail instead, like the inserts.
            loaded = cur.rowcount
            cur.execute("SHOW WARNINGS LIMIT 5")
            problems = [f"{r[2]}" for r in cur.fetchall() if str(r[0]).lower() in ("warning", "error")]
            if problems or loaded != batch.num_rows:
                raise RuntimeError(f"LOAD DATA into {job.table} loaded {loaded} of {batch.num_rows} rows"
                                   + (f": {'; '.join(problems)}" if problems else "")
                                   + ". Nothing was committed.")
            n += batch.num_rows
        raw.commit()                                   # InnoDB: one transaction for the load
    except Exception:
        raw.rollback()
        raise
    finally:
        raw.close()
        os.remove(path)
    job.notes.append("LOAD DATA")
    return n


# ── StarRocks / Doris: Stream Load over HTTP ─────────────────────────────────
# Opt-in per connection (stream_load=1, http_port=8030 in the extra options):
# the FE's HTTP port is often not reachable where the query port is. One
# Stream Load per batch, each its own transaction (as with the inserts).

def _json_default(v):
    import base64
    if isinstance(v, (bytes, bytearray)):
        return base64.b64encode(bytes(v)).decode()
    return str(v)                                      # dates, datetimes, decimals


def _stream_load_batch(http, url: str, auth, rows: list[dict]) -> dict:
    import json
    body = json.dumps(rows, default=_json_default, ensure_ascii=False).encode()
    headers = {"Expect": "100-continue", "format": "json", "strip_outer_array": "true",
               "label": f"sfs_{uuid.uuid4().hex}", "Content-Type": "application/json"}
    for _ in range(4):                                 # the FE redirects to a BE: keep the credentials
        r = http.put(url, content=body, headers=headers, auth=auth)
        if r.status_code in (301, 302, 307, 308) and r.headers.get("location"):
            url = r.headers["location"]
            continue
        break
    try:
        out = r.json()
    except ValueError:
        raise RuntimeError(f"Stream Load: HTTP {r.status_code}: {r.text[:300]}") from None
    status = out.get("Status") or out.get("status")
    if status not in ("Success", "Publish Timeout"):
        raise RuntimeError(f"Stream Load failed ({status}): {out.get('Message') or out.get('msg')}"
                           + (f" — details: {out['ErrorURL']}" if out.get("ErrorURL") else ""))
    return out


def stream_load(job: WriteJob, http=None) -> int:
    o = job.options or {}
    if not o.get("stream_load"):
        job.notes.append("batched inserts (stream_load=1 in the connection's options uses Stream Load)")
        return mysql_insert(job)
    import httpx
    eng = _prepare(job)
    if job.mode == "replace":
        with eng.begin() as c:
            c.exec_driver_sql(f"TRUNCATE TABLE {job.table}")
    db = job.schema or o.get("database")
    if not db:
        raise ValueError("Stream Load needs the database: name the table as db.table or set the connection's database")
    url = f"http://{o['host']}:{o['http_port']}/api/{db}/{job.name}/_stream_load"
    names = job.arrow_schema.names
    n = 0
    own = http is None
    http = http or httpx.Client(timeout=3600, follow_redirects=False)
    try:
        for batch in job.batches:
            rows = [dict(zip(names, r)) for r in _rows(batch)]
            if rows:
                _stream_load_batch(http, url, (o.get("user") or "root", o.get("password") or ""), rows)
            n += batch.num_rows
    finally:
        if own:
            http.close()
    job.notes.append("Stream Load")
    return n


def write(job: WriteJob, loader: Callable | None) -> int:
    """Run the type's loader, or the batched-insert baseline."""
    n = (loader or batched_inserts)(job)
    log.info("fast_write %s → %s: %s rows%s", job.dialect, job.table, n,
             f" ({'; '.join(job.notes)})" if job.notes else "")
    return n
