/** Beside Save: whether the project has changes since the last save (anyone's:
 *  they're kept on the server, so reloading the page doesn't drop them), and a
 *  way to go back to the saved version. */
import { useState } from 'react'
import { Modal, errText } from '@/components/library/parts'
import { discardChanges, useLive } from '@/live/live'

export function UnsavedChip() {
  const { unsaved, offline, access } = useLive()
  const [ask, setAsk] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  if (offline) return <span className="text-xs text-amber-300 whitespace-nowrap" title="Your edits stay here and are sent when SFS answers again">Not connected</span>
  if (!unsaved) return null
  if (!access.edit) return <span className="text-xs text-muted whitespace-nowrap" title="Someone changed this project since it was last saved. Runs and schedules use the saved version">● Unsaved</span>
  return (
    <>
      <button className="text-xs text-muted hover:text-slate-300 whitespace-nowrap" onClick={() => setAsk(true)}
              title="Changes since the last save. Schedules run the saved version. Click to discard them">● Unsaved</button>
      {ask && (
        <Modal title="Discard unsaved changes?" onClose={() => !busy && setAsk(false)}>
          <div className="space-y-3 text-xs">
            <p className="text-slate-300">Every flow in this project goes back to how it was last saved. Changes made since,
              by you, in other tabs and by agents, are dropped.</p>
            {error && <p className="text-red-300">{error}</p>}
            <div className="flex justify-end gap-2">
              <button className="btn-ghost" onClick={() => setAsk(false)} disabled={busy}>Cancel</button>
              <button className="btn-danger" disabled={busy} onClick={async () => {
                setBusy(true); setError('')
                try { await discardChanges(); setAsk(false) } catch (e) { setError(errText(e)) }
                setBusy(false)
              }}>Discard changes</button>
            </div>
          </div>
        </Modal>
      )}
    </>
  )
}
