"""The operation log: every edit to a project's flows, whoever makes it.

Browser tabs, agents (the MCP server) and other parts of SFS change a flow by
applying operations. They go to the project's working copy, are logged in
order, and are published to everyone who has the project open. Save commits the
working copy to the project file, which is what schedules run
(docs/mcp/ARCHITECTURE.md).

    op = {id, seq, ts, actor, client, flow_id, type, payload, before, version}
    actor: "user" ("user:<sign-in name>" where people have accounts),
           "agent:<name>", or "system"

    flow_added {flow}            flow_removed {}          flow_updated {set}
    node_added {node}            node_removed {node_id}
    node_updated {node_id, set, unset, fields}            node_unlocked {node_id}
    edge_added {edge}            edge_removed {edge_id}

`set`/`unset` are keys of the node's data; `fields` are the node's own
(position, style, type…). A node's version goes up when its content changes,
not when it moves. Files: PROJECTS_DIR/.live/<id>.ops.jsonl (appended first)
and <id>.json, a snapshot of the working copy.
"""
from __future__ import annotations

import copy
import json
import logging
import os
import threading
import time
import uuid
from collections import deque
from datetime import UTC, datetime
from pathlib import Path

from app.core.ws_manager import ws_manager
from app.services import project_service

log = logging.getLogger("sfs.ops")

AGENT_LOCK_S = float(os.getenv("SFS_AGENT_LOCK_SECONDS", "10"))
USER_LOCK_S = float(os.getenv("SFS_USER_LOCK_SECONDS", "30"))
KEEP_OPS = 2000                       # the log is cut back to this once it's twice as long

_FLOW_FIELDS = ("name", "active", "imports", "shared_functions", "function_provenance")
# Node fields that aren't content: changing them neither raises the version nor needs the lock
_LAYOUT = {"position", "style", "zIndex", "parentId", "extent"}
# Data the app itself writes after a run (last_persisted)
_BOOKKEEPING = {"persist"}

_now = time.monotonic                 # locks (tests replace it)


class OpError(Exception):
    def __init__(self, code: str, message: str, **extra):
        super().__init__(message)
        self.info = {"code": code, "message": message, **extra}


class _State:
    def __init__(self, seq: int, base: list, flows: list, versions: dict):
        self.seq, self.base, self.flows, self.versions = seq, base, flows, versions
        self.stamp: tuple | None = None                  # the project file as last merged
        self.log_lines = 0
        self.recent: deque[dict] = deque(maxlen=500)     # latest ops, as clients get them


_lock = threading.RLock()
_states: dict[str, _State] = {}
_locks: dict[tuple[str, str, str], dict] = {}            # (project, flow, node) → {by, until}


def reset_for_tests() -> None:
    with _lock:
        _states.clear()
        _locks.clear()


def op(flow_id: str, type_: str, payload: dict, expected_version: int | None = None) -> dict:
    """An operation to apply()."""
    return {"flow_id": flow_id, "type": type_, "payload": payload, "expected_version": expected_version}


def channel(pid: str) -> str:
    return f"project:{pid}"


# ── Files ────────────────────────────────────────────────────────────────────

def _live_dir() -> Path:
    d = project_service._dir() / ".live"
    d.mkdir(exist_ok=True)
    return d


def _state_path(pid: str) -> Path:
    return _live_dir() / f"{pid}.json"


def _log_path(pid: str) -> Path:
    return _live_dir() / f"{pid}.ops.jsonl"


def _write_state(pid: str, st: _State) -> None:
    p = _state_path(pid)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps({"seq": st.seq, "base": st.base, "flows": st.flows, "versions": st.versions},
                              ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, p)


def _read_log(pid: str) -> list[dict]:
    p = _log_path(pid)
    if not p.exists():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            log.warning("Skipped an unreadable line in %s (SFS stopped while writing it)", p.name)
    return out


