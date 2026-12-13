"""Tool calling through both provider kinds: requests are shaped for each API
and answers come back in one format."""
import json

import httpx
import pytest

pytestmark = pytest.mark.asyncio

from app.services import agent_provider_service as aps

TOOLS = [{"name": "list_reports", "description": "List reports",
          "parameters": {"type": "object", "properties": {}, "additionalProperties": False}}]
CONVO = [
    {"role": "user", "content": "Fix sales"},
    {"role": "assistant", "content": "Looking", "tool_calls": [
        {"id": "c1", "name": "list_reports", "arguments": {}},
        {"id": "c2", "name": "list_reports", "arguments": {"q": "x"}}]},
    {"role": "tool", "tool_call_id": "c1", "content": "[]"},
    {"role": "tool", "tool_call_id": "c2", "content": "boom", "is_error": True},
]


class P:
    def __init__(self, kind):
        self.provider_type, self.model, self.base_url, self.api_key_enc = kind, "m", None, None


def _mock(monkeypatch, handler):
    real = httpx.AsyncClient
    monkeypatch.setattr(aps.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))


async def test_anthropic_shapes_tools_and_results(monkeypatch):
    seen = {}

    def handler(req):
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json={"stop_reason": "tool_use", "content": [
            {"type": "text", "text": "Checking"},
            {"type": "tool_use", "id": "t9", "name": "list_reports", "input": {"folder": "F"}}]})
    _mock(monkeypatch, handler)
    monkeypatch.setattr(aps, "decrypt", lambda _: "key")
    p = P("anthropic"); p.api_key_enc = "enc"
    out = await aps.chat(p, "sys", CONVO, TOOLS)
    body = seen["body"]
    assert body["tools"][0]["input_schema"] == TOOLS[0]["parameters"]
    assert body["messages"][1]["content"][1] == {"type": "tool_use", "id": "c1", "name": "list_reports", "input": {}}
    results = body["messages"][2]["content"]                    # both results in one user message
    assert [r["tool_use_id"] for r in results] == ["c1", "c2"] and results[1]["is_error"] is True
    assert out == {"text": "Checking", "stop": "tool_calls",
                   "tool_calls": [{"id": "t9", "name": "list_reports", "arguments": {"folder": "F"}}]}


async def test_openai_compatible_shapes_tools_and_parses_string_arguments(monkeypatch):
    seen = {}

    def handler(req):
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json={"choices": [{"finish_reason": "tool_calls", "message": {
            "content": "", "tool_calls": [{"id": "x", "type": "function",
                                           "function": {"name": "list_reports", "arguments": "{\"a\": 1}"}}]}}]})
    _mock(monkeypatch, handler)
    out = await aps.chat(P("ollama"), "sys", CONVO, TOOLS)
    body = seen["body"]
    assert body["messages"][0] == {"role": "system", "content": "sys"}
    assert body["messages"][2]["tool_calls"][1]["function"]["arguments"] == json.dumps({"q": "x"})
    assert body["messages"][3] == {"role": "tool", "tool_call_id": "c1", "content": "[]"}
    assert body["tools"][0]["type"] == "function"
    assert out["tool_calls"] == [{"id": "x", "name": "list_reports", "arguments": {"a": 1}}]


async def test_a_model_without_tools_says_so(monkeypatch):
    _mock(monkeypatch, lambda req: httpx.Response(400, text='{"error":"m does not support tools"}'))
    with pytest.raises(aps.ToolsUnsupported):
        await aps.chat(P("ollama"), "sys", CONVO[:1], TOOLS)


async def test_plain_answer_ends(monkeypatch):
    _mock(monkeypatch, lambda req: httpx.Response(200, json={"choices": [
        {"finish_reason": "stop", "message": {"content": "Done"}}]}))
    out = await aps.chat(P("openai_compatible"), "sys", CONVO[:1], TOOLS)
    assert out == {"text": "Done", "tool_calls": [], "stop": "end"}
