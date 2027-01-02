"""The caller's rights, for routes and services to check and filter with.

The guard (app/auth/guard.py) checks each request's permission, for the
projects it names, before the route runs, and leaves the caller here. What the
guard can't see (which project writes a persisted table, which connections a
list may show) is checked by the code that knows, with access().

    access().require("projects.edit", project=pid)      # 403 with a message
    [c for c in conns if access().can("connections.use", connection=c.name)]

Where no provider limits people to projects or connections (community, the
desktop app) everything here answers yes at no cost. Code that runs for SFS
itself (the scheduler, startup) has full access too.
"""
from __future__ import annotations

import contextvars
from contextlib import contextmanager
from typing import Iterable

from fastapi import HTTPException

from app.auth.permissions import CATALOGUE
from app.auth.principal import LOCAL, SCHEDULER, Principal

# project=EVERY: what the caller may do in all projects, and outside any
# (create one, change shared things)
EVERY = "*"


class Access:
    def __init__(self, principal: Principal, provider=None):
        self.principal, self._provider = principal, provider

    @property
    def limited(self) -> bool:
        """Whether rights differ by project or connection at all."""
        return self._provider is not None and self._provider.scoped

    def can(self, permission: str, *, project: str | None = None, connection: str | None = None) -> bool:
        """project: an id, EVERY, or None for "in any project"."""
        if self._provider is None:
            return True
        return self._provider.authorize(self.principal, permission, project=project, connection=connection)

    def require(self, permission: str, *, project: str | None = None, connection: str | None = None) -> None:
        if not self.can(permission, project=project, connection=connection):
            raise HTTPException(403, refusal(permission, project=project, connection=connection))

    def sees(self, projects: Iterable[str | None], permission: str = "data.view") -> bool:
        """For something several projects may share (a persisted table, a
        report): allowed in one of them, or, when none is known, everywhere."""
        if not self.limited:
            return self.can(permission)
        known = [p for p in projects if p]
        return any(self.can(permission, project=p) for p in known) if known else self.can(permission, project=EVERY)

    @property
    def actor(self) -> str:
        """Who this is in the operation log and node locks: "user" where
        everyone is the same person to SFS, else "user:<sign-in name>"."""
        return f"user:{self.principal.login}" if self.principal.login else "user"


FULL = Access(LOCAL)
_current: contextvars.ContextVar[Access] = contextvars.ContextVar("sfs_access", default=FULL)


def access() -> Access:
    return _current.get()


def set_access(a: Access) -> None:
    """For this request or task, and what it starts."""
    _current.set(a)


@contextmanager
def as_access(a: Access):
    token = _current.set(a)
    try:
        yield
    finally:
        _current.reset(token)


def everything_for(principal: Principal) -> Access:
    """Full rights under someone's name: running a saved flow for a person who
    may run it uses the flow's connections, not theirs."""
    return Access(principal)


AS_SCHEDULER = Access(SCHEDULER)


def refusal(permission: str, *, project: str | None = None, connection: str | None = None) -> str:
    if connection:
        return f"You don't have access to the connection '{connection}'. An administrator can give it to you."
    where = " in this project" if project and project != EVERY else ""
    return f"You don't have permission to do this{where} ({CATALOGUE[permission].lower()})."


def check_connections_named(old_flows: list[dict], new_flows: list[dict]) -> None:
    """Saving flows that newly name a connection the caller may not use is
    refused: the schedule, or someone who may only run flows, would use it for
    them. Connections are found as exports find them (by name in node settings
    and helper calls); code that hides a name gets past it."""
    a = access()
    if not a.limited:
        return
    from app.services.connection_service import connection_names
    from app.services.portability import connection_refs
    new = set(connection_refs(new_flows)) - set(connection_refs(old_flows))
    for name in sorted(new & connection_names()):
        a.require("connections.use", connection=name)
