/**
 * Meta → Reports: every report published to the report viewer, who publishes
 * it, orphans nothing publishes any more, reports two nodes overwrite, stale
 * ones, folders and descriptions as the viewer shows them, dropping, and
 * compacting the file. See app.services.report_service.
 */
import { useCan } from '@/components/auth/useCan'
import { useEffect, useMemo, useState } from 'react'
import { AlertTriangle, Archive, ExternalLink, Pencil, RefreshCw, Trash2 } from 'lucide-react'
import { api, type ReportItem, type ReportWriter, type ReportsData } from '@/utils/api'
import { Modal, errText } from '@/components/library/parts'
import { bytes } from '@/components/persist/PersistedData'
import { reportLink, useReportViewer } from '@/utils/reports'
import { useStore } from '@/store'

const when = (t: number | null) => (t ? new Date(t * 1000).toLocaleString() : 'unknown')

/** The Meta tab: a summary, and the page itself in a wide dialog. */
export function ReportsDataPanel() {
  const [data, setData] = useState<ReportsData | null>(null)
  const [open, setOpen] = useState(false)
  useEffect(() => { api.reports.list().then(setData).catch(() => setData(null)) }, [open])
  const orphans = data?.reports.filter((r) => r.orphaned).length ?? 0
  const stale = data?.reports.filter((r) => r.stale && !r.orphaned).length ?? 0
  const clashes = data?.reports.filter((r) => r.clash).length ?? 0

  return (
    <div className="space-y-2">
      <p className="text-xs text-muted">Reports Report nodes publish to the report viewer.</p>
      {data && (
        <div className="rounded-lg border border-canvas-border p-2 text-xs space-y-1">
          <div className="text-slate-200">{data.reports.length} {data.reports.length === 1 ? 'report' : 'reports'} · {bytes(data.file_bytes)} on disk</div>
          {orphans > 0 && <div className="text-amber-300">{orphans} orphaned: nothing publishes {orphans === 1 ? 'it' : 'them'} any more</div>}
          {clashes > 0 && <div className="text-amber-300">{clashes} published by two nodes that overwrite each other</div>}
          {stale > 0 && <div className="text-subtle">{stale} not published for {data.stale_days} days</div>}
          {data.reclaimable_bytes > 2 ** 20 && <div className="text-subtle">About {bytes(data.reclaimable_bytes)} can be reclaimed by compacting</div>}
        </div>
      )}
      <button className="btn-ghost border border-canvas-border w-full text-xs" onClick={() => setOpen(true)}>Open reports</button>
      {open && <Modal title="Reports" wide onClose={() => setOpen(false)}>
        <ReportsPage onNavigate={() => setOpen(false)} />
      </Modal>}
    </div>
  )
}

function Badge({ tone, children, title }: { tone: 'amber' | 'grey'; children: React.ReactNode; title?: string }) {
  const cls = tone === 'amber' ? 'bg-amber-500/15 text-amber-300' : 'bg-surface text-muted'
  return <span title={title} className={`px-1.5 py-0.5 rounded text-[10px] font-medium ${cls}`}>{children}</span>
}

function Writers({ writers, onOpen }: { writers: ReportWriter[]; onOpen: (w: ReportWriter) => void }) {
  if (!writers.length) return <Badge tone="amber">Orphaned</Badge>
  return (
    <div className="space-y-0.5">
      {writers.map((w) => (
        <button key={`${w.project_id}/${w.flow_id}/${w.node_id}`} className="block text-left text-accent hover:underline truncate max-w-[20rem]"
                title={`${w.project} › ${w.flow} › ${w.label}`} onClick={() => onOpen(w)}>
          <span className="text-subtle">{w.project} › </span>{w.flow} › {w.label}
        </button>
      ))}
    </div>
  )
}

type Filter = 'all' | 'orphaned' | 'stale' | 'clash'

