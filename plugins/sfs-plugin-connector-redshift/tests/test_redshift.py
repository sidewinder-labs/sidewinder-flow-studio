"""Amazon Redshift connector: registration, URL and hooks (no server needed)."""
import pytest

from app import connectors
from app.connectors import ConnView
from app.engine import registry

from sfs_plugin_connector_redshift import plugin


@pytest.fixture(scope="module")
def spec():
    connectors._ensure()
    connectors.TYPES.pop("redshift", None)
    plugin.register(registry.RegistryAPI(source="pack:connector-redshift"))
    yield connectors.get("redshift")
    connectors.TYPES.pop("redshift", None)


def test_registers_through_the_plugin_api(spec):
    assert spec.kind == "sql" and spec.source == "pack:connector-redshift"


def test_url(spec):
    assert spec.url(ConnView(host="c", database="dev", username="u")) == "redshift+psycopg2://u@c:5439/dev"
    assert spec.connectorx == "redshift" and spec.ibis == "postgres"
