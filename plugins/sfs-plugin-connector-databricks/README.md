# Databricks connector

Connection type `databricks` for Sidewinder Flow Studio. Until SFS 2.3 it was
built in; it is now a free pack, installed from **Plugins → Find more
connectors** (or, on Docker, `SFS_INSTALL_PACKS=connector-databricks`).

| | |
|---|---|
| Driver | databricks-sql-connector |
| Explore, pushdown | SQLGlot `databricks`, Ibis |

Host is the workspace host and the password an access token; options `http_path=` (required), `catalog=`, `schema=`.

Saved connections and flows name the dialect `databricks`, so they keep working
once the pack is installed.

```bash
pip install -e ".[dev]" && pytest -q      # inside an SFS environment
```
