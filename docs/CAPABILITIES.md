# Sidewinder Flow Studio (SFS) — Capabilities & Examples

A visual Python notebook-as-DAG for building, debugging, and scheduling data pipelines — NiFi's canvas meets Jupyter's cells. Every node is code; data flows between nodes as Apache Arrow; you can inspect any edge mid-flight.

This guide walks through every capability with runnable examples.

---

## Core concepts

**The canvas** is a directed graph of nodes. Data flows left to right along the edges. Each node runs, produces a frame, and passes it downstream.

**The Arrow contract.** Between every pair of nodes, data is stored as an Apache Arrow IPC file in the frame cache. This is what makes mixed-engine pipelines work: a pandas node, a Polars node, and a DuckDB node can sit in a chain and hand data to each other with near-zero conversion cost.

**Materialization & inspection.** Because each node's output is cached, you can click any node to inspect its data, and you can re-run from any point without recomputing everything upstream. This inspectability is the core design choice of SFS.

---

## Node types

| Node | Purpose |
|------|---------|
| **Trigger** | Entry point. Manual (click Run) or Schedule (cron). Holds scheduling config. |
| **Processor** | The workhorse. Runs code in one of five engines. Transforms `df`. |
| **Router** | Conditional branching — sends the flow down one of several paths based on expressions evaluated against the data. |
| **Stop / Tap** | Halts a branch (hard) or passes through while marking a checkpoint (tap). |
| **Profile** | Per-column statistics: nulls, distinct counts, top values, numeric stats, mini histogram. |
| **Table View** | Renders the incoming frame as a table. |
| **Chart View** | Renders a chart (ECharts / Plotly / matplotlib). |
| **Explore** | Keeps the frame from each run and opens it in the Explore view (drag-and-drop charts). |
| **Report** | Publishes an authored Streamlit dashboard to the report viewer. |

---

## The five engines

Each Processor node picks an engine. The engine only changes *how you write the transform* — the input and output are always Arrow frames, so engines mix freely in one flow.

### 1. pandas (default, free)

Full Python flexibility. The incoming frame is `df`; leave the result in `df`.

**Injected without imports:** `pd` (pandas), `sa` (sqlalchemy), `get_engine(name)`, `get_storage(name)`, `fast_read(...)`, `fast_write(...)`, `vars`.

```python
# Read from a connection, transform, done
df = fast_read("postgres_local", sql="SELECT * FROM employees.salary WHERE from_date >= '1990-01-01'")
df['year'] = pd.to_datetime(df['from_date']).dt.year
df = df.groupby('year', as_index=False)['amount'].mean()
```

### 2. Polars (free)

Lazy and streaming — the upstream frame is scanned as a `LazyFrame`, nothing loads until the plan collects (with the streaming engine, so larger-than-RAM plans can spill). `pl` is pre-injected. Stay lazy; don't call `.collect()` yourself.

```python
df = (df
      .filter(pl.col("from_date") >= pl.date(1990, 1, 1))
      .with_columns(pl.col("from_date").dt.year().alias("year"))
      .group_by("year")
      .agg(pl.col("amount").mean().alias("avg_salary")))
```

### 3. DuckDB (free)

Write SQL over the upstream frame, available as a table named `df` (additional inputs are `df2`, `df3`). DuckDB reads the cached Arrow file from disk rather than loading it into memory first, so it projects only the columns your query touches and spills to disk rather than failing on large joins.

**With no upstream node it is a source**: write any SQL DuckDB understands, including direct file reads — often faster than the pandas equivalent because filters push down into the reader.

```sql
SELECT * FROM read_csv_auto('/data/imports/sales_*.csv')
SELECT region, sum(amount) FROM read_parquet('/data/lake/**/*.parquet')
WHERE year = 2026 GROUP BY region
```

```sql
SELECT date_trunc('year', from_date) AS year,
       AVG(amount) AS avg_salary
FROM df
GROUP BY 1
ORDER BY 1
```

### 4. SQL pushdown

The SQL executes **in the target warehouse**, not on your machine. Pick a target connection in the node. SFS transpiles dialects with SQLGlot, so you can write in one flavor and target another. `SELECT`/`WITH` results become the node output; DDL/DML commands (`CREATE TABLE AS`, `COPY INTO`, `LOAD DATA`, `MERGE`) execute without fetching — perfect for warehouse-to-warehouse orchestration.

```sql
-- Runs inside the warehouse; only the result crosses into SFS
SELECT d.dept_name, AVG(s.amount) AS avg_salary
FROM employees.salary s
JOIN employees.department_employee de ON de.employee_id = s.employee_id
JOIN employees.department d ON d.id = de.department_id
WHERE s.to_date = DATE '9999-01-01' AND de.to_date = DATE '9999-01-01'
GROUP BY d.dept_name
```

### 5. Ibis

Pandas-like Python that compiles to warehouse SQL and executes there. Injected: `ibis`, `con` (the target backend), and `df` (upstream frame as a memtable, if any). Leave the result expression in `df`.

**Create table** (optional, `schema.table`) builds the result as a table inside the same database (`CREATE TABLE … AS`) instead of returning its rows; the node's output is then the table name and its row count. **Replace if it exists** drops and rebuilds it, in two steps: if the rebuild fails, the old table is already gone.

```python
t = con.table("salary", database="employees")
df = (t.filter(t.from_date >= ibis.date(1990, 1, 1))
        .group_by(year=t.from_date.year())
        .aggregate(avg_salary=t.amount.mean()))
```

### Engines from plugins

The five engines above are built in, but the engine list is extensible. A plugin
is an ordinary Python package that registers an engine through the
[plugin contract](PLUGINS.md); installing it makes the engine appear in the
picker with a 🧩 badge — no changes to SFS. Engines can also declare **form
fields** (a target column dropdown, a model selector, numbers, toggles) that
appear above the code editor.

Crucially, a plugin can run its work in **its own virtual environment**, with the
frame handed over as an Arrow file. The SFS process never imports the library, so
packages with aggressive version pins can be used without destabilising the ETL
environment. `plugins/sfs-plugin-sklearn` ships both an in-process and an
isolated variant of the same engine as a reference.

Plugins can also offer chart templates, example projects (**Start from an
example** in the project picker) and **View as Python** for their form-driven
engines. `plugins/sfs-plugin-curvefit`, included in the Docker images, uses all
of them: see [CURVE_FITTING.md](CURVE_FITTING.md).

### Memory behaviour

