import { create } from 'zustand'
import type { Project, Connection, Variable, FlowMeta, NodeExecState, WsEvent, ExploreSource } from '@/types'
import { askLeftBehind } from '@/components/persist/LeftBehindDialog'
import { api } from '@/utils/api'
import { fromSaved } from '@/components/canvas/saved'
import { applyOp, patchNode, type OpItem } from '@/live/flowDiff'
import { fixOrder } from '@/live/inputs'
import { flushLive, isLive, markSaved, serverFlows, startLive, stopLive, touchLive, useLive } from '@/live/live'

// ── Canvas sync callbacks ─────────────────────────────────────────────────────
// These are registered by the Canvas component so operations from outside
// (context menu, props panel) can push directly into React Flow's internal state.
// Without these, store updates and RF state diverge.

type SetNodesFn = (updater: (prev: any[]) => any[]) => void
type SetEdgesFn = (updater: (prev: any[]) => any[]) => void
type GetNodesFn = () => any[]
type GetEdgesFn = () => any[]

let _setNodes: SetNodesFn | null = null
let _setEdges: SetEdgesFn | null = null
let _getNodes: GetNodesFn | null = null
let _getEdges: GetEdgesFn | null = null

export function registerCanvasCallbacks(
  setNodes: SetNodesFn,
  setEdges: SetEdgesFn,
  getNodes: GetNodesFn,
  getEdges: GetEdgesFn,
) {
  _setNodes = setNodes
  _setEdges = setEdges
  _getNodes = getNodes
  _getEdges = getEdges
}

export function unregisterCanvasCallbacks() {
  _setNodes = null; _setEdges = null
  _getNodes = null; _getEdges = null
}

/** Resolves once React Flow holds node `id`. Canvas updates are async, and
 *  saveProject() reads nodes from the canvas, so saving straight after
 *  addNodeToCanvas() would drop the new node. Resolves at once without a canvas. */
export function waitForCanvasNode(id: string, timeoutMs = 2000): Promise<void> {
  return new Promise((resolve) => {
    const t0 = Date.now()
    const check = () => {
      if (!_getNodes || _getNodes().some((n) => n.id === id) || Date.now() - t0 > timeoutMs) resolve()
      else setTimeout(check, 16)
    }
    check()
  })
}

// Legacy — kept for compatibility, now uses the full callbacks
export function registerCanvasNodeUpdater(fn: (nodeId: string, data: object) => void) {}
export function unregisterCanvasNodeUpdater() {}

// ── Live editing (src/live) ───────────────────────────────────────────────────

/** The flows on screen: the store's, with the open canvas as it is now. */
function flowsOnScreen(): any[] {
  const { activeProject, activeFlowId } = useStore.getState()
  return (activeProject?.flows ?? []).map((f) =>
    (_getNodes && _getEdges && f.id === activeFlowId ? { ...f, nodes: _getNodes(), edges: _getEdges() } : f))
}

/** Someone else's change (an agent, another tab), into the canvas and the store. */
function applyRemote(op: OpItem) {
  const { activeProject, activeFlowId } = useStore.getState()
  if (!activeProject) return
  const p = op.payload
  if (op.flow_id === activeFlowId) {
    if (op.type === 'node_added') _setNodes?.((ns) => (ns.some((n) => n.id === p.node.id) ? ns : [...ns, fromSaved(p.node)]))
    if (op.type === 'node_updated') _setNodes?.((ns) => ns.map((n) => (n.id === p.node_id
      ? (p.fields?.style ? fromSaved(patchNode(n, p)) : patchNode(n, p)) : n)))
    if (op.type === 'node_removed') {
      _setNodes?.((ns) => ns.filter((n) => n.id !== p.node_id))
      _setEdges?.((es) => es.filter((e) => e.source !== p.node_id && e.target !== p.node_id))
    }
    if (op.type === 'edge_added') _setEdges?.((es) => [...es.filter((e) => e.id !== p.edge.id), p.edge])
    if (op.type === 'edge_removed') _setEdges?.((es) => es.filter((e) => e.id !== p.edge_id))
  }
  useStore.setState((s) => {
    if (!s.activeProject) return {}
    const flows = applyOp(s.activeProject.flows, op) as FlowMeta[]
    const gone = !flows.some((f) => f.id === s.activeFlowId)
    const lost = op.type === 'node_removed' && s.selectedNodeId === p.node_id
    return {
      activeProject: { ...s.activeProject, flows },
      ...(gone ? { activeFlowId: flows[0]?.id ?? null, selectedNodeId: null } : lost ? { selectedNodeId: null } : {}),
    }
  })
}

