/**
 * The report viewer from SFS: where it is, whether it runs, and links to it.
 * The backend says where (REPORTS_URL, or none: this page's host on the
 * viewer's port) and whether its health check answers (/api/reports/viewer).
 */
import { useEffect, useState } from 'react'
import { api, type ReportViewer } from './api'

let cached: Promise<ReportViewer | null> | null = null

export function loadViewer(refresh = false): Promise<ReportViewer | null> {
  if (!cached || refresh) cached = api.reports.viewer().catch(() => null)
  return cached
}

/** The viewer's address as this browser reaches it. */
export function viewerBase(v: ReportViewer | null): string | null {
  if (!v) return null
  return v.url ?? `${window.location.protocol}//${window.location.hostname}:${v.port}`
}

/** A report's own page in the viewer (by its table name). */
export function reportLink(v: ReportViewer | null, report: string): string | null {
  const base = viewerBase(v)
  return base ? `${base}/${encodeURIComponent(report)}` : null
}

/** The table name a report name publishes to, as the backend names it
 *  (report_store.sanitize_table). */
export function reportTable(name: string): string {
  let s = name.trim().replace(/[^A-Za-z0-9_]+/g, '_').replace(/^_+|_+$/g, '').toLowerCase()
  if (!s) s = 'unnamed'
  if (/^[0-9]/.test(s)) s = 't_' + s
  return s.slice(0, 63)
}

export function useReportViewer(enabled = true): [ReportViewer | null, () => void] {
  const [v, setV] = useState<ReportViewer | null>(null)
  useEffect(() => { if (enabled) loadViewer().then(setV) }, [enabled])
  return [v, () => loadViewer(true).then(setV)]
}
