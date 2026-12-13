/**
 * The top bar's Reports button: opens the report viewer's catalog in a new
 * tab. When the viewer isn't running it says how to start it instead of
 * opening a dead tab. Hidden where there's no viewer (the desktop app).
 */
import { useEffect, useState } from 'react'
import { LayoutDashboard } from 'lucide-react'
import { useFeatures } from '@/utils/engines'
import { useReportViewer, viewerBase } from '@/utils/reports'
import { Modal } from '@/components/library/parts'

export function ReportsButton() {
  const { reports } = useFeatures()
  const [viewer, refresh] = useReportViewer(!!reports)
  const [help, setHelp] = useState(false)
  useEffect(() => {
    if (!reports) return
    const t = setInterval(refresh, 60_000)              // the viewer may be started later
    return () => clearInterval(t)
  }, [reports])
  if (!reports) return null
  const base = viewerBase(viewer)
  const cls = 'btn-ghost gap-1.5 border border-canvas-border'
  const inner = <><LayoutDashboard size={13} /> <span className="text-xs">Reports</span></>

  if (base && viewer?.reachable)
    return <a className={cls} href={`${base}/`} target="_blank" rel="noreferrer"
              title="Open the report viewer: every published report, by folder">{inner}</a>
  return (
    <>
      <button className={cls} onClick={() => { refresh(); setHelp(true) }} title="The report viewer isn't running">
        {inner}
      </button>
      {help && (
        <Modal title="The report viewer isn't running" onClose={() => setHelp(false)}>
          <div className="space-y-3 text-xs">
            <p className="text-slate-300">Reports open in a separate viewer. Start it next to SFS:</p>
            <pre className="bg-canvas-bg border border-canvas-border rounded p-2 font-mono text-slate-200">docker compose --profile reports up -d</pre>
            <p className="text-muted">SFS looks for it at {base ?? 'the address in REPORTS_URL'} and checks again every
              minute. If it runs behind a proxy, set <span className="font-mono">REPORTS_URL</span> to the address browsers
              open and <span className="font-mono">REPORTS_INTERNAL_URL</span> to the one the backend reaches.</p>
            <div className="flex justify-end gap-2">
              {base && <a className="btn-ghost" href={`${base}/`} target="_blank" rel="noreferrer">Open anyway</a>}
              <button className="btn-pri" onClick={() => setHelp(false)}>Close</button>
            </div>
          </div>
        </Modal>
      )}
    </>
  )
}
