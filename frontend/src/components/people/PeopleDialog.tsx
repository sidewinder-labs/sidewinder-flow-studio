/** People and permissions: who can sign in, what they may do, which
 *  connections are open to whom, and the audit log. The screens are here; an
 *  auth provider that says it has the feature (status.features) answers them. */
import { useState } from 'react'
import { Modal } from '@/components/library/parts'
import { useAuth } from '@/components/auth/AuthGate'
import { useCan } from '@/components/auth/useCan'
import { AuditLog } from './AuditLog'
import { ConnectionAccess } from './ConnectionAccess'
import { People } from './People'

const TABS = [
  { id: 'people', label: 'People', needs: 'people.manage', body: <People /> },
  { id: 'connection_access', label: 'Connection access', needs: 'people.manage', body: <ConnectionAccess /> },
  { id: 'audit', label: 'Audit log', needs: 'audit.view', body: <AuditLog /> },
]

export function usePeopleTabs() {
  const { status } = useAuth()
  const can = useCan()
  return TABS.filter((t) => status?.features?.includes(t.id) && can(t.needs))
}

export function PeopleDialog({ onClose }: { onClose: () => void }) {
  const tabs = usePeopleTabs()
  const [tab, setTab] = useState(tabs[0]?.id)
  return (
    <Modal wide title="People and permissions" onClose={onClose}>
      <div className="space-y-4 text-xs">
        <div className="flex gap-1 border-b border-canvas-border" role="tablist">
          {tabs.map((t) => (
            <button key={t.id} role="tab" aria-selected={tab === t.id} onClick={() => setTab(t.id)}
              className={`px-3 py-2 -mb-px border-b-2 font-medium ${tab === t.id ? 'border-accent text-accent'
                : 'border-transparent text-muted hover:text-slate-300'}`}>{t.label}</button>
          ))}
        </div>
        {tabs.find((t) => t.id === tab)?.body}
      </div>
    </Modal>
  )
}
