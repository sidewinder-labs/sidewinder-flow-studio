"""Snowflake: connection type `snowflake`.

Host is the account identifier, database is DB/SCHEMA, and the warehouse and
role are options. The dialect is saved with connections: never rename it.
"""
from __future__ import annotations

from app.connectors import kit


def url(v: kit.ConnView) -> str:
    # snowflake://user:pass@account/DB/SCHEMA?warehouse=WH&role=R
    extras = kit.options(v)
    params = {k: extras.pop(k) for k in ("warehouse", "role") if k in extras}
    params.update(extras)
    return f"snowflake://{kit.userinfo(v)}{v.host}/{(v.database or '').strip('/')}{kit.query(params)}"


EXPLORE = kit.ExploreHooks(
    timeout_set=lambda c, secs: c.exec_driver_sql(f"ALTER SESSION SET STATEMENT_TIMEOUT_IN_SECONDS = {secs}"),
    timeout_markers=("reached its statement or warehouse timeout",))


def register(api):
    api.register_connection_type(
        dialect="snowflake", label="Snowflake", kind="sql", url=url, requires=("snowflake.sqlalchemy",),
        hints={"host": "xy12345.eu-central-1 (account)", "port": "", "database": "DB/SCHEMA",
               "extra": "warehouse=COMPUTE_WH&role=ANALYST", "password": ""},
        sqlglot="snowflake", ibis="snowflake", explore=EXPLORE)
