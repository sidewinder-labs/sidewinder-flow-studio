/**
 * Shown when an explicit save (Save, Ctrl+S) would leave persisted tables or
 * reports behind: Persist turned off, a table or report name changed, a node
 * renamed whose name came from its label, or a persisted or Report node
 * deleted. Offers to drop them, unticked by default; the backend only offers
 * what nothing else writes. Saves from elsewhere (before a run, Explore) keep
 * them, and they show as orphaned in Meta → Persisted / Meta → Reports.
 */
import { useEffect, useState } from 'react'
import { Database } from 'lucide-react'
import type { LeftBehindReport, LeftBehindTable } from '@/utils/api'

type Answer = { tables: string[]; reports: string[] }
type Ask = { tables: LeftBehindTable[]; reports: LeftBehindReport[]; resolve: (drop: Answer | null) => void }
let listener: ((a: Ask | null) => void) | null = null

/** What to drop (possibly nothing), or null to cancel the save. */
export function askLeftBehind(tables: LeftBehindTable[], reports: LeftBehindReport[] = []): Promise<Answer | null> {
  if (!listener) return Promise.resolve({ tables: [], reports: [] })     // no dialog mounted: keep them
  return new Promise((resolve) => listener!({ tables, reports, resolve }))
}

function List({ items }: { items: { name: string; nodes: string[] }[] }) {
  return (
    <ul className="space-y-1">
      {items.map((t) => (
        <li key={t.name}><span className="font-mono text-slate-200">{t.name}</span>
          <span className="text-subtle"> · was written by {t.nodes.join(', ')}</span></li>
      ))}
    </ul>
  )
}

export function LeftBehindDialog() {
  const [ask, setAsk] = useState<Ask | null>(null)
  const [dropTables, setDropTables] = useState(false)
  const [dropReports, setDropReports] = useState(false)
  useEffect(() => {
    listener = (a) => { setDropTables(false); setDropReports(false); setAsk(a) }
    return () => { listener = null }
  }, [])
  useEffect(() => {
    if (!ask) return
    const k = (e: KeyboardEvent) => { if (e.key === 'Escape') finish(null) }
    window.addEventListener('keydown', k)
    return () => window.removeEventListener('keydown', k)
  })
  if (!ask) return null
  const finish = (answer: Answer | null) => { ask.resolve(answer); setAsk(null) }
  const nT = ask.tables.length, nR = ask.reports.length
  const what = [nT ? (nT === 1 ? 'A persisted table' : 'Persisted tables') : '',
                nR ? (nT ? (nR === 1 ? 'a report' : 'reports') : (nR === 1 ? 'A report' : 'Reports')) : '']
    .filter(Boolean).join(' and ')
  const one = nT + nR === 1

  return (
    <div className="fixed inset-0 z-[9998] bg-black/60 flex items-center justify-center p-4"
         onMouseDown={(e) => e.target === e.currentTarget && finish(null)}>
      <div className="w-full max-w-md bg-surface-raised border border-canvas-border rounded-2xl shadow-node p-6 space-y-4 text-xs">
        <div className="flex items-start gap-3">
          <div className="w-9 h-9 rounded-xl bg-amber-900/40 flex items-center justify-center shrink-0">
            <Database size={16} className="text-amber-300" />
          </div>
          <div>
            <h2 className="text-base font-semibold text-slate-100">{what} will be left behind</h2>
            <p className="text-muted mt-1">After this save, no node writes {one ? 'it' : 'them'} any more.</p>
          </div>
        </div>
        {nT > 0 && <>
          <List items={ask.tables.map((t) => ({ name: t.table, nodes: t.nodes }))} />
          <label className="flex items-center gap-2 text-slate-300">
            <input type="checkbox" checked={dropTables} onChange={(e) => setDropTables(e.target.checked)} />
            Also drop the persisted {nT === 1 ? 'table' : 'tables'}
          </label>
        </>}
        {nR > 0 && <>
          <List items={ask.reports.map((r) => ({ name: r.report, nodes: r.nodes }))} />
          <label className="flex items-center gap-2 text-slate-300">
            <input type="checkbox" checked={dropReports} onChange={(e) => setDropReports(e.target.checked)} />
            Also delete the {nR === 1 ? 'report' : 'reports'} from the report viewer
          </label>
        </>}
        {(!dropTables || !dropReports) && <p className="text-subtle">What you keep shows as orphaned in
          {nT && nR ? ' Meta → Persisted and Meta → Reports' : nT ? ' Meta → Persisted' : ' Meta → Reports'}, where
          you can drop it later.</p>}
        <div className="flex justify-end gap-2">
          <button className="btn-ghost" onClick={() => finish(null)}>Cancel</button>
          <button className="btn-pri" autoFocus onClick={() => finish({
            tables: dropTables ? ask.tables.map((t) => t.table) : [],
            reports: dropReports ? ask.reports.map((r) => r.report) : [],
          })}>Save</button>
        </div>
      </div>
    </div>
  )
}
