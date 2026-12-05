"""Packs installed without clicks, for servers (Docker), at startup:

    SFS_PACKS_DIR=/data/packs        install the signed pack files in that folder
                                     (offline servers: download them from the website)
    SFS_INSTALL_PACKS=onelake,tm1    install these from the catalog, or update them
                                     to the newest version that fits this SFS

Packs land in the data folder, so they survive image upgrades; after an
upgrade, SFS_INSTALL_PACKS brings each one to the version that fits the new
image. Every pack gets the same signature, platform and version checks as one
installed from the Plugins menu. A failure is logged and the rest of startup
goes on: a pack that can't be installed is simply missing, and the
connections and nodes that need it say so.
"""
from __future__ import annotations

import logging
import os
import zipfile
import json
from pathlib import Path

from app.packs import catalog, store
from app.packs.fmt import PackError, version_tuple

log = logging.getLogger("sfs.packs")


def _installed_versions() -> dict[str, str]:
    return {pid: st.get("version") for pid, st in store.load_state()["packs"].items()}


def from_folder(folder: Path, sfs_version: str, *, keys=None) -> list[str]:
    """Install every pack file in folder that isn't installed at that version."""
    done = []
    have = _installed_versions()
    for z in sorted(Path(folder).glob("*.zip")):
        try:
            with zipfile.ZipFile(z) as zf:
                m = json.loads(zf.read("manifest.json"))
        except (OSError, KeyError, ValueError, zipfile.BadZipFile):
            log.warning("SFS_PACKS_DIR: %s isn't a pack; skipped", z.name)
            continue
        if have.get(m.get("id")) == m.get("version"):
            continue
        try:
            got = store.install_zip(z, sfs_version, keys=keys)
            done.append(f"{got['id']} {got['version']}")
            log.info("SFS_PACKS_DIR: installed %s %s", got["id"], got["version"])
        except PackError as exc:
            log.warning("SFS_PACKS_DIR: %s not installed: %s", z.name, exc)   # e.g. built for another platform
    return done


def from_catalog(ids: list[str], sfs_version: str, *, http=None, keys=None) -> list[str]:
    """Install or update the named packs from the catalog."""
    try:
        cat = catalog.fetch(http=http, keys=keys)
    except PackError as exc:
        cat = catalog.cached(keys=keys)
        log.warning("SFS_INSTALL_PACKS: %s%s", exc, "; using the cached catalog" if cat else "")
        if cat is None:
            return []
    offers = {o["id"]: o for o in catalog.offers(cat, sfs_version)}
    have = _installed_versions()
    done = []
    for pid in ids:
        o = offers.get(pid)
        if not o or not o["versions"]:
            log.warning("SFS_INSTALL_PACKS: '%s' has no version for this SFS (%s)", pid, sfs_version)
            continue
        newest = o["versions"][0]
        if have.get(pid) and version_tuple(have[pid]) >= version_tuple(newest):
            continue
        try:
            m = catalog.download_and_install(pid, newest, sfs_version, http=http, keys=keys)
            done.append(f"{m['id']} {m['version']}")
            log.info("SFS_INSTALL_PACKS: installed %s %s", m["id"], m["version"])
        except PackError as exc:
            log.warning("SFS_INSTALL_PACKS: %s not installed: %s", pid, exc)
    return done


def run(sfs_version: str) -> list[str]:
    """Both, from the environment. Called before packs load at startup."""
    done = []
    folder = os.environ.get("SFS_PACKS_DIR", "").strip()
    if folder:
        if Path(folder).is_dir():
            done += from_folder(Path(folder), sfs_version)
        else:
            log.warning("SFS_PACKS_DIR=%s isn't a folder", folder)
    ids = [x.strip() for x in os.environ.get("SFS_INSTALL_PACKS", "").split(",") if x.strip()]
    if ids:
        done += from_catalog(ids, sfs_version)
    return done