def _append_log(pid: str, st: _State, ops: list[dict]) -> None:
    p = _log_path(pid)
    torn = False
    if p.exists() and p.stat().st_size:
        with p.open("rb") as f:
            f.seek(-1, os.SEEK_END)
            torn = f.read(1) != b"\n"
    with p.open("a", encoding="utf-8") as f:
        f.write(("\n" if torn else "") + "".join(json.dumps(o, ensure_ascii=False) + "\n" for o in ops))
    st.log_lines += len(ops)
    if st.log_lines > 2 * KEEP_OPS:
        keep = _read_log(pid)[-KEEP_OPS:]
        tmp = p.with_suffix(".tmp")
        tmp.write_text("".join(json.dumps(o, ensure_ascii=False) + "\n" for o in keep), encoding="utf-8")
        os.replace(tmp, p)
        st.log_lines = len(keep)


def forget(pid: str) -> None:
    """The project is gone for good: remove its working copy and log."""
    with _lock:
        _states.pop(_key(pid), None)
        for p in (_state_path(pid), _log_path(pid)):
            p.unlink(missing_ok=True)


# ── The working copy ─────────────────────────────────────────────────────────

def _key(pid: str) -> str:
    return str(project_service._path(pid))


def _get(pid: str) -> _State | None:
    """The project's state, loaded or created if needed, with any change made
    to the project file since merged in. Call with _lock held."""
    path = project_service._path(pid)
    if not path.exists():
        _states.pop(_key(pid), None)
        return None
    st = _states.get(_key(pid))
    if st is None:
        st = _load(pid)
        _states[_key(pid)] = st
    s = path.stat()
    stamp = (s.st_mtime_ns, s.st_size, s.st_ino)
    if stamp != st.stamp:
        saved = project_service.get_project(pid)["flows"]
        if saved != st.base:
            _merge_file(pid, st, saved)
        st.stamp = stamp
    return st


def _load(pid: str) -> _State:
    p = _state_path(pid)
    if p.exists():
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            st = _State(d["seq"], d["base"], d["flows"], d["versions"])
            entries = _read_log(pid)
            st.log_lines = len(entries)
            tail = [o for o in entries if o.get("seq", 0) > st.seq]
            for o in tail:                              # logged, but SFS stopped before the snapshot
                _mutate(st, o)
                st.seq = o["seq"]
            if tail:
                _write_state(pid, st)
            return st
        except Exception as exc:                         # noqa: BLE001 — never lock someone out of a project
            log.error("The working copy of project %s can't be read (%s): starting from the saved file", pid, exc)
            p.replace(p.with_suffix(".unreadable"))
    flows = project_service.get_project(pid)["flows"]
    st = _State(max((o.get("seq", 0) for o in _read_log(pid)), default=0), flows, copy.deepcopy(flows), {})   # base, working copy
    for f in flows:
        st.versions[f["id"]] = {n["id"]: _new_version() for n in f["nodes"]}
    return st


def _new_version(at: float = 0) -> dict:
    # v: the node's version; keys: the version that last changed each data key;
    # at: when its content or inputs last changed (0: before the log)
    return {"v": 1, "keys": {}, "at": at}


def _merge_file(pid: str, st: _State, saved: list) -> None:
    """The file changed (Save, an import, a report published…): what changed in
    it since the last merge goes into the working copy; the rest stays."""
    items = diff(st.base, saved)
    st.base = saved
    _run(pid, st, items, "system", None, force=True, skip_errors=True)
    _write_state(pid, st)


def _flow(st: _State, fid: str) -> dict:
    f = next((f for f in st.flows if f["id"] == fid), None)
    if f is None:
        raise OpError("not_found", f"There is no flow '{fid}' in this project (it may have been deleted).")
    return f


def _node(flow: dict, nid: str) -> dict:
    n = next((n for n in flow["nodes"] if n["id"] == nid), None)
    if n is None:
        raise OpError("not_found", f"There is no node '{nid}' in this flow (it may have been deleted).")
    return n


def _ver(st: _State, fid: str, nid: str) -> dict:
    return st.versions.setdefault(fid, {}).setdefault(nid, _new_version())


# ── Applying operations ──────────────────────────────────────────────────────

