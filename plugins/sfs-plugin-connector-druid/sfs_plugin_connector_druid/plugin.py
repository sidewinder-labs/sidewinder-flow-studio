"""Apache Druid: connection type `druid`, SQL through the broker or router.

The dialect is saved with connections: never rename it.
"""
from __future__ import annotations

from app.connectors import kit


def register(api):
    api.register_connection_type(
        dialect="druid", label="Apache Druid", kind="sql", url=kit.generic("druid"), requires=("pydruid",),
        hints={"host": "broker-host", "port": "8082", "database": "druid/v2/sql", "extra": "", "password": ""},
        sqlglot="druid")
