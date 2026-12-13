"""
Sidewinder Flow Studio — Report Viewer

Shows the reports Report nodes publish into reports.duckdb. Reading and
rendering live in render.py (shared with check_reports.py), which never holds
the file open, so the SFS backend (the single writer) is never blocked.

Runs as the `reports` service: docker compose --profile reports up -d

Shows reports only to a browser signed in to SFS: it passes the browser's SFS
session cookie (sent to this port too, cookies don't depend on the port) to
the backend's /api/auth/status. If the backend can't be asked, it shows
nothing (SFS_API_URL, default http://localhost:8000).
"""
import json
import os
import time
import urllib.request

import streamlit as st

from render import load_meta, render

st.set_page_config(page_title="SFS Reports", page_icon="🐍", layout="wide")

SFS_API_URL = os.getenv("SFS_API_URL", "http://localhost:8000").rstrip("/")


def _sign_in_problem() -> str | None:
    """None when this browser may see reports; otherwise what to tell it."""
    cookie = st.context.cookies.get("sfs_session")
    headers = {"Cookie": f"sfs_session={cookie}"} if cookie else {}
    try:
        with urllib.request.urlopen(urllib.request.Request(f"{SFS_API_URL}/api/auth/status", headers=headers),
                                    timeout=5) as r:
            status = json.load(r)
    except Exception as e:                    # noqa: BLE001 — fail closed
        return f"The viewer can't reach SFS to check that you're signed in ({e}). It looks for SFS at {SFS_API_URL}."
    if status.get("signed_in") and "data.view" in status.get("permissions", []):
        return None
    if status.get("signed_in"):
        return "Your SFS account can't see report data."
    return "Sign in to Sidewinder Flow Studio in this browser, then reload this page."


_problem = _sign_in_problem()
if _problem:
    st.title("SFS Reports")
    st.warning(_problem)
    st.stop()


meta = load_meta()

# ── Sidebar: report list ──────────────────────────────────────────────────────
st.sidebar.markdown("## 🐍 SFS Reports")

if meta.empty:
    st.sidebar.info("No reports published yet.")
    st.title("Sidewinder Flow Studio — Reports")
    st.markdown(
        "Add a **Report** node to a flow and run it. "
        "Published reports appear here automatically."
    )
    st.stop()

default = st.query_params.get("report")
names = meta["name"].tolist()
idx = names.index(default) if default in names else 0
selected = st.sidebar.radio("Reports", names, index=idx, format_func=lambda n: (
    f"{'🔍' if meta.set_index('name').loc[n, 'kind'] == 'explore' else '📊'} {n}"
))

row = meta.set_index("name").loc[selected]
st.sidebar.caption(
    f"{int(row['row_count']):,} rows · updated "
    f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(row['updated_at']))}"
)
if st.sidebar.button("↻ Refresh data"):
    st.cache_data.clear()
    st.rerun()
st.sidebar.caption(f"Streamlit {st.__version__}")

# ── Render ────────────────────────────────────────────────────────────────────
render(selected, row)
