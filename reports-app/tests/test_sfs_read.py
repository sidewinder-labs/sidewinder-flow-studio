"""sfs.read in report code: asks SFS with the viewer's sign-in, returns a
DataFrame, and says why when SFS refuses."""
import io
import json
import urllib.error
import urllib.request
from email.message import Message

import pyarrow as pa

import check_reports
import render


class _Resp(io.BytesIO):
    def __init__(self, body, headers):
        super().__init__(body)
        self.headers = Message()
        for k, v in headers.items():
            self.headers[k] = v

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _fake_sfs(monkeypatch, seen):
    def urlopen(req, timeout=None):
        seen.append(req)
        body = json.loads(req.data) if req.data else None
        if body and body.get("persisted") == "orders":
            sink = pa.BufferOutputStream()
            t = pa.table({"region": ["EU", "US"], "amount": [1.0, 2.0]})
            with pa.ipc.new_stream(sink, t.schema) as w:
                w.write_table(t)
            return _Resp(sink.getvalue().to_pybytes(), {"x-sfs-truncated": "0"})
        raise urllib.error.HTTPError(req.full_url, 404, "nf", Message(),
                                     io.BytesIO(json.dumps({"detail": "No persisted table 'nope'"}).encode()))
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)


def test_report_code_reads_sfs_data(reports_db, monkeypatch):
    seen = []
    _fake_sfs(monkeypatch, seen)
    monkeypatch.setenv("SFS_API_TOKEN", "tok")
    render._read_cached.clear()
    r = check_reports.check_report("sales_ok", code=(
        "orders = sfs.read(persisted='orders')\n"
        "st.metric('Orders total', orders['amount'].sum())\n"))
    assert r.status == "ok", r
    req = seen[0]
    assert req.full_url.endswith("/api/data/read")
    assert req.headers["Authorization"] == "Bearer tok" and req.headers["X-sfs-report"] == "sales_ok"


def test_a_refused_read_fails_the_report_with_sfs_reason(reports_db, monkeypatch):
    _fake_sfs(monkeypatch, [])
    render._read_cached.clear()
    r = check_reports.check_report("sales_ok", code="sfs.read(persisted='nope')")
    assert r.status == "failed" and "No persisted table 'nope'" in r.errors[0]


def test_a_report_made_from_an_explore_chart_renders(reports_db, monkeypatch):
    # The shape app.explore.reportgen writes: the chart's query, then Vega-Lite
    _fake_sfs(monkeypatch, [])
    render._read_cached.clear()
    code = '''df = sfs.read(persisted='orders', sql="""SELECT region, sum(amount) AS amount FROM data GROUP BY 1""")
spec = {'mark': {'type': 'bar', 'tooltip': True},
 'encoding': {'x': {'field': 'region', 'type': 'nominal', 'title': 'Region'},
              'y': {'field': 'amount', 'type': 'quantitative', 'title': 'sum(Amount)', 'stack': 'zero'}},
 'title': 'Sales by region'}
st.vega_lite_chart(df, spec, width="stretch")
'''
    r = check_reports.check_report("sales_ok", code=code)
    assert r.status == "ok", r
