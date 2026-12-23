/**
 * Keeps one browser tab and the server's working copy of a project the same.
 *
 * The app changes its flows as it always did. flush() compares them with the
 * last state the server confirmed (`shadow`) and sends the difference as
 * operations; operations from others are applied to the flows on screen.
 *
 * A local edit is never overwritten. When it can't go through, because an
 * agent has the node locked or someone changed the same field, the node is
 * *held*: the edit stays on screen, isn't sent, and the person chooses
 * (keepMine / takeTheirs). A hold for a lock is retried when the lock ends.
 *
 * No imports from the app: tested with `npm test`.
 */
import { applyOp, canonFlow, diffFlows, equal, type Op, type OpItem } from './flowDiff.ts'

export interface Hold { flowId: string; nodeId: string; reason: 'locked' | 'changed'; by: string }
export interface Lock { flowId: string; nodeId: string; by: string; until: number }
export interface Snapshot {
  seq: number; flows: any[]; unsaved: boolean
  versions: Record<string, Record<string, number>>
  locks: { flow_id: string; node_id: string; by: string; seconds: number }[]
}
export interface OpsAnswer {
  results: ({ ok: true; op: Op | null } | { ok: false; error: { code: string; message: string; by?: string } })[]
  ops: Op[] | null
}
export interface Deps {
  client: string
  /** The flows on screen, canvas included. */
  local: () => any[]
  /** Change the flows on screen (someone else's operation). */
  apply: (op: OpItem) => void
  send: (ops: OpItem[], since: number) => Promise<OpsAnswer>
  load: () => Promise<Snapshot>
  forceUnlock: (flowId: string, nodeId: string) => Promise<unknown>
  /** holds, locks, unsaved or connection changed */
  changed: () => void
  now?: () => number
}

const FLUSH_MS = 120, RETRY_MS = 2000
export const nodeKey = (flowId: string, nodeId: string) => `${flowId}/${nodeId}`

export class LiveCore {
  shadow: any[] = []
  seq = 0
  unsaved = false
  offline = false
  holds = new Map<string, Hold>()
  locks = new Map<string, Lock>()
  private versions = new Map<string, number>()
  private timer: ReturnType<typeof setTimeout> | null = null
  private lockTimer: ReturnType<typeof setTimeout> | null = null
  private inflight: Promise<void> | null = null
  private stopped = false
  private d: Deps

  constructor(deps: Deps, snap: Snapshot) {
    this.d = deps
    this.take(snap)
  }

  private now() { return (this.d.now ?? Date.now)() }

  private take(s: Snapshot) {
    this.shadow = s.flows.map(canonFlow)
    this.seq = s.seq
    this.unsaved = s.unsaved
    this.versions.clear()
    for (const [f, ns] of Object.entries(s.versions)) for (const [n, v] of Object.entries(ns)) this.versions.set(nodeKey(f, n), v)
    this.locks.clear()
    for (const l of s.locks) this.locks.set(nodeKey(l.flow_id, l.node_id),
      { flowId: l.flow_id, nodeId: l.node_id, by: l.by, until: this.now() + l.seconds * 1000 })
    this.armLocks()
  }

  stop() {
    this.stopped = true
    if (this.timer) clearTimeout(this.timer)
    if (this.lockTimer) clearTimeout(this.lockTimer)
  }

  // ── Local edits → server ───────────────────────────────────────────────────

  /** The flows on screen may have changed: send them shortly. */
  touch(delay = FLUSH_MS) {
    if (this.stopped) return
    if (this.timer) clearTimeout(this.timer)
    this.timer = setTimeout(() => { this.timer = null; this.flush().catch(() => {}) }, delay)
  }