// ── Types ─────────────────────────────────────────────────────────────────────

type SidebarTab = 'properties' | 'imports' | 'output' | 'metadata'

interface AppState {
  projects: Project[]
  activeProject: Project | null
  activeFlowId: string | null
  connections: Connection[]
  variables: Variable[]
  execState: Record<string, NodeExecState>
  running: boolean
  runError: string | null
  clearRunError: () => void
  selectedNodeId: string | null
  sidebarTab: SidebarTab
  sidebarVisible: boolean
  sidebarWidth: number
  pinnedOutputNodeId: string | null   // which node's output to show in Output tab

  // Top-level view: the flow editor, or Explore on a source
  view: 'flows' | 'explore'
  exploreSource: ExploreSource | null
  openExplore: (source?: ExploreSource | null) => void
  closeExplore: () => void

  loadProjects: () => Promise<void>
  openProject: (id: string) => Promise<void>
  closeProject: () => void
  createProject: (name: string, description?: string) => Promise<void>
  /** ask: an explicit save (Save, Ctrl+S): offer to drop persisted tables it leaves behind */
  saveProject: (opts?: { ask?: boolean }) => Promise<void>
  deleteProject: (id: string, dropPersisted?: boolean, dropReports?: boolean) => Promise<void>

  activeFlow: () => FlowMeta | null
  setActiveFlow: (id: string) => void
  addFlow: () => void
  deleteFlow: (id: string, dropPersisted?: boolean, dropReports?: boolean) => Promise<void>
  toggleFlowActive: (id: string) => void
  renameFlow: (flowId: string, name: string) => void

  // Canvas mutations — update BOTH store AND React Flow canvas state
  updateFlowCanvas: (flowId: string, nodes: unknown[], edges: unknown[]) => void
  updateFlowImports: (flowId: string, imports: string) => void
  updateFlowShared: (flowId: string, shared_functions: string) => void
  /** Functions, Imports and library provenance together (insert/update from the library); saves. */
  updateFlowLibrary: (flowId: string, v: { shared_functions: string; imports: string;
    function_provenance: Record<string, any> }) => Promise<void>
  applyBuiltFlow: (flowId: string, built: { node_id: string; label: string; code: string }[]) => void
  updateNodeData: (flowId: string, nodeId: string, data: object) => void
  addNodeToCanvas: (flowId: string, node: object) => void
  addEdgesToCanvas: (flowId: string, edges: object[]) => void
  removeNodesFromCanvas: (flowId: string, nodeIds: string[]) => void
  duplicateNode: (nodeId: string) => void
  addStopAfterNode: (sourceNodeId: string, mode: 'hard' | 'tap') => void

  loadConnections: () => Promise<void>
  loadVariables: () => Promise<void>

  runFlow: (startFromNode?: string, resumeFromNode?: string) => Promise<void>
  handleWsEvent: (event: WsEvent) => void
  /** After the live connection drops and comes back: if the backend no longer
   *  runs the flow (it restarted), end the run here and show why. */
  checkRunAlive: () => Promise<void>
  clearExecState: () => void

  setSelectedNode: (id: string | null) => void
  setSidebarTab: (tab: SidebarTab) => void
  setSidebarVisible: (v: boolean) => void
  setSidebarWidth: (w: number) => void
  inspectNode: (nodeId: string) => void   // open output tab + pin this node
}

// ── Store ─────────────────────────────────────────────────────────────────────

