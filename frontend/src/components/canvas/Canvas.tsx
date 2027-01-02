import { useCallback, useMemo, useEffect, useState, useRef } from 'react'
import {
  ReactFlow, Background, Controls, MiniMap, BackgroundVariant,
  addEdge, useNodesState, useEdgesState, useReactFlow, ReactFlowProvider,
  type Connection, type Node, type Edge, type OnNodesChange, type OnEdgesChange,
} from '@xyflow/react'

import { TriggerNode }   from '@/components/nodes/TriggerNode'
import { ProcessorNode } from '@/components/nodes/ProcessorNode'
import { StopNode, TableOutNode, ChartOutNode, ProfileNode } from '@/components/nodes/OutputNodes'
import { ExploreNode, ReportNode } from '@/components/nodes/ReportNodes'
import { AnnotationNode } from '@/components/nodes/AnnotationNode'
import { AiStartNode, AiStepNode, AiEndNode } from '@/components/nodes/AiNotes'
import { RouterNode } from '@/components/nodes/RouterNode'
import { FlowEdge }      from './FlowEdge'
import { fromSaved, savedNodes } from './saved'
import { LockOverlay }   from './LockOverlay'
import { ContextMenu }   from './ContextMenu'
import { useStore, registerCanvasCallbacks, unregisterCanvasCallbacks } from '@/store'
import { useTheme } from '@/hooks/useTheme'
import { useLive } from '@/live/live'
import { lastInput } from '@/live/inputs'

const NODE_TYPES = {
  trigger:   TriggerNode,
  processor: ProcessorNode,
  stop:      StopNode,
  table_out: TableOutNode,
  chart_out: ChartOutNode,
  explore_out: ExploreNode,
  report_out: ReportNode,
  annotation: AnnotationNode,
  profile_out: ProfileNode,
  ai_start: AiStartNode,
  ai_step: AiStepNode,
  ai_end: AiEndNode,
  router: RouterNode,
}
const EDGE_TYPES = { default: FlowEdge }

const NODE_DEFAULTS: Record<string, object> = {
  trigger:   { label: 'Start', run_mode: 'manual', cron: '', timezone: 'UTC' },
  processor: { label: 'Processor', code: '' },
  stop:      { label: 'Stop', mode: 'hard' },
  table_out: { label: 'Table View' },
  chart_out: { label: 'Chart View', code: '' },
  explore_out: { label: 'Explore' },
  report_out:  { label: 'Report', report_name: '', code: '' },
  annotation: { text: 'Note', color: 'slate', fontSize: 14 },
  profile_out: { label: 'Profile', top_n: 5, hist_bins: 10 },
  ai_start: { label: 'Source', source_mode: 'sql' },
  ai_step:  { label: 'Transform', logic: '' },
  ai_end:   { label: 'Load', target_mode: 'db', write_mode: 'replace' },
  router:   { label: 'Router', branches: [{ label: 'match', expr: 'len(df) > 0' }], default_label: 'else' },
}

interface CanvasInnerProps { flowId: string }

