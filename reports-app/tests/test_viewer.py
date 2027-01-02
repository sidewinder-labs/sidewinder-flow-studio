"""The viewer page itself, signed in and not (the sign-in check is stubbed)."""
import io
import json
import urllib.request

import duckdb
from streamlit.testing.v1 import AppTest

from conftest import APP


EVERYTHING = {"all": True, "names": [], "hidden": [], "others": True, "edit": True}


def _status(monkeypatch, body, visible=EVERYTHING):
    def fake(req, timeout=None):
        return io.BytesIO(json.dumps(visible if "/reports/visible" in req.full_url else body).encode())
    monkeypatch.setattr(urllib.request, "urlopen", fake)


def _signed_in(monkeypatch):
    _status(monkeypatch, {"signed_in": True, "permissions": ["data.view"]})


def _app():
    return AppTest.from_file(str(APP / "app.py"), default_timeout=30)


def test_catalog_lists_every_report(reports_db, monkeypatch):
    _signed_in(monkeypatch)
    at = _app().run()
    assert not at.exception
    assert at.title[0].value == "Reports"
    assert "7 of 7 reports" in [c.value for c in at.caption]


def test_search_narrows_the_catalog(reports_db, monkeypatch):
    _signed_in(monkeypatch)
    at = _app().run()
    at.text_input[0].input("sales").run()
    assert "1 of 7 reports" in [c.value for c in at.caption]


def test_old_report_links_still_open_the_report(reports_db, monkeypatch):
    _signed_in(monkeypatch)
    at = _app()
    at.query_params["report"] = "sales_ok"
    at.run()
    assert not at.exception
    assert any("sales_ok" in m.value for m in at.markdown)
    assert at.metric[0].value == "3"


def test_reports_from_sfs_26_show_folder_and_description(reports_db, monkeypatch):
    with duckdb.connect(str(reports_db)) as con:
        con.execute("ALTER TABLE _reports ADD COLUMN title VARCHAR")
        con.execute("ALTER TABLE _reports ADD COLUMN folder VARCHAR")
        con.execute("ALTER TABLE _reports ADD COLUMN description VARCHAR")
        con.execute("UPDATE _reports SET title = 'Sales overview', folder = 'Finance/Monthly', "
                    "description = 'Revenue by region' WHERE name = 'sales_ok'")
    _signed_in(monkeypatch)
    at = _app().run()
    assert not at.exception
    at.text_input[0].input("revenue").run()
    assert "1 of 7 reports" in [c.value for c in at.caption]


def test_signed_out_viewer_shows_nothing(reports_db, monkeypatch):
    _status(monkeypatch, {"signed_in": False})
    at = _app().run()
    assert not at.exception
    assert "Sign in" in at.warning[0].value
    assert not at.title or at.title[0].value == "SFS Reports"


def _menu_and_count(at):
    return [c.value for c in at.caption if "reports" in c.value and "of" in c.value]


def test_people_see_only_the_reports_of_their_projects(reports_db, monkeypatch):
    _add_draft(reports_db, "sales_ok", "st.dataframe(df)")
    signed_in = {"signed_in": True, "permissions": ["data.view"]}
    _status(monkeypatch, signed_in, {"all": False, "names": ["sales_ok"], "hidden": ["plain_table"], "others": False, "edit": False})
    at = _app().run()
    assert not at.exception and _menu_and_count(at) == ["1 of 1 reports"]
    at = _app()
    at.query_params["report"] = "plain_table"                     # by its address too
    at.run()
    assert at.title[0].value == "Reports" and _menu_and_count(at) == ["1 of 1 reports"]
    _status(monkeypatch, signed_in, {"all": False, "names": ["sales_ok"], "hidden": ["plain_table"], "others": True, "edit": False})
    assert _menu_and_count(_app().run()) == ["6 of 6 reports"]


def test_an_unanswered_question_shows_nothing(reports_db, monkeypatch):
    def fake(req, timeout=None):
        if "/reports/visible" in req.full_url:
            raise OSError("no answer")
        return io.BytesIO(json.dumps({"signed_in": True, "permissions": ["data.view"]}).encode())
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    at = _app().run()
    assert "which reports you may see" in at.warning[0].value and not at.text_input


def _add_draft(db, name, code, base_code=None, note="width"):
    import time as _t
    with duckdb.connect(str(db)) as con:
        con.execute("""CREATE TABLE IF NOT EXISTS _report_drafts (name VARCHAR PRIMARY KEY, kind VARCHAR,
            title VARCHAR, code VARCHAR, folder VARCHAR, description VARCHAR, tags VARCHAR[], note VARCHAR,
            author VARCHAR, created_at DOUBLE, base_code VARCHAR)""")
        con.execute("INSERT INTO _report_drafts VALUES (?, 'dashboard', ?, ?, NULL, NULL, NULL, ?, 'assistant', ?, ?)",
                    [name, name, code, note, _t.time(), base_code])


def _draft_app():
    return AppTest.from_string(
        "import sys\n"
        f"sys.path.insert(0, {str(APP)!r})\n"
        "import assistant, render\n"
        "meta = render.load_meta()\n"
        "d = render.load_drafts().iloc[0]\n"
        "assistant.draft_page(d, meta)._page()\n", default_timeout=30)


def test_a_draft_previews_with_its_diff_and_publishes(reports_db, monkeypatch):
    _add_draft(reports_db, "deprecated_width", "st.dataframe(df)", "st.dataframe(df, use_container_width=True)")
    calls = []

    def fake(req, timeout=None):
        calls.append((req.get_method(), req.full_url))
        return io.BytesIO(json.dumps({"report": "deprecated_width", "created": False,
                                      "nodes_updated": [{"node_id": "n"}]}).encode())
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    at = _draft_app().run()
    assert not at.exception
    assert "use_container_width" in at.code[0].value and "-st.dataframe" in at.code[0].value
    assert "width" in at.markdown[0].value                       # the note
    at.button[0].click().run()                                   # Publish
    assert calls == [("POST", "http://localhost:8000/api/reports/drafts/deprecated_width/publish")]
    assert "next run keeps this" in at.session_state["flash"]


def test_a_new_live_report_draft_previews(reports_db, monkeypatch):
    _add_draft(reports_db, "brand_new", "st.write('live!')")
    at = _draft_app().run()
    assert not at.exception
    assert "new live report" in at.info[0].value
    assert any("live!" in m.value for m in at.markdown)
