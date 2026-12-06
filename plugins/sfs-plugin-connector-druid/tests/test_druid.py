"""Apache Druid connector: registration, URL and hooks (no server needed)."""
import pytest

from app import connectors
from app.connectors import ConnView
from app.engine import registry

from sfs_plugin_connector_druid import plugin


@pytest.fixture(scope="module")
def spec():
    connectors._ensure()
    connectors.TYPES.pop("druid", None)
    plugin.register(registry.RegistryAPI(source="pack:connector-druid"))
    yield connectors.get("druid")
    connectors.TYPES.pop("druid", None)


def test_registers_through_the_plugin_api(spec):
    assert spec.kind == "sql" and spec.source == "pack:connector-druid"


def test_url(spec):
    assert spec.url(ConnView(host="b", port=8082, database="druid/v2/sql")) == "druid://b:8082/druid/v2/sql"
    assert spec.sqlglot == "druid"
