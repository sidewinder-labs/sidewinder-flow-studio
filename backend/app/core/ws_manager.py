"""
WebSocket manager.

The frontend connects to /ws/flow/{flow_id} and receives real-time
execution events as JSON messages:

  { "type": "run_started",   "actor": "...", "run_id": "..." }
  { "type": "node_start",    "node_id": "...", "ts": 1234 }
  { "type": "node_complete", "node_id": "...", "rows_in": N, "rows_out": M, "duration_ms": D }
  { "type": "node_error",    "node_id": "...", "detail": "..." }
  { "type": "node_stopped",  "node_id": "...", "rows": N }
  { "type": "flow_complete", "duration_ms": D }
  { "type": "chart_ready",   "node_id": "...", "chart_type": "plotly|png", "payload": "..." }
  { "type": "table_ready",   "node_id": "...", "schema": [...], "rows": [...], "total": N }

and to /ws/project/{project_id} (channel "project:<id>") for the edits to the
project's flows, whoever makes them (app.services.flow_ops):

  { "type": "flow_op",       "op": {...} }
  { "type": "node_locked",   "flow_id", "node_id", "by", "seconds" }
  { "type": "node_unlocked", "flow_id", "node_id" }
"""
import json
import asyncio
from fastapi import WebSocket
from typing import DefaultDict
from collections import defaultdict

SEND_TIMEOUT_S = 10          # a client that doesn't take a message this long is dropped


class ConnectionManager:
    def __init__(self):
        # channel (flow_id, or "project:<id>") → set of active WebSocket connections
        self._sockets: DefaultDict[str, set[WebSocket]] = defaultdict(set)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._queue: asyncio.Queue | None = None
        self._drain: asyncio.Task | None = None

    async def connect(self, flow_id: str, ws: WebSocket):
        await ws.accept()
        self._ensure_drain()
        self._sockets[flow_id].add(ws)

    def disconnect(self, flow_id: str, ws: WebSocket):
        self._sockets[flow_id].discard(ws)

    def open_channels(self, prefix: str = "") -> list[str]:
        """Channels someone is listening to."""
        return [c for c, s in self._sockets.items() if s and c.startswith(prefix)]

    async def broadcast(self, flow_id: str, message: dict):
        """Send message to all listeners of a flow. Drops stale connections."""
        dead = set()
        payload = json.dumps(message)
        for ws in list(self._sockets.get(flow_id, [])):
            try:
                await asyncio.wait_for(ws.send_text(payload), SEND_TIMEOUT_S)
            except Exception:
                dead.add(ws)
        for ws in dead:
            self._sockets[flow_id].discard(ws)

    # ── From synchronous code ────────────────────────────────────────────────

    def _ensure_drain(self) -> None:
        loop = asyncio.get_running_loop()
        if self._loop is not loop or self._drain is None or self._drain.done():
            self._loop, self._queue = loop, asyncio.Queue()
            self._drain = loop.create_task(self._drain_queue(self._queue))

    async def _drain_queue(self, queue: asyncio.Queue) -> None:
        while True:
            channel, message = await queue.get()
            await self.broadcast(channel, message)

    def publish(self, channel: str, message: dict) -> None:
        """Send from any thread, keeping the order of the calls. Nobody has
        connected yet: nobody to tell."""
        loop, queue = self._loop, self._queue
        if loop is None or queue is None or loop.is_closed() or not self._sockets.get(channel):
            return
        try:
            loop.call_soon_threadsafe(queue.put_nowait, (channel, message))
        except RuntimeError:                      # the loop closed meanwhile (shutdown)
            pass


ws_manager = ConnectionManager()