function CanvasInner({ flowId }: CanvasInnerProps) {
  const theme = useTheme()
  const edit = useLive((s) => s.access.edit)
  const { activeProject, updateFlowCanvas, setSelectedNode } = useStore()
  const { screenToFlowPosition, fitView, getNodesBounds, getViewport } = useReactFlow()

  // Watching an agent build: bring its new nodes into view, unless the person
  // has moved the view themselves or is working on a node
  const agentNode = useLive((s) => s.agentNode)
  const userMoved = useRef(false)
  const paneRef = useRef<HTMLDivElement>(null)
  useEffect(() => {
    if (!agentNode || agentNode.flowId !== flowId) return
    const t = setTimeout(() => {                     // once React Flow has measured it
      if (userMoved.current || useStore.getState().selectedNodeId || !paneRef.current) return
      const b = getNodesBounds([agentNode.nodeId]), v = getViewport(), r = paneRef.current.getBoundingClientRect()
      const x = b.x * v.zoom + v.x, y = b.y * v.zoom + v.y
      if (x < 0 || y < 0 || x + b.width * v.zoom > r.width || y + b.height * v.zoom > r.height)
        fitView({ duration: 300, padding: 0.2, maxZoom: 1.2 })
    }, 120)
    return () => clearTimeout(t)
  }, [agentNode, flowId, fitView, getNodesBounds, getViewport])

  const [contextMenu, setContextMenu] = useState<{
    nodeId: string; nodeType: string; x: number; y: number
  } | null>(null)

  const flow = activeProject?.flows.find((f) => f.id === flowId)
  const initialNodes = useMemo(() => ((flow?.nodes ?? []) as any[]).map(fromSaved), [flowId])
  const initialEdges = useMemo(() => (flow?.edges ?? []) as Edge[], [flowId])

  const [nodes, setNodes, onNodesChange] = useNodesState(initialNodes)
  const [edges, setEdges, onEdgesChange] = useEdgesState(initialEdges)

  // Keep refs so the get callbacks always return the latest value
  const nodesRef = useRef(nodes)
  const edgesRef = useRef(edges)
  useEffect(() => { nodesRef.current = nodes }, [nodes])
  useEffect(() => { edgesRef.current = edges }, [edges])

  // Register all four canvas callbacks so the store can:
  //  - push node data changes (updateNodeData, toggleStopMode)
  //  - add/remove nodes (addNodeToCanvas, removeNodesFromCanvas, duplicateNode)
  //  - add/remove edges (addEdgesToCanvas)
  //  - read current state before running (runFlow syncs RF → store)
  useEffect(() => {
    // The refs change at once, not at the next render: live sync reads them
    // right after applying someone else's change, and must not see the old state
    registerCanvasCallbacks(
      (update) => { nodesRef.current = update(nodesRef.current); setNodes(update) },
      (update) => { edgesRef.current = update(edgesRef.current); setEdges(update) },
      () => savedNodes(nodesRef.current),
      () => edgesRef.current,
    )
    return () => unregisterCanvasCallbacks()
  }, [setNodes, setEdges])

  // Persist canvas on every RF change (move, delete, select, etc.)
  const handleNodesChange = useCallback<OnNodesChange>((changes) => {
    onNodesChange(changes)
    setTimeout(() => {
      setNodes((current) => {
        updateFlowCanvas(flowId, savedNodes(current), edgesRef.current)
        return current
      })
    }, 0)
  }, [onNodesChange, flowId, updateFlowCanvas, setNodes])

  const handleEdgesChange = useCallback<OnEdgesChange>((changes) => {
    onEdgesChange(changes)
    setTimeout(() => {
      setEdges((current) => {
        updateFlowCanvas(flowId, savedNodes(nodesRef.current), current)
        return current
      })
    }, 0)
  }, [onEdgesChange, flowId, updateFlowCanvas, setEdges])

  const onConnect = useCallback((c: Connection) => {
    setEdges((prev) => {
      const newEdges = addEdge({ ...c, type: 'default', data: lastInput(prev, c.target) }, prev)
      updateFlowCanvas(flowId, savedNodes(nodesRef.current), newEdges)
      return newEdges
    })
  }, [flowId, setEdges, updateFlowCanvas])

  const onDrop = useCallback((event: React.DragEvent) => {
    event.preventDefault()
    if (!useLive.getState().access.edit) return
    const nodeType = event.dataTransfer.getData('application/fs-node-type')
    if (!nodeType) return
    const position = screenToFlowPosition({ x: event.clientX, y: event.clientY })
    const isAnnotation = nodeType === 'annotation'
    // If dragged from the Custom section, pre-fill code/engine/label
    let customData = {}
    const customRaw = event.dataTransfer.getData('application/fs-custom-processor')
    if (customRaw) {
      try { customData = JSON.parse(customRaw) } catch {}
    }
    const newNode: Node = {
      id: crypto.randomUUID(),
      type: nodeType,
      position,
      data: { ...(NODE_DEFAULTS[nodeType] ?? {}), ...customData },
      // Annotations render behind functional nodes and start with a usable size
      ...(isAnnotation
        ? { zIndex: -1, width: 220, height: 90 }
        : {}),
    }
    setNodes((prev) => {
      const newNodes = [...prev, newNode]
      updateFlowCanvas(flowId, savedNodes(newNodes), edgesRef.current)
      return newNodes
    })
  }, [flowId, setNodes, updateFlowCanvas, screenToFlowPosition])

  const onDragOver = useCallback((e: React.DragEvent) => {
    e.preventDefault()
    e.dataTransfer.dropEffect = 'copy'
  }, [])

  const onNodeContextMenu = useCallback((e: React.MouseEvent, node: Node) => {
    e.preventDefault()
    e.stopPropagation()
    setContextMenu({ nodeId: node.id, nodeType: node.type ?? 'processor', x: e.clientX, y: e.clientY })
  }, [])

  return (
    <>
      {contextMenu && (
        <ContextMenu
          nodeId={contextMenu.nodeId}
          nodeType={contextMenu.nodeType}
          x={contextMenu.x}
          y={contextMenu.y}
          onClose={() => setContextMenu(null)}
        />
      )}
      <ReactFlow
        ref={paneRef}
        onMoveStart={(e) => { if (e) userMoved.current = true }}      // null: moved by the app
        nodes={nodes}
        edges={edges}
        nodeTypes={NODE_TYPES}
        edgeTypes={EDGE_TYPES}
        onNodesChange={handleNodesChange}
        onEdgesChange={handleEdgesChange}
        onConnect={onConnect}
        onPaneClick={() => { setSelectedNode(null); setContextMenu(null) }}
        onNodeClick={(_, n) => setSelectedNode(n.id)}
        onNodeContextMenu={onNodeContextMenu}
        onPaneContextMenu={(e) => e.preventDefault()}
        onDrop={onDrop}
        onDragOver={onDragOver}
        fitView
        deleteKeyCode={edit ? 'Delete' : null}
        nodesDraggable={edit}
        nodesConnectable={edit}
        proOptions={{ hideAttribution: true }}
        forceColorMode={theme}
        className="bg-canvas-bg"
      >
        <LockOverlay flowId={flowId} />
        <Background variant={BackgroundVariant.Dots} gap={28} size={1} />
        <Controls showInteractive={edit} className="!bg-surface !border-canvas-border" />
        <MiniMap
          nodeColor={(n) => ({
            trigger:   '#0ea5e9', processor: '#34d399',
            stop:      '#fb923c', table_out: '#818cf8', chart_out: '#e879f9',
            explore_out: '#2dd4bf', report_out: '#f472b6',
            annotation: '#475569', profile_out: '#22d3ee',
            ai_start: '#8b5cf6', ai_step: '#8b5cf6', ai_end: '#8b5cf6', router: '#f59e0b',
          }[n.type ?? ''] ?? '#2d3a52')}
          className="!bg-surface !border-canvas-border"
        />
      </ReactFlow>
    </>
  )
}

interface CanvasProps { flowId: string }
export function Canvas({ flowId }: CanvasProps) {
  return (
    <ReactFlowProvider>
      <CanvasInner flowId={flowId} />
    </ReactFlowProvider>
  )
}
