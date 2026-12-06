"""Oracle connector: registration, URL and hooks (no server needed)."""
import pytest

from app import connectors
from app.connectors import ConnView
from app.engine import registry

from sfs_plugin_connector_oracle import plugin


@pytest.fixture(scope="module")
def spec():
    connectors._ensure()
    connectors.TYPES.pop("oracle", None)
    plugin.register(registry.RegistryAPI(source="pack:connector-oracle"))
    yield connectors.get("oracle")
    connectors.TYPES.pop("oracle", None)


def test_registers_through_the_plugin_api(spec):
    assert spec.kind == "sql" and spec.source == "pack:connector-oracle"


def test_url(spec):
    v = ConnView(host="h", database="db", username="u", password="p@ss")
    assert spec.url(v) == "oracle+oracledb://u:p%40ss@h:1521/?service_name=db"


def test_hooks(spec):
    assert spec.sqlglot == "oracle" and spec.connectorx == "oracle" and spec.bulk_name == "array binding"
