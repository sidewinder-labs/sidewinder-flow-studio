import os
from fastapi import Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from starlette.routing import Route
from contextlib import asynccontextmanager
from pathlib import Path

from app.core.config import settings
from app.core.database import init_db
from app.scheduler.scheduler import start_scheduler, stop_scheduler
from app.api import projects, connections, execute, metadata, ws, agent, runs, custom_processors, capabilities, diagnostics, explore, persist, plugins, reports, data, live
from app.api import function_library
from app.api import auth as auth_api
from app.auth.guard import OriginCheck, guard
from app.api import settings as settings_api


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Ensure all data directories exist before anything writes to them.
    # Makes startup robust regardless of Docker/local/env-var overrides.
    from pathlib import Path as _P
    for _p in [
        settings.PROJECTS_DIR,
        settings.FRAME_CACHE_DIR,
        settings.REPORTS_DIR,
        str(_P(settings.PERSIST_DB).parent),
    ]:
        try:
            _P(_p).mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
    # Discover third-party and enterprise plugins (entry point group
    # "sfs.plugins"). A failing plugin is logged and skipped, never fatal.
    try:
        from app.engine import executor as _executor  # registers builtin engines
        from app.engine.registry import load_plugins
        load_plugins()
    except Exception as _exc:
        import logging; logging.getLogger("sfs").error("Plugin load failed: %s", _exc)

    await init_db()
    # Sign-in: the provider in charge (a plugin's, or the community one)
    # prepares itself, e.g. takes SFS_PASSWORD or prints the setup code.
    from app.auth.providers import get_provider
    _provider = get_provider()
    await _provider.startup()
    _extra = _provider.routes()
    if _extra is not None:
        app.include_router(_extra, prefix="/api/auth/provider", tags=["auth"],
                           dependencies=[Depends(guard("auth"))])
        # Before the page route that answers every other GET (SERVE_STATIC)
        app.router.routes.insert(0, app.router.routes.pop())
    try:
        from app.engine.active_runs import close_interrupted_runs
        await close_interrupted_runs()
    except Exception as _exc:                              # noqa: BLE001
        import logging; logging.getLogger("sfs").error("Closing interrupted runs failed: %s", _exc)
    try:
        from app.services.persist_service import cleanup_leftovers
        cleanup_leftovers()
    except Exception as _exc:                              # noqa: BLE001
        import logging; logging.getLogger("sfs").error("Checking persisted data failed: %s", _exc)
    try:
        from app.services.report_service import cleanup_leftovers as _reports_cleanup
        _reports_cleanup()
    except Exception as _exc:                              # noqa: BLE001
        import logging; logging.getLogger("sfs").error("Checking reports failed: %s", _exc)
    from app.core import memory_guard
    memory_guard.start()
    start_scheduler()
    try:
        from app.scheduler.scheduler import load_all_schedules
        load_all_schedules()
    except Exception as _exc:                              # noqa: BLE001
        import logging; logging.getLogger("sfs").error("Loading schedules failed: %s", _exc)
    # Agents: the MCP tools at /mcp (docs/mcp/README.md)
    try:
        from app.mcp.server import serving
        _mcp = serving(app.state.mcp, app.version)
    except Exception as _exc:                              # noqa: BLE001 — SFS works without it
        import logging; logging.getLogger("sfs").error("The MCP server isn't available: %s", _exc)
        from contextlib import nullcontext
        _mcp = nullcontext()
    async with _mcp:
        yield
    stop_scheduler()


HEALTH_PATH = "/api/health"


class _DropPath:
    """Logging filter: drop uvicorn access lines for one path."""
    def __init__(self, path: str):
        self.needle = f'"GET {path} '

    def filter(self, record) -> bool:
        return self.needle not in record.getMessage()


def _quiet_access_log(path: str) -> None:
    """Container healthchecks call the health endpoint every few seconds; an
    access line for each would bury everything else in `docker logs`."""
    import logging
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, _DropPath) for f in access.filters):
        access.addFilter(_DropPath(path))


