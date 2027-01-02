# SFS for agents (MCP)

SFS has a [Model Context Protocol](https://modelcontextprotocol.io) server. An
agent such as Claude Code, Codex or a local model can build, change and run
flows with it, while you watch the canvas update and edit at the same time.

Nothing leaves your machine except what the agent itself sends to its model:
the code it reads and writes, and the previews and errors it asks for.

## Set up

**1. An API token.** In SFS: **Meta → Settings → Sign-in → API tokens**. Skip
this where sign-in is off. The token can do what you can do in SFS and no more, node code
included, so treat it like your password. Where people have roles, an agent sees
your projects and connections, and its runs are in the history as run for you.

**2. Connect the agent.** Two ways, with the same tools.

### HTTP: Docker, or SFS on another machine

The backend serves MCP at `/mcp`, on the address you open SFS at. There is no
separate service to start.

```bash
claude mcp add --transport http sfs http://localhost:8080/mcp \
  --header "Authorization: Bearer YOUR_TOKEN"
```

Other clients: the URL `http://localhost:8080/mcp`, transport *streamable HTTP*,
and that header. Over a network, put SFS behind HTTPS: the token travels with
every request.

### stdio: the `sfs mcp` command

For agents that start their servers as a command. It forwards to a running
SFS, so start SFS first. With SFS installed from source
(`pip install ./backend`):

```bash
claude mcp add sfs --env SFS_API_TOKEN=YOUR_TOKEN -- sfs mcp
```

With Docker, without installing anything:

```bash
claude mcp add sfs --env SFS_API_TOKEN=YOUR_TOKEN -- \
  docker exec -i -e SFS_API_TOKEN flow-studio-backend sfs mcp
```

It looks for SFS at `localhost:8080`, then `localhost:8000`. `--url` or
`SFS_URL` names another address.

As JSON, for clients configured with a file:

```json
{
  "mcpServers": {
    "sfs": { "command": "sfs", "args": ["mcp"], "env": { "SFS_API_TOKEN": "YOUR_TOKEN" } }
  }
}
```

### Local models (Ollama)

Ollama runs the model; an MCP-capable agent in front of it makes the calls. Any
agent that supports both works: point it at Ollama for the model and at SFS as
above. Pick a model that can call tools, and give it a large context (16k or
more): the tool descriptions and flow code take room.

## What the agent can do

| Tool | |
|---|---|
| `list_flows`, `get_flow` | Read flows: code, versions, which input is `df` or `df2`, whether outputs are current |
| `create_flow` | A new flow, in the project you have open unless it names one |
| `add_node`, `edit_cell`, `remove_node` | Python (pandas) and SQL (DuckDB) cells |
| `connect`, `disconnect` | Edges |
| `run_node` | One cell, plus whatever before it has no current output |
| `run_flow` | Everything |
| `preview_output`, `get_run_log` | Rows, errors, and what the code printed |
| `list_connectors` | Your connections' names and types, never their credentials |

Resources: `sfs://flows/{flow_id}` and `sfs://flows/{flow_id}/ops` (who changed
what).

**It asks before writing outside SFS.** `run_flow` always needs your agreement,
and so does `run_node` when a cell it runs writes to a database, file, web
service or report. The agent passes `confirm: true` after asking you. SFS
recognises writes by reading the code: a guard against mistakes, not a sandbox.
Cells can do whatever the SFS server can, and it's the agent that says you
agreed, so only connect agents you trust with that.

**It doesn't save.** Its changes are unsaved work in SFS, like yours. They
survive a restart, but schedules keep running the saved version until you press
**Save**. Click **● Unsaved** to go back to the last saved version.

## Working at the same time

- A node an agent changes gets a violet outline with its name for about 10
  seconds. A node you type in is yours until you leave it; agents are told and
  do something else.
- If you change a node an agent has, your change stays on your screen and is
  applied when the agent is done. **Take over and apply mine** does it at once
  and cancels the edit the agent was preparing.
- If the same code was changed elsewhere while you were editing it, you choose
  which version to keep.
- The canvas follows the agent's new nodes, until you move the view yourself or
  select a node.

## Two-minute demo

Before: SFS open in a browser on a project, Claude Code connected and next to
it, and a CSV where SFS can read it (in Docker, a folder mounted into the
backend, e.g. `/data/imports/orders.csv` with `region`, `status`, `amount`).

1. **0:00** Ask: *"In SFS, build a flow that reads /data/imports/orders.csv,
   keeps the paid orders and sums the amount by region. Run each step as you go."*
2. **0:15** Click the new flow's tab. Nodes appear, connect and turn green while
   the agent works.
3. **0:50** While it's busy, rename a node it isn't working on. Both changes
   land.
4. **1:10** Ask: *"Now only 2026, and add each region's share of the total."*
   Point at the outline as it edits.
5. **1:35** Edit the node it's on. Show the message, then **Take over and apply
   mine**.
6. **1:50** Press **Save**: the flow is an ordinary SFS flow, ready to schedule.

## Settings

| Variable | Default | |
|---|---|---|
| `SFS_AGENT_LOCK_SECONDS` | 10 | How long a node stays locked after an agent's change |
| `SFS_USER_LOCK_SECONDS` | 30 | How long after your last keystroke, if you don't leave the node |
| `SFS_MCP_ALLOWED_HOSTS` | | Only where sign-in is off: extra host names `/mcp` answers to (it answers only this machine's otherwise) |

## If something doesn't work

- **"Sign in to SFS" / 401**: the token is missing, mistyped or deleted.
- **"SFS isn't answering"** over stdio: SFS isn't running, or is elsewhere (`SFS_URL`).
- **"No such file"** in a cell: paths are on the machine SFS runs on; in Docker,
  inside the backend container.
- **The desktop app** serves `/mcp` too, but on a port that changes at each
  start, so it isn't convenient yet.

How it's built: [ARCHITECTURE.md](ARCHITECTURE.md).