def apply(pid: str, items: list[dict], actor: str, client: str | None = None, force: bool = False) -> list[dict]:
    """Apply operations in order. One result each: {"ok": True, "op": op|None}
    (None: it changed nothing) or {"ok": False, "error": {code, message, …}}
    with code not_found | exists | invalid | locked | stale. A refused
    operation changes nothing; the others still apply."""
    with _lock:
        st = _get(pid)
        if st is None:
            raise KeyError(pid)
        results = _run(pid, st, items, actor, client, force)
        if any(r["ok"] and r["op"] for r in results):
            _write_state(pid, st)
        return results


def _run(pid, st, items, actor, client, force=False, skip_errors=False) -> list[dict]:
    results = []
    for item in items:
        try:
            entry = _prepare(pid, st, item, actor, force)
        except OpError as exc:
            if not skip_errors:
                results.append({"ok": False, "error": exc.info})
            continue
        if entry is None:
            results.append({"ok": True, "op": None})
            continue
        o = {"id": uuid.uuid4().hex, "seq": st.seq + 1, "ts": datetime.now(UTC).isoformat(), "actor": actor,
             "client": client, "flow_id": item["flow_id"], "type": item["type"], **entry}
        _append_log(pid, st, [o])
        _mutate(st, o)
        st.seq = o["seq"]
        st.recent.append(public(o))
        results.append({"ok": True, "op": public(o)})
        ws_manager.publish(channel(pid), {"type": "flow_op", "op": public(o)})
        if actor.startswith("agent:") and o["type"] in ("node_added", "node_updated"):
            nid = o["payload"].get("node_id") or o["payload"]["node"]["id"]
            if _touches_content(o):
                _set_lock(pid, o["flow_id"], nid, actor, AGENT_LOCK_S)
    return results


def public(o: dict) -> dict:
    """An op as clients get it: without what it replaced."""
    return {k: v for k, v in o.items() if k != "before"}


def _touches_content(o: dict) -> bool:
    if o["type"] != "node_updated":
        return True
    p = o["payload"]
    return bool(p.get("set") or p.get("unset") or set(p.get("fields") or {}) - _LAYOUT)


