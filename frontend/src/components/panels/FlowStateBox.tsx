import { useCallback, useEffect, useState } from 'react'
import { RotateCcw, X } from 'lucide-react'
import { useStore } from '@/store'
import { api, errorMessage } from '@/utils/api'

/** Trigger panel → what this flow keeps between runs (set_state in node code),
 *  e.g. an incremental load's watermark, with a way to reset it. */
export function FlowStateBox() {
  const { activeProject, activeFlowId, running } = useStore()
  const [rows, setRows] = useState<{ key: string; value: unknown; updated_at: string }[] | null>(null)
  const [error, setError] = useState<string | null>(null)

  const load = useCallback(async () => {
    if (!activeProject || !activeFlowId) return
    try { setRows((await api.execute.state(activeProject.id, activeFlowId)).state); setError(null) }
    catch (e) { setError(errorMessage(e)) }
  }, [activeProject, activeFlowId])
  useEffect(() => { if (!running) load() }, [load, running])          // refresh after each run

  const clear = async (key?: string) => {
    if (!activeProject || !activeFlowId) return
    const what = key ? `"${key}"` : 'every saved value'
    if (!window.confirm(`Forget ${what}? The next run starts from its defaults (an incremental load reloads from the start).`)) return
    try { await api.execute.clearState(activeProject.id, activeFlowId, key); load() } catch (e) { setError(errorMessage(e)) }
  }

  if (!rows?.length && !error) return null
  const show = (v: unknown) => {
    if (v && typeof v === 'object' && !Array.isArray(v)) {
      const o = v as Record<string, unknown>
      const tag = ['$datetime', '$date', '$decimal'].find((k) => k in o)
      if (tag) return String(o[tag])
    }
    return JSON.stringify(v)
  }
  return (
    <div className="rounded-lg border border-canvas-border p-3 space-y-2">
      <div className="flex items-center gap-2">
        <span className="text-xs font-medium text-slate-300 flex-1">Saved state</span>
        {rows && rows.length > 1 && (
          <button className="btn-ghost text-[11px]" onClick={() => clear()} title="Forget every saved value">
            <RotateCcw size={11} /> Reset all
          </button>
        )}
      </div>
      <p className="text-[11px] text-muted">Kept by set_state() in this flow's nodes; saved only by runs that succeed.</p>
      {error && <p className="text-[11px] text-status-error">{error}</p>}
      {rows?.map((r) => (
        <div key={r.key} className="flex items-center gap-2 text-xs">
          <span className="font-mono text-slate-300">{r.key}</span>
          <span className="font-mono text-muted truncate flex-1" title={show(r.value)}>{show(r.value)}</span>
          <button className="btn-ghost p-0.5" onClick={() => clear(r.key)} title={`Forget ${r.key}`}><X size={11} /></button>
        </div>
      ))}
    </div>
  )
}
