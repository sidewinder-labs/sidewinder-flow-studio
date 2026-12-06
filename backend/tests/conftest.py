import importlib
import os
import sys
from pathlib import Path

import pytest

# Most tests call the API without signing in. Sign-in has its own tests
# (test_auth.py), which turn it on.
os.environ.setdefault("SFS_AUTH", "none")
# Startup never reaches the plugin catalog for missing connectors in tests
# (app/packs/migrate.py has its own tests, which turn it back on).
os.environ.setdefault("SFS_AUTO_INSTALL_CONNECTORS", "0")

PLUGINS = Path(__file__).resolve().parents[2] / "plugins"


@pytest.fixture(scope="session", autouse=True)
def connector_packs():
    """The official connector packs, registered from their source the way SFS
    loads an installed pack, so tests of Explore, fast_read and the like can
    use ClickHouse or Trino types. Registration needs no driver; the types'
    drivers are only needed by tests that connect."""
    from app import connectors
    from app.engine.registry import RegistryAPI
    connectors._ensure()
    for d in sorted(PLUGINS.glob("sfs-plugin-connector-*")):
        pid = d.name.removeprefix("sfs-plugin-")
        sys.path.insert(0, str(d))
        try:
            plugin = importlib.import_module(f"sfs_plugin_{pid.replace('-', '_')}.plugin")
        finally:
            # Off the path again once imported: a build's leftover *.egg-info
            # there would otherwise show up as an installed entry point
            sys.path.remove(str(d))
        plugin.register(RegistryAPI(source=f"pack:{pid}"))
    yield
