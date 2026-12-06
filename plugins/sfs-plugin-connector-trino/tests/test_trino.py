"""Trino connector: registration, URL and hooks (no server needed)."""
import pytest

from app import connectors
from app.connectors import ConnView
from app.engine import registry

from sfs_plugin_connector_trino import plugin


@pytest.fixture(scope="module")
def spec():
    connectors._ensure()
    connectors.TYPES.pop("trino", None)
    plugin.register(registry.RegistryAPI(source="pack:connector-trino"))
    yield connectors.get("trino")
    connectors.TYPES.pop("trino", None)


def test_registers_through_the_plugin_api(spec):
    assert spec.kind == "sql" and spec.source == "pack:connector-trino"


def test_url_leaves_connect_args_out(spec):
    v = ConnView(host="h", database="hive/default", username="u", extras={"http_scheme": "https", "verify": "false"})
    assert spec.url(v) == "trino://u@h:8080/hive/default"
    assert plugin.connect_args(v) == {"http_scheme": "https", "verify": False}


def test_hooks(spec):
    assert spec.sqlglot == "trino" and spec.ibis == "trino" and spec.connectorx is None
    assert "exceeded_time_limit" in spec.explore.timeout_markers
