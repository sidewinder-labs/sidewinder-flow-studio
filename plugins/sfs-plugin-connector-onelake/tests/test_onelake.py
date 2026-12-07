"""OneLake connector: options, paths, registration, and a write/read round
trip through SFS's Delta helpers against a local folder standing in for the
lakehouse (no Azure account in tests)."""
from types import SimpleNamespace

import pandas as pd
import pytest

from sfs_plugin_connector_onelake import plugin as ol

GUID = "11111111-2222-3333-4444-555555555555"


def view(**kw):
    base = dict(host="Finance", port=None, database="Sales", username="client", password="secret",
                extras={"tenant_id": "tenant"})
    base.update(kw)
    return SimpleNamespace(**base)


def test_paths_name_or_id():
    assert ol.base_uri(view()) == "abfss://Finance@onelake.dfs.fabric.microsoft.com/Sales.Lakehouse"
    assert ol.base_uri(view(database=GUID, host=GUID)) == f"abfss://{GUID}@onelake.dfs.fabric.microsoft.com/{GUID}"
    assert ol.lakehouse_segment("Sales.Lakehouse") == "Sales.Lakehouse"
    with pytest.raises(ValueError, match="Lakehouse field"):
        ol.base_uri(view(database=""))


def test_storage_options_hand_the_principal_to_delta_rs():
    assert ol.storage_options(view()) == {"azure_tenant_id": "tenant", "azure_client_id": "client",
                                          "azure_client_secret": "secret", "use_fabric_endpoint": "true"}
    with pytest.raises(ValueError, match="tenant id"):
        ol.storage_options(view(extras={}))


def test_the_connection_test_explains_permissions(monkeypatch):
    import adlfs

    class FS:
        def __init__(self, **kw):
            assert kw["account_host"] == "onelake.blob.fabric.microsoft.com" and kw["tenant_id"] == "tenant"

        def ls(self, path, detail=False):
            assert path == "Finance/Sales.Lakehouse/Tables"
            return ["a", "b"]
    monkeypatch.setattr(adlfs, "AzureBlobFileSystem", FS)
    assert ol.test(view()) == {"ok": True, "error": None, "message": "Signed in; the lakehouse has 2 table folders."}

    class Denied(FS):
        def ls(self, path, detail=False):
            raise PermissionError("Server failed to authenticate the request (403)")
    monkeypatch.setattr(adlfs, "AzureBlobFileSystem", Denied)
    r = ol.test(view())
    assert r["ok"] is False and "member of the workspace" in r["error"]


def test_registers_as_a_storage_type_and_round_trips_delta(tmp_path, monkeypatch):
    pytest.importorskip("app.connectors", reason="needs the SFS backend installed")
    pytest.importorskip("deltalake")
    from app import connectors
    from app.engine import executor
    from app.engine.registry import RegistryAPI
    connectors.TYPES.pop("onelake", None)
    ol.register(RegistryAPI("pack:connector-onelake"))
    try:
        t = connectors.get("onelake")
        assert t.kind == "storage" and t.available()[0] and t.hints["labels"]["host"] == "Workspace"
        # The lakehouse root stands in for abfss://…: paths resolve exactly as they would on OneLake
        root = (tmp_path / "Sales.Lakehouse").as_uri()
        ctx = executor.build_exec_context({"lake": "onelake://Finance/Sales"}, {}, {"lake": {"x": "y"}}, {},
                                          {"lake": "onelake"}, {"lake": {"base_uri": root, "default_folder": "Tables"}})
        monkeypatch.setattr("app.connectors.delta.write", _local_write(tmp_path))
        days = ["2026-11-01", "2026-11-02"]
        df = pd.DataFrame({"dt": days, "v": [1, 2]})
        assert ctx["write_delta"](df, "loans", "lake") == 2
        assert ctx["fast_write"](df.iloc[:1].assign(v=9), "lake", "loans", replace_where={"dt": "2026-11-01"}) == 1
        from deltalake import DeltaTable
        monkeypatch.setattr(DeltaTable, "__init__", _local_open(DeltaTable.__init__))
        assert sorted(ctx["read_delta"]("loans", "lake")["v"]) == [2, 9]     # resolved under Tables/ too
        # The URI read_delta resolved (a file:// URI, so "/" on every OS);
        # taken before the check below opens the table itself by local path.
        assert seen_uris[-1].endswith("/Sales.Lakehouse/Tables/loans")
        table = DeltaTable(str(tmp_path / "Sales.Lakehouse" / "Tables" / "loans")).to_pandas().sort_values("dt")
        assert table["v"].tolist() == [9, 2]
        with pytest.raises(ValueError, match="storage connection"):
            ctx["get_engine"]("lake")
    finally:
        connectors.TYPES.pop("onelake", None)


seen_uris = []


def _local_write(tmp_path):
    """delta.write, minus the Azure options: the file:// root has no credentials."""
    from app.connectors import delta
    real = delta.write

    def write(df, uri, storage_options=None, **kw):
        seen_uris.append(uri)
        return real(df, uri, None, **kw)
    return write


def _local_open(real_init):
    def init(self, uri, *a, storage_options=None, **kw):
        seen_uris.append(uri)
        real_init(self, uri, *a, **kw)
    return init


def test_adls_registers_with_its_options():
    pytest.importorskip("app.connectors", reason="needs the SFS backend installed")
    from app import connectors
    from app.connectors import ConnView
    from app.engine.registry import RegistryAPI
    connectors._ensure()
    for d in ("onelake", "adls"):
        connectors.TYPES.pop(d, None)
    try:
        ol.register(RegistryAPI(source="pack:connector-onelake"))
        t = connectors.get("adls")
        v = ConnView(host="acct", database="c", password="key", extras={"sas_token": "s", "unused": "x"})
        assert t.kind == "storage" and t.url(v) == "adls://acct/c"
        assert t.storage_options(v) == {"account_name": "acct", "account_key": "key", "sas_token": "s"}
    finally:
        for d in ("onelake", "adls"):
            connectors.TYPES.pop(d, None)
