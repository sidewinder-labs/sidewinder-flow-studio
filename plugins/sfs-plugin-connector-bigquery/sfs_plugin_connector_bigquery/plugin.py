"""Google BigQuery: connection type `bigquery`.

Host is the project, database the dataset; credentials_path names a
service-account key file. The dialect is saved with connections: never
rename it.
"""
from __future__ import annotations

from app.connectors import kit


def url(v: kit.ConnView) -> str:
    # bigquery://project/dataset?credentials_path=/path/key.json
    extras = kit.options(v)
    params = {"credentials_path": extras.pop("credentials_path")} if extras.get("credentials_path") else {}
    params.update(extras)
    return f"bigquery://{v.host}{kit.database_path(v)}{kit.query(params)}"


def register(api):
    api.register_connection_type(
        dialect="bigquery", label="BigQuery", kind="sql", url=url, requires=("sqlalchemy_bigquery",),
        hints={"host": "gcp-project-id", "port": "", "database": "dataset",
               "extra": "credentials_path=/path/service-account.json", "password": ""},
        sqlglot="bigquery", ibis="bigquery")
