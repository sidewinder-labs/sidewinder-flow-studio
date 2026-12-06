"""Databricks SQL warehouses: connection type `databricks`.

Host is the workspace host, the password an access token; http_path is
required, catalog and schema optional. The dialect is saved with
connections: never rename it.
"""
from __future__ import annotations

from app.connectors import kit


def url(v: kit.ConnView) -> str:
    extras = kit.options(v)
    params = {k: extras.pop(k) for k in ("http_path", "catalog", "schema") if extras.get(k)}
    params.update(extras)
    return f"databricks://token:{v.password or ''}@{v.host}{kit.query(params)}"


def register(api):
    api.register_connection_type(
        dialect="databricks", label="Databricks", kind="sql", url=url, requires=("databricks.sqlalchemy",),
        hints={"host": "dbc-xxxx.cloud.databricks.com", "port": "", "database": "",
               "extra": "http_path=/sql/1.0/warehouses/xxx&catalog=main&schema=default", "password": "access token"},
        sqlglot="databricks", ibis="databricks")
