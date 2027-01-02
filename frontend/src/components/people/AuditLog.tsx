import { Fragment, useEffect, useState } from 'react'
import { Download, Loader2, RefreshCw } from 'lucide-react'
import { api, errorMessage, type AuditEventRow, type AuditView } from '@/utils/api'

const KINDS: [string, string][] = [['auth', 'Sign-ins and people'], ['projects', 'Projects and flows'], ['run', 'Runs'], ['connections', 'Connections'],
  ['reports', 'Reports'], ['persist', 'Persisted data'], ['plugins', 'Plugins'], ['settings', 'Settings']]
const EMPTY = { who: '', kind: '', in_project: '', since: '', until: '', failed: false }
type Filters = typeof EMPTY

/** Days picked in this browser's time zone, as moments; "until" includes its day. */
function query(f: Filters) {
  const q = new URLSearchParams()
  for (const k of ['who', 'kind', 'in_project'] as const) if (f[k]) q.set(k, f[k])
  if (f.since) q.set('since', new Date(`${f.since}T00:00`).toISOString())
  if (f.until) { const d = new Date(`${f.until}T00:00`); d.setDate(d.getDate() + 1); q.set('until', d.toISOString()) }
  if (f.failed) q.set('failed', 'true')
  return q
}

export function AuditLog() {
  const [f, setF] = useState(EMPTY)
  const [v, setV] = useState<AuditView | null>(null)
  const [rows, setRows] = useState<AuditEventRow[]>([])
  const [open, setOpen] = useState<number | null>(null)
  const [error, setError] = useState('')
  const load = async (before?: number) => {
    const q = query(f)
    if (before) q.set('before', String(before))
    try {
      const d = await api.people.audit(q)
      setV(d); setRows((r) => (before ? [...r, ...d.events] : d.events)); setError('')
    } catch (e) { setError(errorMessage(e)) }
  }
  useEffect(() => { load() }, [f])
  const set = (p: Partial<Filters>) => setF((x) => ({ ...x, ...p }))
  const sel = 'input text-xs py-1 w-40'

  if (!v) return error ? <p className="text-status-error" role="alert">{error}</p> : <Loader2 size={16} className="animate-spin text-muted" />
  const href = (format: string) => { const q = query(f); q.set('format', format); return `/api/auth/provider/audit/export?${q}` }
  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-2">
        <select className={sel} value={f.who} aria-label="Who" onChange={(e) => set({ who: e.target.value })}>
          <option value="">Everyone</option>{v.people.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}</select>
        <select className={sel} value={f.kind} aria-label="What" onChange={(e) => set({ kind: e.target.value })}>
          <option value="">Everything</option>{KINDS.map(([k, l]) => <option key={k} value={k}>{l}</option>)}</select>
        <select className={sel} value={f.in_project} aria-label="Project" onChange={(e) => set({ in_project: e.target.value })}>
          <option value="">Every project</option>{v.projects.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}</select>
        <input className="input text-xs py-1 w-36" type="date" aria-label="From" value={f.since} onChange={(e) => set({ since: e.target.value })} />
        <span className="text-muted">to</span>
        <input className="input text-xs py-1 w-36" type="date" aria-label="Until" value={f.until} onChange={(e) => set({ until: e.target.value })} />
        <label className="flex items-center gap-1.5 text-muted"><input type="checkbox" checked={f.failed} onChange={(e) => set({ failed: e.target.checked })} /> Refused or failed</label>
        <span className="flex-1" />
        <button className="btn-ghost" onClick={() => load()} title="Refresh"><RefreshCw size={12} /></button>
        <a className="btn-ghost text-xs" href={href('csv')} download><Download size={12} /> CSV</a>
        <a className="btn-ghost text-xs" href={href('json')} download><Download size={12} /> JSON</a>
      </div>
      {error && <p className="rounded-lg bg-red-950/30 p-2.5 text-red-300" role="alert">{error}</p>}
      <table className="w-full">
        <thead className="text-left text-muted"><tr><th className="py-1.5 font-medium">When</th><th className="font-medium">Who</th>
          <th className="font-medium">What</th><th className="font-medium">Project</th><th className="font-medium">From</th></tr></thead>
        <tbody className="divide-y divide-canvas-border">
          {rows.map((e) => (
            <Fragment key={e.id}>
              <tr className="cursor-pointer hover:bg-surface-overlay align-top [&>td]:py-1.5" onClick={() => setOpen(open === e.id ? null : e.id)}>
                <td className="pr-3 whitespace-nowrap text-muted">{new Date(e.at).toLocaleString()}</td>
                <td className="pr-3 text-slate-200" title={e.login ?? ''}>{e.who}</td>
                <td className="pr-3"><span className="text-slate-200">{e.label}</span>
                  {!e.ok && <span className="ml-1.5 rounded bg-red-500/15 text-red-300 px-1.5">{e.status === 403 ? 'not allowed' : 'failed'}</span>}
                  {e.about && <span className="text-muted"> · {e.about}</span>}</td>
                <td className="pr-3 text-muted">{e.project}</td>
                <td className="text-muted font-mono">{e.ip}</td>
              </tr>
              {open === e.id && <tr><td colSpan={5} className="pb-2"><pre className="rounded bg-canvas-bg border border-canvas-border p-2 font-mono text-[11px] text-muted whitespace-pre-wrap break-all">
                {JSON.stringify({ action: e.action, status: e.status, signed_in_by: e.via, ...e.detail }, null, 2)}</pre></td></tr>}
            </Fragment>
          ))}
        </tbody>
      </table>
      {rows.length === 0 && <p className="text-muted">Nothing matches.</p>}
      {v.more && <button className="btn-ghost border border-canvas-border text-xs" onClick={() => load(rows[rows.length - 1].id)}>Show older</button>}
      <p className="text-muted">{v.keep_days ? `Kept for ${v.keep_days} days (SFS_AUDIT_KEEP_DAYS).` : 'Kept for good.'}</p>
    </div>
  )
}
