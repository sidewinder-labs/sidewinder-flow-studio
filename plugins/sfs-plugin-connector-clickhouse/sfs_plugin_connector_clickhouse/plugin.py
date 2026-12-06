"""ClickHouse: connection type `clickhouse`, over the HTTP interface.

fast_read reads ClickHouse's own ArrowStream output, fast_write inserts
ArrowStream bodies, and Explore gets an exact median and a server-side
timeout carried by the query. The dialect is saved with connections: never
rename it.
"""
from __future__ import annotations

import pyarrow as pa

from app.connectors import kit


def url(v: kit.ConnView) -> str:
    # HTTP interface: 8123, or 8443 with protocol=https
    extras = kit.options(v)
    proto = extras.pop("protocol", None)
    params = {"protocol": "https"} if proto == "https" else {}
    params.update(extras)
    db = kit.database_path(v) or "/default"
    return f"clickhouse+http://{kit.userinfo(v)}{kit.hostinfo(v, 8443 if proto == 'https' else 8123)}{db}{kit.query(params)}"


def median(n):
    # median() is a sampled estimate; quantileExactInclusive matches DuckDB's exact median
    from sqlglot import exp
    return exp.ParameterizedAgg(this="quantileExactInclusive", expressions=[exp.Literal.number(0.5)], params=[n.this])


EXPLORE = kit.ExploreHooks(
    timeout_query=lambda sql, secs: f"{sql}\nSETTINGS max_execution_time = {secs}",
    timeout_markers=("timeout_exceeded",), median=median,
    row_estimates="SELECT database, name, total_rows FROM system.tables", array_results=True)


# ── fast_read: ClickHouse's own Arrow output ─────────────────────────────────

def _http(u) -> str:
    proto = "https" if u.query.get("protocol") == "https" else "http"
    return f"{proto}://{u.host}:{u.port or (8443 if proto == 'https' else 8123)}/"


class ClickHouseArrow:
    """The arrow_reader: query results as ArrowStream over HTTP."""

    def __init__(self, sa_url: str):
        import sqlalchemy as sa
        u = sa.engine.make_url(sa_url)
        self.base = _http(u)
        self.auth = (u.username or "default", str(u.password or ""))
        self.database = u.database or "default"

    def arrow(self, query: str) -> pa.Table:
        import httpx
        r = httpx.post(self.base, auth=self.auth, timeout=3600, params={"database": self.database},
                       content=f"{query}\nFORMAT ArrowStream".encode())
        if r.status_code != 200:
            raise kit.FastReadError(f"ClickHouse: {r.text.strip()[:500]}")
        if not r.content:
            return pa.table({})
        with pa.ipc.open_stream(r.content) as reader:
            return reader.read_all()

    def stream(self, query: str):
        import io
        import httpx
        with httpx.Client(auth=self.auth, timeout=3600) as client:
            with client.stream("POST", self.base, params={"database": self.database},
                               content=f"{query}\nFORMAT ArrowStream".encode()) as r:
                if r.status_code != 200:
                    raise kit.FastReadError(f"ClickHouse: {r.read().decode(errors='replace').strip()[:500]}")
                body = io.BufferedReader(kit.ChunkReader(r.iter_bytes(1 << 20)), 1 << 20)
                if not body.peek(1):
                    return                                   # empty result: no stream at all
                yield from pa.ipc.open_stream(body)


# ── fast_write: ArrowStream over HTTP, one body per batch ────────────────────

def ident(*parts) -> str:
    """Backtick-quoted identifier, e.g. `db`.`table`."""
    return ".".join("`" + p.replace("`", "``") + "`" for p in parts if p)


def column_type(t) -> str:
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


def bulk_write(job: kit.WriteJob) -> int:
    """Columnar, straight from Arrow: going through pandas would turn nullable
    integers into Float64. pandas can't create ClickHouse tables (they need an
    ENGINE), so a missing one is created here. No transaction: a failure can
    leave part of the rows."""
    import httpx
    eng = job.get_engine()
    target = ident(job.schema, job.name)
    with eng.begin() as c:
        if job.recreate:
            c.exec_driver_sql(f"DROP TABLE IF EXISTS {target}")
        if not int(c.exec_driver_sql(f"EXISTS TABLE {target}").scalar() or 0):
            if job.schema:
                c.exec_driver_sql(f"CREATE DATABASE IF NOT EXISTS {ident(job.schema)}")
            cols = ", ".join(f"{ident(f.name)} {column_type(f.type)}" for f in job.arrow_schema)
            c.exec_driver_sql(f"CREATE TABLE {target} ({cols}) ENGINE = MergeTree ORDER BY tuple()")
        elif job.mode == "replace":
            c.exec_driver_sql(f"TRUNCATE TABLE {target}")
    # Over HTTP, executemany can't send row dicts: post ArrowStream bodies instead
    u = eng.url
    collist = ", ".join(ident(c) for c in job.arrow_schema.names)
    params = {"query": f"INSERT INTO {target} ({collist}) FORMAT ArrowStream", "database": u.database or "default"}
    n = 0
    with httpx.Client(auth=(u.username or "default", u.password or ""), timeout=600) as http:
        for batch in job.batches:
            sink = pa.BufferOutputStream()
            with pa.ipc.new_stream(sink, job.arrow_schema) as w:
                w.write_batch(batch)
            r = http.post(_http(u), params=params, content=sink.getvalue().to_pybytes())
            if r.status_code != 200:
                raise RuntimeError(f"ClickHouse insert into {job.table} failed: {r.text[:500]}")
            n += batch.num_rows
    return n


def register(api):
    api.register_connection_type(
        dialect="clickhouse", label="ClickHouse", kind="sql", url=url, requires=("clickhouse_sqlalchemy",),
        hints={"host": "ch-host", "port": "8123", "database": "default", "extra": "protocol=https (for port 8443)",
               "password": ""},
        sqlglot="clickhouse", ibis="clickhouse", arrow_reader=ClickHouseArrow, reader_name="clickhouse-arrow",
        reader_note=("ClickHouse already reads on all cores: partitioning helps only on a column "
                     "in the table's ORDER BY; otherwise each slice scans the whole table."),
        bulk_write=bulk_write, bulk_name="ArrowStream insert", write_chunk_rows=100_000, explore=EXPLORE)
