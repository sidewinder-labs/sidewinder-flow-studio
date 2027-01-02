"""
Sidewinder Flow Studio — Report Viewer

Shows the reports Report nodes publish into reports.duckdb. Reading and
rendering live in render.py (shared with check_reports.py), which never holds
the file open, so the SFS backend (the single writer) is never blocked.

The start page is a catalog (search, folders, tags); the sidebar menu groups
reports by folder. Each report has its own address (/<report>); links from
before 2.6 (/?report=<report>) still open it. Each report links back to the
flow that publishes it.

Runs as the `reports` service: docker compose --profile reports up -d

Shows reports only to a browser signed in to SFS: it passes the browser's SFS
session cookie (sent to this port too, cookies don't depend on the port) to
the backend's /api/auth/status, and asks /api/reports/visible which reports that
person may see. If the backend can't be asked, it shows
nothing (SFS_API_URL, default http://localhost:8000).
"""
import json
import os
import time
import urllib.parse
import urllib.request

import pandas as pd
import streamlit as st

import assistant
from render import load_drafts, load_meta, render

st.set_page_config(page_title="SFS Reports", page_icon="🐍", layout="wide")

SFS_API_URL = os.getenv("SFS_API_URL", "http://localhost:8000").rstrip("/")
# Where browsers open SFS, for "Open in SFS" links. Blank: this page's host on
# SFS_PORT (the frontend's port in docker compose).
SFS_PUBLIC_URL = os.getenv("SFS_PUBLIC_URL", "").rstrip("/")
SFS_PORT = os.getenv("SFS_PORT", "8080")


def _ask(path: str):
    cookie = st.context.cookies.get("sfs_session")
    headers = {"Cookie": f"sfs_session={cookie}"} if cookie else {}
    with urllib.request.urlopen(urllib.request.Request(f"{SFS_API_URL}{path}", headers=headers), timeout=5) as r:
        return json.load(r)


def _sign_in_problem() -> str | None:
    """None when this browser may see reports; otherwise what to tell it."""
    try:
        status = _ask("/api/auth/status")
    except Exception as e:                    # noqa: BLE001 — fail closed
        return f"The viewer can't reach SFS to check that you're signed in ({e}). It looks for SFS at {SFS_API_URL}."
    if status.get("signed_in") and "data.view" in status.get("permissions", []):
        return None
    if status.get("signed_in"):
        return "Your SFS account can't see report data."
    return "Sign in to Sidewinder Flow Studio in this browser, then reload this page."


_problem = _sign_in_problem()
if not _problem:
    try:
        # This file is read directly, so what this person may see comes from SFS
        allowed = _ask("/api/reports/visible")
    except Exception as e:                    # noqa: BLE001 — fail closed
        _problem = f"The viewer can't ask SFS which reports you may see ({e})."
if _problem:
    st.title("SFS Reports")
    st.warning(_problem)
    st.stop()


def _sfs_base() -> str | None:
    if SFS_PUBLIC_URL:
        return SFS_PUBLIC_URL
    url = urllib.parse.urlsplit(st.context.url or "")
    return f"{url.scheme}://{url.hostname}:{SFS_PORT}" if url.hostname else None


def _sfs_link(row: pd.Series) -> str | None:
    """The flow (and node) that publishes this report, opened in SFS."""
    base = _sfs_base()
    if not base or not row.get("project_id"):
        return None
    q = urllib.parse.urlencode({"project": row["project_id"], "flow": row["flow_id"] or "",
                                "node": row["node_id"] or ""})
    return f"{base}/#/flow?{q}"


def _when(t) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(float(t))) if t and t == t else "—"


def _icon(row: pd.Series) -> str:
    return "🔍" if row["kind"] == "explore" else "📊"


def _visible(name: str) -> bool:
    """Reports of projects this person sees; `others`: and of no known project."""
    return allowed["all"] or name in allowed["names"] or (allowed["others"] and name not in allowed["hidden"])


meta = load_meta()
meta = meta[meta["name"].map(_visible).astype(bool)].reset_index(drop=True)


def _report_page(row: pd.Series):
    def page():
        st.sidebar.caption(f"{int(row['row_count'] or 0):,} rows · updated {_when(row['updated_at'])}")
        if st.sidebar.button("↻ Refresh data"):
            st.cache_data.clear()
            st.rerun()
        if link := _sfs_link(row):
            st.sidebar.link_button("Open the flow in SFS", link)
        if row.get("description"):
            st.caption(row["description"])
        render(row["name"], row)
    page.__name__ = f"report_{row['name']}"
    return st.Page(page, title=row["title"], icon=_icon(row), url_path=row["name"])


