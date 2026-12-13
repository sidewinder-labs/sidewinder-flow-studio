"""
Agent provider service.

Manages AI provider configurations (Anthropic, Ollama, OpenAI-compatible),
storing API keys Fernet-encrypted at rest — the same pattern used for DB
connection passwords. Handles the actual code-generation call, adapting the
request/response shape to whichever provider is active.
"""
from __future__ import annotations

import os
import uuid
import base64
from typing import Any

import httpx
from cryptography.fernet import Fernet
from sqlalchemy import select, delete, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.agent_provider import AgentProvider


# ── Encryption (mirrors connection_service) ───────────────────────────────────

def _fernet() -> Fernet:
    key = settings.SECRET_KEY.encode()[:32].ljust(32, b"0")
    return Fernet(base64.urlsafe_b64encode(key))


def encrypt(s: str) -> str:
    return _fernet().encrypt(s.encode()).decode()


def decrypt(s: str) -> str:
    return _fernet().decrypt(s.encode()).decode()


# ── CRUD ──────────────────────────────────────────────────────────────────────

async def list_providers(db: AsyncSession) -> list[AgentProvider]:
    r = await db.execute(select(AgentProvider).order_by(AgentProvider.name))
    return list(r.scalars().all())


async def get_provider(db: AsyncSession, pid: str) -> AgentProvider | None:
    return await db.get(AgentProvider, pid)


async def get_active_provider(db: AsyncSession) -> AgentProvider | None:
    r = await db.execute(select(AgentProvider).where(AgentProvider.is_active == True))  # noqa: E712
    return r.scalars().first()


async def create_provider(db: AsyncSession, data: dict) -> AgentProvider:
    # If this is the first provider, make it active by default
    existing = await list_providers(db)
    make_active = data.get("is_active", False) or len(existing) == 0

    if make_active:
        # Deactivate all others — only one active at a time
        await db.execute(update(AgentProvider).values(is_active=False))

    provider = AgentProvider(
        id=str(uuid.uuid4()),
        name=data["name"],
        provider_type=data["provider_type"],
        model=data["model"],
        base_url=data.get("base_url"),
        api_key_enc=encrypt(data["api_key"]) if data.get("api_key") else None,
        is_active=make_active,
    )
    db.add(provider)
    await db.commit()
    await db.refresh(provider)
    return provider


async def update_provider(db: AsyncSession, pid: str, data: dict) -> AgentProvider | None:
    provider = await db.get(AgentProvider, pid)
    if not provider:
        return None

    if "name" in data:          provider.name = data["name"]
    if "provider_type" in data: provider.provider_type = data["provider_type"]
    if "model" in data:         provider.model = data["model"]
    if "base_url" in data:      provider.base_url = data["base_url"]
    # Only update the key if a new one was provided (blank means "keep existing")
    if data.get("api_key"):
        provider.api_key_enc = encrypt(data["api_key"])

    await db.commit()
    await db.refresh(provider)
    return provider


async def set_active(db: AsyncSession, pid: str) -> bool:
    provider = await db.get(AgentProvider, pid)
    if not provider:
        return False
    await db.execute(update(AgentProvider).values(is_active=False))
    provider.is_active = True
    await db.commit()
    return True


async def delete_provider(db: AsyncSession, pid: str) -> bool:
    r = await db.execute(delete(AgentProvider).where(AgentProvider.id == pid))
    await db.commit()
    return r.rowcount > 0


# ── Provider-aware completion ─────────────────────────────────────────────────

async def _call_anthropic(provider: AgentProvider, system: str, user_message: str) -> str:
    api_key = decrypt(provider.api_key_enc) if provider.api_key_enc else None
    if not api_key:
        raise ValueError("Anthropic provider requires an API key.")

    url = (provider.base_url or "https://api.anthropic.com").rstrip("/") + "/v1/messages"
    payload = {
        "model": provider.model,
        "max_tokens": 4000,   # room for a full processor; 1500 truncated longer ones
        "system": system,
        "messages": [{"role": "user", "content": user_message}],
    }
    headers = {
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }
    async with httpx.AsyncClient(timeout=90) as client:
        resp = await client.post(url, json=payload, headers=headers)
        resp.raise_for_status()
        data = resp.json()
    return "\n".join(
        block["text"] for block in data.get("content", []) if block.get("type") == "text"
    )


