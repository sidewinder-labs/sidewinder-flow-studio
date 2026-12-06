"""Snowflake connector: registration, URL and hooks (no server needed)."""
import pytest

from app import connectors
from app.connectors import ConnView
from app.engine import registry

from sfs_plugin_connector_snowflake import plugin


@pytest.fixture(scope="module")
def spec():
    connectors._ensure()
    connectors.TYPES.pop("snowflake", None)
    plugin.register(registry.RegistryAPI(source="pack:connector-snowflake"))
    yield connectors.get("snowflake")
    connectors.TYPES.pop("snowflake", None)


def test_registers_through_the_plugin_api(spec):
    assert spec.kind == "sql" and spec.source == "pack:connector-snowflake"


def test_url(spec):
    v = ConnView(host="acct", database="DB/PUBLIC", username="u", password="p", extras={"warehouse": "WH", "role": "R"})
    assert spec.url(v) == "snowflake://u:p@acct/DB/PUBLIC?warehouse=WH&role=R"
    assert spec.sqlglot == "snowflake"
