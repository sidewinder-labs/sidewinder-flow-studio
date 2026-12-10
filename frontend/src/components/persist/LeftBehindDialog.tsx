/**
 * Shown when an explicit save (Save, Ctrl+S) would leave persisted tables
 * behind: Persist turned off, a table name changed, a node renamed whose
 * table came from its label, or a persisted node deleted. Offers to drop them,
 * unticked by default; the backend only offers tables nothing else writes.
 * Saves from elsewhere (before a run, Explore) keep the tables, which then
 * show as orphaned in Meta → Persisted data.
 */
import { useEffect, useState } from 'react'
import { Database } from 'lucide-react'
import type { LeftBehindTable } from '@/utils/api'

type Ask = { tables: LeftBehindTable[]; resolve: (drop: string[] | null) => void }
let listener: ((a: Ask | null) => void) | null = null

/** The tables to drop (possibly none), or null to cancel the save. */
export function askLeftBehind(tables: LeftBehindTable[]): Promise<string[] | null> {
  if (!listener) return Promise.resolve([])            // no dialog mounted: keep them
  return new Promise((resolve) => listener!({ tables, resolve }))
}

export function LeftBehindDialog() {
  const [ask, setAsk] = useState<Ask | null>(null)
  const [drop, setDrop] = useState(false)
  useEffect(() => {
    listener = (a) => { setDrop(false); setAsk(a) }
    return () => { listener = null }
  }, [])
  useEffect(() => {
    if (!ask) return
    const k = (e: KeyboardEvent) => { if (e.key === 'Escape') finish(null) }
    window.addEventListener('keydown', k)
    return () => window.removeEventListener('keydown', k)
  })
  if (!ask) return null
  const finish = (answer: string[] | null) => { ask.resolve(answer); setAsk(null) }
  const one = ask.tables.length === 1

  return (
    <div className="fixed inset-0 z-[9998] bg-black/60 flex items-center justify-center p-4"
         onMouseDown={(e) => e.target === e.currentTarget && finish(null)}>
      <div className="w-full max-w-md bg-surface-raised border border-canvas-border rounded-2xl shadow-node p-6 space-y-4 text-xs">
        <div className="flex items-start gap-3">
          <div className="w-9 h-9 rounded-xl bg-amber-900/40 flex items-center justify-center shrink-0">
            <Database size={16} className="text-amber-300" />
          </div>
          <div>
            <h2 className="text-base font-semibold text-slate-100">{one ? 'A persisted table' : 'Persisted tables'} will be left behind</h2>
            <p className="text-muted mt-1">After this save, no node writes {one ? 'it' : 'them'} any more.</p>
          </div>
        </div>
        <ul className="space-y-1">
          {ask.tables.map((t) => (
            <li key={t.table}><span className="font-mono text-slate-200">{t.table}</span>
              <span className="text-subtle"> · was written by {t.nodes.join(', ')}</span></li>
          ))}
        </ul>
        <label className="flex items-center gap-2 text-slate-300">
          <input type="checkbox" checked={drop} onChange={(e) => setDrop(e.target.checked)} />
          Also drop the persisted {one ? 'table' : 'tables'}
        </label>
        {!drop && <p className="text-subtle">Kept tables show as orphaned in Meta → Persisted, where you can drop them later.</p>}
        <div className="flex justify-end gap-2">
          <button className="btn-ghost" onClick={() => finish(null)}>Cancel</button>
          <button className="btn-pri" autoFocus onClick={() => finish(drop ? ask.tables.map((t) => t.table) : [])}>Save</button>
        </div>
      </div>
    </div>
  )
}