  /** Edits on screen that the server doesn't have, except held ones. */
  private pending(): OpItem[] {
    const held = (o: OpItem) => (o.type === 'node_updated' || o.type === 'node_removed')
      && this.holds.has(nodeKey(o.flow_id, o.payload.node_id))
    // React Flow can hold an edge for a moment after its node went
    const local = this.d.local().map(canonFlow).map((f) => {
      const ids = new Set(f.nodes.map((n: any) => n.id))
      return f.edges.every((e: any) => ids.has(e.source) && ids.has(e.target)) ? f
        : { ...f, edges: f.edges.filter((e: any) => ids.has(e.source) && ids.has(e.target)) }
    })
    return diffFlows(this.shadow, local).filter((o) => !held(o))
      .map((o) => (o.type === 'node_updated' ? { ...o, expected_version: this.versions.get(nodeKey(o.flow_id, o.payload.node_id)) } : o))
  }

  /** Send everything pending; resolves when the server has it. */
  async flush(): Promise<void> {
    while (this.inflight) await this.inflight
    if (this.stopped) return
    const items = this.pending()
    if (!items.length) return
    this.inflight = this.exchange(items).finally(() => { this.inflight = null })
    await this.inflight
  }

  private async exchange(items: OpItem[]) {
    let answer: OpsAnswer
    try {
      answer = await this.d.send(items, this.seq)
    } catch (e) {
      if (!this.offline) { this.offline = true; this.d.changed() }
      this.touch(RETRY_MS)
      throw e
    }
    if (this.offline) { this.offline = false; this.d.changed() }
    if (answer.ops) this.ingest(answer.ops)
    else await this.resync()
    let reload = false
    answer.results.forEach((r, i) => {
      if (r.ok) return
      const it = items[i], nodeId = it.payload.node_id
      if (r.error.code === 'locked' || r.error.code === 'stale') {
        const by = r.error.by ?? 'someone else'
        if (it.type === 'node_removed') this.restoreNode(it.flow_id, nodeId)
        this.hold({ flowId: it.flow_id, nodeId, by, reason: r.error.code === 'locked' ? 'locked' : 'changed' })
      } else reload = true                      // the node or flow is gone, or was added already
    })
    if (reload) await this.resync()
    if (this.pending().length) this.touch(reload ? RETRY_MS : FLUSH_MS)
  }

  /** A delete the server refused: the node comes back. */
  private restoreNode(flowId: string, nodeId: string) {
    const f = this.shadow.find((x) => x.id === flowId)
    const n = f?.nodes.find((x: any) => x.id === nodeId)
    if (!n) return
    this.d.apply({ flow_id: flowId, type: 'node_added', payload: { node: n } })
    const here = new Set(this.d.local().find((x) => x.id === flowId)?.nodes.map((x: any) => x.id))
    for (const e of f.edges) if ((e.source === nodeId || e.target === nodeId) && here.has(e.source) && here.has(e.target))
      this.d.apply({ flow_id: flowId, type: 'edge_added', payload: { edge: e } })
  }

  // ── Server → screen ────────────────────────────────────────────────────────

  /** Operations from the server, in order; ones already seen are skipped. */
  ingest(ops: Op[]) {
    for (const op of ops) {
      if (op.seq <= this.seq) continue
      if (op.seq > this.seq + 1) { this.resync().catch(() => {}); return }      // missed some
      if (op.client !== this.d.client) this.toScreen(op, op.actor)
      this.shadow = applyOp(this.shadow, op)
      this.seq = op.seq
      this.unsaved = true
      this.note(op)
    }
    this.d.changed()
  }

  private note(op: Op) {
    const p = op.payload
    if (op.type === 'flow_added') for (const n of p.flow.nodes) this.versions.set(nodeKey(op.flow_id, n.id), 1)
    else if (op.type === 'node_added') this.versions.set(nodeKey(op.flow_id, p.node.id), 1)
    else if (op.version != null) this.versions.set(nodeKey(op.flow_id, p.node_id), op.version)
    else if (op.type === 'node_removed') {
      const k = nodeKey(op.flow_id, p.node_id)
      this.versions.delete(k); this.holds.delete(k); this.locks.delete(k)
    }
  }

