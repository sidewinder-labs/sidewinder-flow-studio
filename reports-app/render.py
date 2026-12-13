"""
Read and render published reports — shared by the viewer (app.py) and
check_reports.py, so a check renders a report exactly as the viewer does.

Reads reports.duckdb with SHORT-LIVED read-only connections — open, query,
close. Never holds the file open, so the SFS backend (the single writer) is
never blocked. (DuckDB allows many read-only processes OR one writer — a held
reader blocks the writer, especially on Windows.)
"""
from __future__ import annotations

import os
import time

import duckdb
import pandas as pd
import streamlit as st

DB_PATH = os.getenv("REPORTS_DB", "../backend/reports_data/reports.duckdb")


def query(sql: str, params: list | None = None) -> pd.DataFrame:
    """Open → query → close. Retries briefly if the writer has the file."""
    last_err: Exception | None = None
    for _ in range(6):
        try:
            con = duckdb.connect(DB_PATH, read_only=True)
            try:
                return con.execute(sql, params or []).df()
            finally:
                con.close()
        except Exception as e:  # writer holds the file, or file not created yet
            last_err = e
            time.sleep(0.4)
    raise last_err  # type: ignore[misc]


def _tag_list(t) -> list[str]:
    """A tags cell as a list: DuckDB gives a list or array, a missing one is
    None, NaN or pd.NA depending on pandas."""
    if isinstance(t, str) or not hasattr(t, "__iter__"):
        return []
    return [str(x) for x in t]


META_COLUMNS = ["name", "kind", "code", "row_count", "updated_at", "title", "folder", "description",
                "tags", "project_id", "flow_id", "node_id", "created_at", "status"]


def load_meta() -> pd.DataFrame:
    """Every published report, newest first. Files written before SFS 2.6
    lack the newer columns; they read as empty."""
    try:
        df = query("SELECT * FROM _reports ORDER BY updated_at DESC")
    except Exception:
        return pd.DataFrame(columns=META_COLUMNS)
    for c in META_COLUMNS:
        if c not in df.columns:
            df[c] = None
    for c in ("kind", "code", "title", "folder", "description", "project_id", "flow_id", "node_id", "status"):
        # Built as object: pandas 3 would infer str and turn None back into NaN
        df[c] = pd.Series([v if isinstance(v, str) and v != "" else None for v in df[c]],
                          index=df.index, dtype=object)
    df["title"] = df["title"].where(df["title"].notna(), df["name"])
    df["tags"] = df["tags"].apply(_tag_list)
    return df[df["status"] != "draft"][META_COLUMNS].reset_index(drop=True)


def load_drafts() -> pd.DataFrame:
    """Changes waiting to be published (made in the viewer, by a person or the
    assistant)."""
    cols = ["name", "kind", "title", "code", "folder", "description", "tags", "note", "author",
            "created_at", "base_code"]
    try:
        # Look before reading: query() retries on errors, and most files have no drafts table
        if query("SELECT 1 AS x FROM duckdb_tables() WHERE table_name = '_report_drafts'").empty:
            return pd.DataFrame(columns=cols)
        df = query("SELECT * FROM _report_drafts ORDER BY created_at DESC")
    except Exception:
        return pd.DataFrame(columns=cols)
    for c in ("kind", "title", "code", "folder", "description", "note", "author", "base_code"):
        df[c] = pd.Series([v if isinstance(v, str) and v != "" else None for v in df[c]],
                          index=df.index, dtype=object)
    df["title"] = df["title"].where(df["title"].notna(), df["name"])
    df["tags"] = df["tags"].apply(_tag_list)
    return df[cols]


def draft_row(draft: pd.Series, meta: pd.DataFrame) -> pd.Series:
    """What render() needs to preview a draft: the published report's row, or
    a new live report's."""
    if draft["name"] in set(meta["name"]):
        row = meta.set_index("name").loc[draft["name"]].copy()
        row["name"] = draft["name"]
    else:
        row = pd.Series({"name": draft["name"], "kind": "live", "row_count": 0, "updated_at": 0.0})
    row["title"] = draft["title"]
    return row


# Cache the DATA (not a connection), keyed by table + freshness stamp so a
# re-published report invalidates automatically.
@st.cache_data(ttl=300, show_spinner=False)
def load_table(name: str, updated_at: float) -> pd.DataFrame:
    return query(f'SELECT * FROM "{name}"')


class ReportError(Exception):
    """The report's own code failed."""


# ── sfs: SFS data in report code ──────────────────────────────────────────────
#
# sfs.read(...) reads any SFS connection, persisted table, node output or other
# report through the SFS backend (POST /api/data/read), as the person viewing
# the report: their sign-in (the sfs_session cookie) goes with the request, so
# they see only what SFS lets them see, and the viewer never holds a
# credential. Headless runs (check_reports.py) use SFS_API_TOKEN instead.

SFS_API_URL = os.getenv("SFS_API_URL", "http://localhost:8000").rstrip("/")


