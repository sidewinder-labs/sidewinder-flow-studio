"""Managing published reports (Meta → Reports).

Report nodes publish into one DuckDB file, reports.duckdb: a table per report
plus a row in _reports, which the Streamlit viewer lists. What grows:

- orphans: a report nothing publishes any more (the Report node was deleted
  or renamed, its report name changed, or its flow or project deleted). SFS
  never drops one on its own: people outside SFS may be looking at it. It
  lists them, and offers to drop them when a save or a deletion leaves them
  behind.
- stale reports: not published for REPORTS_STALE_DAYS (a schedule stopped).
- the file: compact() copies it into a fresh file (app.core.duckdb_compact).

Who publishes a report is worked out from the saved projects, the way the
executor names reports (report_for), so a clash, two Report nodes with one
name, shows as two writers. Each report also records the node that published
it last (publish_report).
"""
from __future__ import annotations

import logging
import time

from app.core import duckdb_compact, report_store
from app.core.config import settings

log = logging.getLogger("sfs.reports")


class Busy(Exception):
    """Refused because a flow is running."""


# ── Who publishes what ───────────────────────────────────────────────────────

def report_for(node: dict) -> str | None:
    """The report a node publishes, named as the executor names it, or None."""
    if node.get("type") != "report_out":
        return None
    data = node.get("data") or {}
    return report_store.sanitize_table(data.get("report_name") or data.get("label") or node.get("type", ""))


def flow_reports(flows: list[dict]) -> set[str]:
    return {r for f in flows for n in f.get("nodes", []) if (r := report_for(n))}


def _projects() -> list[dict]:
    from app.services.persist_service import _projects
    return _projects()


def _label(node: dict) -> str:
    return (node.get("data") or {}).get("label") or node.get("type", "")


def writers() -> dict[str, list[dict]]:
    """report → every saved Report node that publishes it."""
    out: dict[str, list[dict]] = {}
    for p in _projects():
        for f in p.get("flows", []):
            for n in f.get("nodes", []):
                if r := report_for(n):
                    out.setdefault(r, []).append({
                        "project_id": p["id"], "project": p.get("name", ""),
                        "flow_id": f["id"], "flow": f.get("name", ""),
                        "node_id": n["id"], "label": _label(n),
                    })
    return out


def node_meta(data: dict, project_id: str, report_name: str) -> dict:
    """Title, folder, description and tags as the Report node sets them. A
    blank folder keeps the one set in Meta → Reports, else the project's name
    (default_folder)."""
    from app.services import project_service
    tags = [t.strip() for t in (data.get("report_tags") or []) if str(t).strip()]
    return {"title": report_name, "folder": (data.get("report_folder") or "").strip() or None,
            "default_folder": (project_service.get_project(project_id) or {}).get("name") or None,
            "description": (data.get("report_description") or "").strip() or None, "tags": tags or None}


def _where(project_id: str | None, flow_id: str | None, node_id: str | None) -> str:
    for p in _projects():
        if p["id"] != project_id:
            continue
        for f in p.get("flows", []):
            if f["id"] != flow_id:
                continue
            node = next((n for n in f.get("nodes", []) if n["id"] == node_id), None)
            what = f"node “{_label(node)}”" if node else "a node since deleted"
            return f"{what} in flow “{f.get('name', '')}” (project “{p.get('name', '')}”)"
        return f"a flow since deleted in project “{p.get('name', '')}”"
    return "a project since deleted"


def clash_message(report: str, clash: dict | None) -> str | None:
    """What a run says when its report was last published by another node."""
    if not clash:
        return None
    return (f"Report “{report}” was last published by {_where(**clash)}. "
            "Two Report nodes with the same report name overwrite each other: rename one.")


def reports_being_written() -> set[str]:
    """Reports a flow that is running now publishes (as saved)."""
    from app.engine.active_runs import all_running
    running = set(all_running())
    if not running:
        return set()
    out = set()
    for p in _projects():
        out |= flow_reports([f for f in p.get("flows", []) if (p["id"], f["id"]) in running])
    return out


def left_behind(project_id: str, incoming_flows: list[dict]) -> list[dict]:
    """Reports the saved version of the project publishes and this save stops
    publishing, that exist and that no other project publishes. Each with the
    nodes that published it."""
    from app.services import project_service
    stored = (project_service.get_project(project_id) or {}).get("flows", [])
    before: dict[str, list[str]] = {}
    for f in stored:
        for n in f.get("nodes", []):
            if r := report_for(n):
                before.setdefault(r, []).append(_label(n))
    gone = set(before) - flow_reports(incoming_flows)
    if not gone:
        return []
    elsewhere = set()
    for p in _projects():
        if p["id"] != project_id:
            elsewhere |= flow_reports(p.get("flows", []))
    return [{"report": r, "nodes": sorted(set(before[r]))}
            for r in sorted(gone - elsewhere) if report_store.has_report(r)]


