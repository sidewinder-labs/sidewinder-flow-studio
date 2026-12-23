/**
 * Flows as data: comparing two versions as operations, and applying an
 * operation. The same rules as the backend's operation log
 * (backend/app/services/flow_ops.py, project_service.canonical_flow).
 * No imports: tested with `npm test`.
 */
export interface OpItem {
  flow_id: string
  type: 'flow_added' | 'flow_removed' | 'flow_updated' | 'node_added' | 'node_removed' | 'node_updated'
    | 'node_unlocked' | 'edge_added' | 'edge_removed'
  payload: any
  expected_version?: number
}
export interface Op extends OpItem { id: string; seq: number; actor: string; client: string | null; version?: number }

const NODE_TRANSIENT = new Set(['selected', 'dragging', 'positionAbsolute', 'width', 'height', 'measured', 'resizing', 'internals'])
const FLOW_FIELDS = ['name', 'active', 'imports', 'shared_functions', 'function_provenance']

export function equal(a: any, b: any): boolean {
  if (a === b) return true
  if (typeof a !== 'object' || typeof b !== 'object' || a === null || b === null) return false
  if (Array.isArray(a) !== Array.isArray(b)) return false
  const ka = Object.keys(a).filter((k) => a[k] !== undefined), kb = Object.keys(b).filter((k) => b[k] !== undefined)
  return ka.length === kb.length && ka.every((k) => equal(a[k], b[k]))
}

const whole = (o: any) => Object.fromEntries(Object.entries(o).map(([k, v]) => [k, typeof v === 'number' ? Math.round(v) : v]))

/** A flow as it's stored: no canvas state, whole-pixel positions. */
export function canonFlow(f: any): any {
  return {
    ...f,
    nodes: (f.nodes ?? []).map((n: any) => {
      const c = Object.fromEntries(Object.entries(n).filter(([k, v]) => !NODE_TRANSIENT.has(k) && v !== undefined)) as any
      if (c.position) c.position = whole(c.position)
      if (c.style) c.style = whole(c.style)
      return c
    }),
    edges: (f.edges ?? []).map(({ selected: _s, ...e }: any) => e),
  }
}

const byId = (xs: any[]) => new Map<string, any>(xs.map((x) => [x.id, x]))

/** The operations that turn `old` into `next` (lists of canonical flows). */
export function diffFlows(old: any[], next: any[]): OpItem[] {
  const out: OpItem[] = []
  const a = byId(old), b = byId(next)
  for (const id of a.keys()) if (!b.has(id)) out.push({ flow_id: id, type: 'flow_removed', payload: {} })
  for (const [id, f] of b) {
    const g = a.get(id)
    const push = (type: OpItem['type'], payload: any) => out.push({ flow_id: id, type, payload })
    if (!g) { const { next_run: _n, ...flow } = f; push('flow_added', { flow }); continue }
    if (g === f) continue
    const set = Object.fromEntries(FLOW_FIELDS.filter((k) => f[k] !== undefined && !equal(f[k], g[k])).map((k) => [k, f[k]]))
    if (Object.keys(set).length) push('flow_updated', { set })
    const na = byId(g.nodes), nb = byId(f.nodes), ea = byId(g.edges), eb = byId(f.edges)
    for (const [i, e] of ea) if (!equal(eb.get(i), e)) push('edge_removed', { edge_id: i })
    for (const i of na.keys()) if (!nb.has(i)) push('node_removed', { node_id: i })
    for (const [i, n] of nb) {
      const m = na.get(i)
      if (!m) { push('node_added', { node: n }); continue }
      if (equal(m, n)) continue
      const da = m.data ?? {}, db = n.data ?? {}
      push('node_updated', {
        node_id: i,
        set: Object.fromEntries(Object.entries(db).filter(([k, v]) => v !== undefined && !equal(da[k], v))),
        unset: Object.keys(da).filter((k) => db[k] === undefined),
        fields: Object.fromEntries(Object.entries(n).filter(([k, v]) => k !== 'id' && k !== 'data' && !equal(m[k], v))),
      })
    }
    for (const [i, e] of eb) if (!equal(ea.get(i), e)) push('edge_added', { edge: e })
  }
  return out
}

/** One node with a node_updated operation's changes. */
export function patchNode(n: any, p: any): any {
  const data = { ...n.data, ...(p.set ?? {}) }
  for (const k of p.unset ?? []) delete data[k]
  return { ...n, ...(p.fields ?? {}), data }
}

/** The flows after an operation. What it doesn't touch keeps its identity. */
export function applyOp(flows: any[], op: OpItem): any[] {
  const p = op.payload
  if (op.type === 'flow_added') return flows.some((f) => f.id === op.flow_id) ? flows : [...flows, p.flow]
  if (op.type === 'flow_removed') return flows.filter((f) => f.id !== op.flow_id)
  return flows.map((f) => {
    if (f.id !== op.flow_id) return f
    switch (op.type) {
      case 'flow_updated': return { ...f, ...p.set }
      case 'node_added': return f.nodes.some((n: any) => n.id === p.node.id) ? f : { ...f, nodes: [...f.nodes, p.node] }
      case 'node_removed': return {
        ...f, nodes: f.nodes.filter((n: any) => n.id !== p.node_id),
        edges: f.edges.filter((e: any) => e.source !== p.node_id && e.target !== p.node_id),
      }
      case 'node_updated': return { ...f, nodes: f.nodes.map((n: any) => (n.id === p.node_id ? patchNode(n, p) : n)) }
      case 'edge_added': return { ...f, edges: [...f.edges.filter((e: any) => e.id !== p.edge.id), p.edge] }
      case 'edge_removed': return { ...f, edges: f.edges.filter((e: any) => e.id !== p.edge_id) }
      default: return f
    }
  })
}
