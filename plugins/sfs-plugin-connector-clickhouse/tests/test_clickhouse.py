"""ClickHouse connector: registration, URL and hooks (no server needed)."""
import pytest

from app import connectors
from app.connectors import ConnView
from app.engine import registry

from sfs_plugin_connector_clickhouse import plugin


@pytest.fixture(scope="module")
def spec():
    connectors._ensure()
    connectors.TYPES.pop("clickhouse", None)
    plugin.register(registry.RegistryAPI(source="pack:connector-clickhouse"))
    yield connectors.get("clickhouse")
    connectors.TYPES.pop("clickhouse", None)


def test_registers_through_the_plugin_api(spec):
    assert spec.kind == "sql" and spec.source == "pack:connector-clickhouse"


def test_url(spec):
    v = ConnView(host="h", port=None, database="db", username="u", password="p@ss")
    assert spec.url(v) == "clickhouse+http://u:p%40ss@h:8123/db"
    assert spec.url(ConnView(host="h", extras={"protocol": "https"})) == "clickhouse+http://h:8443/default?protocol=https"


@pytest.mark.parametrize("t,want", [
    ("int64", "Nullable(Int64)"), ("float64", "Nullable(Float64)"), ("string", "Nullable(String)"),
    ("bool_", "Nullable(Bool)"), ("date32", "Nullable(Date32)")])
def test_column_types(t, want):
    import pyarrow as pa
    assert plugin.column_type(getattr(pa, t)()) == want


def test_ident_quotes_and_escapes():
    assert plugin.ident("default", "nyc") == "`default`.`nyc`"
    assert plugin.ident(None, "a`b") == "`a``b`"


def test_hooks(spec):
    assert spec.sqlglot == "clickhouse" and spec.ibis == "clickhouse"
    assert spec.arrow_reader is plugin.ClickHouseArrow and spec.bulk_write is plugin.bulk_write
    assert spec.explore.timeout_query("SELECT 1", 30).endswith("SETTINGS max_execution_time = 30")
    assert spec.explore.array_results
