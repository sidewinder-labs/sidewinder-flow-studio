import { useEffect, useRef, useState } from 'react'
import { KeyRound, LogOut, UserRound, Users } from 'lucide-react'
import { Modal } from '@/components/library/parts'
import { PeopleDialog, usePeopleTabs } from '@/components/people/PeopleDialog'
import { useAuth } from './AuthGate'
import { SecuritySettings } from './SecuritySettings'

/** Top bar, where people have accounts of their own: who is signed in, their
 *  password and tokens, and the people screens for those who manage them. */
export function AccountMenu() {
  const { status, signOut } = useAuth()
  const tabs = usePeopleTabs()
  const [open, setOpen] = useState(false)
  const [dialog, setDialog] = useState<'account' | 'people' | null>(null)
  const ref = useRef<HTMLDivElement>(null)
  useEffect(() => {
    if (!open) return
    const close = (e: MouseEvent | KeyboardEvent) => {
      if (e instanceof KeyboardEvent ? e.key === 'Escape' : !ref.current?.contains(e.target as globalThis.Node)) setOpen(false)
    }
    window.addEventListener('mousedown', close); window.addEventListener('keydown', close)
    return () => { window.removeEventListener('mousedown', close); window.removeEventListener('keydown', close) }
  }, [open])

  if (!status?.user || !status.methods.some((m) => m.type === 'accounts')) return null
  const item = 'w-full flex items-center gap-2 px-3 py-2 text-left text-xs text-slate-300 hover:bg-surface-overlay'
  const show = (d: typeof dialog) => { setOpen(false); setDialog(d) }
  return (
    <div className="relative" ref={ref}>
      <button className="btn-ghost gap-1.5" onClick={() => setOpen((o) => !o)} aria-haspopup="menu" aria-expanded={open}
              title={`Signed in as ${status.user.name}`}>
        <UserRound size={15} /> <span className="text-xs max-w-28 truncate hidden md:block">{status.user.name}</span>
      </button>
      {open && (
        <div role="menu" className="absolute right-0 top-full mt-1 w-56 z-50 rounded-xl border border-canvas-border bg-surface-raised shadow-node py-1">
          <div className="px-3 py-2 border-b border-canvas-border">
            <div className="text-xs text-slate-200 truncate">{status.user.name}</div>
            <div className="text-[11px] text-muted truncate">{status.user.login}</div>
          </div>
          <button role="menuitem" className={item} onClick={() => show('account')}><KeyRound size={12} /> Password and API tokens</button>
          {tabs.length > 0 && (
            <button role="menuitem" className={item} onClick={() => show('people')}><Users size={12} /> People and permissions</button>
          )}
          <button role="menuitem" className={item} onClick={signOut}><LogOut size={12} /> Sign out</button>
        </div>
      )}
      {dialog === 'account' && <Modal title="Your account" onClose={() => setDialog(null)}><div className="text-xs"><SecuritySettings /></div></Modal>}
      {dialog === 'people' && <PeopleDialog onClose={() => setDialog(null)} />}
    </div>
  )
}