| Engine | Data larger than RAM? |
|---|---|
| pandas | **No** — loads the whole frame into memory |
| Polars | Yes — lazy scan of the cached file, streaming collect, can sink its result straight to disk |
| DuckDB | Yes — scans the cached file, reads only the columns the query needs, spills to disk above its memory limit |
| SQL / Ibis | N/A — the work happens in the warehouse; only results come back |

Set a DuckDB node's **Memory limit** (e.g. `4GB`) in the node panel, or for all
nodes in **Meta → Settings** (by default half the memory budget); the spill folder
is set there too. Below the limit DuckDB stays in memory, so small frames are
unaffected.

Between nodes, DuckDB, Polars and **Database read** nodes write their output to
the cache batch by batch, so it never has to fit in memory either; a Database
read of a table larger than memory works.

**Memory budget.** SFS stops running flows when it uses more memory than the
budget in **Meta → Settings** (default 80% of the machine's memory), with the
reason in the run history, instead of the machine running out of memory. DuckDB
queries are interrupted, `fast_write` and streamed reads stop between batches; a
pandas node in the middle of one call can't be interrupted, so if memory keeps
climbing SFS restarts itself (Docker, desktop app) and records why.

**pandas nodes are checked before they run.** A pandas node loads its whole input,
so before loading it SFS estimates the memory that takes (from the cached input:
its size, and a sample converted to pandas) and compares it with what is free and
left in the budget. If it won't fit, the node stops at once with the numbers and
the advice to use a Polars or DuckDB node — instead of filling memory first. The
node panel shows the input's rows and that estimate before you run, with a
warning when it's too large. (Turning the budget off turns this check off too.)

**Crashes are named.** If SFS stops in the middle of a run anyway — the system
killing it for lack of memory, a crash, a restart — the run shows as **crashed**
in Meta → Runs, with the node it was running and, when memory was nearly full,
that it most likely ran out of memory.

### Parallel execution

By default nodes run one at a time in dependency order. Turn on **Run
independent branches in parallel** in Meta → Settings to run them concurrently — nodes are
grouped into layers where nothing in a layer depends on anything else in it, and
each layer runs together across cores. A flow that fans into three branches
processes all three at once.

**Which engine when?**

- Small/medium data, arbitrary Python, API calls → **pandas**
- Larger single-machine volumes, speed → **Polars** or **DuckDB**
- Data already in a warehouse; push the work down → **SQL** or **Ibis**

---

## Multi-input: joins and unions

A processor can have several upstream nodes. The first is `df`, the rest are `df2`, `df3`, … and `dfs` is the list of all of them. Run three branches in parallel, then merge.

The order is the one you connected them in, and it stays the same when you save, reopen or export the flow. The node's properties list which input is which, and so do the labels on the lines after a run. To change it, delete the connections and draw them again in the order you want. (Before 2.7 the order could change when a new flow was saved; flows saved then keep the order they have been running in.)

**pandas — join:**
```python
df = df.merge(df2, left_on='employee_id', right_on='id', how='left')   # salary ⋈ employee
```

**pandas — union of all inputs:**
```python
df = pd.concat(dfs, ignore_index=True)
```

**DuckDB:**
```sql
SELECT * FROM df JOIN df2 ON df.employee_id = df2.id
-- or
SELECT * FROM df UNION ALL SELECT * FROM df2
```

**Polars:**
```python
df = df.join(df2, left_on="employee_id", right_on="id", how="left")   # or pl.concat(dfs)
```

---

## Branching, Stop & Tap, and surgical re-runs

A processor can fan out to multiple downstream branches, which run independently.

- **Stop (hard)** — halts its branch. Only *descendants* of the stop are blocked; sibling branches run normally. Halted edges show a "⊗ halted" badge.
- **Tap** — passes data through unchanged but marks a checkpoint you can inspect.

**Run from here** (right-click a processor) re-runs only that node and its descendants, using cached upstream frames. Nothing else recomputes.

**Release & run this branch** (right-click a hard Stop) flips it to tap and runs just that branch — the workflow for "I stopped this branch, inspected it, now let it through" without re-running the expensive upstream.

---

## Conditional branching — the Router node

A Router sends the flow down one of several paths depending on the data. Each
branch has a label and a Python expression evaluated against the incoming frame;
the first expression that is true wins, and the other branches are skipped for
that run.

```
[Load] → [Router]  ──empty──→  [Alert: no data arrived]
                   ──large──→  [Full reprocess]
                   ──else───→  [Normal incremental load]
```

Configure branches in the node panel. Each branch becomes a connection point on
the right edge of the node, so you wire them visually. Expressions see the frame
as `df` plus everything else injected into node code:

```python
len(df) == 0                      # nothing arrived
df.amount.sum() > 1_000_000       # threshold
df.status.eq('error').any()       # contains failures
vars['env'] == 'prod'             # a global variable
```

Branches that aren't taken are skipped, **but a node that several branches feed
into still runs** — so you can fan out and merge back. After a run, the node
shows which branch was taken.

## Reading data fast — `fast_read`

`pd.read_sql` turns every value into a Python object before pandas rebuilds the columns. `fast_read` reads straight into Arrow and returns the node's own type: a pandas DataFrame in a pandas node, a Polars DataFrame in a Polars node. The same line works in both.

```python
df = fast_read("postgres_local", table="employees.salary")
df = fast_read("postgres_local", tables=["sales_2025", "sales_2026"], schema="public")   # stacked, with _source_table
df = fast_read("postgres_local", sql="SELECT * FROM employees.salary WHERE amount > 60000",
               partition_on="employee_id", partitions=8)                                # 8 slices in parallel
```

- Give exactly one of `table`, `tables` or `sql`.
- `partition_on` (a numeric column) splits the read into `partitions` ranges read at the same time. Rows where the column is NULL are included.
- How it reads, shown under the node in the Output panel:
  - **ConnectorX** for PostgreSQL, Redshift, MySQL, SQL Server, Oracle and SQLite (`connectorx` comes with `all-connectors` and the desktop app). ConnectorX partitions on integer columns.
  - **ClickHouse Arrow** (the ClickHouse connector pack): ClickHouse's HTTP interface returns Arrow directly. ClickHouse already reads on all cores, so partitioning only helps on a column in the table's `ORDER BY`.
  - **SQLAlchemy** for anything else, for connections with extra connection options (e.g. Trino auth), or without `connectorx`. Partitioning is ignored there.
- `read_tables(conn, [tables])` still works and returns pandas; it is built on `fast_read`.

**The Database read node** does the same without code: a Processor with the **Database read** engine. Pick a connection, choose *A table*, *Several tables* or *A SQL query*, and optionally a partition column. Its output is Arrow, so any engine can follow, including DuckDB (which runs SQL over frames and can't read a database itself). **View as Python** shows the equivalent `fast_read` line.

Measured on this project's demo data (median of 3, in Docker):

| | `pd.read_sql` | `fast_read` | 4 partitions | 8 partitions |
|---|---|---|---|---|
| PostgreSQL, 2.84M rows | 4.9 s | 1.4 s | 0.65 s | **0.48 s** |
| ClickHouse, 2.96M rows (no sort key) | 88.5 s | **1.6 s** | 2.0 s | 3.4 s |

---

## Writing data fast — `fast_write`

To load a DataFrame into a database, use the injected `fast_write` helper rather than pandas' `df.to_sql`, which inserts row-by-row and is very slow for large volumes:

```python
fast_write(df, "postgres_local", "public.forex", mode="replace")   # append | replace
```

It accepts a pandas DataFrame, a Polars DataFrame **or LazyFrame**, an Arrow
table or a DuckDB relation — so it works in pandas and Polars nodes alike.
**Missing tables are created automatically** from the frame's schema (including
the schema, e.g. `public`). `mode="replace"` empties an existing table but keeps
its definition; pass `recreate=True` to drop and rebuild it when the columns have
changed. Where the database has transactions (PostgreSQL, SQL Server,
MySQL/MariaDB with InnoDB, Oracle, SQLite), each load is one: if it fails halfway,
the table is left as it was. ClickHouse, StarRocks, Doris and Iceberg have no
transactions, so a failed load there can leave part of the rows: load into a
staging table and swap it in (for example ClickHouse `EXCHANGE TABLES`).

**Loads of any size.** The data is sent in batches as it is read, so memory
stays around one batch (`chunk_rows`, 200,000 rows for PostgreSQL) rather than
the whole table. In a Polars node, hand `fast_write` a LazyFrame and the rows go
straight from the files to the database without ever being loaded whole:

```python
df = pl.scan_csv("/data/imports/sales/*.csv")
n = fast_write(df, "postgres_local", "public.sales", mode="replace")
df = pl.DataFrame({"rows_written": [n]})   # keep the node's own output small
```

> `fast_write` is Python — use it in a **Polars** (or pandas) node. A DuckDB node
> runs SQL, so it can't call it; add a Polars node after the DuckDB one. For large
> loads prefer Polars: a pandas node loads its whole input into memory first.

It automatically uses each database's native bulk loader — PostgreSQL `COPY`, ClickHouse native insert, SQL Server `fast_executemany`, MySQL `LOAD DATA`, StarRocks/Doris Stream Load, Oracle array binding, Iceberg via pyiceberg, Delta on a storage connection — falling back to a batched insert for anything else, including databases added by connector plugins. This is typically 10–100× faster than `to_sql`. For upserts, `fast_write` into a staging table then run your merge SQL via a SQL node.

**MySQL `LOAD DATA`** is the fastest MySQL load. It needs `local_infile` allowed on both sides: add `local_infile=1` to the connection's extra options, and the server must have it on (`SET GLOBAL local_infile = 1`). Without either, `fast_write` uses batched inserts, and the log says why. MySQL would normally skip rows it can't store with only a warning; SFS checks every load and rolls it back instead, so nothing is lost silently.

**StarRocks / Doris Stream Load** sends each batch over the FE's HTTP port, much faster than inserts. It's off unless the connection's extra options include `stream_load=1` (and `http_port=…` if it isn't 8030), because that port is often not reachable where the query port is. Each batch is its own load, like the inserts.

