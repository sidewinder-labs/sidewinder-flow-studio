# SFS Editions — Open Core vs Enterprise

This document maps every SFS capability to its **edition**: open core (this
repository, AGPL-3.0) or enterprise (the private `sfs-enterprise` plugin,
commercially licensed).

Status legend:
- ✅ **Implemented** — built and working
- 🟡 **Partial** — works but incomplete or not production-hardened
- ⬜ **Planned** — designed/discussed, not yet built

> **How the editions fit.** Open core is the complete product. Enterprise is a
> plugin package installed on top of it through the `sfs.plugins` entry point
> (docs/PLUGINS.md) — one codebase, no fork. Enterprise holds **new**
> capabilities only; nothing published in this repository is moved out of it.
> Where an enterprise feature needs a hook in core, the hook is open (with a
> no-op default) and the implementation lives in the plugin.

---

## Open-core capabilities (free, AGPL-3.0)

These are the complete, genuinely useful free product. Nothing here is crippled.

### Canvas & flow authoring
- ✅ Visual DAG canvas (React Flow) — drag nodes, wire edges
- ✅ Per-node code cells (Monaco editor)
- ✅ Multi-flow projects
- ✅ Node inspection — click any node to view its cached data
- ✅ Edge labels showing variable name (`df`/`df2`) + row count
- ✅ Input-variable chips in the processor panel
- ✅ Annotation notes (colored, resizable, render behind, never execute)
- ✅ Run-from-here / resume / branch execution controls
- ✅ **Router node** — conditional branching; expressions evaluated against `df`,
  one source handle per branch, untaken branches skipped

- ✅ **Live editing** — open tabs and agents share one working copy; node locks
- ✅ **MCP server** (docs/mcp/) — agents build, edit and run flows while you watch.
  (The semantic catalog and metrics served to agents are enterprise, planned)

### Execution engines (per-processor choice)
- ✅ **pandas** — full Python
- ✅ **Polars** — lazy, streaming, Arrow-native
- ✅ **DuckDB** — SQL over the cached Arrow file: column projection, spills to
  disk above its memory limit, and usable as a source node (read_csv/read_parquet)
- ✅ Arrow IPC contract between all nodes (mixed engines interoperate)
- ✅ **Out-of-core processing on one machine** — Polars lazy scan + streaming
  sink, DuckDB disk scan + spilling. Larger-than-RAM data is a free capability,
  not a paid one (pandas remains in-memory by nature)
- ✅ **Parallel branch execution** — independent branches run concurrently on
  multiple cores (`SFS_PARALLEL_BRANCHES=1`)
- ✅ **SQL pushdown** — SQL runs inside the target warehouse, dialects
  transpiled by SQLGlot (`pip install ".[pushdown]"`)
- ✅ **Ibis pushdown** — pandas-like Python compiled to warehouse SQL

### Data movement
- ✅ Multi-input joins/unions (`df`, `df2`, `df3`, `dfs`)
- ✅ `read_files` / `list_files` — multi-file loading with glob + regex
- ✅ `read_tables` — multi-table loading
- ✅ `read_delta` / `read_iceberg` — direct table-format reads
- ✅ **`write_delta`** — Delta writes in one atomic commit, local or on Azure Data Lake;
  replace only some slices (`replace_where`); `delta_maintenance` compacts small files
- ✅ **`fast_write`** — native bulk load (Postgres COPY, ClickHouse native,
  SQL Server fast_executemany, MySQL LOAD DATA, StarRocks/Doris Stream Load,
  Oracle array bind, Iceberg via pyiceberg, Delta on storage; batched inserts
  for any other database, connector plugins included)
- ✅ Persist & Resume (checkpoint node output to DuckDB or a DB connection)

### Connectors (all free — breadth is not gated)
- ✅ Built in: PostgreSQL, MySQL/MariaDB, StarRocks, Doris, SQL Server, SQLite
- ✅ Free connector packs from the plugin catalog (v2.3; built in before):
  ClickHouse, Trino, Oracle, Druid, Snowflake, BigQuery, Redshift, Databricks
- ✅ Azure connector pack: Azure Data Lake (storage, via `get_storage`) and
  Microsoft OneLake / Fabric Lakehouse (Delta read and write)
