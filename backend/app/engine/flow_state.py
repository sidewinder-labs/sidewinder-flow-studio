"""Per-flow state: values a flow keeps from one run to the next.

    wm = get_state("watermark", datetime(2000, 1, 1))
    ...load what changed since wm...
    set_state("watermark", new_wm)

A run reads the values saved by the last successful run. set_state() is held
until the run ends and saved only if no node failed and the run wasn't
stopped: a failed run leaves the old values, so its retry (or the next run)
picks up from the same point. Values are JSON (numbers, text, lists, dicts,
None) plus dates, datetimes and Decimals, which come back as the same types.
Kept in the metadata database, per project and flow.
"""
from __future__ import annotations

import contextvars
import datetime as _dt
import decimal
import json
import threading
from datetime import UTC, datetime

MAX_VALUE_BYTES = 1 << 20          # state is for watermarks and small settings, not data

# The node whose code is running (set by the executor; copied into worker threads)
current_node: contextvars.ContextVar[str | None] = contextvars.ContextVar("sfs_state_node", default=None)


def _enc(o):
    if isinstance(o, _dt.datetime):
        return {"$datetime": o.isoformat()}
    if isinstance(o, _dt.date):
        return {"$date": o.isoformat()}
    if isinstance(o, decimal.Decimal):
        return {"$decimal": str(o)}
    if hasattr(o, "isoformat") and hasattr(o, "to_pydatetime"):          # pandas Timestamp
        return {"$datetime": o.to_pydatetime().isoformat()}
    if hasattr(o, "item"):                                               # numpy scalars
        return o.item()
    raise TypeError(f"set_state can't store a {type(o).__name__}; use numbers, text, lists, dicts or dates")


def _dec(d: dict):
    if len(d) == 1:
        (k, v), = d.items()
        if k == "$datetime":
            return _dt.datetime.fromisoformat(v)
        if k == "$date":
            return _dt.date.fromisoformat(v)
        if k == "$decimal":
            return decimal.Decimal(v)
    return d


def dumps(value) -> str:
    text = json.dumps(value, default=_enc, sort_keys=True)
    if len(text.encode()) > MAX_VALUE_BYTES:
        raise ValueError("set_state value is over 1 MB: state is for watermarks and small settings, "
                         "keep data in a table or file")
    return text


def loads(text: str):
    return json.loads(text, object_hook=_dec)


def _session():
    from sqlalchemy.orm import Session

    from app.services.connection_service import _metadata_engine
    return Session(_metadata_engine())


def load(project_id: str, flow_id: str) -> dict:
    from sqlalchemy import select

    from app.models.flow_state import FlowState
    try:
        with _session() as s:
            rows = s.execute(select(FlowState).where(FlowState.project_id == project_id,
                                                     FlowState.flow_id == flow_id)).scalars()
            return {r.key: loads(r.value) for r in rows}
    except Exception:                        # no table yet (very first start) or unreadable: start empty
        return {}


def save(project_id: str, flow_id: str, changes: dict) -> None:
    """Apply the run's set_state calls: a value of None deletes the key."""
    if not changes:
        return
    from app.models.flow_state import FlowState
    now = datetime.now(UTC).replace(tzinfo=None)
    with _session() as s:
        for key, text in changes.items():
            row = s.get(FlowState, (project_id, flow_id, key))
            if text is None:
                if row is not None:
                    s.delete(row)
            elif row is None:
                s.add(FlowState(project_id=project_id, flow_id=flow_id, key=key, value=text, updated_at=now))
            else:
                row.value, row.updated_at = text, now
        s.commit()


def listing(project_id: str, flow_id: str) -> list[dict]:
    from sqlalchemy import select

    from app.models.flow_state import FlowState
    with _session() as s:
        rows = s.execute(select(FlowState).where(FlowState.project_id == project_id, FlowState.flow_id == flow_id)
                         .order_by(FlowState.key)).scalars()
        return [{"key": r.key, "value": json.loads(r.value), "updated_at": r.updated_at.isoformat() + "Z"}
                for r in rows]


def clear(project_id: str, flow_id: str, key: str | None = None) -> int:
    from sqlalchemy import delete

    from app.models.flow_state import FlowState
    q = delete(FlowState).where(FlowState.project_id == project_id, FlowState.flow_id == flow_id)
    if key is not None:
        q = q.where(FlowState.key == key)
    with _session() as s:
        n = s.execute(q).rowcount
        s.commit()
    return n or 0


class RunState:
    """One run's view: the saved values plus its own set_state calls."""

    def __init__(self, saved: dict | None = None):
        self.saved = dict(saved or {})
        self.changes: dict[str, str | None] = {}
        self.by_node: dict[str, dict[str, str | None]] = {}   # what each node set, for retries
        self._lock = threading.Lock()

    def carry(self, changes: dict) -> None:
        """Changes made by nodes a retry skips (they succeeded last attempt)."""
        with self._lock:
            self.changes.update(changes)

    def get(self, key: str, default=None):
        with self._lock:
            if key in self.changes:
                text = self.changes[key]
                return default if text is None else loads(text)
            return self.saved.get(key, default)

    def set(self, key: str, value) -> None:
        if not isinstance(key, str) or not key.strip():
            raise ValueError("set_state needs a non-empty text key")
        text = None if value is None else dumps(value)       # checked now, so the node fails, not the save
        with self._lock:
            self.changes[key] = text
            node = current_node.get()
            if node:
                self.by_node.setdefault(node, {})[key] = text
