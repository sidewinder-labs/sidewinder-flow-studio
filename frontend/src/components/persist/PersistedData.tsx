/**
 * Meta → Persisted data: the local persisted tables (right-click → Persist,
 * target "local"), who writes each one, orphans nothing writes any more,
 * dropping them, and compacting the file to give the space back.
 * Tables persisted to a database connection are the user's and aren't shown.
 */
import { useCan } from '@/components/auth/useCan'
import { useEffect, useMemo, useState } from 'react'
import { AlertTriangle, Archive, RefreshCw, Trash2 } from 'lucide-react'
import { api, type PersistedData, type PersistedTable, type PersistWriter } from '@/utils/api'
import { Modal, errText } from '@/components/library/parts'
import { useStore } from '@/store'

export const bytes = (n: number) =>
  n >= 2 ** 30 ? `${(n / 2 ** 30).toFixed(1)} GB`
  : n >= 2 ** 20 ? `${(n / 2 ** 20).toFixed(1)} MB`
  : n > 0 ? `${Math.max(1, Math.round(n / 1024))} KB` : '—'

const when = (t: number | null) => (t ? new Date(t * 1000).toLocaleString() : 'unknown')

/** The Meta tab: a summary, and the page itself in a wide dialog. */
export function PersistedDataPanel() {
  const [data, setData] = useState<PersistedData | null>(null)
  const [open, setOpen] = useState(false)
  const load = () => api.persist.tables().then(setData).catch(() => setData(null))
  useEffect(() => { load() }, [open])
  const orphans = data?.tables.filter((t) => t.orphaned).length ?? 0

  return (
    <div className="space-y-2">
      <p className="text-xs text-muted">Tables saved by Persist (target <span className="text-slate-300">local</span>),
        for Resume from persisted and Explore.</p>
      {data && (
        <div className="rounded-lg border border-canvas-border p-2 text-xs space-y-1">
          <div className="text-slate-200">{data.tables.length} {data.tables.length === 1 ? 'table' : 'tables'} · {bytes(data.file_bytes)} on disk</div>
          {orphans > 0 && <div className="text-amber-300">{orphans} orphaned: nothing writes {orphans === 1 ? 'it' : 'them'} any more</div>}
          {data.reclaimable_bytes > 2 ** 20 && <div className="text-subtle">About {bytes(data.reclaimable_bytes)} can be reclaimed by compacting</div>}
        </div>
      )}
      <button className="btn-ghost border border-canvas-border w-full text-xs" onClick={() => setOpen(true)}>Open persisted data</button>
      {open && <Modal title="Persisted data" wide onClose={() => setOpen(false)}>
        <PersistedDataPage onNavigate={() => setOpen(false)} />
      </Modal>}
    </div>
  )
}

function Writers({ writers, onOpen }: { writers: PersistWriter[]; onOpen: (w: PersistWriter) => void }) {
  if (!writers.length) return <span className="px-1.5 py-0.5 rounded bg-amber-500/15 text-amber-300 text-[10px] font-medium">Orphaned</span>
  return (
    <div className="space-y-0.5">
      {writers.map((w) => (
        <button key={`${w.project_id}/${w.flow_id}/${w.node_id}`} className="block text-left text-accent hover:underline truncate max-w-[22rem]"
                title={`${w.project} › ${w.flow} › ${w.label}`} onClick={() => onOpen(w)}>
          <span className="text-subtle">{w.project} › </span>{w.flow} › {w.label}
        </button>
      ))}
    </div>
  )
}

