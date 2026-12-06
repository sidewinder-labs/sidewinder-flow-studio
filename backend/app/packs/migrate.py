"""Install the connector packs that saved connections need.

Until 2.3, ClickHouse, Trino, Oracle and the other databases in
app.connectors.moved were built into SFS. After the upgrade, a connection of
one of those types has no driver until its pack is installed. At startup,
once every plugin has loaded, this finds the saved connections whose type
nothing registered and installs the packs that provide them from the
catalog, so they work with no action from the user. It's the same for any
type a catalog pack provides (an imported connection, say), and for a pack
that an app update disabled because it doesn't fit the new release: the
newest version that fits replaces it on the first start.

It does nothing, and touches no network, when every connection's type is
there. When the catalog can't be reached, or has no build of a pack for this
SFS, the connection keeps its "Install the … connector" prompt in the editor
and a node using it fails with a message naming the pack: nothing breaks.

SFS_AUTO_INSTALL_CONNECTORS=0 turns it off (packs then only come from the
Plugins menu, SFS_INSTALL_PACKS or SFS_PACKS_DIR).
"""
from __future__ import annotations

import logging
import os

from app.packs import catalog, store
from app.packs.fmt import PackError

log = logging.getLogger("sfs.packs")

CATALOG_TIMEOUT = 8          # seconds: a missing connector mustn't hold startup for long


def saved_dialects() -> set[str]:
    """Dialects of the saved connections, read straight from the metadata
    database (startup runs before the async engine exists)."""
    import sqlalchemy as sa
    from app.core.config import settings
    u = sa.engine.make_url(settings.METADATA_DB_URL)
    sync = {"sqlite+aiosqlite": "sqlite", "postgresql+asyncpg": "postgresql+psycopg"}.get(u.drivername, u.drivername)
    if sync.startswith("sqlite"):
        from pathlib import Path
        if u.database and u.database != ":memory:" and not Path(u.database).exists():
            return set()                                     # a fresh install: nothing saved yet
    eng = sa.create_engine(u.set(drivername=sync))
    try:
        with eng.connect() as c:
            if not sa.inspect(c).has_table("connections"):
                return set()
            return {d for (d,) in c.execute(sa.text("SELECT DISTINCT dialect FROM connections")) if d}
    finally:
        eng.dispose()


def registered_dialects() -> set[str]:
    from app import connectors
    from app.engine.registry import CONNECTION_TYPES
    return {t.dialect for t in connectors.all_types()} | set(CONNECTION_TYPES)


def providers(cat: dict | None, sfs_version: str) -> dict[str, str]:
    """dialect → the catalog pack that provides it, among packs with a build
    for this SFS. app.connectors.moved fills in when the catalog doesn't say."""
    from app.connectors.moved import MOVED
    out = {d: pid for d, (pid, _) in MOVED.items()}
    for o in catalog.offers(cat, sfs_version):
        if o["versions"]:
            for d in (o.get("provides") or {}).get("connection_types") or []:
                out[d] = o["id"]
    return out


def missing() -> set[str]:
    """Dialects of saved connections that nothing registered."""
    return saved_dialects() - registered_dialects()


def run(sfs_version: str, *, http=None, keys=None) -> list[str]:
    """Install the packs saved connections need. Returns the pack ids
    installed; the caller loads them."""
    if os.environ.get("SFS_AUTO_INSTALL_CONNECTORS", "1").strip().lower() in ("0", "false", "no", "off"):
        return []
    try:
        gone = missing()
    except Exception as exc:                                 # an unreadable database is someone else's error
        log.warning("Couldn't check saved connections for missing connectors: %s", exc)
        return []
    if not gone:
        return []
    try:
        import httpx
        cat = catalog.fetch(http=http or httpx.Client(timeout=CATALOG_TIMEOUT, follow_redirects=True), keys=keys)
    except PackError as exc:
        log.warning("Connections of type %s need a connector that isn't installed, and the catalog can't be "
                    "read (%s). Install it from the Plugins menu.", ", ".join(sorted(gone)), exc)
        return []
    by = providers(cat, sfs_version)
    have = {pid: st.get("version") for pid, st in store.load_state()["packs"].items()}
    newest = {o["id"]: o["versions"][0] for o in catalog.offers(cat, sfs_version) if o["versions"]}
    done = []
    for pid in sorted({by[d] for d in gone if d in by}):
        # Installed but not loaded: most often disabled after an app update
        # because it doesn't fit the new release. A newer version that does
        # fit replaces it; the same version again wouldn't help.
        if pid in store.LOADED or (pid in have and have[pid] == newest.get(pid)):
            continue
        try:
            m = catalog.download_and_install(pid, None, sfs_version, http=http, keys=keys)
            done.append(m["id"])
            log.info("Installed %s %s for saved connections that need it", m["id"], m["version"])
        except PackError as exc:
            log.warning("Saved connections need %s, which couldn't be installed: %s", pid, exc)
    unknown = sorted(d for d in gone if d not in by)
    if unknown:
        log.warning("No pack in the catalog provides connection type %s", ", ".join(unknown))
    return done