def droppable(project_id: str, going: list[dict], staying: list[dict]) -> list[str]:
    """Reports of flows that go, that exist and that nothing else publishes."""
    keep = flow_reports(staying)
    for p in _projects():
        if p["id"] != project_id:
            keep |= flow_reports(p.get("flows", []))
    return sorted(r for r in flow_reports(going) - keep if report_store.has_report(r))


# ── Listing and changing ─────────────────────────────────────────────────────

def _rows(con) -> list[dict]:
    cur = con.execute("SELECT name, kind, row_count, updated_at, title, folder, description, tags, "
                      f"project_id, flow_id, node_id, created_at FROM {report_store.REPORTS_META} ORDER BY name")
    names = [d[0] for d in cur.description]
    return [dict(zip(names, r)) for r in cur.fetchall()]


def list_reports() -> dict:
    """Every published report with its writers (orphaned when none), whether
    it's stale, and the file's size on disk against what the data uses."""
    path = report_store.reports_db_path()
    out = {"file_bytes": 0, "used_bytes": 0, "reclaimable_bytes": 0,
           "stale_days": settings.REPORTS_STALE_DAYS, "reports": []}
    who = writers()
    with report_store.REPORTS_LOCK:
        if not path.exists():
            return out
        con = report_store._connect_rw(str(path))       # adds the new columns to an old file
        try:
            report_store.ensure_reports_table(con)
            rows = _rows(con)
        finally:
            con.close()
        out["file_bytes"] = duckdb_compact.on_disk(path)
        out["used_bytes"] = duckdb_compact.used_bytes(path)
    stale_before = time.time() - settings.REPORTS_STALE_DAYS * 86400
    for r in rows:
        w = who.get(r["name"], [])
        out["reports"].append({
            "name": r["name"], "title": r["title"] or r["name"], "kind": r["kind"],
            "folder": r["folder"], "description": r["description"], "tags": list(r["tags"] or []),
            "rows": r["row_count"], "updated_at": r["updated_at"], "created_at": r["created_at"],
            "written_by": ({"project_id": r["project_id"], "flow_id": r["flow_id"], "node_id": r["node_id"]}
                           if r["node_id"] else None),
            "writers": w, "orphaned": not w,
            "clash": len({(x["flow_id"], x["node_id"]) for x in w}) > 1,
            "legacy": r["kind"] == "explore",
            "stale": bool(r["updated_at"]) and r["updated_at"] < stale_before,
        })
    out["reclaimable_bytes"] = max(0, out["file_bytes"] - out["used_bytes"])
    return out


def update_meta(name: str, fields: dict) -> bool:
    if "tags" in fields and fields["tags"] is not None:
        fields = {**fields, "tags": [t.strip() for t in fields["tags"] if str(t).strip()] or None}
    return report_store.update_report_meta(name, fields)


def drop(names: list[str]) -> dict:
    """Drop reports. One a running flow publishes is refused, as is one that
    doesn't exist."""
    busy = reports_being_written()
    dropped, refused = [], []
    for r in dict.fromkeys(names):
        if not report_store.has_report(r):
            refused.append({"report": r, "reason": "No such report"})
        elif r in busy:
            refused.append({"report": r, "reason": "A running flow publishes it. Wait for the run to finish."})
        else:
            report_store.drop_report(r)
            dropped.append(r)
            log.info("Dropped report %s", r)
    return {"dropped": dropped, "refused": refused}


def compact(*, _between_copy_and_swap=None) -> dict:
    """Copy reports.duckdb into a fresh file and swap it in. Refused while a
    flow runs. The viewer opens the file briefly for each read and retries, so
    it carries on across the swap."""
    from app.engine.active_runs import any_running
    if any_running():
        raise Busy("A flow is running. Compact when no flow is running.")
    with report_store.REPORTS_LOCK:
        if any_running():
            raise Busy("A flow is running. Compact when no flow is running.")
        return duckdb_compact.compact_file(report_store.reports_db_path(), what="reports",
                                           _between_copy_and_swap=_between_copy_and_swap)


def cleanup_leftovers() -> None:
    """At startup: finish or undo a compaction that stopped halfway."""
    duckdb_compact.cleanup_leftovers(report_store.reports_db_path(), "reports")
