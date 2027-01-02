"""The report viewer's assistant: its tools and its modes.

The agent loop runs in the viewer (reports-app/assistant.py), because one tool,
check_render, needs the viewer's own Streamlit. Everything else is here, so
provider keys never leave SFS and the same tools can later be served to
outside agents (Phase 6's MCP server) from this one registry:

- TOOLS: name, description, JSON-Schema parameters, the permission it needs,
  and where it runs ("sfs": POST /api/agent/tools/{name}; "viewer": in the
  viewer process). Every tool reads, except write_draft, which only drafts:
  a person publishes.
- MODES: what the assistant is for (prompt and tools). Community has "fix"
  (repair reports that use deprecated or removed Streamlit features). Other
  modes are registered by plugins with register_mode(), the open extension
  point; sfs_enterprise adds Create, Edit and Analyse.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from typing import Any, Callable

ROWS_TO_MODEL = 200          # rows a query tool hands the model, at most


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    permission: str                      # catalogue permission the caller needs
    runs_in: str = "sfs"                 # "sfs" | "viewer"
    handler: Callable[..., Any] | None = None

    def spec(self) -> dict:
        return {"name": self.name, "description": self.description, "parameters": self.parameters,
                "runs_in": self.runs_in}


@dataclass
class Mode:
    id: str
    title: str
    description: str                     # shown in the viewer's mode picker
    system: str                          # the model's instructions; {streamlit} is filled in
    tools: list[str]
    edition: str = "community"
    starters: list[str] = field(default_factory=list)


TOOLS: dict[str, Tool] = {}
MODES: dict[str, Mode] = {}


def register_tool(tool: Tool) -> None:
    TOOLS[tool.name] = tool


def register_mode(mode: Mode) -> None:
    """The extension point: a plugin registers a mode (and any tools it needs)."""
    unknown = [t for t in mode.tools if t not in TOOLS]
    if unknown:
        raise ValueError(f"Mode {mode.id} uses unknown tools: {', '.join(unknown)}")
    MODES[mode.id] = mode


# ── Tool implementations ─────────────────────────────────────────────────────

def _obj(props: dict, required: list[str] = ()) -> dict:
    return {"type": "object", "properties": props, "required": list(required), "additionalProperties": False}


_SOURCE = {
    "connection": {"type": "string", "description": "An SFS connection name (with table or sql)"},
    "table": {"type": "string", "description": "[schema.]table on the connection"},
    "sql": {"type": "string", "description": "One SELECT, in the connection's own SQL dialect"},
    "persisted": {"type": "string", "description": "A local persisted table"},
    "flow": {"type": "string", "description": "Flow id, with node, for a node's last output"},
    "node": {"type": "string", "description": "Node id, with flow"},
    "report": {"type": "string", "description": "Another report's published data (its name)"},
}


def _jsonable(v):
    if v is None or isinstance(v, (bool, int, str)):
        return v
    if isinstance(v, float):
        return None if math.isnan(v) or math.isinf(v) else v
    return str(v)


def _rows(table, n: int) -> list[dict]:
    return [{k: _jsonable(v) for k, v in r.items()} for r in table.slice(0, n).to_pylist()]


async def _read(args: dict, limit: int):
    """A source through the same code as sfs.read (app.services.data_read)."""
    from starlette.concurrency import run_in_threadpool

    from app.core.config import settings
    from app.services import data_read
    spec = {k: v for k, v in args.items() if k in _SOURCE and v}
    spec["limit"] = limit
    if spec.get("connection"):
        from app.api.explore import _engine
        from app.core.database import AsyncSessionLocal
        async with AsyncSessionLocal() as db:
            eng, dialect = await _engine(db, spec["connection"])
        return await run_in_threadpool(data_read.read_live, eng, dialect, spec, limit,
                                       settings.REPORTS_READ_TIMEOUT_S)
    return await run_in_threadpool(data_read.read_cached, spec, limit, settings.REPORTS_READ_TIMEOUT_S)


async def list_sources(**_) -> dict:
    from app.api.data import sources
    from app.core.database import AsyncSessionLocal
    async with AsyncSessionLocal() as db:
        out = await sources(db)
    return {k: v[:100] for k, v in out.items()}


async def describe_source(**args) -> dict:
    t = await _read(args, 20)
    return {"columns": [{"name": f.name, "type": str(f.type)} for f in t.schema], "sample": _rows(t, 20)}


async def query(**args) -> dict:
    n = min(int(args.pop("limit", None) or ROWS_TO_MODEL), ROWS_TO_MODEL)
    t = await _read(args, n + 1)
    return {"rows": _rows(t, n), "truncated": t.num_rows > n}


async def list_reports(text: str = "", **_) -> dict:
    from starlette.concurrency import run_in_threadpool

    from app.services import report_service
    from app.api.reports import reports as visible_reports
    data = await visible_reports()
    t = text.lower()
    out = [{k: r[k] for k in ("name", "title", "kind", "folder", "description", "tags", "rows")}
           for r in data["reports"]
           if not t or t in " ".join([r["name"], r["title"], r["folder"] or "", r["description"] or ""]).lower()]
    return {"reports": out[:200]}


async def read_report(name: str, **_) -> dict:
    from starlette.concurrency import run_in_threadpool

    from app.core import report_store
    from app.services import report_service
    from app.api.reports import reports as visible_reports
    data = await visible_reports()
    r = next((x for x in data["reports"] if x["name"] == report_store.sanitize_table(name)), None)
    if r is None:
        return {"error": f"No report '{name}'"}
    import duckdb
    with report_store.REPORTS_LOCK:
        con = duckdb.connect(str(report_store.reports_db_path()), read_only=True)
        try:
            code = con.execute("SELECT code FROM _reports WHERE name = ?", [r["name"]]).fetchall()[0][0]
        finally:
            con.close()
    out = {"name": r["name"], "title": r["title"], "kind": r["kind"], "folder": r["folder"],
           "description": r["description"], "code": code or ""}
    if r["kind"] != "live":                 # its df: the data the Report node publishes
        t = await _read({"report": r["name"]}, 10)
        out["df_columns"] = [{"name": f.name, "type": str(f.type)} for f in t.schema]
        out["df_sample"] = _rows(t, 10)
        out["df_rows"] = r["rows"]
    draft = await run_in_threadpool(report_store.get_draft, r["name"])
    if draft:
        out["draft"] = {"code": draft["code"], "note": draft["note"]}
    return out


async def write_draft(name: str, code: str, note: str = "", title: str | None = None,
                      folder: str | None = None, description: str | None = None, **_) -> dict:
    from starlette.concurrency import run_in_threadpool

    from app.core import report_store
    from app.services import report_service
    await run_in_threadpool(report_service.check_may_edit, name)
    d = await run_in_threadpool(lambda: report_store.write_draft(
        name, code, title=title, folder=folder, description=description, note=note or None, author="assistant"))
    return {"draft": d["name"], "message": "Saved as a draft. A person reviews and publishes it in the viewer."}


register_tool(Tool("list_sources",
                   "What reports can read through sfs.read: SFS connections (names and SQL dialects), persisted "
                   "tables, node outputs from the last runs, and published reports.",
                   _obj({}), "data.view", handler=list_sources))
register_tool(Tool("describe_source", "One source's columns and types, and 20 sample rows.",
                   _obj(_SOURCE), "data.query", handler=describe_source))
register_tool(Tool("query",
                   f"Read rows from a source (up to {ROWS_TO_MODEL}). With a connection, sql runs in that database "
                   "and should aggregate rather than fetch detail.",
                   _obj({**_SOURCE, "limit": {"type": "integer"}}), "data.query", handler=query))
register_tool(Tool("list_reports", "Published reports: name, title, kind, folder, description, rows.",
                   _obj({"text": {"type": "string", "description": "Only reports mentioning this"}}),
                   "data.view", handler=list_reports))
register_tool(Tool("read_report",
                   "One report: its Streamlit code, what it says about itself, the columns and a sample of its "
                   "df (the data its Report node publishes), and its draft if there is one.",
                   _obj({"name": {"type": "string"}}, ["name"]), "data.view", handler=read_report))
register_tool(Tool("write_draft",
                   "Save code as the report's draft (a new name makes a new live report). Never published "
                   "directly: a person reviews the diff and publishes. Say what changed in note.",
                   _obj({"name": {"type": "string"}, "code": {"type": "string"}, "note": {"type": "string"},
                         "title": {"type": "string"}, "folder": {"type": "string"},
                         "description": {"type": "string"}}, ["name", "code", "note"]),
                   "projects.edit", handler=write_draft))
register_tool(Tool("check_render",
                   "Render code as the report (headless, the viewer's own Streamlit) and return exceptions and "
                   "deprecation warnings. Run it on every draft before saving; status must be ok.",
                   _obj({"name": {"type": "string"}, "code": {"type": "string"}}, ["name", "code"]),
                   "data.view", runs_in="viewer"))


# ── Modes ────────────────────────────────────────────────────────────────────

_RULES = """Report code runs in the SFS report viewer on Streamlit {streamlit}. Pre-injected, no imports needed:
st (streamlit), df (the pandas DataFrame the Report node publishes; empty for live reports), pd (pandas),
duckdb, and sfs (sfs.read(...) reads SFS sources: connection with table or sql, persisted, flow+node, report).
Never call st.set_page_config. Size elements with width="stretch" / width="content", never use_container_width
or use_column_width. No st.experimental_* functions."""

register_mode(Mode(
    id="fix", title="Fix for this Streamlit",
    description="Repair reports that fail, or use deprecated or removed Streamlit features, after an upgrade.",
    system=("You maintain reports in the Sidewinder Flow Studio report viewer. Your job: make a report work on "
            "the installed Streamlit without changing what it shows.\n\n" + _RULES + """

