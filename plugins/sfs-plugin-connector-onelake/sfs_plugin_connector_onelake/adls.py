"""Azure Data Lake Storage (Blob / Gen2): connection type `adls`.

Built into SFS until 2.3; it lives here with OneLake because both are Azure
storage through adlfs. Storage, not SQL: get_storage(), read_delta() and
fast_write() work on it.

host = storage account, password = account key, database = default
container; options may hold sas_token, or tenant_id / client_id /
client_secret for a service principal. The dialect is saved with
connections: never rename it.
"""
from __future__ import annotations


def url(v) -> str:
    return f"adls://{v.host}/{v.database or ''}"


def storage_options(v) -> dict:
    opts: dict = {"account_name": v.host}
    if v.password:
        opts["account_key"] = v.password
    for k in ("sas_token", "tenant_id", "client_id", "client_secret"):
        if (v.extras or {}).get(k):
            opts[k] = v.extras[k]
    return opts


def write_options(v) -> dict:
    return {"account": v.host, "container": v.database}


def test(v) -> dict:
    try:
        import adlfs
    except ImportError:
        return {"ok": False, "error": "The Azure connector needs adlfs, which isn't installed."}
    try:
        adlfs.AzureBlobFileSystem(**storage_options(v)).ls(v.database or "")
        return {"ok": True, "error": None}
    except Exception as e:
        return {"ok": False, "error": str(e)}


HINTS = {"host": "storageaccountname", "port": "", "database": "container",
         "extra": "sas_token=... or client_id/client_secret/tenant_id", "password": "account key"}


def register(api):
    api.register_connection_type(
        dialect="adls", label="Azure Data Lake", kind="storage", url=url, storage_options=storage_options,
        write_options=write_options, test=test, requires=("adlfs",), hints=HINTS,
        description="Storage, not SQL: read and write files and Delta tables with get_storage(), "
                    "read_delta() and fast_write().")
