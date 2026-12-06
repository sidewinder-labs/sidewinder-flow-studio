"""Oracle: connection type `oracle`, through python-oracledb in thin mode.

The connection's database is the service name. fast_write uses array
binding. The dialect is saved with connections: never rename it.
"""
from __future__ import annotations

from app.connectors import kit


def url(v: kit.ConnView) -> str:
    params = {"service_name": v.database or ""}
    params.update(kit.options(v))
    return f"oracle+oracledb://{kit.userinfo(v)}{kit.hostinfo(v, 1521)}/{kit.query(params)}"


def bulk_write(job: kit.WriteJob) -> int:
    """python-oracledb array binding: a native bulk insert, in one transaction."""
    eng = kit.prepare_table(job)
    cols = job.arrow_schema.names
    quoted = ", ".join('"' + c.upper() + '"' for c in cols)
    return kit.executemany(job, eng, f"INSERT INTO {job.table} ({quoted}) "
                                     f"VALUES ({', '.join(f':{i + 1}' for i in range(len(cols)))})")


def register(api):
    api.register_connection_type(
        dialect="oracle", label="Oracle", kind="sql", url=url, requires=("oracledb",),
        hints={"host": "host.domain", "port": "1521", "database": "SERVICE_NAME", "extra": "", "password": ""},
        sqlglot="oracle", ibis="oracle", connectorx="oracle", bulk_write=bulk_write, bulk_name="array binding")
