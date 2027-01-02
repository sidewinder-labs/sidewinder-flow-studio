/**
 * Live editing of the open project: this tab's connection between the store
 * (and the canvas) and LiveCore. Everything the UI needs is in useLive.
 */
import { create } from 'zustand'
import { api, AUTH_REQUIRED } from '@/utils/api'
import type { Op, OpItem } from './flowDiff'
import { LiveCore, nodeKey, type Hold, type Lock, type Snapshot } from './liveCore'

export const CLIENT = crypto.randomUUID()

interface LiveState {
  unsaved: boolean
  offline: boolean
  locks: Record<string, Lock>          // agents' locks, by nodeKey
  holds: Record<string, Hold>
  /** Counts others' changes to a node's content: its open panel starts over */
  rev: Record<string, number>
  /** The node an agent added last: the canvas brings it into view */
  agentNode: { flowId: string; nodeId: string } | null
  /** What this person may do in the open project */
  access: Access
}
export interface Access { edit: boolean; run: boolean }
const FULL: Access = { edit: true, run: true }
const EMPTY: LiveState = { access: FULL, unsaved: false, offline: false, locks: {}, holds: {}, rev: {}, agentNode: null }
export const useLive = create<LiveState>(() => EMPTY)

let core: LiveCore | null = null
let socket: { close: () => void } | null = null
let projectId: string | null = null
let me = 'user'
/** This person's name on locks (the sign-in status says it). */
export const setActor = (actor: string | null | undefined) => { me = actor ?? 'user' }
export const isMe = (by: string) => by === me

export interface Screen { local: () => any[]; apply: (op: OpItem) => void; reopen: () => void }

/** Go live on a project just loaded with api.projects.live(). */
export function startLive(pid: string, snap: Snapshot, screen: Screen, access: Access = FULL) {
  stopLive()
  useLive.setState({ access })
  projectId = pid
  const mine: LiveCore = new LiveCore({
    client: CLIENT,
    local: screen.local,
    apply: (op) => {
      screen.apply(op)
      const { set, unset, node_id } = op.payload
      if (op.type === 'node_added' && (op as Partial<Op>).actor?.startsWith('agent:'))
        useLive.setState({ agentNode: { flowId: op.flow_id, nodeId: op.payload.node.id } })
      if (op.type === 'node_updated' && (Object.keys(set ?? {}).length || unset?.length))
        useLive.setState((s) => ({ rev: { ...s.rev, [node_id]: (s.rev[node_id] ?? 0) + 1 } }))
    },
    send: (ops, since) => api.projects.ops(pid, CLIENT, ops, since).catch((e) => {
      // Editing was taken away meanwhile: show the server's version, read-only
      if (/^API 403/.test(String(e?.message)) && mine === core) {
        useLive.setState({ access: { edit: false, run: false } })
        mine.stop()
        screen.reopen()
      }
      throw e
    }),
    load: async () => {
      const s = await api.projects.live(pid)
      if (mine === core && s.access) useLive.setState({ access: s.access })
      return s
    },
    forceUnlock: (f, n) => api.projects.unlock(pid, f, n, true),
    changed: () => publish(mine),
  }, snap)
  core = mine
  publish(mine)
  socket = connect(pid)
}

export function stopLive() {
  releaseNode()
  core?.stop()
  socket?.close()
  core = null; socket = null; projectId = null
  useLive.setState(EMPTY)
}

function publish(c: LiveCore) {
  if (c !== core) return
  useLive.setState({
    unsaved: c.unsaved, offline: c.offline, holds: Object.fromEntries(c.holds),
    locks: Object.fromEntries([...c.locks].filter(([, l]) => !isMe(l.by))),
  })
}

/** The store changed: send what's different, soon. */
const canEdit = () => useLive.getState().access.edit
export const touchLive = () => { if (canEdit()) core?.touch() }
/** Send now; resolves when the server has it. */
export const flushLive = async () => { if (canEdit()) await core?.flush() }
export const isLive = () => core !== null
/** The flows as the server has them. */
export const serverFlows = () => core?.shadow ?? []
export const markSaved = (unsaved: boolean) => core?.saved(unsaved)
export const keepMine = (h: Hold) => core?.keepMine(h.flowId, h.nodeId)
export const takeTheirs = (h: Hold) => core?.takeTheirs(h.flowId, h.nodeId)
/** Take a node from the agent that has it locked. */
export async function forceUnlock(l: Lock) {
  if (projectId) await api.projects.unlock(projectId, l.flowId, l.nodeId, true)
}
export async function discardChanges() {
  if (!core || !projectId) return
  await core.flush().catch(() => {})
  for (const h of [...core.holds.values()]) core.takeTheirs(h.flowId, h.nodeId)
  await api.projects.discard(projectId)
  await core?.resync()
}

// ── The person's own lock: while they type in a node, agents keep off it ─────

const RENEW_MS = 10_000
let editing: { flowId: string; nodeId: string; at: number } | null = null

export function editingNode(flowId: string, nodeId: string) {
  if (!projectId || !canEdit()) return
  if (editing && nodeKey(editing.flowId, editing.nodeId) === nodeKey(flowId, nodeId)) {
    if (Date.now() - editing.at < RENEW_MS) return
  } else releaseNode()
  editing = { flowId, nodeId, at: Date.now() }
  api.projects.lock(projectId, flowId, nodeId).catch(() => {})
}

/** Done with the node: send the last keystrokes, then let agents in again. */
export function releaseNode() {
  const e = editing, pid = projectId, c = core
  editing = null
  if (!e || !pid) return
  // The panels hold code back up to 600 ms before it reaches the store
  setTimeout(async () => {
    if (editing && nodeKey(editing.flowId, editing.nodeId) === nodeKey(e.flowId, e.nodeId)) return
    await c?.flush().catch(() => {})
    api.projects.unlock(pid, e.flowId, e.nodeId).catch(() => {})
  }, 800)
}

// ── Events ───────────────────────────────────────────────────────────────────

function connect(pid: string) {
  let ws: WebSocket | null = null, closed = false, dropped = false
  let again: ReturnType<typeof setTimeout> | undefined
  const ping = setInterval(() => { if (ws?.readyState === WebSocket.OPEN) ws.send('ping') }, 20_000)
  const open = () => {
    ws = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws/project/${pid}`)
    ws.onopen = () => {
      // Anything between loading the project (or losing the connection) and now
      core?.resync().then(() => { if (canEdit()) core?.touch(0) }).catch(() => {})
      dropped = false
    }
    ws.onmessage = (e) => {
      if (closed || !core) return
      const m = JSON.parse(e.data)
      if (m.type === 'flow_op') core.ingest([m.op])
      else if (m.type === 'node_locked') core.locked(m.flow_id, m.node_id, m.by, m.seconds)
      else if (m.type === 'node_unlocked') core.unlocked(m.flow_id, m.node_id)
      else if (m.type === 'project_saved') core.saved(m.unsaved)
    }
    ws.onclose = (e) => {
      if (closed) return
      if (e.code === 4401) window.dispatchEvent(new Event(AUTH_REQUIRED))
      if (e.code === 4403) return                     // not theirs to see any more
      again = setTimeout(open, dropped ? 2000 : 500)
      dropped = true
    }
  }
  open()
  return { close: () => { closed = true; clearInterval(ping); clearTimeout(again); ws?.close() } }
}
