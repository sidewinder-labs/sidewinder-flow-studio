# ClickHouse connector

Connection type `clickhouse` for Sidewinder Flow Studio. Until SFS 2.3 it was
built in; it is now a free pack, installed from **Plugins → Find more
connectors** (or, on Docker, `SFS_INSTALL_PACKS=connector-clickhouse`).

| | |
|---|---|
| Driver | clickhouse-sqlalchemy over HTTP (8123, or 8443 with `protocol=https`) |
| fast_read | ClickHouse's own ArrowStream output, slices in parallel |
| fast_write | ArrowStream insert; a missing table is created (MergeTree) |
| Explore, pushdown | SQLGlot `clickhouse`, Ibis, exact median, server-side timeout |

Saved connections and flows name the dialect `clickhouse`, so they keep working
once the pack is installed.

```bash
pip install -e ".[dev]" && pytest -q      # inside an SFS environment
```
