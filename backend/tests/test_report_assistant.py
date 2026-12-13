"""The report viewer's assistant: modes, tools run in SFS, one chat step."""
import pyarrow as pa
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import agent as agent_api
from app.core import report_store
from app.core.config import settings
from app.services import agent_provider_service as aps
from app.services import report_assistant as ra


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "PROJECTS_DIR", str(tmp_path / "projects"))
    monkeypatch.setattr(settings, "REPORTS_DIR", str(tmp_path / "reports"))
    monkeypatch.setattr(settings, "PERSIST_DB", str(tmp_path / "reports" / "persist.duckdb"))
    app = FastAPI()
    app.include_router(agent_api.router, prefix="/api/agent")
    return TestClient(app)


def _tool(client, tool, **args):
    r = client.post(f"/api/agent/assistant/tools/{tool}", json={"arguments": args})
    assert r.status_code == 200, r.text
    return r.json()


def test_community_has_the_fix_mode_and_its_tools(client, monkeypatch):
    async def none(_db):
        return None
    monkeypatch.setattr(aps, "get_active_provider", none)
    info = client.get("/api/agent/assistant").json()
    assert [m["id"] for m in info["modes"]] == ["fix"] and info["provider"] is None
    tools = {t["name"]: t for t in info["tools"]}
    assert tools["check_render"]["runs_in"] == "viewer" and tools["write_draft"]["runs_in"] == "sfs"


def test_a_plugin_registers_a_mode_on_known_tools_only():
    with pytest.raises(ValueError):
        ra.register_mode(ra.Mode("x", "X", "", "", ["no_such_tool"]))


def test_tools_read_reports_and_write_only_drafts(client):
    report_store.publish_report("Sales", pa.table({"region": ["EU"], "amount": [1.5]}), "dashboard",
                                "st.dataframe(df, use_container_width=True)")
    assert [r["name"] for r in _tool(client, "list_reports")["reports"]] == ["sales"]
    r = _tool(client, "read_report", name="sales")
    assert "use_container_width" in r["code"] and r["df_columns"][0]["name"] == "region"
    assert r["df_sample"] == [{"region": "EU", "amount": 1.5}]
    out = _tool(client, "write_draft", name="sales", code="st.dataframe(df)", note="width")
    assert out["draft"] == "sales"
    assert report_store.get_draft("sales")["author"] == "assistant"
    assert _tool(client, "read_report", name="sales")["draft"]["code"] == "st.dataframe(df)"


def test_query_caps_rows_and_errors_go_back_to_the_model(client):
    report_store.persist_frame("big", pa.table({"i": list(range(500))}))
    out = _tool(client, "query", persisted="big")
    assert len(out["rows"]) == ra.ROWS_TO_MODEL and out["truncated"] is True
    assert "No persisted table" in _tool(client, "describe_source", persisted="nope")["error"]
    assert client.post("/api/agent/assistant/tools/check_render", json={}).status_code == 404


def test_chat_step_uses_the_mode_prompt_and_tools(client, monkeypatch):
    class P:
        name = "test"
    seen = {}

    async def active(_db):
        return P()

    async def chat(provider, system, messages, tools):
        seen.update(system=system, tools=[t["name"] for t in tools])
        return {"text": "", "tool_calls": [{"id": "1", "name": "read_report", "arguments": {"name": "s"}}],
                "stop": "tool_calls"}
    monkeypatch.setattr(aps, "get_active_provider", active)
    monkeypatch.setattr(aps, "chat", chat)
    r = client.post("/api/agent/assistant/chat", json={"mode": "fix", "streamlit": "1.68.0",
                                                       "messages": [{"role": "user", "content": "fix s"}]})
    assert r.status_code == 200 and r.json()["tool_calls"][0]["name"] == "read_report"
    assert "Streamlit 1.68.0" in seen["system"] and "check_render" in seen["tools"]
    assert client.post("/api/agent/assistant/chat", json={"mode": "nope", "messages": []}).status_code == 404
