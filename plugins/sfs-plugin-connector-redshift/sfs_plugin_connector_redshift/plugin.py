"""Amazon Redshift: connection type `redshift`.

The dialect is saved with connections: never rename it.
"""
from __future__ import annotations

from app.connectors import kit


def _timeout_reset(c) -> None:
    # A timed-out query leaves the transaction aborted: roll back first, and
    # never let cleanup hide the original error.
    try:
        c.rollback()
        c.exec_driver_sql("RESET statement_timeout")
    except Exception:
        pass


EXPLORE = kit.ExploreHooks(
    timeout_set=lambda c, secs: c.exec_driver_sql(f"SET statement_timeout = {secs * 1000}"),
    timeout_reset=_timeout_reset,
    timeout_markers=("canceling statement due to statement timeout",),
    row_estimates='SELECT "schema", "table", tbl_rows FROM svv_table_info')


def register(api):
    api.register_connection_type(
        dialect="redshift", label="Amazon Redshift", kind="sql", url=kit.generic("redshift+psycopg2", 5439),
        requires=("sqlalchemy_redshift", "psycopg2"),
        hints={"host": "cluster.xxxx.region.redshift.amazonaws.com", "port": "5439", "database": "dev",
               "extra": "", "password": ""},
        sqlglot="redshift", ibis="postgres", connectorx="redshift", explore=EXPLORE)