async def _call_openai_compatible(provider: AgentProvider, system: str, user_message: str) -> str:
    """
    Handles Ollama and any OpenAI-compatible endpoint. Ollama's OpenAI-compatible
    API lives at {base_url}/v1/chat/completions and uses the system prompt as a
    message with role 'system'.
    """
    base = (provider.base_url or "http://localhost:11434").rstrip("/")
    # Allow base_url to already include /v1
    if base.endswith("/v1"):
        url = base + "/chat/completions"
    else:
        url = base + "/v1/chat/completions"

    payload = {
        "model": provider.model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user_message},
        ],
        "temperature": 0.2,
        "stream": False,
    }
    headers = {"content-type": "application/json"}
    # Some OpenAI-compatible servers (not Ollama) require a key
    if provider.api_key_enc:
        headers["authorization"] = f"Bearer {decrypt(provider.api_key_enc)}"

    # Local models on CPU can take minutes for one completion; a short timeout
    # turns a slow-but-working Ollama into a ReadTimeout.
    async with httpx.AsyncClient(timeout=600) as client:
        resp = await client.post(url, json=payload, headers=headers)
        resp.raise_for_status()
        data = resp.json()
    return data["choices"][0]["message"]["content"]


async def complete(provider: AgentProvider, system: str, user_message: str) -> str:
    if provider.provider_type == "anthropic":
        return await _call_anthropic(provider, system, user_message)
    else:  # ollama or openai_compatible
        return await _call_openai_compatible(provider, system, user_message)


# ── Tool calling (multi-step assistants) ─────────────────────────────────────
#
# One conversation format for both kinds of provider:
#   {"role": "user", "content": str}
#   {"role": "assistant", "content": str, "tool_calls": [{"id", "name", "arguments": dict}]}
#   {"role": "tool", "tool_call_id": str, "content": str, "is_error": bool}
# Tools: [{"name", "description", "parameters": JSON Schema}]. chat() returns
# {"text": str, "tool_calls": [...], "stop": "tool_calls" | "end" | "length"}.


class ToolsUnsupported(Exception):
    """The provider or model can't call tools (many small local models)."""


def _anthropic_messages(messages: list[dict]) -> list[dict]:
    out: list[dict] = []
    for m in messages:
        if m["role"] == "tool":
            block = {"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": m["content"]}
            if m.get("is_error"):
                block["is_error"] = True
            # Every result of one turn goes back in a single user message
            if out and out[-1]["role"] == "user" and isinstance(out[-1]["content"], list) \
                    and all(b.get("type") == "tool_result" for b in out[-1]["content"]):
                out[-1]["content"].append(block)
            else:
                out.append({"role": "user", "content": [block]})
        elif m["role"] == "assistant":
            blocks = [{"type": "text", "text": m["content"]}] if m.get("content") else []
            blocks += [{"type": "tool_use", "id": c["id"], "name": c["name"], "input": c["arguments"]}
                       for c in m.get("tool_calls") or []]
            out.append({"role": "assistant", "content": blocks or [{"type": "text", "text": ""}]})
        else:
            out.append({"role": "user", "content": m["content"]})
    return out


async def _chat_anthropic(provider: AgentProvider, system: str, messages: list[dict], tools: list[dict]) -> dict:
    api_key = decrypt(provider.api_key_enc) if provider.api_key_enc else None
    if not api_key:
        raise ValueError("Anthropic provider requires an API key.")
    url = (provider.base_url or "https://api.anthropic.com").rstrip("/") + "/v1/messages"
    payload = {
        "model": provider.model, "max_tokens": 16000, "system": system,
        "messages": _anthropic_messages(messages),
        "tools": [{"name": t["name"], "description": t["description"], "input_schema": t["parameters"]}
                  for t in tools],
    }
    headers = {"x-api-key": api_key, "anthropic-version": "2023-06-01", "content-type": "application/json"}
    async with httpx.AsyncClient(timeout=600) as client:
        resp = await client.post(url, json=payload, headers=headers)
        resp.raise_for_status()
        data = resp.json()
    blocks = data.get("content", [])
    calls = [{"id": b["id"], "name": b["name"], "arguments": b.get("input") or {}}
             for b in blocks if b.get("type") == "tool_use"]
    text = "\n".join(b["text"] for b in blocks if b.get("type") == "text")
    stop = data.get("stop_reason")
    return {"text": text, "tool_calls": calls,
            "stop": "tool_calls" if calls else "length" if stop == "max_tokens" else "end"}


