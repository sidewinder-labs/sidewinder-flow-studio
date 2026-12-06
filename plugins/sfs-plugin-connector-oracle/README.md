# Oracle connector

Connection type `oracle` for Sidewinder Flow Studio. Until SFS 2.3 it was
built in; it is now a free pack, installed from **Plugins → Find more
connectors** (or, on Docker, `SFS_INSTALL_PACKS=connector-oracle`).

| | |
|---|---|
| Driver | python-oracledb in thin mode (no Oracle client needed) |
| fast_read | ConnectorX |
| fast_write | array binding |
| Explore, pushdown | SQLGlot `oracle`, Ibis |

The connection's *database* is the service name.

Saved connections and flows name the dialect `oracle`, so they keep working
once the pack is installed.

```bash
pip install -e ".[dev]" && pytest -q      # inside an SFS environment
```
