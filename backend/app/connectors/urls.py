"""Building SQLAlchemy URLs from a saved connection: for the core types and
for connector packs (plugin API 2.3).

    options(v)                the extra options, blanks dropped
    userinfo(v)               "user:password@", both URL-quoted; "" without a user
    hostinfo(v, port)         "host:port", with a default port
    database_path(v)          "/database" or ""
    query(params)             "?a=1&b=2" or ""
    generic(driver, port)     url(v) for the common driver://user:pw@host:port/db?options
"""
from __future__ import annotations

from typing import Callable
from urllib.parse import quote_plus, urlencode

from app.connectors import ConnView


def options(v: ConnView) -> dict:
    return {k: val for k, val in (v.extras or {}).items() if val not in (None, "")}


def userinfo(v: ConnView) -> str:
    if not v.username:
        return ""
    return f"{quote_plus(v.username)}{':' + quote_plus(v.password) if v.password else ''}@"


def hostinfo(v: ConnView, default_port: int | None = None) -> str:
    port = v.port or default_port
    return f"{v.host}:{port}" if port else (v.host or "")


def query(params: dict) -> str:
    return f"?{urlencode(params)}" if params else ""


def database_path(v: ConnView) -> str:
    return f"/{v.database}" if v.database else ""


def generic(driver: str, default_port: int | None = None) -> Callable[[ConnView], str]:
    def url(v: ConnView) -> str:
        return f"{driver}://{userinfo(v)}{hostinfo(v, default_port)}{database_path(v)}{query(options(v))}"
    return url
