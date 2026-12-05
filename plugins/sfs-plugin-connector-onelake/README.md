# sfs-plugin-connector-onelake

Microsoft Fabric **OneLake** (Lakehouse) for Sidewinder Flow Studio: a storage
connection type for reading and writing Delta tables. The user guide is the
*OneLake* part of [docs/CAPABILITIES.md](../../docs/CAPABILITIES.md).

In the Docker images (`SFS_PLUGINS` default); on the desktop app, from the
Plugins menu. It is the reference **connector pack** (`[tool.sfs]` in
`pyproject.toml`: category, connection types, plugin API range).

## Connection

| Field | Value |
|---|---|
| Workspace | name or id |
| Lakehouse | name or id |
| Client ID / Client secret | an Entra ID app registration (service principal) |
| Options | `tenant_id=<directory id>`; `endpoint=…` only for other clouds |

The service principal must be a member of the workspace, and the tenant
setting *Service principals can use Fabric APIs* must be on.

## Tests

`pytest` here checks options, paths, the connection test and registration,
and writes and reads a Delta table through SFS's helpers against a local
folder standing in for the lakehouse. Nothing reaches Azure.
