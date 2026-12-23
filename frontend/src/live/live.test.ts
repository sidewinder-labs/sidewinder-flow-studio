// npm test (Node runs TypeScript itself). A small server with the backend's
// rules, and tabs talking to it.
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { applyOp, canonFlow, diffFlows, type Op, type OpItem } from './flowDiff.ts'
import { LiveCore, type Snapshot } from './liveCore.ts'

const node = (id: string, code = 'a', extra = {}) =>
  ({ id, type: 'processor', position: { x: 0, y: 0 }, data: { label: id, code }, ...extra })
const flow = (nodes: any[] = [], edges: any[] = []) => ({ id: 'f', name: 'F', active: true, imports: '', nodes, edges })
const clone = <T,>(x: T): T => JSON.parse(JSON.stringify(x))

class Server {
  flows: any[]; log: Op[] = []; tabs: LiveCore[] = []; down = false; mute = false
  versions: Record<string, Record<string, number>> = { f: {} }
  keys: Record<string, Record<string, number>> = {}
  lockedBy: Record<string, string> = {}
  constructor(flows: any[]) { this.flows = clone(flows); for (const n of flows[0].nodes) this.versions.f[n.id] = 1 }
  snap(): Snapshot { return clone({ seq: this.log.length, flows: this.flows, unsaved: this.log.length > 0, versions: this.versions, locks: [] }) }
  one(it: OpItem, actor: string, client: string | null) {
    const id = it.payload.node_id
    const content = it.type === 'node_removed' || Object.keys(it.payload.set ?? {}).length > 0
    if (content && this.lockedBy[id] && this.lockedBy[id] !== actor)
      return { ok: false as const, error: { code: 'locked', message: '', by: this.lockedBy[id] } }
    const vs = this.versions.f
    if (it.type === 'node_updated') {
      if (!vs[id]) return { ok: false as const, error: { code: 'not_found', message: '' } }
      if (Object.keys(it.payload.set).some((k) => (this.keys[id]?.[k] ?? 0) > (it.expected_version ?? 1e9)))
        return { ok: false as const, error: { code: 'stale', message: '' } }
    }
    const op: Op = { ...clone(it), id: '', seq: this.log.length + 1, actor, client }
    if (it.type === 'node_updated') {
      op.version = vs[id] + (content ? 1 : 0); vs[id] = op.version
      for (const k of Object.keys(it.payload.set)) (this.keys[id] ??= {})[k] = op.version
    }
    if (it.type === 'node_added') vs[it.payload.node.id] = 1
    this.log.push(op)
    this.flows = clone(applyOp(this.flows, op))
    if (!this.mute) for (const t of this.tabs) t.ingest([clone(op)])
    return { ok: true as const, op }
  }
  agent(it: OpItem) { return this.one(it, 'agent:claude', null) }
}

function tab(server: Server, name: string) {
  let screen = clone(server.flows)
  const core: LiveCore = new LiveCore({
    client: name, local: () => screen, changed: () => {},
    apply: (op) => { screen = applyOp(screen, clone(op)) },
    send: async (ops, since) => {
      if (server.down) throw new Error('down')
      const results = ops.map((o) => server.one(clone(o), 'user', name))
      return { results, ops: clone(server.log.slice(since)) }
    },
    load: async () => server.snap(),
    forceUnlock: async (_f, n) => { delete server.lockedBy[n] },
  }, server.snap())
  server.tabs.push(core)
  const edit = (fn: (f: any) => any) => { screen = screen.map((f: any) => fn(clone(f))) }
  const setCode = (id: string, code: string) => edit((f) => ({ ...f, nodes: f.nodes.map((n: any) => n.id === id ? { ...n, data: { ...n.data, code } } : n) }))
  const code = (id: string) => screen[0].nodes.find((n: any) => n.id === id)?.data.code
  return { core, edit, setCode, code, screen: () => screen, done: () => core.stop() }
}

test('diff and apply are each other’s inverse', () => {
  const a = [flow([node('1'), node('2')], [{ id: 'e', source: '1', target: '2' }])]
  const b = [{ ...flow([node('2', 'b', { position: { x: 5, y: 5 } }), node('3')], [{ id: 'g', source: '2', target: '3' }]), name: 'G' },
             { ...flow(), id: 'h' }]
  const out = diffFlows(a, b).reduce(applyOp, a)
  assert.deepEqual(diffFlows(out, b), [])
})

test('canvas state is not an edit', () => {
  const a = [flow([node('1')])]
  const b = [canonFlow(flow([{ ...node('1'), selected: true, measured: { width: 3 }, width: 9, dragging: false, position: { x: 0.2, y: -0.1 } }]))]
  assert.deepEqual(diffFlows(a, b), [])
})

