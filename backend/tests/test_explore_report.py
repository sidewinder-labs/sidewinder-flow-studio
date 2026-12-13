"""Explore → report: a Graphic Walker chart as a live report's code."""
import pyarrow as pa
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import explore as explore_api
from app.core import report_store
from app.core.config import settings
from app.explore.reportgen import chart_spec
from app.services import data_read


def F(fid, analytic="dimension", semantic="nominal", agg=None, **kw):
    return {"fid": fid, "name": fid.title(), "analyticType": analytic, "semanticType": semantic,
            **({"aggName": agg} if agg else {}), **kw}


def chart(geom="auto", **enc):
    base = {k: [] for k in ("dimensions", "measures", "rows", "columns", "color", "opacity", "size", "shape",
                            "theta", "radius", "longitude", "latitude", "geoId", "details", "filters", "text")}
    return {"visId": "v", "name": "Sales by region", "encodings": {**base, **enc},
            "config": {"defaultAggregated": True, "geoms": [geom], "limit": -1}, "layout": {}}


AMOUNT = F("amount", "measure", "quantitative", "sum")


def test_bar_of_a_measure_by_a_dimension():
    spec, notes = chart_spec(chart(columns=[F("region", sort="descending")], rows=[AMOUNT]))
    assert spec["mark"]["type"] == "bar" and spec["title"] == "Sales by region" and not notes
    assert spec["encoding"]["x"] == {"field": "region", "type": "nominal", "title": "Region", "sort": "descending"}
    assert spec["encoding"]["y"]["field"] == "amount_sum" and spec["encoding"]["y"]["title"] == "sum(Amount)"


def test_auto_is_inferred_like_graphic_walker():
    assert chart_spec(chart(columns=[F("day", semantic="temporal")], rows=[AMOUNT]))[0]["mark"]["type"] == "line"
    two = chart(columns=[F("qty", "measure", "quantitative", "sum")], rows=[AMOUNT])
    assert chart_spec(two)[0]["mark"]["type"] == "point"
    pie = chart(theta=[AMOUNT], color=[F("region")])
    spec = chart_spec(pie)[0]
    assert spec["mark"]["type"] == "arc" and spec["encoding"]["theta"]["field"] == "amount_sum"


def test_explicit_marks_colour_and_facets():
    spec, _ = chart_spec(chart("area", columns=[F("year"), F("month")], rows=[AMOUNT], color=[F("region")]))
    assert spec["mark"]["type"] == "area"
    assert spec["encoding"]["x"]["field"] == "month" and spec["encoding"]["column"]["field"] == "year"
    assert spec["encoding"]["color"]["field"] == "region"


def test_several_measures_fold_into_series():
    spec, _ = chart_spec(chart("line", columns=[F("month")], rows=[AMOUNT, F("cost", "measure", "quantitative", "sum")]))
    assert spec["transform"] == [{"fold": ["amount_sum", "cost_sum"], "as": ["measure", "value"]}]
    assert spec["encoding"]["y"]["field"] == "value" and spec["encoding"]["color"]["field"] == "measure"


def test_table_and_maps_become_a_dataframe():
    assert chart_spec(chart("table", columns=[F("region")]))[0] is None
    spec, notes = chart_spec(chart("point", longitude=[F("lon", "measure", "quantitative")]))
    assert spec is None and "Maps" in notes[0]


def test_unaggregated_measures_keep_their_column():
    c = chart("point", columns=[F("qty", "measure", "quantitative", "sum")], rows=[AMOUNT])
    c["config"]["defaultAggregated"] = False
    spec, _ = chart_spec(c)
    assert spec["encoding"]["x"]["field"] == "qty" and spec["encoding"]["y"]["field"] == "amount"


# ── The endpoint, end to end ─────────────────────────────────────────────────

@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "PROJECTS_DIR", str(tmp_path / "projects"))
    monkeypatch.setattr(settings, "FRAME_CACHE_DIR", str(tmp_path / "frames"))
    monkeypatch.setattr(settings, "REPORTS_DIR", str(tmp_path / "reports"))
    monkeypatch.setattr(settings, "PERSIST_DB", str(tmp_path / "reports" / "persist.duckdb"))
    app = FastAPI()
    app.include_router(explore_api.router, prefix="/api/explore")
    return TestClient(app)


BAR_PAYLOAD = {"workflow": [{"type": "view", "query": [{"op": "aggregate", "groupBy": ["region"],
               "measures": [{"field": "amount", "agg": "sum", "asFieldKey": "amount_sum"}]}]}]}


def _run_report_code(code: str) -> dict:
    """Run the generated code with the real sfs.read backend and a stand-in st."""
    seen = {}

    class SFS:
        def read(self, connection=None, **spec):
            t = data_read.read_cached(spec, 1000, 30)
            return t.to_pandas()

    class ST:
        def vega_lite_chart(self, df, spec, width=None):
            seen.update(df=df, spec=spec, width=width)

        def dataframe(self, df, width=None):
            seen.update(df=df, table=True)
    exec(code, {"sfs": SFS(), "st": ST()})                     # noqa: S102
    return seen


def test_save_a_persisted_chart_as_a_report_draft(client):
    report_store.persist_frame("orders", pa.table({"region": ["EU", "US", "EU"], "amount": [1.0, 2.0, 4.0]}))
    c = chart("bar", columns=[F("region")], rows=[AMOUNT])
    r = client.post("/api/explore/report", json={"source": {"kind": "persist", "table": "orders"},
                                                 "payload": BAR_PAYLOAD, "chart": c, "name": "Sales by region",
                                                 "folder": "Finance"})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["draft"] == "sales_by_region" and out["notes"] == []
    d = report_store.get_draft("sales_by_region")
    assert d["kind"] == "live" and d["folder"] == "Finance" and d["author"] == "explore"
    assert "sfs.read(persisted='orders'" in d["code"] and "st.vega_lite_chart" in d["code"]
    seen = _run_report_code(d["code"])
    df = seen["df"].set_index("region")
    assert df.loc["EU", "amount_sum"] == 5.0 and seen["width"] == "stretch"
    # every field the chart uses is a column of the query's result
    used = {e["field"] for e in seen["spec"]["encoding"].values()}
    assert used <= set(seen["df"].columns)


def test_a_name_taken_by_a_report_is_refused(client):
    report_store.persist_frame("orders", pa.table({"region": ["EU"], "amount": [1.0]}))
    report_store.publish_report("Sales", pa.table({"x": [1]}), "dashboard")
    r = client.post("/api/explore/report", json={"source": {"kind": "persist", "table": "orders"},
                                                 "payload": BAR_PAYLOAD, "chart": chart(), "name": "Sales"})
    assert r.status_code == 409


def test_sql_over_a_persisted_table_reads_as_data(client):
    report_store.persist_frame("orders", pa.table({"region": ["EU", "US", "EU"], "amount": [1.0, 2.0, 4.0]}))
    t = data_read.read_cached({"persisted": "orders", "sql": "SELECT region, sum(amount) AS s FROM data GROUP BY 1"},
                              100, 30)
    assert dict(zip(t.column("region").to_pylist(), t.column("s").to_pylist())) == {"EU": 5.0, "US": 2.0}
    with pytest.raises(data_read.BadSource):
        data_read.read_cached({"persisted": "orders", "sql": "DELETE FROM data"}, 100, 30)
