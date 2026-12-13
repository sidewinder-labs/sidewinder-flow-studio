"""Explore → report: an Explore chart as the Streamlit code of a live report.

The data is the chart's own query (what "Create node → This chart's result"
compiles), read with sfs.read when the report is viewed:

    persisted / node output  → sfs.read(persisted=… | flow=…, node=…, sql=<DuckDB over `data`>)
    connection table / SQL   → sfs.read("<connection>", sql=<the query in its dialect>)

The chart is translated from Graphic Walker's spec to Vega-Lite, which
Streamlit draws with st.vega_lite_chart. Graphic Walker draws with Vega-Lite
too, so marks and channels map one to one:

    columns → x, rows → y (the innermost dimension or the first measure; one
    more dimension on the axis facets), color, size, opacity, shape, theta,
    text; config.geoms[0] → mark ("auto" is inferred the way Graphic Walker
    does: arc with theta, line over time, point for two measures, else bar);
    several measures on one axis are folded into one series per measure; a
    table view becomes st.dataframe. Maps (geographic coordinates) aren't
    translated: those become a table, with a note.
"""
from __future__ import annotations

import pprint

from app.explore import compiler, live

MARKS = {"bar", "line", "area", "point", "circle", "tick", "rect", "arc", "text", "boxplot"}
CHANNELS = ("color", "size", "opacity", "shape", "text", "theta")


def _key(f: dict, aggregated: bool) -> str:
    """The result column Graphic Walker's query names this field."""
    if aggregated and f.get("analyticType") == "measure" and f.get("aggName") and f["aggName"] != "expr":
        return f"{f['fid']}_{f['aggName']}"
    return f["fid"]


def _title(f: dict, aggregated: bool) -> str:
    name = f.get("name") or f["fid"]
    if aggregated and f.get("analyticType") == "measure" and f.get("aggName") and f["aggName"] != "expr":
        return f"{f['aggName']}({name})"
    return name


def _vl_type(f: dict) -> str:
    t = f.get("semanticType") or "nominal"
    return t if t in ("quantitative", "nominal", "ordinal", "temporal") else "nominal"


def _enc(f: dict, aggregated: bool, stack: str | None = None) -> dict:
    e = {"field": _key(f, aggregated), "type": _vl_type(f), "title": _title(f, aggregated)}
    if f.get("sort") in ("ascending", "descending"):
        e["sort"] = f["sort"]
    if stack is not None and f.get("analyticType") == "measure":
        e["stack"] = stack
    return e


def _infer_mark(enc: dict) -> str:
    if enc.get("theta"):
        return "arc"
    x, y = enc.get("columns", []), enc.get("rows", [])
    if any(f.get("semanticType") == "temporal" for f in x + y if f.get("analyticType") == "dimension"):
        return "line"
    if any(f.get("analyticType") == "measure" for f in x) and any(f.get("analyticType") == "measure" for f in y):
        return "point"
    return "bar"