How to work:
1. read_report to get the code (and the problems the user reports).
2. check_render on the current code to see the exceptions and deprecation warnings.
3. Change only what the warnings and errors require: replaced parameters and functions. Keep layout, titles,
   numbers, filters and wording identical.
4. check_render the new code. Repeat until its status is ok.
5. write_draft with a note listing each change (old -> new).
Finish with one short paragraph: what you changed, or why you couldn't. Never claim a fix you didn't check."""),
    tools=["read_report", "list_reports", "check_render", "write_draft"],
    starters=["Fix every problem the check found in this report."],
))


def modes_for(edition_modes: bool = True) -> list[dict]:
    return [{"id": m.id, "title": m.title, "description": m.description, "edition": m.edition,
             "starters": m.starters, "tools": m.tools} for m in MODES.values()]


def system_prompt(mode_id: str, streamlit: str) -> str:
    return MODES[mode_id].system.replace("{streamlit}", streamlit or "1.68+")


async def run_tool(name: str, args: dict) -> dict:
    tool = TOOLS[name]
    if tool.handler is None:
        raise ValueError(f"{name} runs in the viewer")
    try:
        result = await tool.handler(**(args or {}))
    except Exception as exc:                                  # back to the model as the tool's answer
        return {"error": f"{type(exc).__name__}: {str(exc).strip().splitlines()[0][:400] if str(exc) else ''}"}
    json.dumps(result, default=str)                           # must be JSON for the model
    return result
