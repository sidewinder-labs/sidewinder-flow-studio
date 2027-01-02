import { useEffect, useState } from 'react'
import { Loader2, Lock, LockOpen } from 'lucide-react'
import { api, errorMessage, type ConnectionAccessView } from '@/utils/api'

export function ConnectionAccess() {
  const [v, setV] = useState<ConnectionAccessView | null>(null)
  const [error, setError] = useState('')
  const load = () => api.people.connections().then(setV).catch((e) => setError(errorMessage(e)))
  useEffect(() => { load() }, [])
  const set = async (id: string, restricted: boolean, users: string[]) => {
    setError('')
    try { await api.people.setConnection(id, restricted, users) } catch (e) { setError(errorMessage(e)) }
    await load()
  }
  if (!v) return error ? <p className="text-status-error" role="alert">{error}</p> : <Loader2 size={16} className="animate-spin text-muted" />
  const choosable = v.people.filter((p) => !p.admin && p.may_use_connections)
  return (
    <div className="space-y-3">
      <p className="text-muted max-w-3xl">A connection is open to everyone whose role uses connections, until you limit it to the people you pick.
        They alone can then see it, explore it and add it to a flow. Administrators always can. A saved flow keeps using its connections, whoever
        runs it: to keep its results from someone, limit the project too.
        Editors' code runs on the server, so for editors this guards against mistakes, not against someone set on getting in.</p>
      {error && <p className="rounded-lg bg-red-950/30 p-2.5 text-red-300" role="alert">{error}</p>}
      {v.connections.length === 0 && <p className="text-muted">There are no connections yet.</p>}
      {v.connections.map((c) => (
        <div key={c.id} className="rounded-lg border border-canvas-border p-3 space-y-2">
          <div className="flex items-center gap-2">
            {c.restricted ? <Lock size={13} className="text-amber-300" /> : <LockOpen size={13} className="text-muted" />}
            <span className="text-slate-200 font-medium">{c.name}</span>
            <span className="font-mono text-muted bg-surface-overlay rounded px-1.5 py-0.5">{c.dialect}</span>
            <span className="flex-1" />
            <select className="input text-xs py-1 w-48" aria-label={`Who may use ${c.name}`} value={c.restricted ? 'some' : 'all'}
                    onChange={(e) => set(c.id, e.target.value === 'some', c.users)}>
              <option value="all">Everyone</option><option value="some">Only the people I pick</option>
            </select>
          </div>
          {c.restricted && (
            <div className="flex flex-wrap gap-x-4 gap-y-1.5 pl-5">
              {choosable.map((p) => (
                <label key={p.id} className="flex items-center gap-1.5 text-slate-300" title={p.login}>
                  <input type="checkbox" checked={c.users.includes(p.id)}
                         onChange={(e) => set(c.id, true, e.target.checked ? [...c.users, p.id] : c.users.filter((u) => u !== p.id))} />
                  {p.name}
                </label>
              ))}
              {choosable.length === 0 && <span className="text-muted">Only administrators: nobody else has a role that uses connections.</span>}
            </div>
          )}
        </div>
      ))}
    </div>
  )
}