def _prepare(pid, st, item, actor, force) -> dict | None:
    """Check an operation against the working copy. Returns {payload, before,
    version?} with only what really changes, or None for no change."""
    t, fid, p = item.get("type"), item.get("flow_id"), item.get("payload") or {}
    if t == "flow_added":
        flow = p.get("flow") or {}
        if not flow.get("id") or flow["id"] != fid:
            raise OpError("invalid", "A new flow needs an id.")
        if any(f["id"] == fid for f in st.flows):
            raise OpError("exists", f"Flow '{fid}' exists already.")
        flow = project_service.canonical_flow({"name": "Flow", "active": True, "imports": "",
                                               "nodes": [], "edges": [], **flow})
        return {"payload": {"flow": flow}, "before": None}
    flow = _flow(st, fid)
    if t == "flow_removed":
        return {"payload": {}, "before": {"flow": flow}}
    if t == "flow_updated":
        new = {k: v for k, v in (p.get("set") or {}).items() if k in _FLOW_FIELDS and flow.get(k) != v}
        return {"payload": {"set": new}, "before": {"set": {k: flow.get(k) for k in new}}} if new else None
    if t == "node_added":
        node = p.get("node") or {}
        if not node.get("id") or not node.get("type"):
            raise OpError("invalid", "A new node needs an id and a type.")
        if any(n["id"] == node["id"] for n in flow["nodes"]):
            raise OpError("exists", f"Node '{node['id']}' exists already.")
        node = project_service.canonical_flow({"nodes": [{"position": {"x": 0, "y": 0}, "data": {}, **node}]})["nodes"][0]
        return {"payload": {"node": node}, "before": None, "version": 1}
    if t in ("node_updated", "node_removed", "node_unlocked"):
        nid = p.get("node_id")
        node, ver = _node(flow, nid), _ver(st, fid, nid)
        if t == "node_unlocked":
            return {"payload": {"node_id": nid}, "before": None, "version": ver["v"] + 1}
        if t == "node_removed":
            _check_lock(pid, fid, node, actor, force)
            return {"payload": {"node_id": nid}, "before": {
                "node": node, "edges": [e for e in flow["edges"] if nid in (e["source"], e["target"])]}}
        data = node.get("data") or {}
        set_ = {k: v for k, v in (p.get("set") or {}).items() if k not in data or data[k] != v}
        unset = [k for k in p.get("unset") or [] if k in data]
        norm = project_service.canonical_flow({"nodes": [{"id": nid, **(p.get("fields") or {})}]})["nodes"][0]
        fields = {k: v for k, v in norm.items() if k not in ("id", "data") and node.get(k) != v}
        if not (set_ or unset or fields):
            return None
        keys = set(set_) | set(unset)
        content = keys | (set(fields) - _LAYOUT)
        if content - _BOOKKEEPING:
            _check_lock(pid, fid, node, actor, force)
        expected = item.get("expected_version")
        if content and expected is not None and not force:
            newer = (ver["v"] != expected if actor.startswith("agent:")
                     else any(ver["keys"].get(k, 0) > expected for k in keys))
            if newer:
                raise OpError("stale", f"Node '{_name(node)}' changed since version {expected} (it's now version "
                              f"{ver['v']}). Read it again and redo the edit on the current code.",
                              version=ver["v"], node=node)
        return {"payload": {"node_id": nid, "set": set_, "unset": unset, "fields": fields},
                "before": {"set": {k: data[k] for k in keys if k in data},
                           "unset": [k for k in set_ if k not in data],
                           "fields": {k: node.get(k) for k in fields}},
                "version": ver["v"] + (1 if content else 0)}
    if t == "edge_added":
        e = {k: v for k, v in (p.get("edge") or {}).items() if k not in project_service._EDGE_TRANSIENT}
        ids = {n["id"] for n in flow["nodes"]}
        if not e.get("id") or e.get("source") not in ids or e.get("target") not in ids:
            raise OpError("invalid", "A connection needs an id and two nodes of this flow.")
        cur = next((x for x in flow["edges"] if x["id"] == e["id"]), None)
        if cur is not None:
            if cur == e:
                return None
            raise OpError("exists", f"Connection '{e['id']}' exists already.")
        return {"payload": {"edge": e}, "before": None}
    if t == "edge_removed":
        e = next((x for x in flow["edges"] if x["id"] == p.get("edge_id")), None)
        return {"payload": {"edge_id": e["id"]}, "before": {"edge": e}} if e else None
    raise OpError("invalid", f"Unknown operation '{t}'.")


def _mutate(st: _State, o: dict) -> None:
    """Change the working copy. Also replays the log, so it only uses what the
    op says."""
    t, fid, p = o["type"], o["flow_id"], o["payload"]
    at = datetime.fromisoformat(o["ts"]).timestamp()
    if t == "flow_added":
        st.flows.append(copy.deepcopy(p["flow"]))
        st.versions[fid] = {n["id"]: _new_version(at) for n in p["flow"]["nodes"]}
        return
    if t == "flow_removed":
        st.flows[:] = [f for f in st.flows if f["id"] != fid]
        st.versions.pop(fid, None)
        return
    i = next(i for i, f in enumerate(st.flows) if f["id"] == fid)
    f = st.flows[i]
    if t == "flow_updated":
        f.update(copy.deepcopy(p["set"]))
        if {"imports", "shared_functions"} & set(p["set"]):
            for v in st.versions.get(fid, {}).values():
                v["at"] = at                                  # every node's code sees these
    elif t == "node_added":
        f["nodes"].append(copy.deepcopy(p["node"]))
        st.versions.setdefault(fid, {})[p["node"]["id"]] = _new_version(at)
    elif t == "node_removed":
        for e in f["edges"]:
            if e["source"] == p["node_id"] and e["target"] in st.versions.get(fid, {}):
                st.versions[fid][e["target"]]["at"] = at
        f["nodes"] = [n for n in f["nodes"] if n["id"] != p["node_id"]]
        f["edges"] = [e for e in f["edges"] if p["node_id"] not in (e["source"], e["target"])]
        st.versions.get(fid, {}).pop(p["node_id"], None)
    elif t == "node_unlocked":
        _ver(st, fid, p["node_id"])["v"] = o["version"]
    elif t == "node_updated":
        n = next(n for n in f["nodes"] if n["id"] == p["node_id"])
        n.update(copy.deepcopy(p.get("fields") or {}))
        data = n.setdefault("data", {})
        data.update(copy.deepcopy(p.get("set") or {}))
        for k in p.get("unset") or []:
            data.pop(k, None)
        ver = _ver(st, fid, p["node_id"])
        if o["version"] != ver["v"]:
            ver["v"] = o["version"]
            if (set(p.get("set") or {}) | set(p.get("unset") or [])) - _BOOKKEEPING - {"label"}:
                ver["at"] = at
        for k in (*(p.get("set") or {}), *(p.get("unset") or [])):
            ver["keys"][k] = o["version"]
    elif t == "edge_added":
        f["edges"].append(copy.deepcopy(p["edge"]))
        _ver(st, fid, p["edge"]["target"])["at"] = at
    elif t == "edge_removed":
        e = next((e for e in f["edges"] if e["id"] == p["edge_id"]), None)
        if e:
            _ver(st, fid, e["target"])["at"] = at
        f["edges"] = [x for x in f["edges"] if x["id"] != p["edge_id"]]
    st.flows[i] = project_service.canonical_flow(f)


