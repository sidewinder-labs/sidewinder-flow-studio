"""Databricks connector: registration, URL and hooks (no server needed)."""
import pytest

from app import connectors
from app.connectors import ConnView
from app.engine import registry

from sfs_plugin_connector_databricks import plugin


@pytest.fixture(scope="module")
def spec():
    connectors._ensure()
    connectors.TYPES.pop("databricks", None)
    plugin.register(registry.RegistryAPI(source="pack:connector-databricks"))
    yield connectors.get("databricks")
    connectors.TYPES.pop("databricks", None)


def test_registers_through_the_plugin_api(spec):
    assert spec.kind == "sql" and spec.source == "pack:connector-databricks"


def test_url(spec):
    v = ConnView(host="dbc", password="tok", extras={"http_path": "/sql/1", "catalog": "main"})
    assert spec.url(v) == "databricks://token:tok@dbc?http_path=%2Fsql%2F1&catalog=main"
