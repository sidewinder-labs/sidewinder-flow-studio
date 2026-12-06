# Apache Druid connector

Connection type `druid` for Sidewinder Flow Studio. Until SFS 2.3 it was
built in; it is now a free pack, installed from **Plugins → Find more
connectors** (or, on Docker, `SFS_INSTALL_PACKS=connector-druid`).

| | |
|---|---|
| Driver | pydruid (SQL over the broker) |
| Explore, pushdown | SQLGlot `druid` |

Host is the broker (or router), port 8082 (8888 for the router); the database is `druid/v2/sql`.

Saved connections and flows name the dialect `druid`, so they keep working
once the pack is installed.

```bash
pip install -e ".[dev]" && pytest -q      # inside an SFS environment
```