# ── Comparing two versions of a project ──────────────────────────────────────

_MISSING = object()


def diff(old: list[dict], new: list[dict]) -> list[dict]:
    """The operations that turn one list of (canonical) flows into another."""
    out = []
    a, b = {f["id"]: f for f in old}, {f["id"]: f for f in new}
    out += [op(fid, "flow_removed", {}) for fid in a if fid not in b]
    for fid, f in b.items():
        if fid not in a:
            out.append(op(fid, "flow_added", {"flow": f}))
            continue
        g = a[fid]
        meta = {k: f.get(k) for k in _FLOW_FIELDS if k in f and g.get(k, _MISSING) != f[k]}
        if meta:
            out.append(op(fid, "flow_updated", {"set": meta}))
        na, nb = {n["id"]: n for n in g["nodes"]}, {n["id"]: n for n in f["nodes"]}
        ea, eb = {e["id"]: e for e in g["edges"]}, {e["id"]: e for e in f["edges"]}
        out += [op(fid, "edge_removed", {"edge_id": i}) for i in ea if eb.get(i) != ea[i]]
        out += [op(fid, "node_removed", {"node_id": i}) for i in na if i not in nb]
        out += [op(fid, "node_added", {"node": n}) for i, n in nb.items() if i not in na]
        for i, n in nb.items():
            if i not in na or na[i] == n:
                continue
            da, db = na[i].get("data") or {}, n.get("data") or {}
            out.append(op(fid, "node_updated", {
                "node_id": i,
                "set": {k: v for k, v in db.items() if da.get(k, _MISSING) != v},
                "unset": [k for k in da if k not in db],
                "fields": {k: v for k, v in n.items() if k not in ("id", "data") and na[i].get(k, _MISSING) != v}}))
        out += [op(fid, "edge_added", {"edge": e}) for i, e in eb.items() if ea.get(i) != e]
    return out


# ── Reading ──────────────────────────────────────────────────────────────────

def snapshot(pid: str) -> dict | None:
    """The working copy, for a client opening the project."""
    with _lock:
        st = _get(pid)
        if st is None:
            return None
        return {"seq": st.seq, "flows": copy.deepcopy(st.flows), "unsaved": st.flows != st.base,
                "versions": {f: {n: v["v"] for n, v in ns.items()} for f, ns in st.versions.items()},
                "locks": locks(pid)}


def project_of_flow(fid: str) -> str | None:
    """The project a flow is in, going by the working copies."""
    for p in project_service.list_projects():
        if any(f["id"] == fid for f in live_flows(p["id"])):
            return p["id"]
    return None


def live_flows(pid: str) -> list[dict]:
    with _lock:
        st = _get(pid)
        return copy.deepcopy(st.flows) if st else []


