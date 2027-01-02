/** What others are doing on the canvas: an outline and a label on each node an
 *  agent or another person has locked, with a way to take it back. */
import { ViewportPortal, useNodes } from '@xyflow/react'
import { Bot, LockOpen, UserRound } from 'lucide-react'
import { forceUnlock, useLive } from '@/live/live'

export const agentName = (by: string) => by.replace(/^(agent|user):/, '')

export function LockOverlay({ flowId }: { flowId: string }) {
  const locks = useLive((s) => s.locks), edit = useLive((s) => s.access.edit)
  const nodes = useNodes()
  const here = Object.values(locks).filter((l) => l.flowId === flowId)
  if (!here.length) return null
  return (
    <ViewportPortal>
      {here.map((l) => {
        const n = nodes.find((x) => x.id === l.nodeId)
        if (!n) return null
        const w = n.measured?.width ?? 200, h = n.measured?.height ?? 80
        return (
          <div key={l.nodeId} data-testid="agent-lock" className="absolute pointer-events-none"
               style={{ transform: `translate(${n.position.x - 6}px, ${n.position.y - 6}px)`, width: w + 12, height: h + 12, zIndex: 1000 }}>
            <div className="absolute inset-0 rounded-xl border-2 border-violet-400 animate-pulse" />
            <div className="absolute left-0 -top-6 flex items-center gap-1 rounded-md bg-violet-600 text-white text-[10px] font-medium pl-1.5 pr-1 py-0.5 whitespace-nowrap pointer-events-auto nodrag nopan">
              {l.by.startsWith('agent:') ? <Bot size={11} /> : <UserRound size={11} />} {agentName(l.by)} is editing
              {edit && <button className="ml-1 rounded hover:bg-white/20 p-0.5" title="Take this node over"
                      onClick={(e) => { e.stopPropagation(); forceUnlock(l) }}><LockOpen size={10} /></button>}
            </div>
          </div>
        )
      })}
    </ViewportPortal>
  )
}
