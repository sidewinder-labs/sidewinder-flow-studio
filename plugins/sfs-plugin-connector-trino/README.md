# Trino connector

Connection type `trino` for Sidewinder Flow Studio. Until SFS 2.3 it was
built in; it is now a free pack, installed from **Plugins → Find more
connectors** (or, on Docker, `SFS_INSTALL_PACKS=connector-trino`).

| | |
|---|---|
| Driver | trino (Python client) |
| Explore, pushdown | SQLGlot `trino`, Ibis, approximate median, session timeout |

With a user and a password, SFS signs in with basic authentication over HTTPS. Options: `http_scheme=https`, `verify=false` for a self-signed certificate.

Saved connections and flows name the dialect `trino`, so they keep working
once the pack is installed.

```bash
pip install -e ".[dev]" && pytest -q      # inside an SFS environment
```
