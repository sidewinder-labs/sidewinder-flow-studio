/** Above a node's properties: an agent is editing it, or this tab has an edit
 *  that couldn't be applied. The edit stays until the person chooses. */
import { Bot, TriangleAlert, UserRound } from 'lucide-react'
import { agentName } from '@/components/canvas/LockOverlay'
import { forceUnlock, isMe, keepMine, takeTheirs, useLive } from '@/live/live'
import { nodeKey } from '@/live/liveCore'

const who = (by: string) => (by.startsWith('agent:') ? agentName(by) : isMe(by) ? 'another tab' : by.startsWith('user:') ? by.slice(5) : 'someone else')

export function NodeLiveBanner({ flowId, nodeId }: { flowId: string; nodeId: string }) {
  const key = nodeKey(flowId, nodeId)
  const hold = useLive((s) => s.holds[key]), lock = useLive((s) => s.locks[key]), edit = useLive((s) => s.access.edit)
  if (hold) return (
    <div role="alert" className="m-3 mb-0 rounded-lg border border-amber-500/40 bg-amber-950/30 p-2.5 text-xs text-amber-100 space-y-2">
      <div className="flex gap-2">
        <TriangleAlert size={14} className="shrink-0 mt-0.5 text-amber-400" />
        <span>{hold.reason === 'locked'
          ? <><b>{who(hold.by)}</b> is editing this node, so your change isn't applied yet. It's kept here and will be applied when they're done.</>
          : <>This node was changed by <b>{who(hold.by)}</b> while you were editing it. Your version is shown here and isn't applied.</>}</span>
      </div>
      <div className="flex gap-2 pl-5">
        <button className="btn-pri text-xs py-1" onClick={() => keepMine(hold)}>
          {hold.reason === 'locked' ? 'Take over and apply mine' : 'Keep mine'}</button>
        <button className="btn-ghost text-xs py-1 border border-canvas-border" onClick={() => takeTheirs(hold)}>
          {hold.reason === 'locked' ? 'Drop my change' : 'Use theirs'}</button>
      </div>
    </div>
  )
  if (lock) return (
    <div className="m-3 mb-0 flex items-center gap-2 rounded-lg border border-violet-500/40 bg-violet-950/30 p-2 text-xs text-violet-100">
      {lock.by.startsWith('agent:') ? <Bot size={14} className="shrink-0 text-violet-300" /> : <UserRound size={14} className="shrink-0 text-violet-300" />}
      <span className="flex-1"><b>{who(lock.by)}</b> is editing this node.</span>
      {edit && <button className="btn-ghost text-xs py-0.5 border border-canvas-border" onClick={() => forceUnlock(lock)}>Unlock</button>}
    </div>
  )
  return null
}
