"""Staging packs before a desktop update, so they work offline after it.

A pack fits a range of plugin APIs and one Python version. When an update
changes either, the packs installed now stop fitting, and without staging the
new version could only replace them from the catalog on its first start,
which needs the network then. So before the desktop shell installs an update
it calls stage() with what the new version will run (its version, plugin API
and Python ABI, from the update's latest.json): every installed pack that
won't fit gets its newest catalog version that does, downloaded and checked
against the catalog into plugins/staged/. On the first start of the new
version, install_staged() installs them before any pack loads, with no
network.

Staging never stands in the way of an update: failures are logged and
returned, and the first-start migration (app.packs.migrate) still installs
whatever is missing then.
"""
from __future__ import annotations

import json
import logging
import shutil
from pathlib import Path

from app.packs import catalog, store
from app.packs.fmt import PackError, compatible, current_platform, version_tuple

log = logging.getLogger("sfs.packs")


def _dir() -> Path:
    return store.folder() / "staged"


def _installed_manifest(pid: str, version: str) -> dict | None:
    try:
        return json.loads((store.folder() / pid / str(version) / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def stage(sfs_version: str, plugin_api: tuple, python_abi: str, *, http=None, keys=None) -> dict:
    """Download, for the update to sfs_version, the packs that won't fit it.
    Returns {"staged": [{id, version}], "failed": [{id, reason}]}."""
    platform = current_platform()
    out = {"staged": [], "failed": []}
    state = store.load_state()["packs"]
    need = []
    for pid, st in sorted(state.items()):
        if not st.get("enabled", True):
            continue
        m = _installed_manifest(pid, st.get("version"))
        if m and not compatible(m, sfs_version, platform=platform, abi=python_abi, api=plugin_api):
            continue                              # fits the new version as it is
        need.append(pid)
    if not need:
        return out
    try:
        cat = catalog.fetch(http=http, keys=keys)
    except PackError as exc:
        out["failed"] = [{"id": pid, "reason": str(exc)} for pid in need]
        return out
    fits = {o["id"]: o["versions"] for o in catalog.offers(cat, sfs_version, platform=platform,
                                                          abi=python_abi, api=plugin_api)}
    shutil.rmtree(_dir(), ignore_errors=True)     # only the latest staging counts
    _dir().mkdir(parents=True, exist_ok=True)
    for pid in need:
        versions = fits.get(pid) or []
        if not versions:
            out["failed"].append({"id": pid, "reason": f"no version fits SFS {sfs_version}"})
            continue
        plugin = next(p for p in cat["plugins"] if p["id"] == pid)
        v = next(x for x in plugin["versions"] if x["version"] == versions[0])
        try:
            catalog.download(plugin, v, platform, python_abi, http=http, dest=_dir() / f"{pid}-{versions[0]}.zip")
            out["staged"].append({"id": pid, "version": versions[0]})
        except PackError as exc:
            out["failed"].append({"id": pid, "reason": str(exc)})
    (_dir() / "for.json").write_text(json.dumps({"sfs_version": sfs_version}), encoding="utf-8")
    for s in out["staged"]:
        log.info("Staged %s %s for SFS %s", s["id"], s["version"], sfs_version)
    for f in out["failed"]:
        log.warning("Couldn't stage %s for SFS %s: %s", f["id"], sfs_version, f["reason"])
    return out


def install_staged(sfs_version: str, *, keys=None) -> list[str]:
    """At startup, before packs load: install the packs staged for this
    version. Staging for a newer version (the update hasn't happened yet) is
    kept; anything else is cleared. Returns the ids installed."""
    d = _dir()
    if not d.exists():
        return []
    try:
        target = json.loads((d / "for.json").read_text(encoding="utf-8"))["sfs_version"]
    except (OSError, ValueError, KeyError):
        target = None
    if target and version_tuple(target) > version_tuple(sfs_version):
        return []                                 # staged for an update still to come
    done = []
    if target and version_tuple(target) == version_tuple(sfs_version):
        for z in sorted(d.glob("*.zip")):
            try:
                m = store.install_zip(z, sfs_version, keys=keys)
                done.append(m["id"])
                log.info("Installed %s %s, staged before the update", m["id"], m["version"])
            except PackError as exc:
                log.warning("A pack staged before the update couldn't be installed (%s): %s", z.name, exc)
    shutil.rmtree(d, ignore_errors=True)
    return done