- ✅ Delta & Iceberg (table formats — via engine or direct helpers)
- ✅ Connection management: create / edit / delete / test, Fernet-encrypted
  credentials, dialect-aware URL building, Trino auth/verify connect_args

### Outputs & inspection
- ✅ Table View node
- ✅ Chart View node (ECharts / Plotly / matplotlib)
- ✅ Profile node (per-column stats: nulls, distinct, top values, numeric
  stats, text histogram)
- ✅ **Explore view** (Graphic Walker) — drag-and-drop charts compiled to SQL and
  run where the data lives, over cached node outputs, persisted tables, and
  **live connections** (browse tables or explore a SELECT, before any flow
  exists); row cap, timeouts and read-only SQL guard included
- ✅ Explore node (no code) — opens its output from the last run in the
  Explore view
- ✅ Report node (Streamlit dashboards)
- ✅ Streamlit reports viewer app

### Extensibility
- ✅ **Engine registry + plugin system** — add engines via `sfs.plugins` entry
  points, no core changes (docs/PLUGINS.md)
- ✅ `/api/capabilities` — engines/plugins/features discovery; UI renders from it
- ✅ **Declarative engine parameters** — engines declare form fields (string,
  number, boolean, select, column, connection) rendered above the code editor
- ✅ **Isolated plugin runtime** — run a plugin in its own virtual environment,
  exchanging Arrow files, so heavy/conflicting dependencies never enter the core
  environment (`app/engine/runtime.py`); reference implementation in
  `plugins/sfs-plugin-sklearn`
- ✅ **Plugin connection types** — plugins add kinds of connection (fields,
  encrypted `secret` fields, a Test button) to Meta → Connections
- ✅ **Plugins menu and official catalog** — signed plugin packs installed on the
  desktop app and Docker without a rebuild; safe startup, safe mode, roll back
- ✅ **IBM Planning Analytics (TM1)** — `sfs-plugin-tm1`: TM1 read (MDX, views),
  TM1 load (replace slice, add, overwrite, bulk, dry run); v11 and v12
- ✅ **Power BI refresh** — `sfs-plugin-powerbi`: enhanced refresh of models,
  tables and partitions, waiting on refreshes in progress

### Productivity
- ✅ Shared functions / imports preamble (flow-level)
- ✅ Custom processors (save a processor, reuse via toolbar drag)
- ✅ Variables (global config dict)
- ✅ Function library — reusable functions copied into flows, with provenance and deliberate updates
- ✅ Export / import of flows and projects (`.sfs.json`: new ids, connection mapping,
  schedules inactive) and of connection metadata (no secrets; imported as *needs credentials*)
- ✅ Deterministic project files (byte-identical on an unchanged save)
- ✅ Explore table browser — schemas first, lazy loading, in-database search,
  PostgreSQL partitions hidden behind their parent
- ✅ Built-in AI agent — code generation per engine/node type (uses user's own
  provider: Anthropic / Ollama / OpenAI-compatible)
- ✅ AI Flow Builder — design with AI Start/Step/End notes, "Build with AI"
  compiles them into processors (topological, schema-threaded)
- ✅ Cron scheduling (trigger node, cron + timezone)
- ✅ Advanced scheduling — retries with exponential backoff, failure alerts
  (Slack + email), calendar rules (weekdays only, skip dates)
- ✅ `AGENTS.md` context file for external AI agents

### Ops & deployment
- ✅ Desktop app (Windows, Linux) and Docker (single / multi-container)
- ✅ Self-healing data directories, SECRET_KEY encryption
- ✅ Run history + Runs panel, with who or what started each run
- ✅ **Sign-in** — one password for the instance, API tokens, session timeout,
  rate limiting, server-side reset; cross-site requests refused (off by
  default on the desktop app)

---

## Enterprise capabilities

Enterprise lives in the private `sfs-enterprise` repository as one plugin
package. Licensing, people and permissions, and the TM1 modeling and Power BI
operations packs are built; the rest is planned.

> **Commitment:** functionality already published in the open repository will not
> be retroactively removed from it. The SQL and Ibis pushdown engines and the
> advanced scheduler were once marked enterprise; they are open core and stay
> that way.

### Roadmap

Rows marked *Core (open)* are open-core work that enterprise builds on.

