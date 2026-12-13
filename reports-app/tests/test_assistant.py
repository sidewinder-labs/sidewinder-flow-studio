"""The viewer's assistant loop, with SFS (model and tools) mocked: it reads a
report, renders the fix here with check_render, and saves a draft."""
import io
import json
import urllib.request

from streamlit.testing.v1 import AppTest

from conftest import APP

INFO = {"provider": "test", "modes": [{"id": "fix", "title": "Fix", "description": "d", "edition": "community",
                                       "starters": ["Fix it"], "tools": []}],
        "tools": [{"name": "read_report", "runs_in": "sfs"}, {"name": "check_render", "runs_in": "viewer"},
                  {"name": "write_draft", "runs_in": "sfs"}]}

STEPS = [
    {"text": "", "tool_calls": [{"id": "1", "name": "read_report", "arguments": {"name": "deprecated_width"}}]},
    {"text": "", "tool_calls": [{"id": "2", "name": "check_render", "arguments": {
        "name": "deprecated_width", "code": "st.dataframe(df, width='stretch')"}}]},
    {"text": "", "tool_calls": [{"id": "3", "name": "write_draft", "arguments": {
        "name": "deprecated_width", "code": "st.dataframe(df, width='stretch')", "note": "width"}}]},
    {"text": "Replaced use_container_width with width='stretch'.", "tool_calls": []},
]


def test_fix_mode_runs_tools_and_checks_here(reports_db, monkeypatch):
    sent = []

    def fake(req, timeout=None):
        url = req.full_url
        body = json.loads(req.data) if req.data else None
        sent.append((url.split("/api/")[1], body))
        if url.endswith("/api/agent/assistant"):
            out = INFO
        elif url.endswith("/assistant/chat"):
            out = STEPS[sum(1 for u, _ in sent if u.endswith("assistant/chat")) - 1]
        elif url.endswith("/tools/read_report"):
            out = {"code": "st.dataframe(df, use_container_width=True)"}
        else:
            out = {"draft": "deprecated_width"}
        return io.BytesIO(json.dumps(out).encode())
    monkeypatch.setattr(urllib.request, "urlopen", fake)

    at = AppTest.from_string(
        "import sys\n"
        f"sys.path.insert(0, {str(APP)!r})\n"
        "import assistant\n"
        "assistant.assistant_page()\n", default_timeout=120).run()
    assert not at.exception
    at.chat_input[0].set_value("Fix deprecated_width").run()
    assert not at.exception
    # check_render ran in this viewer and its result went back to the model
    last_chat = [b for u, b in sent if u.endswith("assistant/chat")][-1]
    check = next(m for m in last_chat["messages"] if m["role"] == "tool" and m["tool_call_id"] == "2")
    assert json.loads(check["content"])["status"] == "ok"
    assert last_chat["streamlit"] and last_chat["mode"] == "fix"
    assert any(u.endswith("tools/write_draft") for u, _ in sent)
    assert any("Drafts" in i.value for i in at.info)