export function ReportsPage({ onNavigate }: { onNavigate?: () => void }) {
  const can = useCan()
  const { activeProject, openProject, setActiveFlow, setSelectedNode } = useStore()
  const [viewer] = useReportViewer()
  const [data, setData] = useState<ReportsData | null>(null)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [filter, setFilter] = useState<Filter>('all')
  const [text, setText] = useState('')
  const [picked, setPicked] = useState<Set<string>>(new Set())
  const [confirm, setConfirm] = useState<'drop' | 'compact' | null>(null)
  const [editing, setEditing] = useState<ReportItem | null>(null)
  const [busy, setBusy] = useState(false)

  const load = async () => {
    try { setData(await api.reports.list()); setError('') } catch (e) { setError(errText(e)) }
  }
  useEffect(() => { load() }, [])

  const shown = useMemo(() => {
    const t = text.trim().toLowerCase()
    return (data?.reports ?? []).filter((r) =>
      (filter === 'all' || (filter === 'orphaned' && r.orphaned) || (filter === 'stale' && r.stale)
        || (filter === 'clash' && r.clash))
      && (!t || [r.title, r.name, r.folder ?? '', r.description ?? '', ...r.tags].join(' ').toLowerCase().includes(t)))
  }, [data, filter, text])
  const chosen = (data?.reports ?? []).filter((r) => picked.has(r.name))
  const toggle = (name: string) => setPicked((s) => { const n = new Set(s); n.has(name) ? n.delete(name) : n.add(name); return n })
  const allShown = shown.length > 0 && shown.every((r) => picked.has(r.name))

  const openWriter = async (w: ReportWriter) => {
    if (activeProject?.id !== w.project_id) await openProject(w.project_id)
    setActiveFlow(w.flow_id)
    setSelectedNode(w.node_id)
    onNavigate?.()
  }

  const drop = async () => {
    setBusy(true)
    try {
      const r = await api.reports.drop(chosen.map((x) => x.name))
      setNotice([r.dropped.length ? `Deleted ${r.dropped.join(', ')}.` : '',
                 ...r.refused.map((x) => `${x.report}: ${x.reason}`)].filter(Boolean).join(' '))
      setPicked(new Set())
      await load()
    } catch (e) { setError(errText(e)) }
    setBusy(false); setConfirm(null)
  }

  const compact = async () => {
    setBusy(true)
    try {
      const r = await api.reports.compact()
      setNotice(`Compacted: ${bytes(r.before_bytes)} → ${bytes(r.after_bytes)}.`)
      await load()
    } catch (e) { setError(errText(e)) }
    setBusy(false); setConfirm(null)
  }

  if (!data) return error ? <p className="text-xs text-red-300">{error}</p> : <p className="text-xs text-muted">Loading…</p>

  if (data.reports.length === 0) return (
    <div className="text-sm text-muted space-y-2 max-w-xl">
      <p>No reports have been published yet.</p>
      <p className="text-xs">Add a <span className="text-slate-300">Report</span> node after a processor and run the
        flow: its dashboard appears in the report viewer, and here.</p>
    </div>
  )

  const count = (f: Filter) => data.reports.filter((r) => (f === 'orphaned' ? r.orphaned : f === 'stale' ? r.stale : r.clash)).length

  return (
    <div className="space-y-3 text-xs">
      <div className="flex flex-wrap items-center gap-2">
        <input className="input text-xs w-56" placeholder="Search title, folder, tag…" value={text}
               onChange={(e) => setText(e.target.value)} />
        <div className="flex gap-1 bg-canvas-bg rounded-lg p-0.5">
          {(['all', 'orphaned', 'clash', 'stale'] as const).map((f) => (
            <button key={f} onClick={() => setFilter(f)}
                    className={`px-2 py-1 rounded ${filter === f ? 'bg-surface-raised text-accent' : 'text-muted hover:text-slate-300'}`}>
              {f === 'all' ? 'All' : f === 'orphaned' ? `Orphaned (${count(f)})` : f === 'clash' ? `Clashes (${count(f)})`
                : `Stale (${count(f)})`}
            </button>
          ))}
        </div>
        <div className="flex-1" />
        <span className="text-slate-300">{bytes(data.file_bytes)} on disk
          {data.reclaimable_bytes > 0 && <span className="text-subtle"> · about {bytes(data.reclaimable_bytes)} reclaimable</span>}</span>
        <button className="btn-ghost" onClick={load} title="Refresh"><RefreshCw size={12} /></button>
        {can('projects.edit') && <button className="btn-ghost border border-canvas-border flex items-center gap-1.5" disabled={!chosen.length || busy}
                onClick={() => setConfirm('drop')}><Trash2 size={12} /> Delete{chosen.length ? ` (${chosen.length})` : ''}</button>}
        {can('settings.admin') && <button className="btn-ghost border border-canvas-border flex items-center gap-1.5" disabled={busy}
                title="Copy the reports into a fresh file, which gives back the space of deleted reports"
                onClick={() => setConfirm('compact')}><Archive size={12} /> Compact</button>}
      </div>
      {notice && <div className="rounded bg-surface p-2 text-slate-300">{notice}</div>}
      {error && <div className="rounded bg-red-950/30 p-2 text-red-300">{error}</div>}

      <table className="w-full">
        <thead className="text-left text-subtle">
          <tr className="border-b border-canvas-border">
            <th className="py-1.5 w-6"><input type="checkbox" checked={allShown}
              onChange={() => setPicked(allShown ? new Set() : new Set(shown.map((r) => r.name)))} /></th>
            <th>Report</th><th>Folder</th><th className="text-right">Rows</th>
            <th className="pl-4">Last published</th><th>Published by</th>
          </tr>
        </thead>
        <tbody>
          {shown.map((r) => {
            const link = reportLink(viewer, r.name)
            return (
              <tr key={r.name} className="border-b border-canvas-border/50 align-top">
                <td className="py-1.5"><input type="checkbox" checked={picked.has(r.name)} onChange={() => toggle(r.name)} /></td>
                <td className="py-1.5 max-w-[18rem]">
                  <div className="flex items-center gap-1.5">
                    <span className="text-slate-200 truncate" title={r.name}>{r.title}</span>
                    {link && <a href={link} target="_blank" rel="noreferrer" className="text-accent" title="Open in the report viewer">
                      <ExternalLink size={11} /></a>}
                    {can('projects.edit') && <button className="text-subtle hover:text-slate-300" title="Folder, description and tags"
                            onClick={() => setEditing(r)}><Pencil size={11} /></button>}
                  </div>
                  {r.description && <div className="text-subtle truncate">{r.description}</div>}
                  <div className="flex flex-wrap gap-1 mt-0.5">
                    {r.clash && <Badge tone="amber" title="Two Report nodes publish this name and overwrite each other">Clash</Badge>}
                    {r.stale && <Badge tone="grey" title={`Not published for ${data.stale_days} days`}>Stale</Badge>}
                    {r.legacy && <Badge tone="grey" title="Published by an Explore node before 1.22">Old Explore</Badge>}
                    {r.tags.map((t) => <Badge key={t} tone="grey">{t}</Badge>)}
                  </div>
                </td>
                <td className="py-1.5 text-muted">{r.folder ?? <span className="text-subtle">Unfiled</span>}</td>
                <td className="py-1.5 text-right tabular-nums">{r.rows.toLocaleString()}</td>
                <td className="py-1.5 pl-4 text-muted">{when(r.updated_at)}</td>
                <td className="py-1.5"><Writers writers={r.writers} onOpen={openWriter} /></td>
              </tr>
            )
          })}
        </tbody>
      </table>
      <p className="text-subtle">Deleting a report frees its space for new data, but the file keeps its size until you
        compact it.</p>

      {editing && <EditReport report={editing} onClose={() => setEditing(null)} onSaved={() => { setEditing(null); load() }} />}

      {confirm === 'drop' && (
        <Modal title={`Delete ${chosen.length === 1 ? 'this report' : `${chosen.length} reports`}?`} onClose={() => !busy && setConfirm(null)}>
          <div className="space-y-3 text-xs">
            <ul className="space-y-1">
              {chosen.map((r) => (
                <li key={r.name}>
                  <span className="text-slate-200">{r.title}</span>
                  <span className="text-subtle"> · {r.rows.toLocaleString()} rows</span>
                  {!r.orphaned && <div className="text-amber-300 flex items-center gap-1">
                    <AlertTriangle size={11} /> {r.writers.map((w) => w.label).join(', ')} will publish it again on {r.writers.length === 1 ? 'its' : 'their'} next run.
                  </div>}
                </li>
              ))}
            </ul>
            <p className="text-muted">The reports disappear from the report viewer, and links to them stop working.</p>
            <div className="flex justify-end gap-2">
              <button className="btn-ghost" onClick={() => setConfirm(null)} disabled={busy}>Cancel</button>
              <button className="btn-danger" onClick={drop} disabled={busy}>Delete</button>
            </div>
          </div>
        </Modal>
      )}
      {confirm === 'compact' && (
        <Modal title="Compact reports?" onClose={() => !busy && setConfirm(null)}>
          <div className="space-y-3 text-xs">
            <p className="text-slate-300">SFS copies the reports into a fresh file and swaps it in, which gives back
              {data.reclaimable_bytes > 0 ? ` about ${bytes(data.reclaimable_bytes)}` : ' the space of deleted reports'}.</p>
            <p className="text-muted">It needs about {bytes(data.used_bytes)} of free disk space while it works. The report
              viewer carries on; compacting can't start while a flow is running.</p>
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

function EditReport({ report, onClose, onSaved }: { report: ReportItem; onClose: () => void; onSaved: () => void }) {
  const [title, setTitle] = useState(report.title)
  const [folder, setFolder] = useState(report.folder ?? '')
  const [description, setDescription] = useState(report.description ?? '')
  const [tags, setTags] = useState(report.tags.join(', '))
  const [error, setError] = useState('')
  const save = async () => {
    try {
      await api.reports.update(report.name, {
        title, folder, description, tags: tags.split(',').map((t) => t.trim()).filter(Boolean),
      })
      onSaved()
    } catch (e) { setError(errText(e)) }
  }
  return (
    <Modal title={`Report ${report.name}`} onClose={onClose}>
      <div className="space-y-2 text-xs">
        <label className="block space-y-1"><span className="text-muted">Title</span>
          <input className="input text-xs" value={title} onChange={(e) => setTitle(e.target.value)} /></label>
        <label className="block space-y-1"><span className="text-muted">Folder (use / for subfolders, e.g. Finance/Monthly)</span>
          <input className="input text-xs" value={folder} onChange={(e) => setFolder(e.target.value)} /></label>
        <label className="block space-y-1"><span className="text-muted">Description</span>
          <textarea className="input text-xs" rows={2} value={description} onChange={(e) => setDescription(e.target.value)} /></label>
        <label className="block space-y-1"><span className="text-muted">Tags (comma-separated)</span>
          <input className="input text-xs" value={tags} onChange={(e) => setTags(e.target.value)} /></label>
        {!report.orphaned && <p className="text-subtle">A value set on the Report node replaces this at its next run;
          a blank one on the node keeps it.</p>}
        {error && <p className="text-red-300">{error}</p>}
        <div className="flex justify-end gap-2">
          <button className="btn-ghost" onClick={onClose}>Cancel</button>
          <button className="btn-pri" onClick={save}>Save</button>
        </div>
      </div>
    </Modal>
  )
}
