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


META_COLUMNS = ["name", "kind", "code", "row_count", "updated_at"]


def load_meta() -> pd.DataFrame:
    try:
        return query(f"SELECT {', '.join(META_COLUMNS)} FROM _reports ORDER BY updated_at DESC")
    except Exception:
        return pd.DataFrame(columns=META_COLUMNS)


# Cache the DATA (not a connection), keyed by table + freshness stamp so a
# re-published report invalidates automatically.
@st.cache_data(ttl=300, show_spinner=False)
def load_table(name: str, updated_at: float) -> pd.DataFrame:
    return query(f'SELECT * FROM "{name}"')


class ReportError(Exception):
    """The report's own code failed."""


def render(name: str, row: pd.Series, code: str | None = None, raise_errors: bool = False) -> None:
    """Draw one report. `code` replaces the published code (a draft being
    checked). With raise_errors, a failing report raises instead of showing
    the error on the page."""
    if row["kind"] == "explore":
        # Published by an Explore node before v1.22. Explore now runs inside SFS,
        # so only a preview is loaded here — these tables can be tens of millions of rows.
        st.markdown(f"### 🔍 {name}")
        st.info("Explore has moved into Sidewinder Flow Studio. Re-run the flow and use "
                "**Open in Explore** on the Explore node. Below: the first 1,000 rows it last published.")
        st.dataframe(query(f'SELECT * FROM "{name}" LIMIT 1000'))
        return

    df = load_table(name, float(row["updated_at"]))
    st.markdown(f"### 📊 {name}")
    code = row["code"] if code is None else code
    code = code or ""
    if not code.strip():
        st.dataframe(df)
        return
    try:
        exec(code, {"st": st, "df": df, "pd": pd, "duckdb": duckdb})  # noqa: S102
    except Exception as e:
        if raise_errors:
            raise ReportError(f"{type(e).__name__}: {e}") from e
        st.error(f"Report code error: {e}")
        with st.expander("Report code"):
            st.code(code, language="python")