### Delta tables — `write_delta`

On an **Azure Data Lake** connection, or for a local folder, write Delta tables without a query engine:

```python
write_delta(df, "gold/loans", "Prod ADLS")                                 # append (creates the table)
write_delta(df, "gold/loans", "Prod ADLS", replace_where={"dt": days})     # replace those days only
write_delta(df, "gold/loans", "Prod ADLS", replace_where={("project", "dt"): slices})
fast_write(df, "Prod ADLS", "gold/loans")                                  # the same as the first line
delta_maintenance("gold/loans", "Prod ADLS", vacuum_hours=168)            # compact small files, weekly
```

- **One atomic commit per write**: readers (Power BI Direct Lake, Spark, DuckDB) see the table before or after it, never half-written, and a failed write changes nothing.
- **`replace_where`** replaces only those slices: rows deleted at the source disappear too, which a key-based MERGE wouldn't do, and running it again is safe. Empty input deletes the slices. Every input row must belong to the slices.
- **The table's schema wins** once it exists: columns are matched by name and cast; an extra column fails, naming it. A new table stores timezone-less timestamps as **UTC** with the same clock values, because the timezone-less type isn't read by every reader (Fabric among them); `timestamps="keep"` opts out.
- **Paths**: a path without a scheme is inside the connection's default container (`abfss://container@account.dfs.core.windows.net/gold/loans`); a full URI or a local folder is used as it is.
- **Maintenance**: frequent slice replacements leave small files; `delta_maintenance` merges them, and `vacuum_hours` deletes unreferenced files older than that. delta-rs can't write V-Order: for that, run `OPTIMIZE … VORDER` in Fabric.

## Persist & Resume (checkpointing)

Heavy first query you don't want to repeat tomorrow? Right-click a processor → **Persist output**. After each run its output is written to a local DuckDB file (or any configured database connection — the easy way to do `to_sql` without writing it).

Once persisted, the right-click menu offers:

- **Resume from persisted** — hydrates that node's frame from the saved table and runs only its descendants. The heavy node never executes. Works across restarts and days.
- **Flush persisted data** — drops the table so the next run starts fresh from source.

Configure the target (local DuckDB vs. a DB connection) and table name in the Processor panel's Persist section.

### Persisted data

Local persisted tables all live in one DuckDB file, `persist.duckdb` in the data folder (`reports_data/`). A run replaces its table, so a table doesn't grow run by run. **Meta → Persisted → Open persisted data** lists every table with its rows, an estimate of its size, when it was last written, and the nodes that write it (click one to open it). Several nodes, even in different projects, can write the same table. Tables persisted to a database connection are yours and never appear here.

- **Orphaned** tables are ones no node writes any more: the node was renamed while its table name came from its label, its table name changed, Persist was turned off, or the node was deleted. SFS never drops them on its own (keeping the data is the point of *Resume from persisted*): pick them, filtered with *Orphaned only*, and **Drop**. When you save (Save or Ctrl+S) a change that leaves a table behind and no other node writes it, SFS asks whether to drop it too, unticked by default. A table a running flow writes is never dropped.
- **Why the file doesn't shrink.** DuckDB reuses the space of a dropped or replaced table for new data, and gives back free space at the end of the file, but space in the middle stays part of the file. **Compact** copies the data into a fresh file, checks that every table and row count matches, and swaps it in, which gives that space back. The page shows how much it would reclaim. It needs free disk space about the size of the data, can't start while a flow is running, and a run that comes to persist meanwhile waits for it. If SFS stops halfway, the original file is kept; the next start tidies up.

