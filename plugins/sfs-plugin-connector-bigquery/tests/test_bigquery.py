"""BigQuery connector: registration, URL and hooks (no server needed)."""
import pytest

from app import connectors
from app.connectors import ConnView
from app.engine import registry

from sfs_plugin_connector_bigquery import plugin


@pytest.fixture(scope="module")
def spec():
    connectors._ensure()
    connectors.TYPES.pop("bigquery", None)
    plugin.register(registry.RegistryAPI(source="pack:connector-bigquery"))
    yield connectors.get("bigquery")
    connectors.TYPES.pop("bigquery", None)


def test_registers_through_the_plugin_api(spec):
    assert spec.kind == "sql" and spec.source == "pack:connector-bigquery"


def test_url(spec):
    v = ConnView(host="proj", database="ds", extras={"credentials_path": "/k.json"})
    assert spec.url(v) == "bigquery://proj/ds?credentials_path=%2Fk.json"