| Capability | Status | Edition | Notes |
|---|---|---|---|
| **Engine-registry + plugin loader** (entry-points; `/api/capabilities`) | ✅ | Core (open) | DONE — `app/engine/registry.py`, contract in docs/PLUGINS.md. |
| **Licensing** — Ed25519 offline-signed keys, expiry/features, evaluation licences | ✅ | Enterprise | `sfs-enterprise`; verifies offline; perpetual = `expires:null`; unlicensed engines register as placeholders. Seats not enforced (offline). |
| **TM1 modeling** — dimension builder, rules and feeders as versioned text, TurboIntegrator | ✅ | Enterprise | `sfs-plugin-tm1-modeling` in `sfs-enterprise`. |
| **Power BI operations** — multi-model orchestration, refresh history | ✅ | Enterprise | `sfs-plugin-powerbi-ops`; partition management over XMLA evaluated, not built. |
| **Sign-in — protecting the instance**: one password (first-run setup code or `SFS_PASSWORD`), API tokens, session timeout and sign-out, rate limiting, server-side reset; WebSocket, Explore and the reports viewer covered; cross-site requests refused | ✅ | Core (open) | `app/auth/`. Basic safety, not a paid feature: node code is shell-equivalent. |
| **Auth interface** — replaceable providers, permission catalogue, every route guarded | ✅ | Core (open) | `api.register_auth_provider()`; `app/auth/permissions.py`; docs/PLUGINS.md "Sign-in providers". |
| **User accounts** — several people with their own sign-in | ✅ | Enterprise | `sfs-plugin-access`, a provider on the auth interface; reuses core's sessions and tokens. Invitation and reset links, turn off, delete. |
| **Auth — SSO** (Entra ID, Okta, Google; OIDC/SAML) | ⬜ | Enterprise | The #1 enterprise procurement ask. Extra endpoints through the provider's `routes()`. |
| **RBAC** (viewer / operator / editor / admin; per-project roles; who may use which connection) | ✅ | Enterprise | `sfs-plugin-access`. The checks and the screens are in core, unused without a provider. Roles are sets of catalogue permissions; edit access stays equivalent to shell access. |
| **Audit log** — who signed in, changed and ran what | ✅ | Enterprise | `sfs-plugin-access` stores, filters and exports the events core emits. |
| **Publish from desktop** — prototype and test on the desktop app, then push flows to a server | ⬜ | Core (open) | One instance pushing to another with an API token: a preview of new/changed flows and of connections the server lacks; connections matched by name, so each side points at its own databases; no credentials sent. Builds on project export/import. |
| **Versioning and approvals** — every publish kept as a version; rollback; approval before a flow runs on schedule | ⬜ | Enterprise | Who may publish into which project comes from RBAC; publishes are recorded in the audit log. |
| **Isolated plugin runtime** — separate venv per plugin, Arrow file handoff | ✅ | Core (open) | DONE — `app/engine/runtime.py`, exposed to plugins as `api.run_isolated()`. |
| **Worker queue scaling** — Celery/RQ workers, Postgres metadata, shared frame store | ⬜ | Enterprise (plugin + infra) | Distributed execution across machines and concurrent users — distinct from the free single-machine parallelism. |
| **Vector/MCP semantic catalog** — profile tables + DAG lineage → catalog → expose as MCP server for AI tools | ⬜ | Enterprise | Flagship AI-native differentiator. |
| **Pushdown-aware profiling** — compute stats in-database, return only the stats | ⬜ | Enterprise | Pairs with catalog + pushdown engines. |
| **Ibis `create_table` in-DB materialization** — write back same DB with zero round-trip | ⬜ | Core (open) | Small addition to the Ibis engine. |
| **Power BI partition management** (XMLA/TMDL) | ⬜ | Enterprise | See `sfs-enterprise/XMLA_EVALUATION.md`: list via Fabric getDefinition, change via a TOM CLI. |
| **StarRocks Stream Load / MySQL LOAD DATA** — best-tier bulk paths | ✅ | Core (open) | v2.1: `fast_write` loaders; Stream Load opt-in per connection. |
| **`fast_read`** (ConnectorX Arrow-native fast source reads) | ✅ | Core (open) | ConnectorX and SQLAlchemy paths; packs add theirs through hooks (the ClickHouse pack reads Arrow over HTTP). |
| **Connection-type registry** — every database and store described once, with hooks | ✅ | Core (open) | v2.1: `app/connectors`; core types register like plugins (`kind="sql"`/`"storage"`); the step before connector packs. |
| **Connector packs** — connectors as free plugins, the same on desktop and Docker | ✅ | Core (open) | v2.2: pack `category`/`provides`/`requires_api`, install prompts for missing types, `SFS_INSTALL_PACKS`/`SFS_PACKS_DIR`; OneLake first. v2.3: every database beyond the core moved into packs, installed for existing connections on upgrade. Always free. |
| **Microsoft OneLake** (Fabric Lakehouse) — Delta tables, read and write | ✅ | Core (open) | v2.2, as a connector pack (`sfs-plugin-connector-onelake`, which brings Azure Data Lake too since v2.3). |
| **Delta write** — `write_delta` / `fast_write` on storage, slice replacement, maintenance | ✅ | Core (open) | v2.1: one atomic commit per write; `replace_where`. |
| **Persisted data management** — list local persisted tables with their writers, mark orphans, drop, compact the file | ✅ | Core (open) | v2.4: Meta → Persisted. Rule for any future *append* persist mode (add rows each run): it ships with retention from the start (keep the last N runs or N days, enforced after each write) and is listed on that page. |
| **Resume from failed node** — scheduled retries re-run only what failed | ⬜ | Core (open) | Today a retry re-runs the whole flow; writes must be idempotent. |
| **Automated tests + CI** | ✅ | Core (open) | pytest suite in `backend/tests`; GitHub Actions runs tests, desktop builds (Windows, Linux) and lock checks. |
| **Desktop app** (Tauri) — Windows and Linux | ✅ | Core (open) | `desktop/`; frozen backend sidecar, bound to 127.0.0.1. |
| **Git integration for flows** — flows as files in the organisation's Git repository | ⬜ | Enterprise | Saving stays local and frequent; publishing is deliberate: **Push to Git**, used when a set of changes is finished, shows a diff of everything changed since the last push and asks for a commit message. Pull to update from the remote, branch-per-environment promotion (development → test → production), review through pull requests. Depends on deterministic serialization (done, v1.37). |
| **Spark pushdown** — run work on the organisation's existing Spark | ⬜ | Enterprise | A PySpark engine whose node code executes on a remote cluster through Spark Connect and returns results as Arrow, plus Spark as an Ibis backend. Results written inside the cluster by default, with Explore-style row caps when pulled back; Kerberos authentication for Hadoop environments. Plain Spark SQL through a Thrift Server dialect may work with the existing SQL pushdown engine and stays in Community. |

