"""/mcp in the app's routes. Apart from server.py so that creating the app
doesn't import the MCP SDK."""
from __future__ import annotations

from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse


class McpEndpoint:
    """/mcp: signed-in callers only, then the SDK's streamable HTTP app."""

    def __init__(self):
        self.inner = None                                     # set while the app runs

    async def __call__(self, scope, receive, send):
        from app.auth.providers import get_provider
        if self.inner is None:
            res = JSONResponse({"detail": "SFS is starting."}, 503)
        elif await get_provider().authenticate(HTTPConnection(scope)) is None:
            res = JSONResponse({"detail": "Sign in to SFS: send an API token (Meta → Settings → Sign-in) as "
                                          "Authorization: Bearer <token>."}, 401,
                               headers={"WWW-Authenticate": 'Bearer realm="sfs"'})
        else:
            return await self.inner(scope, receive, send)
        await res(scope, receive, send)