test('an edit in one tab appears in the other', async () => {
  const s = new Server([flow([node('1')])]), A = tab(s, 'A'), B = tab(s, 'B')
  A.setCode('1', 'new'); await A.core.flush()
  assert.equal(B.code('1'), 'new')
  assert.equal(s.log.length, 1)
  await B.core.flush()
  assert.equal(s.log.length, 1, 'the other tab sends nothing back')
  A.done(); B.done()
})

test('the user and an agent edit different nodes at once', async () => {
  const s = new Server([flow([node('1'), node('2')])]), A = tab(s, 'A')
  A.setCode('1', 'user')
  s.agent({ flow_id: 'f', type: 'node_updated', payload: { node_id: '2', set: { code: 'agent' } } })
  await A.core.flush()
  assert.deepEqual([A.code('1'), A.code('2')], ['user', 'agent'])
  assert.deepEqual(s.flows[0].nodes.map((n: any) => n.data.code), ['user', 'agent'])
  assert.equal(A.core.holds.size, 0)
  A.done()
})

test('an unsent edit is held, not lost, when the same code changes elsewhere', async () => {
  const s = new Server([flow([node('1')])]), A = tab(s, 'A')
  A.setCode('1', 'mine')
  s.agent({ flow_id: 'f', type: 'node_updated', payload: { node_id: '1', set: { code: 'theirs', label: 'L' } } })
  await A.core.flush()
  assert.equal(A.code('1'), 'mine')
  assert.equal(A.screen()[0].nodes[0].data.label, 'L', 'the other field still arrives')
  assert.equal(s.flows[0].nodes[0].data.code, 'theirs')
  assert.deepEqual([...A.core.holds.values()], [{ flowId: 'f', nodeId: '1', reason: 'changed', by: 'agent:claude' }])
  await A.core.keepMine('f', '1')
  assert.equal(s.flows[0].nodes[0].data.code, 'mine')
  A.done()
})

test('takeTheirs drops the edit', async () => {
  const s = new Server([flow([node('1')])]), A = tab(s, 'A')
  A.setCode('1', 'mine')
  s.agent({ flow_id: 'f', type: 'node_updated', payload: { node_id: '1', set: { code: 'theirs' } } })
  A.core.takeTheirs('f', '1')
  await A.core.flush()
  assert.equal(A.code('1'), 'theirs'); assert.equal(A.core.holds.size, 0); assert.equal(s.log.length, 1)
  A.done()
})

test('editing a locked node keeps the edit and sends it when the lock ends', async () => {
  const s = new Server([flow([node('1')])]), A = tab(s, 'A')
  s.lockedBy['1'] = 'agent:claude'
  A.setCode('1', 'mine'); await A.core.flush()
  assert.equal(A.code('1'), 'mine'); assert.equal([...A.core.holds.values()][0].reason, 'locked')
  await A.core.flush()
  assert.equal(s.log.length, 0, 'not sent again while held')
  delete s.lockedBy['1']
  A.core.unlocked('f', '1'); await A.core.flush()
  assert.equal(s.flows[0].nodes[0].data.code, 'mine')
  A.done()
})

test('keepMine on a locked node takes it from the agent', async () => {
  const s = new Server([flow([node('1')])]), A = tab(s, 'A')
  s.lockedBy['1'] = 'agent:claude'
  A.setCode('1', 'mine'); await A.core.flush()
  await A.core.keepMine('f', '1')
  assert.equal(s.flows[0].nodes[0].data.code, 'mine')
  A.done()
})

test('deleting a locked node brings it back with its edges', async () => {
  const s = new Server([flow([node('1'), node('2')], [{ id: 'e', source: '1', target: '2' }])]), A = tab(s, 'A')
  s.lockedBy['1'] = 'agent:claude'
  A.edit((f) => ({ ...f, nodes: f.nodes.slice(1), edges: [] })); await A.core.flush()
  assert.deepEqual(A.screen()[0].nodes.map((n: any) => n.id).sort(), ['1', '2'])
  A.done()
})

test('edits made while the server is away are sent when it is back', async () => {
  const s = new Server([flow([node('1')])]), A = tab(s, 'A')
  s.down = true; A.setCode('1', 'offline')
  await assert.rejects(A.core.flush()); assert.equal(A.core.offline, true)
  s.down = false; await A.core.flush()
  assert.equal(s.flows[0].nodes[0].data.code, 'offline'); assert.equal(A.core.offline, false)
  A.done()
})

test('a tab that missed events catches up and keeps its own edit', async () => {
  const s = new Server([flow([node('1'), node('2')])]), A = tab(s, 'A')
  s.mute = true
  s.agent({ flow_id: 'f', type: 'node_updated', payload: { node_id: '2', set: { code: 'missed' } } })
  s.mute = false
  A.setCode('1', 'mine')
  await A.core.resync(); await A.core.flush()
  assert.deepEqual([A.code('1'), A.code('2')], ['mine', 'missed'])
  assert.equal(s.flows[0].nodes[0].data.code, 'mine')
  A.done()
})
