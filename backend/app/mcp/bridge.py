"""`sfs mcp`: SFS's MCP tools over stdio, for agents that start their servers as
a command (Claude Code and most others can).

It forwards each request to a running SFS's /mcp and adds nothing, so both
transports have the same tools, and what the agent does shows in open browsers.
Each request makes its own connection: SFS can restart in between."""
from __future__ import annotations

import os
import sys

import anyio
import httpx2
from mcp import Client, MCPError, stdio_server
from mcp.client.streamable_http import streamable_http_client
from mcp.server.lowlevel import Server
from mcp.types import INTERNAL_ERROR, Implementation

from app.mcp.instructions import INSTRUCTIONS, NAME

# Docker (docker-compose.yml), then a backend on its own port
DEFAULT_URLS = ("http://localhost:8080", "http://localhost:8000")
READ_TIMEOUT_S = 660                  # a run may be waited for up to 600 s


def find_url(url: str | None = None) -> str:
    """SFS's address: --url, SFS_URL, or whichever default answers."""
    url = url or os.getenv("SFS_URL")
    if url:
        return url.rstrip("/").removesuffix("/mcp")
    for candidate in DEFAULT_URLS:
        try:
            r = httpx2.get(f"{candidate}/api/health", timeout=2)
            if r.status_code == 200 and r.json() == {"status": "ok"}:
                return candidate
        except Exception:                                     # noqa: BLE001 — not there: try the next
            continue
    return DEFAULT_URLS[0]


def _root(exc: BaseException) -> BaseException:
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    return exc


def _why(exc: BaseException, status: int | None, url: str) -> str:
    if status == 401:
        return ("SFS refused the sign-in. Make an API token in SFS (Meta → Settings → Sign-in) and give it to this "
                "server as the environment variable SFS_API_TOKEN.")
    if status == 404:
        return f"The SFS at {url} has no MCP server: update SFS, or set SFS_URL to the right address."
    if isinstance(exc, httpx2.TransportError) or status in (502, 503, 504):
        return f"SFS isn't answering at {url}. Start it, or set SFS_URL to its address."
    return f"SFS at {url} couldn't answer: {exc or type(exc).__name__}"


def build(url: str, token: str | None) -> Server:
    headers = {"Authorization": f"Bearer {token}"} if token else {}

    async def forward(ctx, call):
        params = ctx.session.client_params
        info = params.client_info if params else Implementation(name="agent", version="")
        refused: list[int] = []                               # HTTP errors: the SDK's message leaves them out

        async def note(response):
            if response.status_code in (401, 404, 502, 503, 504):
                refused.append(response.status_code)
        connected = False
        try:
            async with httpx2.AsyncClient(headers=headers, timeout=httpx2.Timeout(30, read=READ_TIMEOUT_S),
                                          event_hooks={"response": [note]}) as http:
                async with Client(streamable_http_client(f"{url}/mcp", http_client=http), client_info=info,
                                  read_timeout_seconds=READ_TIMEOUT_S, cache=None) as sfs:
                    connected = True
                    return await call(sfs)
        except Exception as exc:                              # noqa: BLE001
            root = _root(exc)
            if connected and isinstance(root, MCPError):      # SFS's own answer
                raise root from None
            raise MCPError(INTERNAL_ERROR, _why(root, refused[0] if refused else None, url)) from None

    def cursor(p):
        return p.cursor if p else None

    return Server(
        "sfs", title=NAME, instructions=INSTRUCTIONS,
        on_list_tools=lambda ctx, p: forward(ctx, lambda s: s.list_tools(cursor=cursor(p))),
        on_call_tool=lambda ctx, p: forward(ctx, lambda s: s.call_tool(p.name, p.arguments or {})),
        on_list_resources=lambda ctx, p: forward(ctx, lambda s: s.list_resources(cursor=cursor(p))),
        on_list_resource_templates=lambda ctx, p: forward(ctx, lambda s: s.list_resource_templates(cursor=cursor(p))),
        on_read_resource=lambda ctx, p: forward(ctx, lambda s: s.read_resource(str(p.uri))),
    )


async def _serve(server: Server) -> None:
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


def main(url: str | None = None) -> int:
    url = find_url(url)
    print(f"SFS MCP server: forwarding to {url}/mcp", file=sys.stderr)      # stdout is the protocol
    anyio.run(_serve, build(url, os.getenv("SFS_API_TOKEN")))
    return 0