export function PersistedDataPage({ onNavigate }: { onNavigate?: () => void }) {
  const can = useCan()
  const { activeProject, openProject, setActiveFlow, setSelectedNode } = useStore()
  const [data, setData] = useState<PersistedData | null>(null)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [onlyOrphans, setOnlyOrphans] = useState(false)
  const [picked, setPicked] = useState<Set<string>>(new Set())
  const [confirm, setConfirm] = useState<'drop' | 'compact' | null>(null)
  const [busy, setBusy] = useState(false)

  const load = async () => {
    try { setData(await api.persist.tables()); setError('') } catch (e) { setError(errText(e)) }
  }
  useEffect(() => { load() }, [])

  const shown = useMemo(() => (data?.tables ?? []).filter((t) => !onlyOrphans || t.orphaned), [data, onlyOrphans])
  const chosen = (data?.tables ?? []).filter((t) => picked.has(t.name))
  const toggle = (name: string) => setPicked((s) => { const n = new Set(s); n.has(name) ? n.delete(name) : n.add(name); return n })
  const allShown = shown.length > 0 && shown.every((t) => picked.has(t.name))

  const openWriter = async (w: PersistWriter) => {
    if (activeProject?.id !== w.project_id) await openProject(w.project_id)
    setActiveFlow(w.flow_id)
    setSelectedNode(w.node_id)
    onNavigate?.()
  }

  const drop = async () => {
    setBusy(true)
    try {
      const r = await api.persist.drop(chosen.map((t) => t.name))
      setNotice([r.dropped.length ? `Dropped ${r.dropped.join(', ')}.` : '',
                 ...r.refused.map((x) => `${x.table}: ${x.reason}`)].filter(Boolean).join(' '))
      setPicked(new Set())
      await load()
    } catch (e) { setError(errText(e)) }
    setBusy(false); setConfirm(null)
  }

  const compact = async () => {
    setBusy(true)
    try {
      const r = await api.persist.compact()
      setNotice(`Compacted: ${bytes(r.before_bytes)} → ${bytes(r.after_bytes)}.`)
      await load()
    } catch (e) { setError(errText(e)) }
    setBusy(false); setConfirm(null)
  }

  if (!data) return error ? <p className="text-xs text-red-300">{error}</p> : <p className="text-xs text-muted">Loading…</p>

  if (data.tables.length === 0) return (
    <div className="text-sm text-muted space-y-2 max-w-xl">
      <p>Nothing has been persisted yet.</p>
      <p className="text-xs">Right-click a node and choose <span className="text-slate-300">Persist</span> to save its output
        here on every run. <span className="text-slate-300">Resume from persisted</span> can then start a flow from that
        node without running what comes before it.</p>
    </div>
  )

  return (
    <div className="space-y-3 text-xs">
      <div className="flex flex-wrap items-center gap-3">
        <div className="text-slate-300">
          {bytes(data.file_bytes)} on disk
          {data.reclaimable_bytes > 0 && <span className="text-subtle"> · about {bytes(data.reclaimable_bytes)} reclaimable</span>}
        </div>
        <label className="flex items-center gap-1.5 text-muted">
          <input type="checkbox" checked={onlyOrphans} onChange={(e) => setOnlyOrphans(e.target.checked)} /> Orphaned only
        </label>
        <div className="flex-1" />
        <button className="btn-ghost" onClick={load} title="Refresh"><RefreshCw size={12} /></button>
        {can('projects.edit') && <button className="btn-ghost border border-canvas-border flex items-center gap-1.5" disabled={!chosen.length || busy}
                onClick={() => setConfirm('drop')}><Trash2 size={12} /> Drop{chosen.length ? ` (${chosen.length})` : ''}</button>}
        {can('settings.admin') && <button className="btn-ghost border border-canvas-border flex items-center gap-1.5" disabled={busy}
                title="Copy the data into a fresh file, which gives back the space of dropped tables"
                onClick={() => setConfirm('compact')}><Archive size={12} /> Compact</button>}
      </div>
      {notice && <div className="rounded bg-surface p-2 text-slate-300">{notice}</div>}
      {error && <div className="rounded bg-red-950/30 p-2 text-red-300">{error}</div>}

      <table className="w-full">
        <thead className="text-left text-subtle">
          <tr className="border-b border-canvas-border">
            <th className="py-1.5 w-6"><input type="checkbox" checked={allShown}
              onChange={() => setPicked(allShown ? new Set() : new Set(shown.map((t) => t.name)))} /></th>
            <th>Table</th><th className="text-right">Rows</th>
            <th className="text-right" title="An estimate: the storage blocks the table occupies">Size (est.)</th>
            <th className="pl-4">Last written</th><th>Written by</th>
          </tr>
        </thead>
        <tbody>
          {shown.map((t: PersistedTable) => (
            <tr key={t.name} className="border-b border-canvas-border/50 align-top">
              <td className="py-1.5"><input type="checkbox" checked={picked.has(t.name)} onChange={() => toggle(t.name)} /></td>
              <td className="py-1.5 font-mono text-slate-200">{t.name}<div className="text-subtle font-sans">{t.columns} columns</div></td>
              <td className="py-1.5 text-right tabular-nums">{t.rows.toLocaleString()}</td>
              <td className="py-1.5 text-right tabular-nums">{bytes(t.size_bytes)}</td>
              <td className="py-1.5 pl-4 text-muted">{when(t.written_at)}</td>
              <td className="py-1.5"><Writers writers={t.writers} onOpen={openWriter} /></td>
            </tr>
          ))}
        </tbody>
      </table>
      <p className="text-subtle">Dropping or replacing a table frees its space for new data, but the file keeps its size
        until you compact it.</p>

      {confirm === 'drop' && (
        <Modal title={`Drop ${chosen.length === 1 ? 'this table' : `${chosen.length} tables`}?`} onClose={() => !busy && setConfirm(null)}>
          <div className="space-y-3 text-xs">
            <ul className="space-y-1">
              {chosen.map((t) => (
                <li key={t.name}>
                  <span className="font-mono text-slate-200">{t.name}</span>
                  <span className="text-subtle"> · {t.rows.toLocaleString()} rows</span>
                  {!t.orphaned && <div className="text-amber-300 flex items-center gap-1">
                    <AlertTriangle size={11} /> {t.writers.map((w) => w.label).join(', ')} will recreate it on {t.writers.length === 1 ? 'its' : 'their'} next run.
                  </div>}
                </li>
              ))}
            </ul>
            <p className="text-muted">Resume from persisted can't start from a dropped table until it's written again.</p>
            <div className="flex justify-end gap-2">
              <button className="btn-ghost" onClick={() => setConfirm(null)} disabled={busy}>Cancel</button>
              <button className="btn-danger" onClick={drop} disabled={busy}>Drop</button>
            </div>
          </div>
        </Modal>
      )}
      {confirm === 'compact' && (
        <Modal title="Compact persisted data?" onClose={() => !busy && setConfirm(null)}>
          <div className="space-y-3 text-xs">
            <p className="text-slate-300">SFS copies the persisted data into a fresh file and swaps it in, which gives back
              {data.reclaimable_bytes > 0 ? ` about ${bytes(data.reclaimable_bytes)}` : ' the space of dropped tables'}.</p>
            <p className="text-muted">It needs about {bytes(data.used_bytes)} of free disk space while it works. A run that
              comes to persist meanwhile waits until it's done; compacting can't start while a flow is running.</p>
            <div className="flex justify-end gap-2">
              <button className="btn-ghost" onClick={() => setConfirm(null)} disabled={busy}>Cancel</button>
              <button className="btn-pri" onClick={compact} disabled={busy}>{busy ? 'Compacting…' : 'Compact'}</button>
            </div>
          </div>
        </Modal>
      )}
    </div>
  )
}
