"""Trino: connection type `trino`.

Options that don't belong in the URL (http_scheme, verify, and basic auth
from the user and password) go to the driver as connect_args. The dialect is
saved with connections: never rename it.
"""
from __future__ import annotations

from app.connectors import kit


def url(v: kit.ConnView) -> str:
    # trino://user@host:port/catalog/schema; scheme, verify and auth are connect_args
    extras = {k: val for k, val in kit.options(v).items() if k not in ("http_scheme", "verify", "auth")}
    return f"trino://{kit.userinfo(v)}{kit.hostinfo(v, 8080)}{kit.database_path(v)}{kit.query(extras)}"


def connect_args(v: kit.ConnView) -> dict:
    extras = v.extras or {}
    args: dict = {}
    if extras.get("http_scheme"):
        args["http_scheme"] = extras["http_scheme"]
    if "verify" in extras:
        args["verify"] = str(extras["verify"]).strip().lower() not in ("false", "0", "no", "off")
    if v.username and v.password:
        try:
            from trino.auth import BasicAuthentication
            args["auth"] = BasicAuthentication(v.username, v.password)
            args.setdefault("http_scheme", "https")          # basic auth needs https
        except Exception:
            pass
    return args


def median(n):
    # Trino has no exact percentile aggregate
    from sqlglot import exp
    return exp.Anonymous(this="approx_percentile", expressions=[n.this, exp.Literal.number(0.5)])


EXPLORE = kit.ExploreHooks(
    timeout_set=lambda c, secs: c.exec_driver_sql(f"SET SESSION query_max_execution_time = '{secs}s'"),
    timeout_markers=("exceeded_time_limit", "exceeded maximum time limit"), median=median)


def register(api):
    api.register_connection_type(
        dialect="trino", label="Trino", kind="sql", url=url, connect_args=connect_args, requires=("trino",),
        hints={"host": "coordinator-host", "port": "8080", "database": "catalog/schema",
               "extra": "http_scheme=https (for TLS)", "password": ""},
        sqlglot="trino", ibis="trino", explore=EXPLORE)
