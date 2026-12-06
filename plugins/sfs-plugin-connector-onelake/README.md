# sfs-plugin-connector-onelake

Azure storage for Sidewinder Flow Studio: Microsoft Fabric **OneLake**
(Lakehouse) and **Azure Data Lake** (`adls`, built into SFS until 2.3). Both are
storage connection types for reading and writing files and Delta tables. The user guide is the
*OneLake* part of [docs/CAPABILITIES.md](../../docs/CAPABILITIES.md).

In the Docker images (`SFS_PLUGINS` default); on the desktop app, from the
Plugins menu. It is the reference **connector pack** (`[tool.sfs]` in
`pyproject.toml`: category, connection types, plugin API range).

## OneLake connection

| Field | Value |
|---|---|
| Workspace | name or id |
| Lakehouse | name or id |
| Client ID / Client secret | an Entra ID app registration (service principal) |
| Options | `tenant_id=<directory id>`; `endpoint=…` only for other clouds |

The service principal must be a member of the workspace, and the tenant
setting *Service principals can use Fabric APIs* must be on.

## Azure Data Lake connection

| Field | Value |
|---|---|
| Host | storage account name |
| Database | default container |
| Password | account key |
| Options | `sas_token=…`, or `tenant_id`, `client_id`, `client_secret` for a service principal |

## Tests

`pytest` here checks options, paths, the connection test and registration,
and writes and reads a Delta table through SFS's helpers against a local
folder standing in for the lakehouse. Nothing reaches Azure.