def _openai_messages(system: str, messages: list[dict]) -> list[dict]:
    import json
    out = [{"role": "system", "content": system}]
    for m in messages:
        if m["role"] == "tool":
            out.append({"role": "tool", "tool_call_id": m["tool_call_id"], "content": m["content"]})
        elif m["role"] == "assistant":
            msg = {"role": "assistant", "content": m.get("content") or ""}
            if m.get("tool_calls"):
                msg["tool_calls"] = [{"id": c["id"], "type": "function",
                                      "function": {"name": c["name"], "arguments": json.dumps(c["arguments"])}}
                                     for c in m["tool_calls"]]
            out.append(msg)
        else:
            out.append({"role": "user", "content": m["content"]})
    return out


async def _chat_openai_compatible(provider: AgentProvider, system: str, messages: list[dict],
                                  tools: list[dict]) -> dict:
    import json
    import uuid
    base = (provider.base_url or "http://localhost:11434").rstrip("/")
    url = base + ("/chat/completions" if base.endswith("/v1") else "/v1/chat/completions")
    payload = {
        "model": provider.model, "temperature": 0.2, "stream": False,
        "messages": _openai_messages(system, messages),
        "tools": [{"type": "function", "function": t} for t in tools],
    }
    headers = {"content-type": "application/json"}
    if provider.api_key_enc:
        headers["authorization"] = f"Bearer {decrypt(provider.api_key_enc)}"
    async with httpx.AsyncClient(timeout=600) as client:
        resp = await client.post(url, json=payload, headers=headers)
        if resp.status_code == 400 and "tool" in resp.text.lower():
            raise ToolsUnsupported(f"{provider.model} can't call tools: {resp.text[:200]}")
        resp.raise_for_status()
        data = resp.json()
    choice = data["choices"][0]
    msg = choice.get("message") or {}
    calls = []
    for c in msg.get("tool_calls") or []:
        fn = c.get("function") or {}
        args = fn.get("arguments") or {}
        if isinstance(args, str):            # OpenAI sends a JSON string; Ollama may send an object
            try:
                args = json.loads(args) if args.strip() else {}
            except ValueError:
                args = {"_unparsed": args}
        calls.append({"id": c.get("id") or uuid.uuid4().hex, "name": fn.get("name", ""), "arguments": args})
    return {"text": msg.get("content") or "", "tool_calls": calls,
            "stop": "tool_calls" if calls else "length" if choice.get("finish_reason") == "length" else "end"}


async def chat(provider: AgentProvider, system: str, messages: list[dict], tools: list[dict]) -> dict:
    """One step of a tool-calling conversation (see the format above)."""
    if provider.provider_type == "anthropic":
        return await _chat_anthropic(provider, system, messages, tools)
    return await _chat_openai_compatible(provider, system, messages, tools)


def explain_error(provider: AgentProvider, exc: Exception) -> str:
    """Turn a failed provider call into something actionable. The common case is
    a local Ollama that the backend container can't reach."""
    msg = str(exc) or type(exc).__name__
    if not isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
        return msg
    from urllib.parse import urlparse
    base = provider.base_url or ("http://localhost:11434" if provider.provider_type == "ollama" else "")
    host = urlparse(base).hostname or ""
    if host in ("localhost", "127.0.0.1", "::1") and os.path.exists("/.dockerenv"):
        return (f"Can't reach {base}: inside Docker, localhost is the backend container itself. "
                f"Use http://host.docker.internal:{urlparse(base).port or 11434} as the base URL.")
    if host == "host.docker.internal" and provider.provider_type == "ollama":
        return (f"Can't reach {base}. Ollama listens on 127.0.0.1 by default, which containers can't "
                "reach — start it with OLLAMA_HOST=0.0.0.0:11434 (see docs/CAPABILITIES.md → AI providers).")
    return f"Can't reach {base}: {msg}"


async def test_provider(provider: AgentProvider) -> dict:
    """Ping the provider with a trivial prompt to confirm it works."""
    try:
        text = await complete(
            provider,
            system="You are a test. Reply with exactly the word: ok",
            user_message="Say ok",
        )
        return {"ok": True, "error": None, "sample": text.strip()[:100]}
    except httpx.HTTPStatusError as e:
        return {"ok": False, "error": f"HTTP {e.response.status_code}: {e.response.text[:200]}"}
    except Exception as e:
        return {"ok": False, "error": explain_error(provider, e)}