def changed_at(pid: str, fid: str) -> dict[str, float]:
    """node id → when its content or inputs last changed (0: before the log)."""
    with _lock:
        st = _get(pid)
        return {n: v["at"] for n, v in (st.versions.get(fid, {}) if st else {}).items()}


def history(pid: str, fid: str | None = None, limit: int = 100) -> list[dict]:
    """The latest operations, oldest first."""
    with _lock:
        return [o for o in _read_log(pid) if fid is None or o.get("flow_id") == fid][-limit:]


def since(pid: str, seq: int) -> list[dict] | None:
    """Operations after `seq`, or None when they're no longer at hand (reload
    the project instead)."""
    with _lock:
        st = _get(pid)
        if st is None or seq > st.seq:
            return None
        if seq == st.seq:
            return []
        ops = [o for o in st.recent if o["seq"] > seq]
        return ops if ops and ops[0]["seq"] == seq + 1 else None


def discard(pid: str, actor: str) -> None:
    """Undo everything since the last save, as operations."""
    with _lock:
        st = _get(pid)
        if st is None:
            raise KeyError(pid)
        _run(pid, st, diff(st.flows, st.base), actor, None, force=True)
        # Same content either way; take the file's flow order too
        st.flows = copy.deepcopy(st.base)
        _write_state(pid, st)


# ── Locks ────────────────────────────────────────────────────────────────────

def _name(node: dict) -> str:
    return (node.get("data") or {}).get("label") or node["id"]


def _holder(key) -> dict | None:
    held = _locks.get(key)
    if held and held["until"] <= _now():
        del _locks[key]
        return None
    return held


def _check_lock(pid, fid, node, actor, force) -> None:
    held = _holder((pid, fid, node["id"]))
    if force or not held or held["by"] == actor:
        return
    secs = max(1, round(held["until"] - _now()))
    raise OpError("locked", f"Node `{node['id']}` ({_name(node)}) is locked by {held['by'].removeprefix('user:')}, who is editing it. "
                  f"The lock ends {secs} s after their last edit: try again then, or work on another node.",
                  by=held["by"], seconds=secs, node_id=node["id"])


def _set_lock(pid, fid, nid, by, seconds) -> None:
    _locks[(pid, fid, nid)] = {"by": by, "until": _now() + seconds}
    ws_manager.publish(channel(pid), {"type": "node_locked", "flow_id": fid, "node_id": nid, "by": by,
                                      "seconds": seconds})


def lock(pid: str, fid: str, nid: str, by: str) -> dict:
    """Take or renew a node's lock."""
    with _lock:
        st = _get(pid)
        if st is None:
            raise KeyError(pid)
        try:
            _check_lock(pid, fid, _node(_flow(st, fid), nid), by, False)
        except OpError as exc:
            return {"ok": False, "error": exc.info}
        _set_lock(pid, fid, nid, by, AGENT_LOCK_S if by.startswith("agent:") else USER_LOCK_S)
        return {"ok": True}


def unlock(pid: str, fid: str, nid: str, by: str) -> None:
    with _lock:
        held = _holder((pid, fid, nid))
        if held and held["by"] == by:
            del _locks[(pid, fid, nid)]
            ws_manager.publish(channel(pid), {"type": "node_unlocked", "flow_id": fid, "node_id": nid})


def force_unlock(pid: str, fid: str, nid: str, actor: str) -> list[dict]:
    """A person takes a node back. Its version goes up, so an edit the agent
    was preparing on the old one is refused."""
    with _lock:
        _locks.pop((pid, fid, nid), None)
        ws_manager.publish(channel(pid), {"type": "node_unlocked", "flow_id": fid, "node_id": nid})
        return apply(pid, [op(fid, "node_unlocked", {"node_id": nid})], actor)


def locks(pid: str) -> list[dict]:
    with _lock:
        out = []
        for key in list(_locks):
            if key[0] == pid and (held := _holder(key)):
                out.append({"flow_id": key[1], "node_id": key[2], "by": held["by"],
                            "seconds": round(held["until"] - _now(), 1)})
        return out