def create_app() -> FastAPI:
    # Settings saved in the app (Meta → Settings) first: some are read once,
    # e.g. Polars' thread count when Polars is first imported.
    from app.core import app_settings
    app_settings.apply_all()

    app = FastAPI(
        title="Sidewinder Flow Studio API",
        version="2.7.0",
        description="Visual Python notebook DAG with scheduling",
        lifespan=lifespan,
    )
    from app.engine import registry as _registry
    _registry.APP_VERSION = app.version            # plugin packs check compatibility against it

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.CORS_ORIGINS,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    # Outermost: refuse cross-site state changes and WebSockets before anything runs
    app.add_middleware(OriginCheck)
    from app.auth.audit import AuditLog
    app.add_middleware(AuditLog)

    app.include_router(projects.router, prefix="/api/projects", tags=["projects"], dependencies=[Depends(guard("projects"))])
    app.include_router(live.router, prefix="/api/projects", tags=["projects"], dependencies=[Depends(guard("projects"))])
    app.include_router(connections.router, prefix="/api/connections", tags=["connections"], dependencies=[Depends(guard("connections"))])
    app.include_router(execute.router, prefix="/api/execute", tags=["execute"], dependencies=[Depends(guard("execute"))])
    app.include_router(metadata.router, prefix="/api/metadata", tags=["metadata"], dependencies=[Depends(guard("metadata"))])
    app.include_router(agent.router, prefix="/api/agent", tags=["agent"], dependencies=[Depends(guard("agent"))])
    app.include_router(runs.router, prefix="/api/runs", tags=["runs"], dependencies=[Depends(guard("runs"))])
    app.include_router(custom_processors.router, prefix="/api/custom-processors", tags=["custom"], dependencies=[Depends(guard("custom_processors"))])
    app.include_router(function_library.router, prefix="/api/function-library", tags=["library"], dependencies=[Depends(guard("function_library"))])
    app.include_router(capabilities.router, prefix="/api/capabilities", tags=["capabilities"], dependencies=[Depends(guard("capabilities"))])
    app.include_router(diagnostics.router, prefix="/api/diagnostics", tags=["diagnostics"], dependencies=[Depends(guard("diagnostics"))])
    app.include_router(plugins.router, prefix="/api/plugins", tags=["plugins"], dependencies=[Depends(guard("plugins"))])
    app.include_router(settings_api.router, prefix="/api/settings", tags=["settings"], dependencies=[Depends(guard("settings"))])
    app.include_router(explore.router, prefix="/api/explore", tags=["explore"], dependencies=[Depends(guard("explore"))])
    app.include_router(persist.router, prefix="/api/persist", tags=["persist"], dependencies=[Depends(guard("persist"))])
    app.include_router(reports.router, prefix="/api/reports", tags=["reports"], dependencies=[Depends(guard("reports"))])
    app.include_router(data.router, prefix="/api/data", tags=["data"], dependencies=[Depends(guard("data"))])
    app.include_router(auth_api.router, prefix="/api/auth", tags=["auth"], dependencies=[Depends(guard("auth"))])
    app.include_router(ws.router,          prefix="/ws",              tags=["websocket"])
    from app.mcp.endpoint import McpEndpoint
    app.state.mcp = McpEndpoint()                      # checks sign-in itself
    app.router.routes.append(Route("/mcp", endpoint=app.state.mcp, include_in_schema=False))
    @app.get(HEALTH_PATH, include_in_schema=False)
    async def health():
        return {"status": "ok"}
    _quiet_access_log(HEALTH_PATH)

    if os.getenv("SFS_DESKTOP") == "1":
        from app.api import desktop
        app.include_router(desktop.router, prefix="/api/desktop", tags=["desktop"], dependencies=[Depends(guard("desktop"))])

    # Single-container and desktop mode: serve the built React app. The
    # default is backend/static (next to main.py); STATIC_DIR overrides it.
    static_dir = Path(os.getenv("STATIC_DIR") or Path(__file__).resolve().parents[2] / "static")
    if os.getenv("SERVE_STATIC", "false").lower() == "true" and static_dir.exists():
        assets_dir = static_dir / "assets"
        if assets_dir.exists():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

        @app.get("/{full_path:path}", include_in_schema=False)
        async def serve_spa(full_path: str):
            # Client-side routes get the app; unknown API paths stay 404s
            if full_path.startswith(("api/", "ws/")):
                raise HTTPException(404, "Not found")
            # Revalidated on every load, so an update is never hidden behind a cached page
            return FileResponse(str(static_dir / "index.html"), headers={"Cache-Control": "no-cache"})

    return app