---

## Connections (all free)

Add connections in **Meta → Connections**. Passwords are encrypted at rest with your `SECRET_KEY`, and so are **secret extra options**: any option whose name contains `password`, `passwd`, `token`, `secret`, `key` or `credentials` (`sas_token`, `client_secret`, `private_key`, `api_key`…). Their values are never sent back to the browser: editing a connection lists the stored secret names, keeps each one unless you type a new value, and can remove one. Options stored in plain text before v1.37 are encrypted the first time the new version starts. Each connection has a **Test** button.

Supported dialects and what the fields mean:

| Dialect | Host | Database | Extra options (`k=v&k2=v2`) |
|---|---|---|---|
| PostgreSQL / MySQL / SQLite | host | db | — |
| SQL Server | server | db | `driver=ODBC Driver 18 for SQL Server` |
| Oracle | host | **service name** | — (thin mode, no client install) |
| Druid | broker host | `druid/v2/sql` | — |
| Snowflake | account id (`xy12345.eu-central-1`) | `DB/SCHEMA` | `warehouse=WH&role=ANALYST` |
| BigQuery | GCP project | dataset | `credentials_path=/path/key.json` |
| ClickHouse | host | database | `protocol=https` (for port 8443) |
| Redshift | cluster endpoint | db | — (port 5439) |
| Azure Data Lake | storage account | container | `sas_token=...` or `client_id/client_secret/tenant_id` |
| MySQL (fast loads) | — | — | `local_infile=1` (`fast_write` with LOAD DATA) |
| StarRocks / Doris (fast loads) | — | — | `stream_load=1&http_port=8030` (`fast_write` with Stream Load) |

**Using a connection in a processor:**
```python
df = fast_read("Prod Postgres", sql="SELECT * FROM schema.table LIMIT 1000")   # fast, see "Reading data fast"
eng = get_engine("Prod Postgres")                                              # a SQLAlchemy engine, for anything else
```

**SQL Server needs Microsoft's ODBC driver** on the machine running SFS for `get_engine`, writing (`fast_write`), the SQL engine and Explore: install **ODBC Driver 18 for SQL Server** ([Windows, Linux, macOS](https://learn.microsoft.com/sql/connect/odbc/download-odbc-driver-for-sql-server)) and set `driver=ODBC Driver 18 for SQL Server` in the connection's extra options. Without it, the connection test fails with an error naming the missing driver. `fast_read` and the Database read node don't need it: they reach SQL Server through ConnectorX, which speaks its protocol directly.

**Built in** are PostgreSQL, MySQL/MariaDB (and StarRocks, Doris), SQL Server and SQLite. ClickHouse, Trino, Oracle, Druid, Snowflake, BigQuery, Redshift, Databricks and Azure (OneLake, Data Lake) are free **connector packs**, the same on the desktop app and Docker: *Find more connectors* in the connection editor opens them in the Plugins menu. Until 2.3 these were built in; after the upgrade, SFS installs the packs your saved connections need from the catalog on its first start. The connection editor only offers the types whose drivers are installed; a saved connection of another type (an imported one, say) is marked *not installed*, and only nodes that use it fail, saying so. On the desktop, a database on your own computer is at `localhost`, not `host.docker.internal`.

**Export and import connections** (Meta → Connections → *Export connections*): one file with each connection's name, dialect, host, port, database, username, non-secret options and Explore browser settings, plus your variables. It never holds a password or a secret option. Importing on another machine creates each connection marked **needs credentials** (a node using it fails with that message, not a login error) until you edit it and enter what it lacks. A name that already exists can be skipped, overwritten (the password and secret options stored here are kept), or imported under a new name.

**Microsoft OneLake (Fabric Lakehouse)** comes from the **OneLake connector** plugin (in the Docker images; on the desktop app, install it from the Plugins menu). The connection's fields are the **workspace** and **lakehouse** (names or ids), the service principal's **client ID** and **client secret**, and `tenant_id=…` in the options. The service principal must be a member of the workspace, with the tenant setting *Service principals can use Fabric APIs* on. Paths are relative to the lakehouse, and a bare name is a Delta table under `Tables/`:

```python
write_delta(df, "loans", "Fabric lake", replace_where={"dt": days})   # Tables/loans, one atomic commit
df = read_delta("loans", "Fabric lake")
fast_write(df, "Fabric lake", "loans")                                 # the same as write_delta
```

Writes go straight to OneLake, so a Direct Lake semantic model sees them after a **Power BI refresh** node with no tables listed (a reframe). delta-rs can't write V-Order: for that, run `OPTIMIZE … VORDER` in a Fabric notebook.

**Azure Data Lake is storage, not SQL** — use `get_storage()`:
```python
opts = get_storage("Prod ADLS")
df = pd.read_parquet("abfs://container/path/data.parquet", storage_options=opts)
df.to_parquet("abfs://container/out/result.parquet", storage_options=opts)
```

---

## Plugins menu

The **puzzle icon** in the top bar opens the Plugins menu:

- **Installed**: bundled plugins and installed packs, with their status (running, disabled, failed with the error), and *Disable*, *Enable*, *Roll back* to the previous version, *Remove*.
- **Available**: plugins from the official Sidewinder Labs catalog with a version for this SFS and platform. *Install*. Every pack is signed (badge *Official*) and checked before install and at every start.
- **Updates**: newer versions for this SFS.
- **Enterprise licence**: paste a licence key to install and use Enterprise plugins (badge *Enterprise*).
- *From file* installs a signed pack without a connection (same checks); *Check* refreshes the catalog. Offline, the menu shows the last catalog it saw.
- *Next start: safe mode* starts SFS without any plugin, if one stops it from working (also `SFS_SAFE_MODE=1`, or the desktop app with `--safe-mode`).

Changes apply when SFS restarts: on Docker and the desktop app, *Restart now* does it. A plugin that fails to load is disabled and shown as failed; SFS always starts.

---

## IBM Planning Analytics (TM1)

