"""
The viewer's working pages: Problems (check every report on this Streamlit),
Drafts (review, publish or discard changes), and the Assistant.

The assistant's loop runs here: SFS calls the model (POST /api/agent/assistant/
chat, provider keys stay in SFS) and runs the data tools under the signed-in
person's permissions (POST /api/agent/assistant/tools/<name>); check_render
runs here, in a subprocess with this viewer's Streamlit (check_reports.py).
The assistant only writes drafts; a person publishes them on the Drafts page.

Which modes exist comes from SFS: community has Fix; plugins add others.
"""
from __future__ import annotations

import difflib
import json
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

import pandas as pd
import streamlit as st

import render

HERE = Path(__file__).resolve().parent
MAX_STEPS = 16                       # model calls per message, at most


# ── SFS API, as the signed-in person ─────────────────────────────────────────

class SFSError(Exception):
    pass


def api(method: str, path: str, body: dict | None = None, timeout: float = 600):
    req = urllib.request.Request(
        f"{render.SFS_API_URL}{path}", method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={**render._auth_headers(), "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read()).get("detail", "")
        except Exception:
            detail = ""
        raise SFSError(detail or f"SFS answered {e.code}") from None
    except urllib.error.URLError as e:
        raise SFSError(f"Can't reach SFS at {render.SFS_API_URL} ({e.reason})") from None


# ── Checking code on this Streamlit ──────────────────────────────────────────

def check(name: str | None = None, code: str | None = None, timeout: float = 120) -> list[dict]:
    """check_reports.py in a subprocess (Streamlit's test harness can't run
    inside a live session). One report (optionally with other code), or all."""
    args = [sys.executable, str(HERE / "check_reports.py"), "--json", "--db", render.DB_PATH]
    tmp = None
    if name:
        args += ["--report", name]
    if code is not None:
        tmp = tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8")
        tmp.write(code)
        tmp.close()
        args += ["--code", tmp.name]
    try:
        out = subprocess.run(args, capture_output=True, text=True, timeout=timeout, cwd=HERE)
        return json.loads(out.stdout)["results"]
    except subprocess.TimeoutExpired:
        return [{"name": name or "", "status": "failed", "errors": [f"Rendering took over {timeout:g} s"],
                 "warnings": []}]
    except Exception as e:                                     # noqa: BLE001
        return [{"name": name or "", "status": "failed", "errors": [f"The check didn't run: {e}"],
                 "warnings": []}]
    finally:
        if tmp:
            Path(tmp.name).unlink(missing_ok=True)


# ── Problems ─────────────────────────────────────────────────────────────────

def problems_page():
    st.title("Problems")
    st.caption(f"Renders every report on this viewer's Streamlit {st.__version__} and lists the ones that fail "
               "or use something Streamlit has deprecated or removed. Run it after an update.")
    if st.button("Check all reports", type="primary"):
        with st.spinner("Rendering every report…"):
            mine = st.session_state.get("visible_reports")
            st.session_state["problems"] = [r for r in check() if mine is None or r["name"] in mine]
    results = st.session_state.get("problems")
    if results is None:
        return
    bad = [r for r in results if r["status"] != "ok"]
    st.success("Every report renders cleanly.") if not bad else st.warning(
        f"{len(bad)} of {len(results)} reports need attention.")
    for r in bad:
        with st.container(border=True):
            st.markdown(f"**{r['name']}** · {'fails' if r['status'] == 'failed' else 'deprecated features'}")
            for m in r["errors"] + r["warnings"]:
                st.code(m.strip(), language=None)
            if st.button("Fix with the assistant", key=f"fix_{r['name']}"):
                st.session_state["assistant_request"] = {
                    "mode": "fix", "text": f"Fix report {r['name']}. The check found:\n"
                                          + "\n".join(r["errors"] + r["warnings"])}
                st.switch_page(st.session_state["assistant_page"])


# ── Drafts ───────────────────────────────────────────────────────────────────

def draft_page(draft: pd.Series, meta: pd.DataFrame):
    def page():
        new = draft["name"] not in set(meta["name"])
        st.info(f"**Draft** {'of a new live report' if new else 'of this report'}"
                f"{' by the assistant' if draft['author'] == 'assistant' else ''}: nobody else sees it until "
                "it's published.")
        if draft["note"]:
            st.markdown(f"**What changed:** {draft['note']}")
        c1, c2, _ = st.columns([1, 1, 4])
        if c1.button("Publish", type="primary"):
            try:
                out = api("POST", f"/api/reports/drafts/{draft['name']}/publish")
                msg = "Published."
                if out.get("nodes_updated"):
                    msg += " The Report node's code changed too, so its next run keeps this."
                st.session_state["flash"] = msg
                st.rerun()
            except SFSError as e:
                st.error(str(e))
        if c2.button("Discard"):
            try:
                api("DELETE", f"/api/reports/drafts/{draft['name']}")
                st.session_state["flash"] = "Draft discarded."
                st.rerun()
            except SFSError as e:
                st.error(str(e))
        if draft["base_code"] is not None:
            diff = "".join(difflib.unified_diff(
                (draft["base_code"] or "").splitlines(keepends=True), (draft["code"] or "").splitlines(keepends=True),
                "published", "draft"))
            with st.expander("Changes", expanded=True):
                st.code(diff or "No change to the code.", language="diff")
        st.divider()
        render.render(draft["name"], render.draft_row(draft, meta), code=draft["code"] or "")
    page.__name__ = f"draft_{draft['name']}"
    return st.Page(page, title=draft["title"], icon="✏️", url_path=f"draft_{draft['name']}")


# ── Assistant ────────────────────────────────────────────────────────────────

def _run_tool(call: dict, tools: dict) -> dict:
    name, args = call["name"], call.get("arguments") or {}
    if tools.get(name, {}).get("runs_in") == "viewer":
        if name == "check_render":
            r = check(args.get("name"), args.get("code", ""))[0]
            return {"status": r["status"], "errors": r["errors"], "warnings": r["warnings"]}
        return {"error": f"Unknown viewer tool {name}"}
    try:
        return api("POST", f"/api/agent/assistant/tools/{name}", {"arguments": args})
    except SFSError as e:
        return {"error": str(e)}


def _show(m: dict):
    if m["role"] == "user":
        with st.chat_message("user"):
            st.markdown(m["content"])
    elif m["role"] == "assistant":
        with st.chat_message("assistant"):
            if m.get("content"):
                st.markdown(m["content"])
            for c in m.get("tool_calls") or []:
                st.caption(f"🔧 {c['name']}({', '.join(f'{k}=…' if k == 'code' else f'{k}={v!r}' for k, v in c['arguments'].items())})")


def assistant_page():
    st.title("Assistant")
    try:
        info = api("GET", "/api/agent/assistant")
    except SFSError as e:
        st.warning(f"The assistant isn't available: {e}")
        return
    if not info.get("provider"):
        st.info("Set up an AI provider in SFS first (Meta → AI). The assistant needs a model that can call tools.")
        return
    modes = {m["id"]: m for m in info["modes"]}
    tools = {t["name"]: t for t in info["tools"]}
    preset = st.session_state.pop("assistant_request", None)
    mode_ids = list(modes)
    mode = st.selectbox("What for", mode_ids, format_func=lambda i: modes[i]["title"],
                        index=mode_ids.index(preset["mode"]) if preset and preset["mode"] in mode_ids else 0)
    st.caption(modes[mode]["description"] + f" · {info['provider']}")
    if len(modes) == 1:
        st.caption("Creating, editing and analysing reports with the assistant come with SFS Enterprise.")

    convo = st.session_state.setdefault("assistant_convo", {}).setdefault(mode, [])
    if st.button("New conversation", disabled=not convo):
        convo.clear()
        st.rerun()
    for m in convo:
        _show(m)

    text = st.chat_input(modes[mode]["starters"][0] if modes[mode]["starters"] else "Ask…")
    text = text or (preset["text"] if preset else None)
    if not text:
        return
    convo.append({"role": "user", "content": text})
    _show(convo[-1])
    with st.spinner("Working…"):
        for _ in range(MAX_STEPS):
            try:
                step = api("POST", "/api/agent/assistant/chat",
                           {"mode": mode, "messages": convo, "streamlit": st.__version__})
            except SFSError as e:
                st.error(str(e))
                return
            convo.append({"role": "assistant", "content": step.get("text", ""),
                          "tool_calls": step.get("tool_calls") or []})
            _show(convo[-1])
            if not step.get("tool_calls"):
                break
            for call in step["tool_calls"]:
                result = _run_tool(call, tools)
                convo.append({"role": "tool", "tool_call_id": call["id"], "content": json.dumps(result, default=str),
                              "is_error": "error" in result})
        else:
            st.warning(f"Stopped after {MAX_STEPS} steps. Ask it to carry on, or start over.")
    if any(c["name"] == "write_draft" for m in convo for c in (m.get("tool_calls") or [])):
        st.info("The assistant saved a draft: review and publish it under **Drafts** in the menu.")
