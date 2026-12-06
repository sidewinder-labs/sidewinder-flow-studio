# Amazon Redshift connector

Connection type `redshift` for Sidewinder Flow Studio. Until SFS 2.3 it was
built in; it is now a free pack, installed from **Plugins → Find more
connectors** (or, on Docker, `SFS_INSTALL_PACKS=connector-redshift`).

| | |
|---|---|
| Driver | sqlalchemy-redshift with psycopg2 |
| fast_read | ConnectorX |
| Explore, pushdown | SQLGlot `redshift`, Ibis (PostgreSQL backend), statement timeout |

Saved connections and flows name the dialect `redshift`, so they keep working
once the pack is installed.

```bash
pip install -e ".[dev]" && pytest -q      # inside an SFS environment
```