export const useStore = create<AppState>((set, get) => ({
  projects: [],
  activeProject: null,
  activeFlowId: null,
  connections: [],
  variables: [],
  execState: {},
  running: false,
  runError: null,
  clearRunError: () => set({ runError: null }),
  selectedNodeId: null,
  sidebarTab: 'properties',
  sidebarVisible: true,
  sidebarWidth: 380,
  pinnedOutputNodeId: null,

  view: 'flows',
  exploreSource: null,
  openExplore: (source) => set((s) => ({ view: 'explore', exploreSource: source === undefined ? s.exploreSource : source })),
  closeExplore: () => set({ view: 'flows' }),

  // ── Projects ───────────────────────────────────────────────────────────────

  loadProjects: async () => set({ projects: await api.projects.list() }),

  openProject: async (id) => {
    if (isLive()) await flushLive().catch(() => {})
    const { seq, versions, locks, unsaved, access, ...project } = await api.projects.live(id)
    stopLive()
    set({ activeProject: project, activeFlowId: project.flows[0]?.id ?? null, selectedNodeId: null, execState: {}, running: false })
    startLive(id, { seq, versions, locks, unsaved, flows: project.flows }, {
      local: flowsOnScreen, apply: applyRemote,
      reopen: () => { get().openProject(id).catch(() => get().closeProject()) },
    }, access)
  },

  closeProject: () => {
    const done = () => { stopLive(); set({ activeProject: null, activeFlowId: null, execState: {} }) }
    flushLive().then(done, done)
  },

  createProject: async (name, description) => {
    const project = await api.projects.create(name, description)
    set((s) => ({ projects: [...s.projects, project] }))
    await get().openProject(project.id)
  },

  saveProject: async (opts) => {
    let { activeProject } = get()
    if (!activeProject || !useLive.getState().access.edit) return
    // Sync latest canvas state into store before saving
    if (_getNodes && _getEdges && get().activeFlowId) {
      const nodes = _getNodes()
      const edges = _getEdges()
      const flowId = get().activeFlowId!
      const flows = activeProject.flows.map((f) =>
        f.id === flowId ? { ...f, nodes, edges } : f
      )
      activeProject = { ...activeProject, flows }
      set({ activeProject })
    }
    const { id, flows, name } = activeProject
    let drop_tables: string[] = [], drop_reports: string[] = []
    if (opts?.ask) {
      const left = await api.projects.leftBehind(id, flows).catch(() => ({ tables: [], reports: [] }))
      if (left.tables.length || left.reports?.length) {
        const answer = await askLeftBehind(left.tables, left.reports ?? [])
        if (answer === null) return                       // cancelled: not saved
        drop_tables = answer.tables
        drop_reports = answer.reports
      }
    }
    // The server saves its working copy, which holds everyone's edits; make
    // sure it has this tab's first
    await flushLive()
    const held = Object.values(useLive.getState().holds)
    if (held.length && opts?.ask) {
      const names = held.map((h) => (flows.find((f) => f.id === h.flowId)?.nodes as any[])?.find((n) => n.id === h.nodeId)?.data?.label ?? h.nodeId)
      if (!window.confirm(`Your changes to ${names.join(', ')} aren't applied yet (select the node to decide) and won't be saved.\n\nSave everything else?`)) return
    }
    const saved = await api.projects.save(id, { from_live: true, name, ...(drop_tables.length ? { drop_tables } : {}),
                                                ...(drop_reports.length ? { drop_reports } : {}) })
    markSaved(saved.unsaved)
    const refused = [...(saved.persist_refused ?? []).map((r) => `${r.table}: ${r.reason}`),
                     ...(saved.reports_refused ?? []).map((r) => `${r.report}: ${r.reason}`)]
    if (refused.length) window.alert('Saved, but not dropped:\n' + refused.join('\n'))
  },

  deleteProject: async (id, dropPersisted = false, dropReports = false) => {
    await api.projects.delete(id, dropPersisted, dropReports)
    const { activeProject } = get()
    if (activeProject?.id === id) stopLive()
    set((s) => ({
      projects: s.projects.filter((p) => p.id !== id),
      ...(activeProject?.id === id ? { activeProject: null, activeFlowId: null } : {}),
    }))
  },

  // ── Flows ──────────────────────────────────────────────────────────────────

  activeFlow: () => {
    const { activeProject, activeFlowId } = get()
    return activeProject?.flows.find((f) => f.id === activeFlowId) ?? null
  },

  setActiveFlow: (id) => set({ activeFlowId: id, selectedNodeId: null, execState: {} }),

  addFlow: () => {
    set((s) => {
      if (!s.activeProject) return {}
      const newFlow: FlowMeta = {
        id: crypto.randomUUID(),
        name: `Flow ${s.activeProject.flows.length + 1}`,
        active: true,
        imports: 'import pandas as pd\nimport sqlalchemy as sa\n',
        nodes: [{
          id: crypto.randomUUID(),
          type: 'trigger',
          position: { x: 80, y: 200 },
          data: { label: 'Start', run_mode: 'manual', cron: '', timezone: 'UTC' },
        }],
        edges: [],
      }
      return {
        activeProject: { ...s.activeProject, flows: [...s.activeProject.flows, newFlow] },
        activeFlowId: newFlow.id,
      }
    })
  },

  // Saved straight away, so the backend stops the flow's schedule and removes
  // its cached frames now (the canvas keeps the store's flows up to date).
  deleteFlow: async (id, dropPersisted = false, dropReports = false) => {
    const { activeProject, activeFlowId } = get()
    if (!activeProject) return
    await flushLive()
    await api.projects.save(activeProject.id, {
      flows: serverFlows().filter((f) => f.id !== id), name: activeProject.name, drop_persisted: dropPersisted, drop_flow_reports: dropReports,
    })
    const now = get().activeProject
    if (!now) return
    const flows = now.flows.filter((f) => f.id !== id)
    set({
      activeProject: { ...now, flows },
      activeFlowId: activeFlowId === id ? (flows[0]?.id ?? null) : get().activeFlowId,
    })
  },

  toggleFlowActive: (id) => {
    set((s) => {
      if (!s.activeProject) return {}
      const flows = s.activeProject.flows.map((f) => f.id === id ? { ...f, active: !f.active } : f)
      return { activeProject: { ...s.activeProject, flows } }
    })
  },

  renameFlow: (flowId, name) => {
    set((s) => {
      if (!s.activeProject) return {}
      const flows = s.activeProject.flows.map((f) => f.id === flowId ? { ...f, name } : f)
      return { activeProject: { ...s.activeProject, flows } }
    })
  },

  // ── Canvas mutations ────────────────────────────────────────────────────────

  updateFlowCanvas: (flowId, nodes, edges) => {
    set((s) => {
      if (!s.activeProject) return {}
      const flows = s.activeProject.flows.map((f) => f.id === flowId ? { ...f, nodes, edges } : f)
      return { activeProject: { ...s.activeProject, flows } }
    })
  },

  updateFlowImports: (flowId, imports) => {
    set((s) => {
      if (!s.activeProject) return {}
      const flows = s.activeProject.flows.map((f) => f.id === flowId ? { ...f, imports } : f)
      return { activeProject: { ...s.activeProject, flows } }
    })
  },

  updateFlowShared: (flowId: string, shared_functions: string) => {
    set((s) => {
      if (!s.activeProject) return {}
      const flows = s.activeProject.flows.map((f) => f.id === flowId ? { ...f, shared_functions } : f)
      return { activeProject: { ...s.activeProject, flows } }
    })
  },

  updateFlowLibrary: async (flowId, v) => {
    set((s) => {
      if (!s.activeProject) return {}
      const flows = s.activeProject.flows.map((f) => f.id === flowId ? { ...f, ...v } : f)
      return { activeProject: { ...s.activeProject, flows } }
    })
    await get().saveProject()
  },

  applyBuiltFlow: (flowId, built) => {
    const byId: Record<string, { label: string; code: string }> = {}
    built.forEach((b) => { byId[b.node_id] = b })
    const convert = (n: any) =>
      byId[n.id]
        ? { ...n, type: 'processor',
            data: { ...n.data, label: byId[n.id].label, code: byId[n.id].code, engine: 'pandas' } }
        : n
    // Update the canvas immediately
    _setNodes?.((prev) => prev.map(convert))
    // And the store (source of truth)
    set((s) => {
      if (!s.activeProject) return {}
      const flows = s.activeProject.flows.map((f) => {
        if (f.id !== flowId) return f
        return { ...f, nodes: (f.nodes as any[]).map(convert) }
      })
      return { activeProject: { ...s.activeProject, flows } }
    })
  },

  updateNodeData: (flowId, nodeId, data) => {
    // 1. Push into React Flow canvas (immediate visual update on node card)
    _setNodes?.((prev) =>
      prev.map((n) => n.id === nodeId ? { ...n, data: { ...n.data, ...data } } : n)
    )
    // 2. Update Zustand store (source of truth for persistence & run)
    set((s) => {
      if (!s.activeProject) return {}
      const flows = s.activeProject.flows.map((f) => {
        if (f.id !== flowId) return f
        const nodes = (f.nodes as any[]).map((n) =>
          n.id === nodeId ? { ...n, data: { ...n.data, ...data } } : n
        )
        return { ...f, nodes }
      })
      return { activeProject: { ...s.activeProject, flows } }
    })
  },

  addNodeToCanvas: (flowId, node) => {
    const n = node as any
    // Push into React Flow
    _setNodes?.((prev) => [...prev, n])
    // Update store
    set((s) => {
      if (!s.activeProject) return {}
      const flows = s.activeProject.flows.map((f) =>
        f.id === flowId ? { ...f, nodes: [...(f.nodes as any[]), n] } : f
      )
      return { activeProject: { ...s.activeProject, flows } }
    })
  },

  addEdgesToCanvas: (flowId, newEdges) => {
    _setEdges?.((prev) => {
      // Remove any edges that are being replaced (same source/target)
      const filtered = prev.filter((e: any) =>
        !newEdges.some((ne: any) =>
          (ne.source === e.source && ne.target === e.target) || ne.id === e.id
        )
      )
      return [...filtered, ...(newEdges as any[])]
    })
    set((s) => {
      if (!s.activeProject) return {}
      const flows = s.activeProject.flows.map((f) => {
        if (f.id !== flowId) return f
        const existing = (f.edges as any[]).filter((e: any) =>
          !newEdges.some((ne: any) =>
            (ne.source === e.source && ne.target === e.target) || ne.id === e.id
          )
        )
        return { ...f, edges: [...existing, ...newEdges] }
      })
      return { activeProject: { ...s.activeProject, flows } }
    })
  },

  removeNodesFromCanvas: (flowId, nodeIds) => {
    _setNodes?.((prev) => prev.filter((n: any) => !nodeIds.includes(n.id)))
    _setEdges?.((prev) => prev.filter((e: any) => !nodeIds.includes(e.source) && !nodeIds.includes(e.target)))
    set((s) => {
      if (!s.activeProject) return {}
      const flows = s.activeProject.flows.map((f) => {
        if (f.id !== flowId) return f
        return {
          ...f,
          nodes: (f.nodes as any[]).filter((n: any) => !nodeIds.includes(n.id)),
          edges: (f.edges as any[]).filter((e: any) => !nodeIds.includes(e.source) && !nodeIds.includes(e.target)),
        }
      })
      return { activeProject: { ...s.activeProject, flows } }
    })
  },

  duplicateNode: (nodeId) => {
    const { activeProject, activeFlowId } = get()
    if (!activeProject || !activeFlowId) return
    const nodes = _getNodes?.() ?? []
    const source = nodes.find((n: any) => n.id === nodeId)
    if (!source) return
    const clone = {
      ...source,
      id: crypto.randomUUID(),
      position: { x: source.position.x + 40, y: source.position.y + 40 },
      data: { ...source.data, label: (source.data.label ?? '') + ' (copy)' },
      selected: false,
    }
    get().addNodeToCanvas(activeFlowId, clone)
  },

  addStopAfterNode: (sourceNodeId: string, mode: 'hard' | 'tap') => {
    const { activeProject, activeFlowId } = get()
    if (!activeProject || !activeFlowId) return

    const currentNodes = _getNodes?.() ?? []
    const currentEdges = _getEdges?.() ?? []
    const sourceNode = currentNodes.find((n: any) => n.id === sourceNodeId)
    if (!sourceNode) return

    const newNodeId = crypto.randomUUID()
    const newNode = {
      id: newNodeId,
      type: 'stop',
      position: { x: sourceNode.position.x + 300, y: sourceNode.position.y },
      data: { label: mode === 'hard' ? 'Stop' : 'Tap', mode },
    }

    // Rewire: source→existing-targets becomes source→stop→existing-targets
    // The new edges take the old ones' place among each target's inputs
    const ordered = currentEdges.filter((e: any) => e.source === sourceNodeId)
      .reduce((es: any[], e: any) => fixOrder(es, e.target), currentEdges)
    const outgoing = ordered.filter((e: any) => e.source === sourceNodeId)
    const others   = ordered.filter((e: any) => e.source !== sourceNodeId)
    const newEdges = [
      ...others,
      { id: crypto.randomUUID(), source: sourceNodeId, target: newNodeId, type: 'default' },
      ...outgoing.map((e: any) => ({ ...e, id: crypto.randomUUID(), source: newNodeId })),
    ]

    // Update RF canvas
    _setNodes?.((prev: any[]) => [...prev, newNode])
    _setEdges?.(() => newEdges)

    // Update store
    set((s) => {
      if (!s.activeProject) return {}
      const flows = s.activeProject.flows.map((f) => {
        if (f.id !== activeFlowId) return f
        return { ...f, nodes: [...(f.nodes as any[]), newNode], edges: newEdges }
      })
      return { activeProject: { ...s.activeProject, flows } }
    })
  },

  // ── Metadata ───────────────────────────────────────────────────────────────

  loadConnections: async () => set({ connections: await api.connections.list().catch(notAllowed) }),
  loadVariables: async () => set({ variables: await api.metadata.listVars().catch(notAllowed) }),

  // ── Execution ──────────────────────────────────────────────────────────────

  runFlow: async (startFromNode, resumeFromNode) => {
    const { activeProject, activeFlowId } = get()
    if (!activeProject || !activeFlowId) return

    // Sync latest canvas state from RF before running
    // This ensures node data changes (mode, code) are captured
    let liveFlow = activeProject.flows.find((f) => f.id === activeFlowId)
    if (!liveFlow) return

    if (_getNodes && _getEdges) {
      const currentNodes = _getNodes()
      const currentEdges = _getEdges()
      liveFlow = { ...liveFlow, nodes: currentNodes, edges: currentEdges }
    }

    set({ running: true, runError: null, execState: {}, sidebarTab: 'output', sidebarVisible: true })
    await flushLive().catch(() => {})          // so everyone sees what is running
    try {
      await api.execute.run(activeProject.id, activeFlowId, liveFlow, startFromNode, resumeFromNode)
    } catch (e: any) {
      // Previously only logged to the console, so a failed start looked like
      // "nothing happened". Surface the backend's reason instead.
      console.error('Run flow error:', e)
      let msg = String(e?.message ?? e)
      const m = msg.match(/^API (\d+): (.*)$/s)
      if (m) {
        try { msg = JSON.parse(m[2]).detail ?? m[2] } catch { msg = m[2] }
        msg = `Run failed to start (HTTP ${m[1]}): ${msg}`
      } else if (/Failed to fetch|NetworkError/i.test(msg)) {
        msg = 'Run failed to start: the backend is unreachable. Is the backend container running?'
      }
      set({ running: false, runError: msg })
    }
  },

  handleWsEvent: (event) => {
    switch (event.type) {
      case 'run_started' as any:                // someone else's run (an agent, another tab)
        set({ running: true, runError: null })
        break
      case 'node_start':
        set((s) => ({ execState: { ...s.execState, [event.node_id]: { status: 'running' } } }))
        break
      case 'node_complete':
        set((s) => ({
          execState: {
            ...s.execState,
            [event.node_id]: {
              status: 'ok',
              rows_in: event.rows_in,
              rows_out: event.rows_out,
              duration_ms: event.duration_ms,
              ...(event.reads ? { reads: event.reads } : {}),
            },
          },
        }))
        break
      case 'node_error':
        set((s) => ({
          execState: {
            ...s.execState,
            [event.node_id]: { status: 'error', detail: event.detail, duration_ms: event.duration_ms },
          },
        }))
        break
      case 'node_routed':
        set((s) => ({
          execState: {
            ...s.execState,
            [event.node_id]: {
              status: 'ok',
              rows_out: event.row_count,
              duration_ms: event.duration_ms,
              chosen: event.chosen,
            },
          },
        }))
        break
      case 'node_stopped':
        set((s) => ({
          execState: {
            ...s.execState,
            [event.node_id]: {
              status: event.mode === 'hard' ? 'stopped' : 'ok',
              rows_out: event.row_count,
              duration_ms: event.duration_ms,
              table_schema: event.schema,
              table_rows: event.rows,
              table_total: event.total,
            },
          },
        }))
        break
      case 'chart_ready':
        set((s) => ({
          execState: {
            ...s.execState,
            [event.node_id]: {
              status: 'ok',
              duration_ms: event.duration_ms,
              chart_type: event.chart_type,
              chart_payload: event.payload,
            },
          },
        }))
        break
      case 'table_ready':
        set((s) => ({
          execState: {
            ...s.execState,
            [event.node_id]: {
              status: 'ok',
              duration_ms: event.duration_ms,
              table_schema: event.schema,
              table_rows: event.rows,
              table_total: event.total,
            },
          },
        }))
        break
      case 'explore_ready' as any:
        set((s) => ({
          execState: {
            ...s.execState,
            [(event as any).node_id]: {
              status: 'ok',
              rows_in: (event as any).rows, rows_out: (event as any).rows,
              duration_ms: (event as any).duration_ms,
            },
          },
        }))
        break
      case 'report_ready' as any:
        set((s) => ({
          execState: {
            ...s.execState,
            [(event as any).node_id]: {
              status: 'ok',
              rows_in: (event as any).rows, rows_out: (event as any).rows,
              duration_ms: (event as any).duration_ms,
              report_name: (event as any).report,
              report_kind: (event as any).kind,
              report_url: (event as any).url ?? undefined,
              report_warning: (event as any).warning ?? undefined,
            },
          },
        }))
        break
      case 'node_persisted' as any: {
        const ev = event as any
        // Record the persist timestamp on the node so the UI can offer Resume
        const { activeFlowId } = get()
        if (activeFlowId) {
          const flow = get().activeProject?.flows.find((f) => f.id === activeFlowId)
          const node = (flow?.nodes as any[])?.find((n) => n.id === ev.node_id)
          const prev = node?.data?.persist ?? { enabled: true, target: ev.target, table_name: ev.table }
          get().updateNodeData(activeFlowId, ev.node_id, {
            persist: { ...prev, table_name: ev.table, target: ev.target, last_persisted: ev.ts },
          })
        }
        break
      }
      case 'flow_complete':
        set({ running: false })
        break
      case 'node_blocked' as any:
        set((s) => ({
          execState: {
            ...s.execState,
            [(event as any).node_id]: { status: 'blocked' as any },
          },
        }))
        break
    }
  },

  checkRunAlive: async () => {
    const { running, activeProject, activeFlowId } = get()
    if (!running || !activeProject || !activeFlowId) return
    try {
      const { flow_ids } = await api.execute.running(activeProject.id)
      if (flow_ids.includes(activeFlowId)) return
      const last = (await api.runs.list(activeProject.id, 20)).find((r) => r.flow_id === activeFlowId)
      set((s) => ({
        running: false,
        runError: last?.error ?? 'The run was interrupted: SFS restarted while this flow was running.',
        execState: Object.fromEntries(Object.entries(s.execState).map(([id, st]) =>
          [id, st.status === 'running' ? { ...st, status: 'error' as const } : st])),
      }))
    } catch { /* backend still unreachable: the next reconnect checks again */ }
  },
  clearExecState: () => set({ execState: {}, running: false }),

  setSelectedNode: (id) => set((s) => {
    // If the clicked node has execution output, pin it in the Output tab too.
    // This lets you click any Processor/Table/Chart/Stop to see its output,
    // in addition to selecting from the log.
    const hasOutput = id ? !!s.execState[id] : false
    return {
      selectedNodeId: id,
      sidebarTab: id && s.sidebarTab !== 'output' ? 'properties' : s.sidebarTab,
      sidebarVisible: id ? true : s.sidebarVisible,
      // Pin output if the node has state; otherwise leave current pin
      pinnedOutputNodeId: hasOutput ? id : s.pinnedOutputNodeId,
    }
  }),

  setSidebarTab: (tab) => set({ sidebarTab: tab }),
  setSidebarVisible: (v) => set({ sidebarVisible: v }),
  setSidebarWidth: (w) => set({ sidebarWidth: Math.max(280, Math.min(1200, w)) }),

  inspectNode: (nodeId) => set({
    pinnedOutputNodeId: nodeId,
    sidebarTab: 'output',
    sidebarVisible: true,
  }),
}))

// Whatever changed the flows (a panel, the canvas, a menu), the server hears of it
/** A list this person's role doesn't include is empty for them. */
function notAllowed(e: unknown): never[] {
  if (/^API 403/.test(String((e as Error)?.message))) return []
  throw e
}

useStore.subscribe((s, prev) => { if (s.activeProject !== prev.activeProject) touchLive() })
