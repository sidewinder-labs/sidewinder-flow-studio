"""
Render every published report headless and list the ones that fail or use
deprecated Streamlit features. Run it before and after a Streamlit upgrade:

    docker compose --profile reports run --rm reports python check_reports.py
    python check_reports.py --db path/to/reports.duckdb [--report NAME ...] [--json]

Exit code: 1 when a report fails (raises, or uses something Streamlit has
removed), else 0; with --strict, deprecation warnings count as failures too.

Each report runs in Streamlit's own test harness (streamlit.testing.v1.AppTest)
through render.py, the code the viewer uses, so a report that passes here
renders in the viewer. Streamlit reports a deprecated feature only to its log
(and to the page when client.showErrorDetails is "full"); the check listens to
that log. Removed features either raise or show a warning on the page; both
are caught.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent


@dataclass
class Result:
    name: str
    status: str                     # ok | warning | failed
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


class _Collect(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


def _script(name: str, code: str | None) -> str:
    # A name with no published report: a new live report's draft
    return (
        "import sys\n"
        f"sys.path.insert(0, {str(HERE)!r})\n"
        "import pandas as pd, render\n"
        "meta = render.load_meta()\n"
        f"name = {name!r}\n"
        "row = (meta.set_index('name').loc[name] if name in set(meta['name']) else\n"
        "       pd.Series({'kind': 'live', 'row_count': 0, 'updated_at': 0.0, 'title': name}))\n"
        f"render.render(name, row, code={code!r}, raise_errors=True)\n"
    )


def check_report(name: str, code: str | None = None, timeout: float = 60) -> Result:
    """Render one report (or `code` in its place, for a draft) and report
    what went wrong. `name` must be a published report: it provides `df`."""
    import streamlit.deprecation_util as deprecation
    from streamlit.testing.v1 import AppTest

    collect = _Collect()
    log = logging.getLogger(deprecation.__name__)
    log.addHandler(collect)
    try:
        at = AppTest.from_string(_script(name, code), default_timeout=timeout).run()
    except Exception as e:          # the run itself timed out or crashed
        return Result(name, "failed", errors=[f"{type(e).__name__}: {e}"])
    finally:
        log.removeHandler(collect)

    errors = [str(e.value) for e in at.exception]
    # On-page warnings are what Streamlit shows for removed parameters
    # ("… was removed and has no effect"); a report's own st.warning is not.
    removed = [str(w.value) for w in at.warning if "removed" in str(w.value)]
    warnings = list(dict.fromkeys(collect.messages + removed))
    status = "failed" if errors else "warning" if warnings else "ok"
    return Result(name, status, errors, warnings)


def check_all(names: list[str] | None = None, timeout: float = 60) -> list[Result]:
    import render
    meta = render.load_meta()
    wanted = names or meta["name"].tolist()
    missing = [n for n in wanted if n not in set(meta["name"])]
    results = [Result(n, "failed", errors=["No published report with this name."]) for n in missing]
    return results + [check_report(n, timeout=timeout) for n in wanted if n not in missing]


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--db", help="reports.duckdb to check (default: $REPORTS_DB)")
    p.add_argument("--report", action="append", help="check only this report (repeatable)")
    p.add_argument("--json", action="store_true", help="print the results as JSON")
    p.add_argument("--strict", action="store_true", help="deprecation warnings fail the check too")
    p.add_argument("--timeout", type=float, default=60, help="seconds per report (default 60)")
    p.add_argument("--code", help="with one --report: check this file's code in place of the published code")
    a = p.parse_args(argv)
    if a.db:
        os.environ["REPORTS_DB"] = a.db
    sys.path.insert(0, str(HERE))
    # Running outside a Streamlit server is the point here; Streamlit says so
    # on every report (no runtime, no ScriptRunContext). Keep the output clean.
    # A filter, not a level: Streamlit resets its loggers' levels on each run.
    from streamlit.logger import get_logger
    for quiet in ("streamlit.runtime.caching.cache_data_api",
                  "streamlit.runtime.scriptrunner_utils.script_run_context"):
        get_logger(quiet).addFilter(lambda r: r.levelno >= logging.ERROR)
    import render
    if a.db:
        render.DB_PATH = a.db
    import streamlit

    if a.code:
        if not a.report or len(a.report) != 1:
            p.error("--code needs exactly one --report")
        results = [check_report(a.report[0], code=open(a.code, encoding="utf-8").read(), timeout=a.timeout)]
    else:
        results = check_all(a.report, a.timeout)
    if a.json:
        print(json.dumps({"streamlit": streamlit.__version__,
                          "results": [asdict(r) for r in results]}, indent=2))
    else:
        print(f"Streamlit {streamlit.__version__} — {len(results)} report(s)")
        for r in results:
            print(f"  {r.status.upper():8} {r.name}")
            for m in r.errors + r.warnings:
                print("           " + m.strip().replace("\n\n", " ").replace("\n", " "))
        bad = sum(r.status == "failed" for r in results)
        warn = sum(r.status == "warning" for r in results)
        print(f"{bad} failed, {warn} with deprecation warnings, {len(results) - bad - warn} ok")
    fail = {"failed", "warning"} if a.strict else {"failed"}
    return 1 if any(r.status in fail for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
