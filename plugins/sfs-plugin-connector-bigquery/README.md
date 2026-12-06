# BigQuery connector

Connection type `bigquery` for Sidewinder Flow Studio. Until SFS 2.3 it was
built in; it is now a free pack, installed from **Plugins → Find more
connectors** (or, on Docker, `SFS_INSTALL_PACKS=connector-bigquery`).

| | |
|---|---|
| Driver | sqlalchemy-bigquery |
| Explore, pushdown | SQLGlot `bigquery`, Ibis |

Host is the GCP project, database the dataset, and `credentials_path=` points at a service-account key file.

Saved connections and flows name the dialect `bigquery`, so they keep working
once the pack is installed.

```bash
pip install -e ".[dev]" && pytest -q      # inside an SFS environment
```
