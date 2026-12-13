"""The viewer page itself, signed in and not (the sign-in check is stubbed)."""
import io
import json
import urllib.request

from streamlit.testing.v1 import AppTest

from conftest import APP


def _status(monkeypatch, body):
    def fake(req, timeout=None):
        return io.BytesIO(json.dumps(body).encode())
    monkeypatch.setattr(urllib.request, "urlopen", fake)


def test_signed_in_viewer_shows_the_requested_report(reports_db, monkeypatch):
    _status(monkeypatch, {"signed_in": True, "permissions": ["data.view"]})
    at = AppTest.from_file(str(APP / "app.py"), default_timeout=30)
    at.query_params["report"] = "sales_ok"
    at.run()
    assert not at.exception
    assert at.sidebar.radio[0].value == "sales_ok"
    assert any("sales_ok" in m.value for m in at.markdown)


def test_signed_out_viewer_shows_nothing(reports_db, monkeypatch):
    _status(monkeypatch, {"signed_in": False})
    at = AppTest.from_file(str(APP / "app.py"), default_timeout=30).run()
    assert not at.exception
    assert "Sign in" in at.warning[0].value
    assert not at.sidebar.radio
