# Snowflake connector

Connection type `snowflake` for Sidewinder Flow Studio. Until SFS 2.3 it was
built in; it is now a free pack, installed from **Plugins → Find more
connectors** (or, on Docker, `SFS_INSTALL_PACKS=connector-snowflake`).

| | |
|---|---|
| Driver | snowflake-sqlalchemy and the Snowflake connector |
| Explore, pushdown | SQLGlot `snowflake`, Ibis, statement timeout |

Host is the account (`xy12345.eu-central-1`), database `DB/SCHEMA`, options `warehouse=…&role=…`.

Saved connections and flows name the dialect `snowflake`, so they keep working
once the pack is installed.

```bash
pip install -e ".[dev]" && pytest -q      # inside an SFS environment
```