class SFSReadError(Exception):
    """SFS refused or failed a read; the message says why."""


def _auth_headers() -> dict:
    token = os.getenv("SFS_API_TOKEN", "")
    if token:
        return {"Authorization": f"Bearer {token}"}
    try:
        cookie = st.context.cookies.get("sfs_session")
    except Exception:                                   # no browser session (bare run)
        cookie = None
    return {"Cookie": f"sfs_session={cookie}"} if cookie else {}


def _post(path: str, body: dict | None, headers: dict):
    import json
    import urllib.error
    import urllib.request
    req = urllib.request.Request(f"{SFS_API_URL}{path}", method="POST" if body is not None else "GET",
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={**headers, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            return r.read(), r.headers           # case-insensitive lookups
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read()).get("detail", "")
        except Exception:
            detail = ""
        raise SFSReadError(detail or f"SFS answered {e.code}") from None
    except urllib.error.URLError as e:
        raise SFSReadError(f"Can't reach SFS at {SFS_API_URL} ({e.reason})") from None


@st.cache_data(ttl=300, show_spinner="Reading from SFS…")
def _read_cached(spec: tuple, auth: tuple, report: str) -> pd.DataFrame:
    import pyarrow as pa
    data, headers = _post("/api/data/read", dict(spec), {**dict(auth), "X-SFS-Report": report})
    df = pa.ipc.open_stream(data).read_all().to_pandas()
    df.attrs["sfs_truncated"] = headers.get("X-SFS-Truncated") == "1"
    return df


class SFS:
    """What report code sees as `sfs`."""

    def __init__(self, report: str = ""):
        self._report = report

    def read(self, connection: str | None = None, *, table: str | None = None, sql: str | None = None,
             persisted: str | None = None, flow: str | None = None, node: str | None = None,
             report: str | None = None, columns: list[str] | None = None, limit: int | None = None,
             fresh: bool = False) -> pd.DataFrame:
        """One SFS source as a DataFrame, cached for 5 minutes (fresh=True reads again):

            sfs.read("Sales PG", table="public.orders")
            sfs.read("Sales PG", sql="SELECT region, sum(amount) AS total FROM orders GROUP BY 1")
            sfs.read(persisted="orders_clean")            # durable: the usual choice
            sfs.read(flow="<flow id>", node="<node id>")  # last run's output (a cache)
            sfs.read(report="monthly_sales")              # another report's data
        """
        spec = {k: v for k, v in dict(connection=connection, table=table, sql=sql, persisted=persisted,
                                       flow=flow, node=node, report=report, columns=columns,
                                       limit=limit).items() if v is not None}
        if connection and not (table or sql):
            raise SFSReadError("With a connection, give table= or sql=")
        key = tuple(sorted((k, tuple(v) if isinstance(v, list) else v) for k, v in spec.items()))
        auth = tuple(sorted(_auth_headers().items()))
        if fresh:
            _read_cached.clear()
        df = _read_cached(key, auth, self._report)
        if df.attrs.get("sfs_truncated"):
            st.caption(f"Only the first {len(df):,} rows were read. Filter or aggregate in the source.")
        return df

    def sources(self) -> dict:
        """What you can read: connections, persisted tables, node outputs, reports."""
        import json
        data, _ = _post("/api/data/sources", None, _auth_headers())
        return json.loads(data)


def render(name: str, row: pd.Series, code: str | None = None, raise_errors: bool = False) -> None:
    """Draw one report. `code` replaces the published code (a draft being
    checked). With raise_errors, a failing report raises instead of showing
    the error on the page."""
    if row["kind"] == "explore":
        # Published by an Explore node before v1.22. Explore now runs inside SFS,
        # so only a preview is loaded here — these tables can be tens of millions of rows.
        st.markdown(f"### 🔍 {row.get('title') or name}")
        st.info("Explore has moved into Sidewinder Flow Studio. Re-run the flow and use "
                "**Open in Explore** on the Explore node. Below: the first 1,000 rows it last published.")
        st.dataframe(query(f'SELECT * FROM "{name}" LIMIT 1000'))
        return

    # A live report has no published table: its code reads with sfs.read
    df = pd.DataFrame() if row["kind"] == "live" else load_table(name, float(row["updated_at"]))
    st.markdown(f"### {'⚡' if row['kind'] == 'live' else '📊'} {row.get('title') or name}")
    code = row["code"] if code is None else code
    code = code if isinstance(code, str) else ""
    if not code.strip():
        st.dataframe(df)
        return
    try:
        exec(code, {"st": st, "df": df, "pd": pd, "duckdb": duckdb, "sfs": SFS(name)})  # noqa: S102
    except Exception as e:
        if raise_errors:
            raise ReportError(f"{type(e).__name__}: {e}") from e
        st.error(f"Report code error: {e}")
        with st.expander("Report code"):
            st.code(code, language="python")
