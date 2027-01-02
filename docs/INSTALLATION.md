# Sidewinder Flow Studio (SFS) — Installation Guide

SFS is installed one of two ways:

1. **Desktop app** — one person on one computer. An installer for Windows and Linux; no Docker, Python or terminal.
2. **Docker** — servers and teams. Either a **single container**, or **two to three containers** (backend, frontend and the optional report viewer).

Both are built and tested for every release. They share the same project format, so you can move work between them with export and import.

---

## Desktop app

Download the installer from [sidewinderlabs.dev/download](https://sidewinderlabs.dev/download/) and run it. The app starts its own backend, keeps your data in your user folder, and updates itself.

- **Data** lives in the OS app-data folder (Linux: `~/.local/share/dev.sidewinderlabs.flowstudio/`, Windows: `%APPDATA%\dev.sidewinderlabs.flowstudio\`). About (click the FS logo) → *Where is my data* opens it.
- **Back up `secret.key`** in that folder: it encrypts your saved connection passwords.
- **Drivers built in**: PostgreSQL, MySQL/MariaDB (and StarRocks, Doris), SQL Server and SQLite. ClickHouse, Trino, Oracle, Druid, Snowflake, BigQuery, Redshift, Databricks and Azure (OneLake, Data Lake) are free connector packs: **Plugins → Find more connectors**, or *Install from file* on a machine without internet. Delta and Iceberg in node code need Docker.
- **Plugins built in**: curve fitting, IBM Planning Analytics (TM1), Power BI refresh.
- **Settings** (the optional variables listed under [Settings](#settings)) go in a `.env` file in the data folder.
- A database on your own computer is at `localhost`.

Windows may show a SmartScreen warning while code signing is being set up: *More info → Run anyway*. See the [code signing policy](https://sidewinderlabs.dev/code-signing/). More detail: [desktop/README.md](../desktop/README.md).

---

## Docker

**Needs:** Docker 24+ and Docker Compose v2. To use the UI, a browser from 2023 or later: Chrome or Edge 111+, Firefox 128+, Safari 16.4+.

**Generate a SECRET_KEY** (it encrypts stored connection passwords and API keys):

```bash
docker run --rm python:3.14-slim sh -c "pip -q install cryptography && python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'"
```

(`make gen-key` runs the same.) Copy the output, a ~44-character string ending in `=`. Keep it stable: if you change it later, previously saved connection passwords can no longer be decrypted.

### Single container

One image runs the backend and serves the built frontend from the same port. Good for a personal server or a quick trial. The report viewer is not included; use the multi-container setup if you need it.

```bash
git clone https://github.com/sidewinder-labs/sidewinder-flow-studio.git
cd sidewinder-flow-studio
cp .env.docker .env          # then set SECRET_KEY in .env
docker compose -f docker-compose.single.yml up --build -d
# → http://localhost:8000
```

Stop it with `docker compose -f docker-compose.single.yml down`.

### Multi-container (2–3 containers)

- **backend** — FastAPI and the engines (internal, not exposed directly)
- **frontend** — nginx serving the UI and proxying `/api` and `/ws` to the backend (exposed on `:8080`)
- **reports** — the Streamlit report viewer (optional; starts only with a profile flag)

They share a Docker volume, so the reports container reads what the backend writes (read-only: the backend is the single writer).

```bash
cp .env.docker .env          # set SECRET_KEY; optionally FRONTEND_PORT (default 8080)
docker compose up --build -d
# → http://localhost:8080
```

To add the report viewer:

```bash
docker compose --profile reports up --build -d
# → UI on http://localhost:8080, reports on http://localhost:8501
```

SFS links to the viewer (the **Reports** button, **Open report** on a Report
node) at the address the browser used for SFS, on `REPORTS_PORT` (8501): a
server reached as `http://box:8080` links to `http://box:8501`. Behind a
reverse proxy, set `REPORTS_URL` to the address browsers open. The viewer
links back to SFS the same way (`SFS_PUBLIC_URL`, else the same host on
`FRONTEND_PORT`).

Report code runs against the viewer's Streamlit version, which moves with SFS
releases (shown at the bottom of the viewer's sidebar). After an update that
moves Streamlit, check your reports:

```bash
docker compose --profile reports run --rm reports python check_reports.py
```

It renders every report and lists the ones that fail or use something
Streamlit has deprecated or removed (`--json` for a machine-readable list,
`--strict` to fail on deprecations too). Reports that read SFS data with
`sfs.read` need a sign-in to do that headless: create an API token in
**Meta → Settings → Sign-in** and pass it as `-e SFS_API_TOKEN=…`. The viewer's
**Problems** page runs the same check from the browser.

`make docker`, `make docker-down`, `make docker-logs` and `make docker-single` do the same.

### Data

- Everything persistent (projects, frame cache, metadata database, reports) lives in the `flow_data` named volume, so it survives restarts and rebuilds. To use a host directory instead, uncomment the `driver_opts` bind block at the bottom of `docker-compose.yml` and point `device:` at your path.
- The metadata database is SQLite in the volume by default. For more than one user, set `METADATA_DB_URL` in `.env` to a PostgreSQL URL (see `.env.docker`).
- **On Linux**, a database running on the host machine is at `host.docker.internal` (the compose files map it), not `localhost`.
- Files you read in node code must be inside the container: mount a host folder (for example at `/data/imports`) in `docker-compose.yml`.

### Signing in

The server edition (Docker, or the backend run by hand) asks for a password: node code runs on the server, so an open SFS on a network would let anyone who reaches it run code there and use every stored credential. There is no default password.

**Set it** in one of three ways:

- **In the browser, on first start.** SFS prints a one-time setup code to its log; the first page asks for it and the new password. In Docker: `docker compose logs backend`. The code changes at every start until a password is set, so whoever reaches the page first can't claim it.
- **From the environment:** `SFS_PASSWORD=…` in `.env`. It then wins at every start and can't be changed in the app.
- **On the server:** `docker compose exec -it backend python -m app.auth set-password` (outside Docker, `python -m app.auth set-password` in `backend/`).

**Forgot it?** The same `set-password` command resets it and signs every browser out. `python -m app.auth sign-out-all` and `python -m app.auth revoke-tokens` end all sessions or revoke all API tokens.

**In the app** (**Meta → Settings → Security**): sign out, change the password (other browsers must sign in again), and create **API tokens** for scripts and CI. A token is shown once; send it as `Authorization: Bearer <token>`:

```bash
curl -H "Authorization: Bearer sfs_…" http://localhost:8080/api/projects/
```

**What's protected:** every API call, the run-event WebSocket, Explore queries and the reports viewer (it checks the same sign-in). Sessions end after 12 hours without use (**Meta → Settings → Sign-in**) and after 30 days at most. After 5 wrong passwords, each further attempt waits longer, up to 15 minutes. Requests sent from other websites are refused.

**Use HTTPS beyond localhost.** Over plain HTTP the password can be read on the network. Put SFS behind a reverse proxy that terminates TLS, such as Caddy (`sfs.example.com { reverse_proxy localhost:8080 }`) or Traefik. SFS marks its cookie Secure when the proxy says the browser used HTTPS (`X-Forwarded-Proto`). If the proxy changes the `Host` header, add the address users open to `CORS_ORIGINS`, or SFS refuses their changes as coming from another site.

**Accounts and roles.** In the community edition everyone shares one password and can do everything. Accounts for each person, roles, per-project access and an audit log come with SFS Enterprise; where they're in use, a lost administrator password is reset with `python -m app.auth set-password --user <email>`.

**Turning it off.** `SFS_AUTH=none` removes sign-in. Only do this when something in front of SFS already signs people in (an SSO proxy, a VPN-only host). The desktop app has no sign-in by default: it listens on 127.0.0.1 only.

### Choosing drivers

Connectors come from two build settings in `.env`:

- **`SFS_PLUGINS`**: the plugins built into the image. Its default, `curvefit,tm1,powerbi`, has no connector packs: since 2.5 a saved connection installs its pack from the catalog on the first start, into the data volume, where it survives image upgrades. To build packs in, for a server without internet, name them (`connector-clickhouse`, …) or add `connectors`, which stands for every one: ClickHouse, Trino, Oracle, Druid, Snowflake, BigQuery, Redshift, Databricks and Azure (OneLake, Data Lake).
- **`SFS_EXTRAS`**: drivers for the built-in types and optional engines. Its default, `all-connectors,pushdown`, covers everything below.

For example, an image with two connector packs built in and only the extras it needs:

```ini
SFS_PLUGINS=curvefit,connector-clickhouse,connector-trino
SFS_EXTRAS=mysql,fastread,pushdown
```

| Extra | Adds |
|---|---|
| `mssql` | SQL Server (`pyodbc`; also needs the OS-level Microsoft ODBC Driver 18) |
| `mysql` | MySQL, StarRocks, Doris |
| `deltalake`, `iceberg` | `read_delta()` / `read_iceberg()` in node code |
| `fastread` | ConnectorX, the fastest path for `fast_read` and the Database read node |
| `pushdown` | the SQL ⚡ and Ibis ⚡ engines |
| `all-connectors` | every extra above except `pushdown` |

| Connector pack | Connection type |
|---|---|
| `connector-clickhouse` | ClickHouse |
| `connector-trino` | Trino |
| `connector-oracle` | Oracle (thin mode; no Oracle client needed) |
| `connector-druid` | Apache Druid |
| `connector-snowflake` | Snowflake |
| `connector-bigquery` | BigQuery |
| `connector-redshift` | Amazon Redshift |
| `connector-databricks` | Databricks SQL |
| `connector-onelake` | Azure Data Lake and Microsoft OneLake |

PostgreSQL and SQLite work without an extra. The build log prints each connection type the image has and whether its driver imports:

```
SFS drivers: 22/22 ok: postgresql mysql sqlite mssql ... clickhouse trino ... ibis | missing: -
```

Then rebuild: `docker compose up --build -d` (or `docker compose -f docker-compose.single.yml up --build -d`).

### Settings

Change settings in the app: **Meta → Settings**. No config file to find or edit.

| Group | Settings |
|---|---|
| Memory & performance | Memory budget, DuckDB memory limit and spill folder, Polars threads, `fast_write` batch size, parallel branches |
| Explore | Rows per chart query, query time limit |
| Sign-in | Sign out after idle (hours) |
| Failure alerts | Slack webhook, SMTP server, port, user, password, sender |

Most apply at once. A setting marked **restart** (Polars threads) shows a **Restart now** button after saving; in Docker and the desktop app SFS restarts itself in a few seconds. Values are kept in the data folder (`settings.json`), so they survive updates and come along in a backup; the Slack webhook and SMTP password are encrypted like connection passwords and never shown again. AI providers are set in **Meta → AI**.

**Memory budget.** When SFS uses more memory than this, running flows are stopped with a message in the run history, instead of the machine running out of memory. The default is 80% of the machine's memory (or of the container's limit). A smaller machine can lower it, a large server can raise it; `off` turns it off. DuckDB nodes get half the budget by default and spill to disk beyond it.

**Managed deployments.** Every setting can also be set as an environment variable of the same name (`SFS_MEMORY_BUDGET`, `SFS_DUCKDB_MEMORY_LIMIT`, `SFS_DUCKDB_TEMP_DIR`, `POLARS_MAX_THREADS`, `SFS_WRITE_CHUNK_ROWS`, `SFS_PARALLEL_BRANCHES`, `EXPLORE_ROW_CAP`, `EXPLORE_TIMEOUT_S`, `SFS_SESSION_IDLE_HOURS`, `SLACK_WEBHOOK_URL`, `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM`): in Docker in the `backend` service's `environment:` block, in the desktop app in the data folder's `.env`. An environment variable wins and shows as locked in the app.

Deployment settings stay in the environment, because SFS needs them to start: data folders, `METADATA_DB_URL`, `SECRET_KEY`, `SFS_PLUGIN_VENVS_DIR`, and sign-in's `SFS_PASSWORD` and `SFS_AUTH`.

**A hard memory cap.** The budget is checked four times a second, so a sudden huge allocation can overshoot it. To make sure SFS can never take the whole machine, also give the container a limit in `docker-compose.yml` (`mem_limit: 24g` under `backend`); the budget then works within it.

---

## Plugins

Plugins add engines, connection types, chart templates and examples. More come from the **Plugins** menu (puzzle icon, top bar): official, signed packs from the Sidewinder Labs catalog that install on the desktop app and on Docker without rebuilding anything. The rest of this section is about building plugins into a Docker image yourself. **Curve fitting**, **IBM Planning Analytics (TM1)** and **Power BI refresh** are included in the desktop app and the Docker images; the **connector packs** (ClickHouse, Trino, Oracle and the rest) in the Docker images (on the desktop app, from the Plugins menu).

**Packs without clicks (Docker).** Two variables install packs at every start, kept in the data volume so they survive image upgrades:

```bash
SFS_INSTALL_PACKS=connector-onelake     # from the catalog; each start updates to the newest that fits this SFS
SFS_PACKS_DIR=/data/packs               # signed pack files in a folder, for servers without internet
```

Every pack gets the same signature, platform and version checks as one installed from the Plugins menu. A pack that can't be installed is logged and skipped; the connections and nodes that need it say what's missing.

**Connectors your connections need are installed for you** (desktop and Docker). At start-up, if a saved connection's type isn't installed (a ClickHouse connection after the upgrade to 2.3, say, or an imported one), SFS installs the connector pack that provides it from the catalog and loads it, with no restart. The same happens when an app update disabled a connector pack because it doesn't fit the new release: the newest version that fits replaces it. Nothing is fetched when every connection's type is there. Without internet, the connection shows *Install the … connector* until you install it from the Plugins menu or a file. `SFS_AUTO_INSTALL_CONNECTORS=0` turns this off.

**In Docker**, the image installs the plugins named in `SFS_PLUGINS`, by short name (`sfs-plugin-<name>`). Add one in `.env` and rebuild the backend:

```bash
SFS_PLUGINS=curvefit,tm1,powerbi,sklearn
docker compose build --no-cache backend && docker compose up -d
```

The engine appears in the node picker with a 🧩 badge.

### Isolated plugin environments

A plugin can run in **its own virtual environment**, so its dependencies never touch SFS's. SFS hands the frame over as an Arrow file and never imports the library itself. In Docker, build the environment into the image and point `SFS_PLUGIN_VENVS_DIR` at it:

```dockerfile
RUN python -m venv /opt/sfs-venvs/sklearn \
 && /opt/sfs-venvs/sklearn/bin/pip install --no-cache-dir pyarrow pandas scikit-learn
ENV SFS_PLUGIN_VENVS_DIR=/opt/sfs-venvs
```

Then pick the **scikit-learn (isolated)** engine on a node; its "Plugin environment" field takes the folder name (`sklearn`) or an absolute path.

See [PLUGINS.md](PLUGINS.md) to write your own.

---

## Verifying the install

1. Open the UI (desktop: the app window; Docker: `:8080` multi-container, `:8000` single).
2. Click the **FS** logo (top-left): the About dialog shows the version.
3. Create a project, add a **Processor** after the trigger, put `df = pd.DataFrame({'x':[1,2,3]})` in it, and click **Run Flow**.
4. The processor shows `3 rows`.

For the report viewer (Docker with `--profile reports`), add a **Report** node after a processor, run, then open the link on the node (or browse to `:8501`).

---

## Common issues

| Symptom | Fix |
|---|---|
| Saved connection passwords stop working / `InvalidToken` in the logs | `SECRET_KEY` changed since they were saved (desktop: `secret.key` was replaced). Restore the original key, or edit each connection and re-enter its password. Other connections and flows keep working; only nodes using the affected connection fail. |
| A connection to a database on this computer fails in Docker | Use `host.docker.internal` as the host, not `localhost`. |
| A file path works on your computer but not in a node (Docker) | The node runs in the container: mount the folder and use the container path. |
| Engine errors "sqlglot/ibis not installed" | The image was built without `pushdown` in `SFS_EXTRAS`. Add it and rebuild. |
| Warehouse connection fails on Test | Check its driver is in `SFS_EXTRAS` (the build log lists them); for Snowflake verify the account-identifier format in the Host field. |
| A driver you need isn't in the desktop app | Use Docker, which includes every driver. |
| `IO Error ... file is being used by another process` (Windows) | Keep the data folder out of OneDrive/Dropbox: sync locks corrupt DuckDB files. |

Logs: Docker `docker compose logs backend --tail 100`; desktop About → *Where is my data* → logs.

**Reporting a bug:** click the FS logo → **Copy diagnostics** and paste the result into the [bug report form](https://github.com/sidewinder-labs/sidewinder-flow-studio/issues/new/choose). It lists the SFS version, how it's installed, the OS, plugins and library versions; no connections, paths or secrets.

**Why the builds are reproducible:** the Docker images and the desktop app install every Python package at the version pinned in `locks/requirements.lock`, so the same release builds the same way on any day. Updates to those versions arrive as tested pull requests.
