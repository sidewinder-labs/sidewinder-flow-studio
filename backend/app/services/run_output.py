"""What node code prints during a run, by node.

Engines run node code in worker threads, several runs at once, so sys.stdout
can't simply be redirected: while anything is being captured, a proxy in its
place copies each write to the run it belongs to (a context variable, which
asyncio.to_thread carries into the thread) and still passes it on to the log.
"""
from __future__ import annotations

import contextvars
import sys
import threading
from contextlib import contextmanager

MAX_CHARS = 20_000                    # kept per node

_sink: contextvars.ContextVar[dict | None] = contextvars.ContextVar("sfs_run_output", default=None)
_lock = threading.Lock()
_active = 0
_proxy: "_Proxy | None" = None


class _Proxy:
    def __init__(self, real):
        self._real = real

    def write(self, text: str) -> int:
        sink = _sink.get()
        if sink is not None and text:
            from app.engine import flow_state
            node = flow_state.current_node.get(None) or ""
            with _lock:
                have = sink.get(node, "")
                if len(have) < MAX_CHARS:
                    sink[node] = (have + text)[:MAX_CHARS]
        return self._real.write(text)

    def __getattr__(self, name):
        return getattr(self._real, name)


@contextmanager
def capturing():
    """Yields {node id: text}, filled while the block runs."""
    global _active, _proxy
    out: dict[str, str] = {}
    with _lock:
        if _active == 0:
            _proxy = _Proxy(sys.stdout)
            sys.stdout = _proxy
        _active += 1
    token = _sink.set(out)
    try:
        yield out
    finally:
        _sink.reset(token)
        with _lock:
            _active -= 1
            if _active == 0:
                if sys.stdout is _proxy:
                    sys.stdout = _proxy._real
                _proxy = None
