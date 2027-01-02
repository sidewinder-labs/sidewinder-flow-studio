import { useEffect, useState } from 'react'
import { Check, Copy, KeyRound, Loader2, Plus, Trash2, UserPlus } from 'lucide-react'
import { api, errorMessage, type PeopleView, type PersonRow } from '@/utils/api'
import { useAuth } from '@/components/auth/AuthGate'

const when = (iso: string | null) => (iso ? new Date(iso).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' }) : 'never')
/** The link someone sets their password with. After the #, so it's never sent
 *  to a server or proxy as part of an address. */
const linkFor = (token: string) => `${window.location.origin}${window.location.pathname}#/join?token=${token}`

export function People() {
  const { status } = useAuth()
  const [v, setV] = useState<PeopleView | null>(null)
  const [error, setError] = useState('')
  const [link, setLink] = useState<{ who: string; url: string; reset: boolean } | null>(null)
  const [open, setOpen] = useState<string | null>(null)
  const [deleting, setDeleting] = useState<PersonRow | null>(null)

  const load = () => api.people.list().then(setV).catch((e) => setError(errorMessage(e)))
  useEffect(() => { load() }, [])
  const act = async (fn: () => Promise<unknown>) => {
    setError('')
    try { await fn() } catch (e) { setError(errorMessage(e)) }
    await load()                                      // also after a refusal: show what is true
  }

  if (!v) return error ? <p className="text-status-error" role="alert">{error}</p> : <Loader2 size={16} className="animate-spin text-muted" />
  const { licence } = v, locked = !licence.ok
  const roleName = (id: string) => v.roles.find((r) => r.id === id)?.name ?? id

  return (
    <div className="space-y-4">
      {locked && (
        <p className="rounded-lg border border-amber-500/40 bg-amber-950/30 p-2.5 text-amber-100">
          {licence.message} Everyone keeps the access they have, and you can still turn people off. Nothing else here can be changed.
        </p>
      )}
      <Invite v={v} disabled={locked} onInvite={(b) => act(async () => {
        const r = await api.people.invite(b)
        setLink({ who: b.email, url: linkFor(r.token), reset: false })
      })} />
      {link && <LinkBox {...link} onClose={() => setLink(null)} />}
      {error && <p className="rounded-lg bg-red-950/30 p-2.5 text-red-300" role="alert">{error}</p>}

      <table className="w-full">
        <thead className="text-left text-muted">
          <tr><th className="py-1.5 font-medium">Person</th><th className="font-medium">Role in every project</th>
            <th className="font-medium">Exceptions</th><th className="font-medium">Last signed in</th><th /></tr>
        </thead>
        <tbody className="divide-y divide-canvas-border">
          {v.people.flatMap((p) => {
            const n = Object.keys(p.projects).length, me = p.id === status?.user?.id
            return [
              <tr key={p.id} className={p.disabled ? 'opacity-60' : ''}>
                <td className="py-2 pr-3">
                  <div className="text-slate-200">{p.name}{me && <span className="text-muted"> (you)</span>}
                    {p.disabled && <span className="ml-1.5 rounded bg-surface-overlay px-1.5 py-0.5 text-[11px] text-muted">Turned off</span>}</div>
                  <div className="text-muted">{p.login}</div>
                </td>
                <td className="pr-3">
                  <RoleSelect roles={v.roles} value={p.role} disabled={locked} label={`Role of ${p.name}`}
                    onChange={(role) => act(() => api.people.change(p.id, { role }))} />
                </td>
                <td className="pr-3">
                  {p.role === 'admin' ? <span className="text-muted">None: administrators have everything</span> : (
                    <button className="text-accent hover:underline" aria-expanded={open === p.id}
                            onClick={() => setOpen(open === p.id ? null : p.id)}>
                      {n ? `${n} project${n === 1 ? '' : 's'}` : 'Add…'}</button>
                  )}
                </td>
                <td className="pr-3 text-muted">{when(p.last_sign_in_at)}</td>
                <td className="text-right whitespace-nowrap">
                  <button className="btn-ghost text-xs" disabled={locked && p.disabled}
                    onClick={() => act(() => api.people.change(p.id, { disabled: !p.disabled }))}
                    title={p.disabled ? 'Let them sign in again' : 'Sign them out now and refuse them, API tokens included'}>
                    {p.disabled ? 'Turn on' : 'Turn off'}</button>
                  <button className="btn-ghost p-1.5" title="Make a link to choose a new password with" aria-label={`Reset the password of ${p.name}`}
                    onClick={() => act(async () => {
                      const r = await api.people.reset(p.id)
                      setLink({ who: p.name, url: linkFor(r.token), reset: true })
                    })}><KeyRound size={12} /></button>
                  <button className="btn-ghost p-1.5 text-red-400" title="Delete" aria-label={`Delete ${p.name}`}
                    onClick={() => setDeleting(p)}><Trash2 size={12} /></button>
                </td>
              </tr>,
              open === p.id && p.role !== 'admin' && (
                <tr key={`${p.id}-projects`}><td colSpan={5} className="pb-3">
                  <ProjectRoles v={v} person={p} disabled={locked}
                    onChange={(projects) => act(() => api.people.change(p.id, { projects }))} />
                </td></tr>
              ),
            ]
          })}
        </tbody>
      </table>

      {v.links.length > 0 && (
        <section className="space-y-1">
          <h3 className="text-slate-300 font-medium">Links not used yet</h3>
          {v.links.map((x) => (
            <div key={x.id} className="flex items-center gap-2 text-muted">
              <span className="flex-1">{x.login} · {x.kind === 'reset' ? 'password reset' : `invited as ${roleName(x.role)}`} · valid until {when(x.expires_at)}</span>
              <button className="btn-ghost text-xs" onClick={() => act(() => api.people.cancelLink(x.id))}>Cancel</button>
            </div>
          ))}
        </section>
      )}

      <section className="rounded-lg border border-canvas-border p-3 space-y-1.5">
        <h3 className="text-slate-300 font-medium">What each role can do</h3>
        {v.roles.map((r) => <p key={r.id} className="text-muted"><span className="text-slate-200">{r.name}:</span> {r.description}</p>)}
      </section>
      <p className="text-muted">{licence.used} {licence.used === 1 ? 'person' : 'people'} with access
        {licence.seats ? `, ${licence.seats} on the licence` : ''}.</p>

      {deleting && (
        <div className="fixed inset-0 z-10 bg-black/50 flex items-center justify-center p-4">
          <div role="alertdialog" aria-label="Delete a person" className="panel max-w-md space-y-3">
            <p className="text-slate-200">Delete {deleting.name}?</p>
            <p className="text-muted">Their sign-in and API tokens stop working now, and scripts that use those tokens with them.
              Projects stay, and so does their name in the run history and the audit log. To keep the account, turn it off instead.</p>
            <div className="flex justify-end gap-2">
              <button className="btn-ghost" onClick={() => setDeleting(null)}>Cancel</button>
              <button className="btn-danger" onClick={() => { const p = deleting; setDeleting(null); act(() => api.people.remove(p.id)) }}>Delete</button>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}

function RoleSelect({ roles, value, onChange, disabled, label }: {
  roles: PeopleView['roles']; value: string; onChange: (v: string) => void; disabled?: boolean; label: string
}) {
  return (
    <select className="input text-xs py-1 w-40" value={value} disabled={disabled} aria-label={label}
            title={roles.find((r) => r.id === value)?.description} onChange={(e) => onChange(e.target.value)}>
      {roles.map((r) => <option key={r.id} value={r.id}>{r.name}</option>)}
    </select>
  )
}

function Invite({ v, disabled, onInvite }: {
  v: PeopleView; disabled: boolean; onInvite: (b: { email: string; role: string }) => Promise<void>
}) {
  const [email, setEmail] = useState('')
  const [role, setRole] = useState('viewer')
  return (
    <form className="flex flex-wrap items-end gap-2" onSubmit={async (e) => { e.preventDefault(); await onInvite({ email: email.trim(), role }); setEmail('') }}>
      <div className="flex-1 min-w-52">
        <label className="label" htmlFor="invite-email">Invite someone</label>
        <input id="invite-email" className="input py-1" type="email" placeholder="name@company.com" value={email} disabled={disabled}
               onChange={(e) => setEmail(e.target.value)} />
      </div>
      <RoleSelect roles={v.roles} value={role} onChange={setRole} disabled={disabled} label="Role for the invitation" />
      <button className="btn-pri text-xs" disabled={disabled || !email.trim()}><UserPlus size={12} /> Create invitation link</button>
    </form>
  )
}

function LinkBox({ who, url, reset, onClose }: { who: string; url: string; reset: boolean; onClose: () => void }) {
  const [copied, setCopied] = useState(false)
  return (
    <div className="rounded-lg border border-status-ok/40 bg-status-ok/10 p-2.5 space-y-1.5">
      <p className="text-slate-200">Send this link to {who}: SFS doesn't send email. It works once, for 7 days, and isn't shown again.
        {reset && ' Their current password works until they use it.'}</p>
      <div className="flex gap-1">
        <input className="input font-mono text-[11px] py-1" readOnly value={url} aria-label="Link" onFocus={(e) => e.currentTarget.select()} />
        <button className="btn-ghost" title="Copy" onClick={async () => {
          try { await navigator.clipboard.writeText(url); setCopied(true) } catch { /* select it by hand */ }
        }}>{copied ? <Check size={12} className="text-status-ok" /> : <Copy size={12} />}</button>
        <button className="btn-ghost text-xs" onClick={onClose}>Done</button>
      </div>
    </div>
  )
}

function ProjectRoles({ v, person, disabled, onChange }: {
  v: PeopleView; person: PersonRow; disabled: boolean; onChange: (p: Record<string, string>) => void
}) {
  const roles = v.roles.filter((r) => v.project_roles.includes(r.id))
  const free = v.projects.filter((p) => !(p.id in person.projects))
  const name = (id: string) => v.projects.find((p) => p.id === id)?.name ?? 'A project in the trash'
  return (
    <div className="rounded-lg bg-canvas-bg border border-canvas-border p-2.5 space-y-2">
      <p className="text-muted">In these projects {person.name} has the role below instead.</p>
      {Object.entries(person.projects).map(([pid, role]) => (
        <div key={pid} className="flex items-center gap-2">
          <span className="flex-1 truncate text-slate-300">{name(pid)}</span>
          <RoleSelect roles={roles} value={role} disabled={disabled} label={`Role in ${name(pid)}`}
                      onChange={(r) => onChange({ ...person.projects, [pid]: r })} />
          <button className="btn-ghost p-1.5" disabled={disabled} title="Back to the role in every project" aria-label={`Remove the exception for ${name(pid)}`}
                  onClick={() => { const { [pid]: _, ...rest } = person.projects; onChange(rest) }}><Trash2 size={12} /></button>
        </div>
      ))}
      {free.length > 0 && (
        <label className="flex items-center gap-2 text-muted"><Plus size={12} />
          <select className="input text-xs py-1 w-64" value="" disabled={disabled} aria-label="Add a project"
                  onChange={(e) => onChange({ ...person.projects, [e.target.value]: person.role === 'none' ? 'viewer' : 'none' })}>
            <option value="" disabled>Add a project…</option>
            {free.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}
          </select>
        </label>
      )}
    </div>
  )
}
