"""Whether running nodes may write outside SFS, so a run can ask first.

A guard for honest mistakes, not a sandbox: it recognises SFS's own writers and
the usual library calls in the code. Python that hides what it does gets past
it, and node code can do whatever the SFS server can."""
from __future__ import annotations

import re

_CODE = [
    (r"\bfast_write\s*\(", "loads a database table (fast_write)"),
    (r"\bto_sql\s*\(", "writes a database table (to_sql)"),
    (r"\b(write_delta|delta_maintenance|write_deltalake)\s*\(", "writes a Delta table"),
    (r"\.to_(csv|parquet|excel|json|feather|pickle|hdf|orc|xml|stata)\s*\(\s*[^)\s]", "writes a file"),
    (r"\.(write|sink)_(csv|parquet|ipc|ndjson|json|excel|delta|database|iceberg)\s*\(", "writes a file or table"),
    (r"\bopen\s*\([^)]*['\"][rbt]*[wax+][rbt+]*['\"]", "writes a file (open)"),
    (r"\.write_(text|bytes)\s*\(", "writes a file"),
    (r"\b(httpx|requests)\.(post|put|patch|delete)\s*\(", "sends data to a web service"),
    (r"\bsubprocess\b|\bos\.(system|remove|unlink|rename|replace|rmdir|makedirs)\b|\bshutil\.", "changes files or runs a program"),
    (r"\.(execute|exec_driver_sql)\s*\(", "runs a database statement"),
    (r"\.(create_table|create_view|insert|drop_table)\s*\(", "changes a database"),
]
_SQL = r"\b(insert\s+into|update\s+\w|delete\s+from|merge\s+into|create\s|drop\s|alter\s|truncate\s|copy\s|load\s|grant\s)"
_KNOWN_ENGINES = {"pandas", "polars", "duckdb", "sql", "ibis", "fast_read"}


def _strip_comments(code: str, sql: bool) -> str:
    return re.sub(r"--[^\n]*|/\*.*?\*/" if sql else r"(?m)^\s*#[^\n]*", " ", code, flags=re.S if sql else 0)


def _in_code(code: str) -> list[str]:
    code = _strip_comments(code, False)
    return [why for pat, why in _CODE if re.search(pat, code)]


def external_writes(flow: dict, node_ids: set[str]) -> list[dict]:
    """[{node_id, title, what}] for the nodes, of those given, that seem to
    write outside SFS when they run."""
    shared = f"{flow.get('imports') or ''}\n{flow.get('shared_functions') or ''}"
    helpers = {}                                           # shared functions that write
    for m in re.finditer(r"(?ms)^def\s+(\w+)\s*\(.*?(?=^\S|\Z)", shared):
        if why := _in_code(m.group(0)):
            helpers[m.group(1)] = why[0]
    out = []
    for n in flow.get("nodes", []):
        if n["id"] not in node_ids:
            continue
        data = n.get("data") or {}
        what: list[str] = []
        if n["type"] == "report_out":
            what.append("publishes a report")
        if n["type"] == "processor":
            engine, code = data.get("engine") or "pandas", data.get("code") or ""
            if engine in ("duckdb", "sql"):
                if re.search(_SQL, _strip_comments(code, True), re.I):
                    what.append("runs SQL that writes" + (f" in {data.get('target_connection')}" if engine == "sql" else ""))
            elif engine in _KNOWN_ENGINES:
                what += _in_code(code)
                what += [f"{w} (in {f}())" for f, w in helpers.items() if re.search(rf"\b{f}\s*\(", code)]
            else:
                what.append(f"uses the {engine} plugin, which may write to its system")
        persist = data.get("persist") or {}
        if persist.get("enabled") and persist.get("target", "local") != "local":
            what.append(f"persists its output to {persist['target']}")
        out += [{"node_id": n["id"], "title": data.get("label") or n["id"], "what": w} for w in dict.fromkeys(what)]
    return out
