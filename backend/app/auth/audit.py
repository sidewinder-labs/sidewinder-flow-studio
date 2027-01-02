"""Audit events: sign-ins, changes made through the API, and runs.

Community keeps nothing: without a sink, events aren't even built. A plugin
stores them with `add_sink(fn)`; fn(event) is called from request and worker
threads and must return fast and never raise.

    event = {at, action, ok, status, who {id, name, login, kind, via}, ip,
             project, target, detail}

Every state-changing route is an event named "<area>.<function>", refused ones
included, unless it's listed in QUIET: too frequent to be useful and recorded
elsewhere (edits are in the operation log), or it changes nothing. Events carry
names and ids from the request, never its contents: bodies hold passwords and
code.
"""
from __future__ import annotations

import contextvars
import logging
from datetime import UTC, datetime
from typing import Callable

log = logging.getLogger("sfs.audit")

QUIET = {
    "projects.post_ops", "projects.lock", "projects.unlock", "projects.left_behind", "projects.import_preview",
    "connections.preview_import", "agent.agent_generate", "agent.build_flow", "agent.assistant_chat", "agent.assistant_tool",
    "function_library.functions_in", "function_library.propose", "function_library.insert",
    "function_library.update_copy", "capabilities.to_code", "explore.query", "explore.run_drill", "explore.make_node",
    "explore.put_browser_settings", "explore.put_drill_config", "data.read", "plugins.refresh_catalog",
    "desktop.welcome_seen", "desktop.welcome_again", "desktop.open_folder",
}
# Names worth keeping from a request body. Nothing that could hold a secret or code.
_FIELDS = ("name", "flow_id", "node_id", "table_name", "target", "tables", "reports", "id", "version", "on",
           "deprecated", "scope", "key", "email", "role", "project_id", "connection", "restricted", "users", "disabled")

_sinks: list[Callable[[dict], None]] = []
_holder: contextvars.ContextVar[dict | None] = contextvars.ContextVar("sfs_audit", default=None)


def add_sink(fn: Callable[[dict], None]) -> None:
    if fn not in _sinks:
        _sinks.append(fn)


def remove_sink(fn) -> None:
    if fn in _sinks:
        _sinks.remove(fn)


def enabled() -> bool:
    return bool(_sinks)


def event(action: str, *, principal=None, ok: bool = True, status: int | None = None, ip: str | None = None,
          project: str | None = None, target: str | None = None, detail: dict | None = None) -> None:
    """Record one event. principal: default, whoever this code runs for."""
    if not _sinks:
        return
    if principal is None:
        from app.auth.access import access
        principal = access().principal
    e = {"at": datetime.now(UTC).isoformat(), "action": action, "ok": ok, "status": status, "ip": ip,
         "who": {"id": principal.id, "name": principal.name, "login": principal.login, "kind": principal.kind,
                 "via": principal.via},
         "project": project, "target": target, "detail": detail or {}}
    for sink in list(_sinks):
        try:
            sink(e)
        except Exception:                                     # noqa: BLE001 — auditing never breaks SFS
            log.exception("An audit sink failed")


def note(**detail) -> None:
    """Add to the event of the request being handled."""
    h = _holder.get()
    if h is not None:
        h.setdefault("detail", {}).update(detail)


def begin(holder: dict, *, action: str, principal, project: str | None, path: dict, body) -> None:
    """The guard: this request is an event, recorded when it's answered."""
    detail = {k: body[k] for k in _FIELDS if isinstance(body, dict) and isinstance(body.get(k), (str, int, bool, list))}
    values = body.get("values") if isinstance(body, dict) else None
    if isinstance(values, dict):
        detail["settings"] = sorted(values)                   # which ones, not what to
    target = next((str(path[k]) for k in ("name", "table", "cid", "vid", "entry_id", "pid", "uid", "token_id") if k in path), None)
    holder.update(action=action, principal=principal, project=project, target=target,
                  detail={**detail, **holder.get("detail", {})})
    _holder.set(holder)


class AuditLog:
    """ASGI middleware: gives each change a holder the guard fills in, and
    records it with the answer's status."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not _sinks or scope["method"] in ("GET", "HEAD", "OPTIONS"):
            return await self.app(scope, receive, send)
        holder = scope["sfs.audit"] = {}
        status = [500]

        async def watch(message):
            if message["type"] == "http.response.start":
                status[0] = message["status"]
                _done(holder, status[0], scope)
            await send(message)
        await self.app(scope, receive, watch)


def _done(h: dict, status: int, scope) -> None:
    if "action" not in h or h["action"] in QUIET:
        return
    from starlette.requests import HTTPConnection

    from app.auth.ratelimit import client_key
    event(h["action"], principal=h["principal"], ok=status < 400, status=status, ip=client_key(HTTPConnection(scope)),
          project=h.get("project"), target=h.get("target"), detail=h.get("detail"))