---

## Free vs enterprise: the intended line

**Free (open core):** a complete tool for an individual or a team — every
engine, including SQL and Ibis pushdown into the warehouse, **all** connectors,
fast_write, reports, profiling, exploration (including live database
exploration), AI authoring, scheduling with retries, alerts and calendar rules,
the plugin system and isolated plugin runtime, and self-hosting.

Out-of-core processing and single-machine parallelism are deliberately **free**:
the individual with a laptop and a file bigger than their RAM is exactly who
needs them. What organizations pay for is scale *across* machines and users.

**Enterprise (paid):** what organizations need to run SFS for many people —
licensing, authentication and SSO, RBAC, worker-queue scaling across machines,
the semantic catalog / MCP layer, and support. The theme: **individuals get a
great tool; companies pay for security, scale, governance and support.**

Connectors are deliberately **never** gated — gating them would just fork the
community, and open connectors are table stakes.

---

## Repository split

1. ✅ **Engine-registry refactor** — `executor.py` dispatches through
   `app/engine/registry.py`; builtins register like any plugin.
2. ✅ **Plugin loader** — entry-point group `sfs.plugins`, plus
   `/api/capabilities` so the frontend renders engines dynamically.
3. ✅ **Enterprise repository** — `sfs-enterprise` (private) holds the
   `sfs_enterprise` plugin package.
4. ✅ **Licensing library** — Ed25519 sign/verify, offline; the first enterprise
   feature.
5. ✅ **Auth interface** — the password provider in open core; user accounts,
   SSO and roles as providers in the enterprise plugin.
