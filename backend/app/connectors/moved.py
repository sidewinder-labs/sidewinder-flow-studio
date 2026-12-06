"""Connection types that were built into SFS before 2.3 and are now packs.

Saved connections and flows still name these dialects. This table says which
official pack brings each one, so SFS can install it on the first start after
an upgrade (app.packs.migrate) and name it when the catalog can't be reached.
It only ever grows: a type that moves out of the core is added here, and the
catalog's `provides` covers every type that was never built in.
"""
from __future__ import annotations

MOVED: dict[str, tuple[str, str]] = {          # dialect: (pack id, what to call it)
    "clickhouse": ("connector-clickhouse", "ClickHouse"),
    "trino": ("connector-trino", "Trino"),
    "oracle": ("connector-oracle", "Oracle"),
    "druid": ("connector-druid", "Apache Druid"),
    "snowflake": ("connector-snowflake", "Snowflake"),
    "bigquery": ("connector-bigquery", "BigQuery"),
    "redshift": ("connector-redshift", "Amazon Redshift"),
    "databricks": ("connector-databricks", "Databricks"),
    "adls": ("connector-onelake", "Azure Data Lake"),
}


def pack_for(dialect: str | None) -> str | None:
    hit = MOVED.get(dialect or "")
    return hit[0] if hit else None