The **TM1** plugin (in the desktop app and the Docker images) reads cubes and loads data into them, through [TM1py](https://github.com/cubewise-code/tm1py).

**Connection** — Meta → Connections → *IBM Planning Analytics (TM1)*. Pick the version and authentication, and the form shows what that mode needs:

| Mode | For | Fields |
|---|---|---|
| v11 · TM1 security | Planning Analytics on premises, native security | address, HTTP port (`HTTPPortNumber` in tm1s.cfg), SSL, user, password |
| v11 · CAM security | on premises with Cognos security | + CAM namespace |
| v11 · Windows integrated login | on premises, the desktop app on Windows | address, port, SSL |
| v12 · Planning Analytics as a Service | IBM's SaaS (AWS) | database URL, API key |
| v12 · IBM Cloud | Planning Analytics on IBM Cloud | PA URL, tenant, database, IAM API key |
| v12 · Engine on premises / Cloud Pak | Planning Analytics Engine | address, instance, database, application client ID and secret, user |

**Test** signs in and shows the server name and version. Passwords, API keys and client secrets are encrypted and never leave the server.

**TM1 read** — a source node: an **MDX** query, or a **cube view** (public or private). The output has one row per cell: a column per dimension, then `value`.

**TM1 load** — writes its input into a cube. The input has a column per cube dimension (named like the dimension, or mapped: one `column = Dimension` per line) and a value column.

- **Replace slice** (default) zeroes the slice the data covers (every combination of its distinct elements per dimension), then writes. Re-running a load gives the same numbers, so a retried or re-run flow is safe. Zeroing uses `ViewZeroOut` when the TM1 user is an admin; otherwise SFS reads the slice and writes zeros, which needs only write access.
- **Add** increments the existing values; **Overwrite cells** writes only the given cells.
- **Bulk mode** uses TM1py's blob upload for large volumes (needs an admin user).
- **Unknown elements**: *Fail* (default) lists the elements a dimension doesn't have, per dimension; *Skip* writes the rest and reports what it skipped. Element names compare as TM1 does, ignoring case and spaces.
- **Dry run** checks every element and reports, writing nothing.

The output is one status row: cube, mode, cells written, cells skipped, duration, status and message. *Start from an example → TM1 · Load sales actuals into a cube* shows the whole path: CSV → one row per cell → TM1 load (starting as a dry run).

---

## Power BI refresh

The **Power BI** plugin (in the desktop app and the Docker images) refreshes semantic models with the enhanced refresh API, so a flow can refresh exactly the tables and partitions it just loaded.

**Connection** — Meta → Connections → *Power BI (service principal)*: tenant ID, client ID and client secret of an Entra ID app registration. In the Power BI admin portal, *Developer settings → Service principals can use Fabric APIs* must be enabled for it (or a security group it's in), and it must be a **Member** or **Admin** of each workspace it refreshes. No Entra API permissions are needed. **Test** signs in and counts the workspaces it can see.

**Power BI refresh** node:
- **Workspace** and **Semantic model** by name or id.
- **Refresh type**: full, data only, calculate, clear values, automatic. **Commit mode**: transactional or partial batch. Max parallelism and Power BI's own retry count.
- **Tables and partitions**: a list (`Table` or `Table/Partition`, one per line), or **from upstream columns**: e.g. a node listing the month partitions just loaded. Empty refreshes the whole model. Duplicates are sent once.
- **Table names** are matched against the model's definition, so a table named `📊 Sales` can be given as `Sales` (when exactly one table ends with it). A name that isn't in the model fails before anything is refreshed, listing the tables it has. Reading the definition uses the Fabric API with the same service principal; if that isn't allowed, names are sent as typed.
- **Apply refresh policy** (on by default, as in Power BI): for incremental-refresh tables. Turn it off to reload **historical partitions** by name, e.g. after a correction to old data. **Effective date** (optional, `YYYY-MM-DD`) sets the date the policy treats as today; it only applies while the policy is applied.
- **A refresh already running** is waited for first (or fails, if you choose): Power BI queues one refresh and drops the rest, so firing blind loses requests.
- **Wait for the refresh** (default) polls until it finishes; **Timeout** then cancels it (or leaves it running).

The output has one row per refreshed object (one row for a whole-model refresh): workspace, model, refresh id, **status** (`Completed`, `Failed`, `Cancelled`, `TimedOut`), table, partition, the object's status, start, end, duration, Power BI's messages, **kind** (`refresh`, or `reframe` for a Direct Lake model; empty when the definition couldn't be read) and **table_requested** (the name as typed, when it differed from the model's). A failed refresh is a status, not an error, so connect a **Router** on `status` to alert or retry.

**Direct Lake models**: a refresh with no tables listed copies no data; it *reframes* the model onto the latest version of its Delta tables. Put the node after the step that writes the lakehouse tables.

**Long refreshes**: the service principal's sign-in renews itself while the node waits, so a refresh with a timeout of several hours doesn't fail halfway.

Enhanced refresh needs the workspace on **Premium, Premium Per User, Fabric or Embedded** capacity; on shared capacity the node fails with a message saying so.

---

## Function library

Functions written in a flow's **Imports → Functions** tab are available in every node of that flow. To reuse one in other flows, save it to the **function library**.

- **Save to library**: under the Functions editor, each function has *Save to library*. SFS proposes the imports it needs from the flow's Imports tab (only what the function uses), and you can add a description and tags.
- **Insert**: *From library* lists the library with search and tags. Inserting **copies** the function into the flow's Functions and adds any of its imports the flow doesn't have yet. If the flow already has a function of that name, choose to replace it or insert under another name.
- **A flow never depends on the library.** Its copy is its own and can be edited freely; library changes can't break a scheduled run; a project runs on another machine without the library.
- **Updates are deliberate.** Each copy remembers where it came from and shows its state: *up to date*, *update available* (the library has a newer version: **Update** shows the difference first), *modified here* (changed in the flow; **Compare** shows the difference, and updating would overwrite it), *deprecated in library*, or *library entry deleted* (the copy keeps working). Renaming a copy makes it the flow's own.
- **Managing the library** (Meta → Library, or the settings icon beside *From library*): every entry with its version, tags and **where it is used**: which flows hold a copy, and in what state. Filter *Unused* to find entries no flow holds. Edit (each edit is a new version), **Deprecate** with a note (hidden from Insert, flagged in flows that hold a copy), or **Delete** (shows where it is used first, and suggests Deprecate if any flow holds a copy).
- **Export library / Import** saves the library and your custom processors as one file, to share or move to another machine.

The library lives in the app's data folder (desktop) or the data volume (Docker), next to custom processors. Library functions are listed in the help panel under **Your library**.

---

## Variables

**Meta → Variables** holds reusable config values, available in any processor as `vars`:

```python
cutoff = vars["reporting_start_date"]
df = pd.read_sql(f"SELECT * FROM t WHERE d >= '{cutoff}'", get_engine("Prod Postgres"))
```

Treat variables as non-secret config, not a secrets store (use encrypted Connections for credentials). Variables are plain text, and they travel with *Export connections*.

---

## The AI agent

Every Processor, Chart, and Report node has a **Generate with AI** button. Describe what you want in plain language; the agent generates code using your **live upstream schema** (column names, dtypes, and a small sample) for context, so it knows your actual columns. It's engine-aware — a DuckDB node gets SQL, a Polars node gets lazy Polars, an Ibis node gets Ibis, a Report node gets Streamlit.

Flow is review-before-insert: it shows the code, notes whether it had your schema, and you accept or retry. Nothing runs automatically.

### AI providers (Meta → AI)

Configure providers in the UI (keys encrypted at rest). Two-tier setup works nicely:

- **Local** — Ollama with e.g. `qwen2.5-coder:7b`. No key, runs offline. Base URL: `http://localhost:11434` in the desktop app; `http://host.docker.internal:11434` when it runs in Docker. In the Docker case Ollama must also listen beyond loopback — it binds `127.0.0.1` by default, which containers can't reach — so start it with `OLLAMA_HOST=0.0.0.0:11434 ollama serve` (or set that variable in its systemd unit), and keep port 11434 closed to your network in the firewall, since Ollama has no authentication.
- **Premium** — Anthropic Claude with an API key, or any OpenAI-compatible endpoint.

Toggle the active provider with one click; the AgentBox shows which provider generated each snippet. Also supports a legacy `ANTHROPIC_API_KEY` in `.env` as a fallback.

---

## Live editing, and agents building flows (MCP)

Everyone with a project open works on the same copy of it: an edit in one tab appears in the others within a second, and so does what an agent changes. **Save** works as before: it writes the project file, which is what schedules run. **● Unsaved** next to it means there are changes since the last save, yours or anyone's. They're kept on the server, so closing or reloading the page doesn't drop them; click it to go back to the saved version.

An MCP-capable agent (Claude Code, Codex, a local model) can build, edit and run flows while you watch, and you can edit at the same time: a node someone is working on is locked for the other, and a change of yours that can't be applied stays on screen until you decide. It asks before running anything that writes outside SFS, and it can't save. Setup and a two-minute demo: [mcp/README.md](mcp/README.md).

## Reports & Explore

**Explore node** — no code. Connect it, run the flow, then click **Open in Explore** on the node (or in its panel). It opens the node's output from the last run in the Explore view below. Before v1.22 this node published a PyGWalker explorer to the report viewer; reports published that way still show in the viewer as a plain table.

**Explore view** — the **Explore** button in the top bar opens a drag-and-drop explorer (Graphic Walker) inside SFS, over any node output from a flow run or any persisted table. Charts are compiled to SQL and run by DuckDB on the server, so a 30M-row frame answers in well under a second and only the aggregated result reaches the browser. **Show SQL** at the bottom lists every query with its timings. Guardrails: a view returns at most `EXPLORE_ROW_CAP` rows (default 50,000; a banner says when it was capped) and a query is stopped after `EXPLORE_TIMEOUT_S` seconds (default 30). A view can be bookmarked — the URL carries the source (`#/explore?kind=frame&project_id=…&node_id=…`).

**Exploring a database directly** — under **Databases — live** in Explore, open any connection to browse its schemas and tables (with row estimates where the database keeps them), or choose **SQL query…** to explore the result of your own SELECT, written in that database's SQL. No flow is needed. Charts are compiled to the database's own dialect and run there, so only aggregates travel: on ClickHouse a chart over 3M rows typically answers in 10–200 ms. Guardrails for production databases:

- the same row cap, plus a statement timeout enforced by the database itself where it supports one (PostgreSQL, Redshift, MySQL, ClickHouse, Snowflake, Trino); elsewhere SFS stops waiting after `EXPLORE_TIMEOUT_S`
- a SQL source must be a single SELECT — anything else is refused before it reaches the database
- date filters are sent as plain ranges on the column, so indexes and partition pruning still apply
- **use read-only credentials for exploration connections.** A ClickHouse user with `readonly = 1` cannot change any setting, so its timeout falls back to SFS's own; `readonly = 2` keeps the user read-only and lets the server enforce it

**Browsing a large database.** Opening a connection lists its schemas first (collapsed when there are more than three); a schema's tables and views load when you open it. Typing in the search box searches table and schema names *in the database* across all schemas of each open connection, so a catalogue of thousands of tables never loads into the browser. Tables, views, materialized views and partitions have their own icons. PostgreSQL lists every declarative partition as a table; Explore hides partitions (and legacy inheritance children) and shows the partitioned parent, the table you query, with the row estimate of all its partitions. The settings icon beside an open connection changes this per connection: *show partitions* (off), *show views* (on, including materialized views), *show system schemas* (off: `pg_catalog`, `information_schema`, ClickHouse `system`…) and lists of schemas to show only, or to hide. The settings are saved with the connection and export with it.

Median is exact on PostgreSQL, ClickHouse and DuckDB, approximate on Trino, and not offered on MySQL or SQL Server, which have no median aggregate. Dates are bucketed as stored (no time-zone shift); change *Display offset* in a chart's config if your timestamps are in UTC and you want local days.

**Explore → flow** — **Create node** (top right of the chart) adds what you built to the flow you have open, as an unconnected processor, saved:

- *The data, with this chart's filters* (default) — every column of the source, filtered like the chart; the flow does its own shaping. Filters on computed fields (bins, date parts) belong to the chart and are left out, with a note
- *This chart's result* — the aggregated rows the chart shows

From a node output or persisted table you get a **DuckDB** processor over `df` — connect the source node to it. From a database you choose the engine: **pandas** runs the query through `get_engine()` and brings the result into the flow; **SQL ⚡** runs it inside the database and returns only the result.

**Explore → report** — **Save as report** (next to Create node; Docker with the report viewer) saves the chart as a live report in the report viewer. The report runs the chart's query each time it's viewed, through `sfs.read` as the person viewing (cached 5 minutes), and draws the same chart with `st.vega_lite_chart`: bar, line, area, point, tick, rect, pie (arc), text and box plot, with colour, size, opacity, shape, one facet per axis, sorting and stacking; several measures on one axis become one series each; a table view becomes a table. Maps aren't translated (the report shows the data as a table). The chart's filters are fixed as they were. It's saved as a draft: open it from the dialog or the viewer's *Drafts*, check it and publish. The code is ordinary report code, so you can change it afterwards like any report. A chart on a node output reads a cache that a restart clears; persist the node and explore the persisted table for a report that lasts. Create node is unaffected.

**Drill-through** — on a node output or persisted table, **Drill** fetches the detail rows behind a chart point from a live table. Set it up once per source: pick the connection and detail table, and map the fields that identify a row (same-named text and date columns are suggested). The panel lists the chart's points; picking one runs `SELECT * FROM <detail> WHERE …` with that point's values and the chart's filters on the mapped columns, under the same guardrails, showing up to 1,000 rows. Fields without a mapping are listed as not applied — nothing is guessed. **Explore these rows** opens the detail query as a live SQL source.

**Report node** — a data product viewable by people who never open SFS: the optional Streamlit viewer reads a shared DuckDB file. Authored dashboard. Write Streamlit code (or have the AI draft it). Pre-injected: `st`, `df`, `pd`.

```python
c1, c2, c3 = st.columns(3)
c1.metric("Rows", len(df))
c2.metric("Avg salary", f"{df['amount'].mean():,.0f}")
c3.metric("Departments", df['dept_name'].nunique())

st.bar_chart(df.groupby('dept_name')['amount'].mean())
st.dataframe(df)
```

The viewer runs in Docker: start it with `docker compose --profile reports up -d` (see INSTALLATION.md). The **Reports** button in the top bar opens it (it says how to start the viewer when it isn't running), and **Open report** on the node opens that report.

**In the viewer**, the start page is a catalog: search by title, description, folder or tag, filter by folder and tag, sort by name, last update or size. The sidebar lists reports by folder. Each report has its own address (`…:8501/<report>`; links from before 2.6, `?report=<report>`, still work) and an **Open the flow in SFS** link to the flow and node that publish it. The viewer's Streamlit version is shown at the bottom of its sidebar.

**Folder, description and tags** are set on the Report node (*Folder, description and tags in the viewer*) or in Meta → Reports. A blank folder on the node keeps the one set in Meta → Reports, else uses the project's name; `/` makes subfolders (`Finance/Monthly`). A value set on the node replaces the stored one at its next run.

**Report names are shared by every project.** Two Report nodes with the same report name overwrite each other's report; a run whose report was last published by a different node says so on the node and in run history.

**SFS data in report code.** Besides `df`, report code gets `sfs`, which reads any SFS source through SFS itself, as the person viewing the report: what they may see in SFS is what the report can read, and the viewer never holds a password.

```python
orders  = sfs.read(persisted="orders_clean")                        # durable: the usual choice
by_reg  = sfs.read(persisted="orders_clean", sql="SELECT region, sum(amount) AS amount FROM data GROUP BY 1")
targets = sfs.read("Sales PG", sql="SELECT region, target FROM targets")   # runs in the database
recent  = sfs.read("Sales PG", table="public.orders", columns=["region", "amount"], limit=10_000)
last    = sfs.read(flow="<flow id>", node="<node id>")               # a node's last output (a cache)
other   = sfs.read(report="monthly_sales")                          # another report's data
st.bar_chart(orders.merge(targets, on="region").set_index("region")[["amount", "target"]])
```

Reads are cached for 5 minutes (`fresh=True` reads again), stop at 1,000,000 rows (`REPORTS_READ_ROW_CAP`; the report says so when it cut) and 120 s (`REPORTS_READ_TIMEOUT_S`). A connection's SQL must be one read query, as in Explore; with a persisted table, node output or report, `sql=` is one DuckDB query over it, named `data`. Reading needs the *query data* permission. Node outputs are a cache that clearing or a restart removes; persist the node for data a report relies on. `sfs.sources()` lists what you can read.

**Live reports and drafts.** A report doesn't need a flow: a *live* report is just code reading with `sfs.read`, shown with ⚡. Changes made in the viewer, a new live report or new code for an existing one, wait as **drafts** (the viewer's *Drafts* section) until someone publishes them: the draft page shows what changed, a preview and **Publish** / **Discard**. Publishing new code for a report a Report node publishes changes that node's code too, so its next run keeps it; if the flow was open in the editor with the old code, saving or running it keeps the new code (an edit you make there still wins).

**Problems** (in the viewer) renders every report on the viewer's Streamlit and lists the ones that fail or use something deprecated or removed, the same check as `check_reports.py`.

**The viewer's assistant** (*Assistant* in the viewer's menu) works with the AI provider set in Meta → AI, through SFS: the key stays in SFS, and it reads only what the signed-in person may read. It needs a model that can call tools. In the community edition it has one mode, **Fix for this Streamlit**: it reads a report, renders it on the viewer's Streamlit, changes only what the errors and deprecation warnings require, renders the result again until it's clean, and saves a draft with a note of each change for you to publish. **Fix with the assistant** on the Problems page starts it on that report. Creating, editing and analysing reports with the assistant come with SFS Enterprise.

**Meta → Reports** lists every published report: folder, rows, last published, and the nodes that publish it (click one to open it). It marks **orphaned** reports (nothing publishes them any more: the node was deleted or renamed, its report name changed, or its flow or project deleted), **clashes** (two nodes publish one name) and **stale** reports (not published for 90 days, `REPORTS_STALE_DAYS`). From there you can change a report's title, folder, description and tags, **delete** reports, and **compact** `reports.duckdb`: deleting frees space for new reports, but the file only shrinks when compacted. SFS never deletes a report on its own; when a save stops publishing one (the node deleted or renamed), it offers to delete it, unticked.

---

## Charts inline

The **Chart View** node renders inside the canvas. Set `result` to an ECharts option dict (most reliable), a Plotly figure, or draw with matplotlib.

```python
# ECharts
df_m = df.groupby('dept_name')['amount'].mean()
result = {
    "xAxis": {"data": df_m.index.tolist()},
    "yAxis": {},
    "series": [{"type": "bar", "data": df_m.values.tolist()}]
}
```

```python
# Plotly
import plotly.express as px
result = px.line(df, x="year", y="avg_salary", color="dept_name")
```

---

## Scheduling

On the **Trigger** node, switch Run Mode to **Schedule** and set a cron expression + timezone.

```
0 6 * * 1-5     # weekdays at 06:00
0 */4 * * *     # every 4 hours
30 2 1 * *      # 02:30 on the 1st of each month
```

**Advanced scheduling**, on the same trigger node:

- **Retries** with **exponential backoff** (`wait × 2^(attempt−1)`). By default a retry runs **only what failed** and what depends on it: loads that already succeeded aren't repeated, their outputs feed the rest, and branches a Router ruled out stay ruled out. *A retry runs → The whole flow again* restores the old behaviour. A run stopped with the Stop button isn't retried.
- **Failure alerting** — Slack webhook + email (configure them in **Meta → Settings → Failure alerts**)
- **Calendar rules** — weekdays-only, and a skip-dates list for holidays
- **Run history / audit** — every run and retry recorded, visible in **Meta → Runs** (status, trigger, attempt, duration, node counts, errors)

A schedule runs only while its flow is **active** (the dot on the flow tab). Schedules are loaded when the backend starts, so they survive restarts.

**Stop** (top bar, while a flow runs) stops it on the server: no further node starts, DuckDB queries are interrupted, and `fast_write` and streamed reads stop at their next batch. Code in the middle of one pandas or Polars call can't be stopped from outside; the run stops as soon as that call returns. Run history shows the run as *cancelled*.

### Incremental loads: state between runs

A flow can keep small values from one run to the next with `get_state` and `set_state`, typically the watermark of an incremental load:

```python
since = get_state("watermark", datetime(2000, 1, 1))
df = fast_read("warehouse", sql=f"SELECT * FROM sales WHERE updated_at > '{since:%Y-%m-%d %H:%M:%S}'")
n = write_delta(df, "gold/sales", "lake", replace_where={"dt": sorted(df["dt"].unique())}) if len(df) else 0
if len(df):
    set_state("watermark", df["updated_at"].max())
df = pd.DataFrame({"rows": [n]})
```

- A run sees what the **last successful run** saved. Its own `set_state` calls are saved only if no node fails and the run isn't stopped, so a failed run's retry starts from the old watermark: nothing is skipped.
- Values: numbers, text, lists, dicts, dates, datetimes and decimals (they come back as the same types), up to 1 MB each. For data, use a table or a file.
- The trigger panel shows the flow's **Saved state**, and resetting a value makes the next run start from its default, e.g. a full reload.

---

## Moving flows and projects between machines

**Export**: right-click a flow tab → *Export flow*, or hover a project in the project picker → the download icon. You get one `<name>.sfs.json` file holding the flows (nodes, edges, code, imports, functions, settings), the definitions of the custom processors they use, and a manifest of what they need: connection names, custom processors, and plugin engines with their versions. It never holds the frame cache, persisted data, credentials or run history. Exporting the same flows twice gives the same file.

**Import**: in the project picker, *Import* (as a new project) or *Import flows* (into the open project). SFS shows what the file needs first:

- **Connections not found here** each get a dropdown: map it to one of your connections (nodes and code that name it are rewritten), or leave it unresolved, and nodes using it show *connection not found* until you add it.
- **Plugin engines not installed** are listed by name and version. Their nodes keep their engine and run on pandas until the plugin is installed, like any unknown engine.
- **Custom processors** in the file that you don't have are added to your toolbar.

Every id (project, flows, nodes, edges) is new, so an import never collides with what you have. **Imported flows come in turned off**, so no schedule starts until you turn it on. A file from a newer SFS is refused with a message naming its version; files from older versions are upgraded as they are read.

**Project files are deterministic.** Saving a flow you haven't changed writes the same bytes: sorted keys, nodes and edges ordered by id, positions in whole pixels, code as plain multi-line strings, and no canvas state (selection, drag, measured sizes). Exports diff cleanly, and so will flows kept in Git.

---

## Deleting projects and flows

- **Delete a project** from the project picker (hover a project, click the bin) and type its name to confirm. It moves to the **Trash** (bottom of the picker), where it can be restored or deleted permanently. Restored flows come back **turned off**, so no schedule starts firing until you turn it on again.
- **Delete a flow** with the × on its tab. The project is saved straight away.
- Either way, the deleted flows' schedules stop and their cached node outputs are removed (running again recreates them). Run history is kept.
- **Persisted tables** (local DuckDB) are kept unless you tick *Also delete persisted tables*. Only tables no other flow persists to are offered; tables persisted to a database connection are never touched.
- **Reports** are kept unless you tick *Also delete reports*: people may still look at them in the report viewer. Only reports no other flow publishes are offered. Kept ones show as orphaned in Meta → Reports.
- Deleting is refused while a flow that would be deleted is running.

---

## Worked example: warehouse-to-warehouse transfer

Move salary data from Snowflake to BigQuery, orchestrated by SFS — the data never touches your machine.

```
[Trigger: schedule 0 5 * * *]
        │
[Processor · SQL engine · target = Snowflake]
   COPY INTO @gcs_stage/salary
   FROM (SELECT employee_id, amount, from_date, to_date
         FROM employees.salary
         WHERE from_date >= DATEADD(day, -1, CURRENT_DATE))
   FILE_FORMAT = (TYPE = PARQUET);
        │
[Processor · SQL engine · target = BigQuery]
   LOAD DATA INTO analytics.salary_daily
   FROM FILES (format='PARQUET', uris=['gs://my-stage/salary/*']);
        │
[Processor · SQL engine · target = BigQuery]   -- validation
   SELECT COUNT(*) AS rows_loaded FROM analytics.salary_daily;
        │
[Table View]   -- the small validation result is fine to pull into pandas
```

Both bulk steps run inside the warehouses; only the final count crosses into SFS.

---

## Worked example: daily P&L dashboard

```
[Trigger: schedule 0 6 * * 1-5, retries=2, alert_on_failure=on, weekdays_only=on]
        │
[Processor · pandas]   read raw P&L from Postgres, cast dates
        │
[Processor · DuckDB]   SELECT ... aggregate by cost center & month
        │
[Persist: ON → local]  checkpoint the aggregate
        │
        ├─[Report node]   authored Streamlit KPI dashboard
        └─[Explore node]  ad-hoc slicing in the Explore view
```

Runs every weekday at 06:00, retries twice with backoff on failure, alerts on final failure, publishes a curated dashboard, and keeps the aggregate ready for ad-hoc slicing in Explore.

---

## Tips

- **Inspect liberally.** Click any node after a run to see its data. Tap edges you're unsure about.
- **Persist heavy nodes** early in development so you're not re-running expensive source queries on every iteration.
- **Keep engines per-node.** Use pandas for the fiddly Python bits and SQL/DuckDB/Polars for the heavy relational work; the Arrow boundaries between them are cheap.
- **Let the agent draft, then read it.** Especially for charts and Streamlit reports where the boilerplate is tedious.
- **Push down at scale.** The further you push filtering/aggregation toward the source (SQL/Ibis engines, or SQL in a pandas node), the less data crosses into SFS.
- **Light or dark.** **Meta → Settings → Appearance** switches between the dark theme, a light one, or following your system setting. The choice is saved per browser. Charts you write yourself keep the colours their code sets.
