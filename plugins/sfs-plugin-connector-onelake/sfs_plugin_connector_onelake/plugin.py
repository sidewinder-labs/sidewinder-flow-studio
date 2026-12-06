"""Microsoft Fabric OneLake: a Lakehouse's Delta tables and files.

A storage connection type (kind="storage"): read_delta, write_delta and
fast_write work on it, with paths relative to the lakehouse:

    write_delta(df, "sales", "lakehouse")                  # Tables/sales
    write_delta(df, "sales", "lakehouse", replace_where={"dt": days})
    df = read_delta("sales", "lakehouse")
    df = read_delta("Files/raw/orders", "lakehouse")       # a Delta folder under Files

Sign-in is an Entra ID service principal, which must be a member of the
workspace, with the tenant setting "Service principals can use Fabric APIs"
on. The credentials go to delta-rs as they are (not a token), so it renews
its own token during a long load.

The dialect "onelake" is saved with connections: never rename it.
"""
from __future__ import annotations

import re

DEFAULT_ENDPOINT = "onelake.dfs.fabric.microsoft.com"
_GUID = re.compile(r"[0-9a-fA-F]{8}-([0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}")


def _extras(v) -> dict:
    return {k: val for k, val in (v.extras or {}).items() if val not in (None, "")}


def lakehouse_segment(name: str) -> str:
    """A lakehouse by id, or by name (OneLake paths name it 'Sales.Lakehouse')."""
    name = (name or "").strip().strip("/")
    if not name:
        raise ValueError("Name the lakehouse (or give its id) in the connection's Lakehouse field")
    if _GUID.fullmatch(name) or "." in name:
        return name
    return f"{name}.Lakehouse"


def base_uri(v) -> str:
    if not (v.host or "").strip():
        raise ValueError("Name the workspace (or give its id) in the connection's Workspace field")
    endpoint = _extras(v).get("endpoint") or DEFAULT_ENDPOINT
    return f"abfss://{v.host.strip()}@{endpoint}/{lakehouse_segment(v.database)}"


def storage_options(v) -> dict:
    """Credentials for delta-rs (and Polars' scan_delta)."""
    e = _extras(v)
    missing = [what for what, val in (("the tenant id (tenant_id=… in the options)", e.get("tenant_id")),
                                      ("the client id (User)", v.username), ("the client secret (Password)", v.password))
               if not val]
    if missing:
        raise ValueError("OneLake needs " + ", ".join(missing))
    opts = {"azure_tenant_id": e["tenant_id"], "azure_client_id": v.username, "azure_client_secret": v.password,
            "use_fabric_endpoint": "true"}
    if e.get("endpoint"):
        opts["azure_storage_endpoint"] = "https://" + e["endpoint"].split("://")[-1]
    return opts


def write_options(v) -> dict:
    """Where relative paths resolve: the lakehouse root, Delta tables under Tables/."""
    return {"base_uri": base_uri(v), "default_folder": "Tables"}


def url(v) -> str:
    return f"onelake://{v.host or ''}/{v.database or ''}"


def test(v) -> dict:
    """Sign in and list the lakehouse's tables."""
    try:
        import adlfs
    except ImportError:
        return {"ok": False, "error": "The OneLake connector needs adlfs, which isn't installed."}
    try:
        e = _extras(v)
        opts = storage_options(v)
        endpoint = (e.get("endpoint") or DEFAULT_ENDPOINT).replace(".dfs.", ".blob.")
        fs = adlfs.AzureBlobFileSystem(account_name="onelake", account_host=endpoint, tenant_id=opts["azure_tenant_id"],
                                       client_id=opts["azure_client_id"], client_secret=opts["azure_client_secret"])
        tables = fs.ls(f"{v.host.strip()}/{lakehouse_segment(v.database)}/Tables", detail=False)
        n = len(tables)
        return {"ok": True, "error": None,
                "message": f"Signed in; the lakehouse has {n} table folder{'' if n == 1 else 's'}."}
    except Exception as exc:
        msg = str(exc)
        hint = (" Check that the service principal is a member of the workspace and that the tenant setting "
                "'Service principals can use Fabric APIs' is on." if any(w in msg for w in ("403", "Forbidden", "401"))
                else "")
        return {"ok": False, "error": msg.splitlines()[0][:400] + hint}


HINTS = {
    "host": "workspace name or id", "database": "lakehouse name or id",
    "username": "client id (app registration)", "password": "client secret",
    "extra": "tenant_id=<directory id>  (endpoint=… only for other clouds)",
    "labels": {"host": "Workspace", "database": "Lakehouse", "username": "Client ID", "password": "Client secret"},
    "hide": ["port"],
}


def register(api):
    api.register_connection_type(
        dialect="onelake", label="Microsoft OneLake (Fabric Lakehouse)", kind="storage",
        description="Delta tables in a Fabric Lakehouse: read_delta / write_delta / fast_write with paths "
                    "relative to the lakehouse (a bare name is under Tables/).",
        url=url, storage_options=storage_options, write_options=write_options, test=test,
        requires=("deltalake",), hints=HINTS)
    from sfs_plugin_connector_onelake import adls        # Azure Data Lake, built into SFS before 2.3
    adls.register(api)
