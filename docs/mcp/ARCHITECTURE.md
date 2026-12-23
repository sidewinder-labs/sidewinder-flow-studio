# SFS MCP server: how it fits

What SFS looked like before this work, and where the operation log, the live
canvas and the MCP layer hook in.

## What was there

| | |
|---|---|
| Backend | FastAPI, one process per installation (schedules, run tracking and WebSockets are in memory) |
| Flows | One JSON file per project (`PROJECTS_DIR/<id>.json`) holding all its flows. `project_service` reads and writes it in a canonical form |
| Editing | In the browser only. The Zustand store and React Flow held unsaved edits; **Save** sent the whole project with `PUT /api/projects/{id}` |
| Running | `POST /api/execute/run` carries the browser's copy of the flow, so a run uses unsaved edits. Schedules use the saved file |
| Data between nodes | Arrow IPC files in the frame cache, by project and node id |
| Live events | `/ws/flow/{flow_id}`: run events only |

## The decision that needed care: Save

The spec wants every edit in one log, visible to everyone at once, and also
"nothing changes for users". Writing each edit straight to the project file
would break the second: a schedule could run a half-finished edit.

So each project has a **working copy** on the server, next to its saved file:

```
browser tabs ─┐  ops                       ┌─► op events (/ws/project/{id}) ─► every tab
agents (MCP) ─┼────► flow_ops (log) ─► working copy ─── Save ───► project file ─► schedules
REST API ─────┘
```

- Operations change the working copy. Tabs and agents share it.
- **Save** commits the working copy to the project file, as before. Schedules,
  exports, reports and deletion checks still read the file.
- Agents have no save tool: a person saves. Their work isn't lost meanwhile,
  because the working copy is on disk.
- Unsaved edits now survive a page reload, so the top bar shows "Unsaved" with
  a way to discard them (reloading used to be that way).

## The operation log (`app/services/flow_ops.py`)

An operation is `{id, seq, ts, actor, client, flow_id, type, payload, before}`.
`actor` is `user`, `agent:<name>` or `system`; `seq` counts up per project;
`before` holds what it replaced, enough to undo it.

| Type | Payload |
|---|---|
| `flow_added` / `flow_removed` | the flow / its id |
| `flow_updated` | changed flow fields (name, active, imports, functions) |
| `node_added` / `node_removed` | the node / its id (its edges go with it) |
| `node_updated` | `set` and `unset` keys of the node's data; `fields` (position, size, type) |
| `edge_added` / `edge_removed` | the edge / its id |
| `node_unlocked` | a person took a node back from an agent |

Files, in `PROJECTS_DIR/.live/`: `<project>.ops.jsonl` (the log, appended
first) and `<project>.json` (the working copy, a snapshot of the log so far).
After a crash the log's tail is replayed onto the snapshot. A project from
before this version gets its working copy from its file the first time it's
opened.

**When the file changes another way** (an import into the project, a report's
code published from the viewer, a restore, a Git pull), the change is merged
into the working copy three-way: whatever changed in the file since the last
save wins, everything else in the working copy stays.

**Versions.** Each node has a version that goes up when its content changes
(not when it moves). An edit names the version it's based on:

- agents: any newer version refuses the edit (`stale`), with the current code;
- the browser: only a newer change to the *same field* refuses it.

**Locks** are in memory with a timeout. An agent's change locks that node for a
few seconds; a person typing in a node's panel locks it for them. Locks are
between people and agents, and between agents; a person's tabs don't lock each
other out. Force-unlock raises the node's version, so an edit the agent was
preparing on the old one is refused.

## The browser (`frontend/src/store/liveSync.ts`)

The panels and the canvas still change the store as before. One module compares
the store with the last state the server confirmed, sends the difference as
operations, and applies operations from others. A local edit is never
overwritten: if someone else changed the same field, or the node is locked, the
edit stays on screen and the person chooses.

## MCP (`app/mcp/`)

- `server.py`: the tools. Each checks the caller's permission and calls the
  same services as the UI (`flow_ops`, `run_service`, `connection_service`).
- HTTP: mounted at `/mcp` in the backend. It has to be the same process: locks,
  events and run tracking live there. In Docker it's the existing backend
  service, through the frontend's port.
- stdio (`sfs mcp`): a small bridge that forwards to a running SFS's `/mcp`, so
  both transports have exactly the same tools and stdio agents' changes show in
  the browser too.

Sign-in is SFS's own: an API token (Meta → Settings → Sign-in), or none where
sign-in is off.