def _catalog(pages: dict[str, st.Page]):
    def page():
        st.title("Reports")
        if meta.empty:
            st.markdown("No reports yet. Add a **Report** node to a flow and run it: "
                        "published reports appear here.")
            return
        folders = sorted({f for f in meta["folder"].dropna() if f})
        tags = sorted({t for ts in meta["tags"] for t in ts})
        c1, c2, c3, c4 = st.columns([3, 2, 2, 1.4])
        text = c1.text_input("Search", placeholder="Title, description, folder or tag",
                             label_visibility="collapsed")
        pick_folders = c2.multiselect("Folders", folders, placeholder="All folders", label_visibility="collapsed")
        pick_tags = c3.multiselect("Tags", tags, placeholder="All tags", label_visibility="collapsed")
        order = c4.selectbox("Sort", ["Recently updated", "Name", "Rows"], label_visibility="collapsed")

        shown = meta
        if text:
            t = text.lower()
            hay = (shown["title"].fillna("") + " " + shown["description"].fillna("") + " "
                   + shown["folder"].fillna("") + " " + shown["tags"].apply(" ".join) + " " + shown["name"])
            shown = shown[hay.str.lower().str.contains(t, regex=False)]
        if pick_folders:
            shown = shown[shown["folder"].isin(pick_folders)]
        if pick_tags:
            shown = shown[shown["tags"].apply(lambda ts: bool(set(ts) & set(pick_tags)))]
        shown = (shown.sort_values("title", key=lambda s: s.str.lower()) if order == "Name"
                 else shown.sort_values("row_count", ascending=False) if order == "Rows"
                 else shown.sort_values("updated_at", ascending=False))

        st.caption(f"{len(shown)} of {len(meta)} reports")
        for _, row in shown.head(300).iterrows():
            with st.container(border=True):
                a, b = st.columns([4, 2])
                a.page_link(pages[row["name"]], label=row["title"], icon=_icon(row))
                if row.get("description"):
                    a.caption(row["description"])
                bits = [row["folder"] or "Unfiled", f"{int(row['row_count'] or 0):,} rows",
                        f"updated {_when(row['updated_at'])}"]
                b.caption(" · ".join(bits) + ("  \n" + " ".join(f"`{t}`" for t in row["tags"]) if row["tags"] else ""))
        if len(shown) > 300:
            st.caption("Showing the first 300. Search or filter to narrow the list.")
    return st.Page(page, title="All reports", icon="🗂️", url_path="catalog", default=True)


# ── Navigation: the catalog, then one section per folder ─────────────────────
pages = {row["name"]: _report_page(row) for _, row in meta.iterrows()}
catalog = _catalog(pages)
# Checking, fixing and drafts are for people who can change reports
problems = st.Page(assistant.problems_page, title="Problems", icon="🩺", url_path="problems")
helper = st.Page(assistant.assistant_page, title="Assistant", icon="✨", url_path="assistant")
st.session_state["assistant_page"] = helper
sections: dict[str, list] = {"": [catalog, problems, helper] if allowed["edit"] else [catalog]}
st.session_state["visible_reports"] = set(meta["name"])
drafts = load_drafts()
drafts = drafts[drafts["name"].map(lambda n: allowed["edit"] and _visible(n)).astype(bool)]
for _, row in meta.sort_values("title", key=lambda s: s.str.lower()).iterrows():
    folder = " / ".join(p.strip() for p in (row["folder"] or "Unfiled").split("/") if p.strip()) or "Unfiled"
    sections.setdefault(folder, []).append(pages[row["name"]])
sections = {"": sections.pop("")} | dict(sorted(sections.items(), key=lambda kv: kv[0].lower()))
if not drafts.empty:
    sections = {"": sections.pop(""), "Drafts": [assistant.draft_page(d, meta) for _, d in drafts.iterrows()]} \
        | sections

st.sidebar.markdown("## 🐍 SFS Reports")
current = st.navigation(sections, expanded=12)

# Links from before 2.6: /?report=<name>
wanted = st.query_params.get("report")
if wanted in pages and current.url_path == "":            # the catalog is the default page
    st.switch_page(pages[wanted])

st.sidebar.caption(f"Streamlit {st.__version__}")
if flash := st.session_state.pop("flash", None):
    st.toast(flash)
current.run()