def chart_spec(chart: dict) -> tuple[dict | None, list[str]]:
    """Vega-Lite spec for a Graphic Walker chart, or None for a table; notes."""
    enc = chart.get("encodings") or {}
    cfg = chart.get("config") or {}
    notes: list[str] = []
    aggregated = cfg.get("defaultAggregated", True)
    geom = (cfg.get("geoms") or ["auto"])[0]
    if any(enc.get(k) for k in ("longitude", "latitude", "geoId")) or cfg.get("coordSystem") == "geographic":
        notes.append("Maps aren't translated: the report shows the chart's data as a table.")
        return None, notes
    if geom == "table":
        return None, notes
    mark = _infer_mark(enc) if geom == "auto" else geom
    if mark not in MARKS:
        notes.append(f"The '{mark}' chart type isn't translated: shown as bars.")
        mark = "bar"
    stack = {"stack": "zero", "normalize": "normalize", "center": "center", "none": None, "zero": "zero"}.get(
        cfg.get("stack") or "stack", "zero")

    spec: dict = {"mark": {"type": mark, "tooltip": True}, "encoding": {}}
    if chart.get("name"):
        spec["title"] = chart["name"]
    folded: list[str] = []
    for axis, gw_key, facet in (("x", "columns", "column"), ("y", "rows", "row")):
        fields = enc.get(gw_key) or []
        dims = [f for f in fields if f.get("analyticType") == "dimension"]
        meas = [f for f in fields if f.get("analyticType") == "measure"]
        if meas:
            spec["encoding"][axis] = _enc(meas[0], aggregated, stack)
            if len(meas) > 1:
                folded = [_key(m, aggregated) for m in meas]
                spec["transform"] = [{"fold": folded, "as": ["measure", "value"]}]
                spec["encoding"][axis] = {"field": "value", "type": "quantitative", "title": None}
            outer = dims
        elif dims:
            spec["encoding"][axis] = _enc(dims[-1], aggregated)
            outer = dims[:-1]
        else:
            outer = []
        if outer:
            spec["encoding"][facet] = _enc(outer[-1], aggregated)
            if len(outer) > 1:
                notes.append(f"Only one extra dimension on {gw_key} is kept (as a {facet} facet).")
    for ch in CHANNELS:
        if f := (enc.get(ch) or [None])[0]:
            spec["encoding"][ch] = _enc(f, aggregated)
    if folded and "color" not in spec["encoding"]:
        spec["encoding"]["color"] = {"field": "measure", "type": "nominal", "title": None}
    elif folded:
        spec["encoding"]["column" if "column" not in spec["encoding"] else "row"] = {"field": "measure",
                                                                                     "type": "nominal"}
    if mark == "arc" and "theta" not in spec["encoding"]:
        notes.append("A pie needs a measure on angle (theta); shown without one.")
    return spec, notes


def _read_call(kind: str, sql: str, *, persisted: str | None = None, flow: str | None = None,
               node: str | None = None, connection: str | None = None) -> str:
    q = '"""\n' + sql.strip().replace('"""', '\\"\\"\\"') + '\n"""'
    if kind == "persist":
        return f"df = sfs.read(persisted={persisted!r}, sql={q})"
    if kind == "frame":
        return f"df = sfs.read(flow={flow!r}, node={node!r}, sql={q})"
    return f"df = sfs.read({connection!r}, sql={q})"


def make_report(kind: str, payload: dict, fields: list[dict], chart: dict, *, label: str,
                persisted: str | None = None, flow: str | None = None, node: str | None = None,
                connection: str | None = None, dialect: str | None = None, table: str | None = None,
                sql: str | None = None) -> tuple[str, list[str]]:
    """The report's Streamlit code, and notes for the person saving it."""
    spec, notes = chart_spec(chart)
    if kind in ("frame", "persist"):
        from app.explore.nodegen import _pretty_duckdb
        query = _pretty_duckdb(compiler.compile(payload, fields, relation="data"))
        if kind == "frame":
            notes.append("This chart reads a node's last output, a cache that clearing or a restart removes. "
                         "Persist that node and explore the persisted table for a report that lasts.")
    else:
        query = live.live_sql(compiler.compile(payload, fields), live.relation_sql(kind, dialect, table=table, sql=sql),
                              dialect, cap=None, pretty=True)
    lines = [f"# From Explore: {label}" + (f" — {chart['name']}" if chart.get("name") else ""),
             "# The chart's query runs each time the report is viewed (cached for 5 minutes).",
             _read_call(kind, query, persisted=persisted, flow=flow, node=node, connection=connection), ""]
    if spec is None:
        lines.append('st.dataframe(df, width="stretch")')
    else:
        lines += ["spec = " + pprint.pformat(spec, indent=1, width=100, sort_dicts=False),
                  'st.vega_lite_chart(df, spec, width="stretch")']
    return "\n".join(lines) + "\n", notes