  /** Apply someone else's change, except where this tab has its own unsent
   *  edit to the same field: that node is held instead. `shadow` must still
   *  be the state before the change. */
  private toScreen(op: OpItem, by: string) {
    if (op.type !== 'node_updated' && op.type !== 'flow_updated') { this.d.apply(op); return }
    const find = (flows: any[]) => {
      const f = flows.find((x) => x.id === op.flow_id)
      return op.type === 'flow_updated' ? f : f?.nodes.find((n: any) => n.id === op.payload.node_id)
    }
    const mine = find(this.d.local().map(canonFlow)), base = find(this.shadow)
    if (!mine || !base) return
    const free = (a: any, b: any, k: string) => equal(a?.[k], b?.[k])
    if (op.type === 'flow_updated') {
      const set = Object.fromEntries(Object.entries(op.payload.set).filter(([k]) => free(mine, base, k)))
      if (Object.keys(set).length) this.d.apply({ ...op, payload: { set } })
      return
    }
    const p = op.payload
    let clash = false
    const ok = (k: string, next: any) => {
      if (free(mine.data, base.data, k)) return true
      if (!equal(mine.data?.[k], next)) clash = true
      return false
    }
    const set = Object.fromEntries(Object.entries(p.set ?? {}).filter(([k, v]) => ok(k, v)))
    const unset = (p.unset ?? []).filter((k: string) => ok(k, undefined))
    const fields = Object.fromEntries(Object.entries(p.fields ?? {}).filter(([k]) => free(mine, base, k)))
    if (Object.keys(set).length || unset.length || Object.keys(fields).length)
      this.d.apply({ ...op, payload: { node_id: p.node_id, set, unset, fields } })
    if (clash) this.hold({ flowId: op.flow_id, nodeId: p.node_id, reason: 'changed', by })
  }

  /** Read the working copy again (after a gap), keeping unsent edits. */
  async resync() {
    const s = await this.d.load()
    if (this.stopped) return
    for (const op of diffFlows(this.shadow, s.flows.map(canonFlow))) {
      this.toScreen(op, 'someone else')
      this.shadow = applyOp(this.shadow, op)
    }
    this.take(s)
    this.d.changed()
  }

  // ── Locks and held edits ───────────────────────────────────────────────────

  private hold(h: Hold) {
    this.holds.set(nodeKey(h.flowId, h.nodeId), h)
    this.d.changed()
  }

  locked(flowId: string, nodeId: string, by: string, seconds: number) {
    this.locks.set(nodeKey(flowId, nodeId), { flowId, nodeId, by, until: this.now() + seconds * 1000 })
    this.armLocks()
    this.d.changed()
  }

  unlocked(flowId: string, nodeId: string) {
    const k = nodeKey(flowId, nodeId)
    this.locks.delete(k)
    if (this.holds.get(k)?.reason === 'locked') { this.holds.delete(k); this.touch(0) }   // try again
    this.d.changed()
  }

  private armLocks() {
    if (this.lockTimer) clearTimeout(this.lockTimer)
    this.lockTimer = null
    if (this.stopped || !this.locks.size) return
    const next = Math.min(...[...this.locks.values()].map((l) => l.until))
    this.lockTimer = setTimeout(() => {
      for (const l of [...this.locks.values()]) if (l.until <= this.now()) this.unlocked(l.flowId, l.nodeId)
      this.armLocks()
    }, Math.max(50, next - this.now() + 50))
  }

  /** Send this tab's version of a held node, taking it from an agent if needed. */
  async keepMine(flowId: string, nodeId: string) {
    const k = nodeKey(flowId, nodeId), h = this.holds.get(k)
    if (!h) return
    if (h.reason === 'locked' || this.locks.has(k)) await this.d.forceUnlock(flowId, nodeId)
    this.holds.delete(k)
    this.locks.delete(k)
    this.d.changed()
    await this.flush()
  }

  /** Drop this tab's edit to a held node. */
  takeTheirs(flowId: string, nodeId: string) {
    const of = (flows: any[]) => flows.map(canonFlow).filter((f) => f.id === flowId)
    for (const op of diffFlows(of(this.d.local()), of(this.shadow)))
      if ((op.payload.node_id ?? op.payload.node?.id) === nodeId) this.d.apply(op)
    this.holds.delete(nodeKey(flowId, nodeId))
    this.d.changed()
  }

  saved(unsaved: boolean) { this.unsaved = unsaved; this.d.changed() }
}
