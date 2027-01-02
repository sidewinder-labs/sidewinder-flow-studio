import type { Project, Connection, Variable, AgentProvider, RunRow,
  ExploreSource, ExploreFrame, ExplorePersisted, ExploreField, ExploreQueryResult, ExploreTable, ExploreDrillConfig, BrowserSettings } from '@/types'

import type { OpItem } from '@/live/flowDiff'
import type { OpsAnswer, Snapshot } from '@/live/liveCore'

const BASE = '/api'

/** What deleting a project, or one of its flows, would affect. */
export interface DeletePreview {
  flows: { id: string; name: string; scheduled: boolean }[]
  persisted_tables: string[]
  reports: string[]
  running: boolean
}

/** A Report node that publishes a report (Meta → Reports). */
export type ReportWriter = PersistWriter

/** One published report (Meta → Reports). */
export interface ReportItem {
  name: string                  // the table name, and the viewer's address for it
  title: string
  kind: 'dashboard' | 'explore'
  folder: string | null
  description: string | null
  tags: string[]
  rows: number
  updated_at: number | null
  created_at: number | null     // null for reports published before 2.6
  written_by: { project_id: string; flow_id: string; node_id: string } | null
  writers: ReportWriter[]
  orphaned: boolean
  clash: boolean                // published by more than one Report node
  legacy: boolean               // an Explore node's report from before 1.22
  stale: boolean
}

export interface ReportsData {
  file_bytes: number
  used_bytes: number
  reclaimable_bytes: number
  stale_days: number
  reports: ReportItem[]
}

/** Where the report viewer is: url null = this page's host on `port`. */
export interface ReportViewer { url: string | null; port: number; reachable: boolean }

/** A report a save would stop publishing, with the nodes that published it. */
export interface LeftBehindReport { report: string; nodes: string[] }

/** A node whose persist settings write a local persisted table. */
export interface PersistWriter {
  project_id: string; project: string; flow_id: string; flow: string; node_id: string; label: string
}

/** One local persisted table (Meta → Persisted data). */
export interface PersistedTable {
  name: string
  rows: number
  columns: number
  size_bytes: number            // an estimate: blocks the table occupies
  written_at: number | null     // epoch seconds; null for tables written before 2.4
  writers: PersistWriter[]
  orphaned: boolean
}

export interface PersistedData {
  file_bytes: number
  used_bytes: number
  reclaimable_bytes: number
  tables: PersistedTable[]
}

/** A persisted table a save would stop writing, with the nodes that wrote it. */
export interface LeftBehindTable { table: string; nodes: string[] }

/** One entry of the function reference (generated from the helpers' docstrings). */
export interface HelperDoc {
  name: string
  signature: string
  category: string
  engines: string[]
  sfs_specific: boolean
  source: string            // builtin | plugin:<dist> | the library (pandas, Polars, DuckDB)
  link: string | null
  library?: boolean         // from the user's function library (copied into flows on insert)
  deprecated?: boolean
  summary: string
  description: string
  args: { name: string; doc: string }[]
  returns: string
  example: string
}

/** A ready-to-insert code example for one engine. */
export interface Snippet {
  id: string
  topic: string
  topic_title: string
  engine: string
  title: string
  note?: string
  code: string
  needs: string[]
}

/** A function in the user's library (copied into flows on insert). */
export interface LibraryEntry {
  id: string
  name: string
  description: string
  code: string
  imports: string
  tags: string[]
  version: number
  content_hash: string
  deprecated: boolean
  deprecation_note: string
  updated_at: string
  usage?: { count: number; last_inserted: string | null;
            copies: { project_id: string; project: string; flow_id: string; flow: string; function: string; state: string }[] }
}

export type CopyState = 'current' | 'update' | 'modified' | 'deleted'

export interface FlowFunction {
  name: string
  kind: 'function' | 'class'
  source: string
  library?: { state: CopyState; library_id?: string; version?: number; latest_version?: number;
              deprecated?: boolean; deprecation_note?: string; library_code?: string; library_imports?: string }
}

export interface LibraryResult {
  functions: string; imports: string; provenance: Record<string, any>; added_imports: string[]; name: string
}

export interface TrashedProject { id: string; name: string; deleted_at: string | null; flows: number }

/** Raised (on window) when the backend answers 401: the session ended or was
 *  never there. AuthGate then shows the sign-in screen. */
export const AUTH_REQUIRED = 'sfs:auth-required'

function checkSignedIn(path: string, res: Response) {
  // Sign-in calls answer 401 for a wrong password: that's not a lost session
  if (res.status === 401 && !path.startsWith('/auth/')) window.dispatchEvent(new Event(AUTH_REQUIRED))
}

/** The message of an API error: the backend's `detail`, else the raw text. */
export function errorMessage(e: unknown): string {
  const msg = String((e as Error)?.message ?? e).replace(/^Error: /, '')
  const m = msg.match(/^API \d+: (.*)$/s)
  if (!m) return msg
  try { const d = JSON.parse(m[1]).detail; return typeof d === 'string' ? d : m[1] } catch { return m[1] }
}

async function req<T>(path: string, opts?: RequestInit): Promise<T> {
  const res = await fetch(`${BASE}${path}`, {
    headers: { 'Content-Type': 'application/json' },
    ...opts,
  })
  checkSignedIn(path, res)
  if (!res.ok) {
    const body = await res.text()
    throw new Error(`API ${res.status}: ${body}`)
  }
  if (res.status === 204) return undefined as T
  return res.json()
}

/** A kind of connection a plugin adds (TM1, Power BI…), rendered from its fields. */
/** A database or store SFS can connect to (built in or from a connector plugin). */
export interface DatabaseType {
  dialect: string
  label: string
  kind: 'sql' | 'storage'
  description?: string
  hints: { host?: string; port?: string; database?: string; extra?: string; password?: string; username?: string
           /** field labels a type renames, e.g. OneLake: host → "Workspace" */
           labels?: { host?: string; port?: string; database?: string; username?: string; password?: string }
           /** standard fields the type doesn't use, e.g. ["port"] */
           hide?: string[] }
  sqlglot?: string | null
  /** false: this SFS doesn't have its driver; the editor doesn't offer it */
  available: boolean
  unavailable_reason?: string
  fast_read?: string
  bulk_write?: string
  source: string
}

export interface ConnectionType {
  dialect: string
  label: string
  description?: string
  source: string
  testable: boolean
  fields: { key: string; label?: string; type?: 'string' | 'number' | 'boolean' | 'select' | 'secret';
            default?: unknown; required?: boolean; help?: string; options?: (string | { value: string; label?: string })[]
            /** Show only when another field has one of these values, e.g. {auth: ['basic', 'cam']} */
            show_when?: Record<string, string[]> }[]
}

// ── Plugins menu ─────────────────────────────────────────────────────────────

export type PluginCategory = 'connector' | 'engine' | 'integration'
export interface PluginOffer { id: string; name?: string; description?: string; edition?: 'community' | 'enterprise'
  licence_feature?: string; versions: string[]; installed?: string
  category?: PluginCategory | null; provides?: { connection_types?: string[] } | null }
export interface InstalledPack { id: string; name?: string; version: string; edition?: string; description?: string
  enabled: boolean; error?: string | null; notice?: string | null; previous?: string | null; loaded: boolean
  category?: PluginCategory | null; provides?: { connection_types?: string[] } | null }
export interface PluginsView {
  sfs_version: string; platform: string; python_abi: string; install: string
  safe_mode: boolean; restart_needed: string[]; can_restart: boolean
  bundled: { id: string; version?: string; loaded?: boolean; error?: string | null }[]
  installed: InstalledPack[]; available: PluginOffer[]; updates: PluginOffer[]
  /** Which pack brings each connection type (from the catalog and installed packs) */
  connector_for?: Record<string, { id: string; name: string; installed: boolean }>
  catalog: { url: string; generated_at?: string | null; error?: string | null }
  licence: { licensee?: string; expires?: string | null; features?: string[]; evaluation?: boolean
             verified?: boolean; expired?: boolean; error?: string } | null
}

// ── Export / import ──────────────────────────────────────────────────────────

export interface FlowBundle {
  format: 'sfs-export'
  format_version: number
  sfs_version?: string
  kind: 'flow' | 'project'
  name: string
  description?: string
  flows: unknown[]
  manifest: { connections: string[]; custom_processors: string[]; engines: { name: string; plugin: string | null; version: string | null }[] }
  custom_processors?: { name: string; description?: string; engine?: string; code: string }[]
}

export interface ImportPreview {
  kind: 'flow' | 'project'
  name: string
  sfs_version?: string
  flows: string[]
  connections: string[]
  missing_connections: string[]
  local_connections: string[]
  missing_engines: { name: string; plugin: string | null; version: string | null }[]
  custom_processors: { name: string; here: boolean }[]
}

export interface ConnectionBundle {
  format: 'sfs-connections'
  format_version: number
  connections: { name: string; dialect: string; requires?: { password: boolean; extras: string[] } }[]
  variables?: { scope: string; key: string; value: string | null; description: string | null }[]
}

export interface ConnectionImportPreview {
  connections: { name: string; dialect: string; exists: boolean; requires: { password?: boolean; extras?: string[] } }[]
  variables: number
  variables_existing: string[]
}

export interface ConnectionImportResult {
  created: string[]; overwritten: string[]; renamed: Record<string, string>; skipped: string[]
  variables_added: number; variables_skipped: number
}

/** One entry of Meta → Settings. Secret values are never sent: only is_set. */
export interface AppSetting {
  key: string; label: string; group: string
  type: 'int' | 'float' | 'bool' | 'size' | 'budget' | 'text' | 'secret'
  help: string; applies: 'now' | 'restart'; placeholder: string; default: unknown
  source: 'default' | 'app' | 'environment'; locked: boolean
  value?: unknown; is_set?: boolean
}
export interface SettingsView {
  settings: AppSetting[]; restart_needed: string[]; can_restart: boolean
  memory: { total: number | null; used: number | null; budget: number | null }
}

export interface AuthUser { id: string; name: string; login?: string | null; kind: 'user' | 'token' | 'service' | 'local'; via: string }
export interface AuthStatus {
  provider: string
  sign_in_required: boolean
  signed_in: boolean
  user: AuthUser | null
  permissions: string[]                 // in at least one project
  permissions_everywhere?: string[]     // in every project
  actor?: string | null                 // this person's name on locks and edits
  features?: string[]                   // screens the provider answers (components/people)
  needs_setup: boolean
  password_from_env?: boolean
  methods: { type: string; [k: string]: unknown }[]
}
export interface PersonRow {
  id: string; login: string; name: string; role: string; disabled: boolean
  projects: Record<string, string>      // project id → role there
  created_at: string | null; last_sign_in_at: string | null
}
export interface PeopleView {
  people: PersonRow[]
  links: { id: string; kind: 'invite' | 'reset'; login: string; name: string; role: string; expires_at: string }[]
  roles: { id: string; name: string; description: string }[]
  project_roles: string[]
  projects: { id: string; name: string }[]
  licence: { ok: boolean; message?: string; seats?: number | null; used: number }
}
export interface ConnectionAccessView {
  connections: { id: string; name: string; dialect: string; restricted: boolean; users: string[] }[]
  people: { id: string; name: string; login: string; admin: boolean; may_use_connections: boolean }[]
}
export interface AuditEventRow {
  id: number; at: string; action: string; label: string; about: string; ok: boolean; status: number | null
  who: string; login: string | null; via: string | null; ip: string | null; project: string | null; detail: Record<string, unknown>
}
export interface AuditView {
  events: AuditEventRow[]; more: boolean; keep_days: number
  people: { id: string; name: string }[]; projects: { id: string; name: string }[]
}
export interface ApiTokenRow {
  id: string; name: string; prefix: string
  created_at: string; last_used_at: string | null; expires_at: string | null
}

export const api = {
  auth: {
    status: () => req<AuthStatus>('/auth/status'),
    login: (password: string, login?: string) =>
      req<{ ok: boolean }>('/auth/login', { method: 'POST', body: JSON.stringify({ password, login }) }),
    setup: (body: { code: string; password: string; login?: string; name?: string }) =>
      req<{ ok: boolean }>('/auth/setup', { method: 'POST', body: JSON.stringify(body) }),
    openLink: (token: string) => req<{ kind: 'invite' | 'reset'; login: string; name: string }>(
      '/auth/provider/links/open', { method: 'POST', body: JSON.stringify({ token }) }),
    acceptLink: (body: { token: string; name?: string; password: string }) =>
      req<{ login: string }>('/auth/provider/links/accept', { method: 'POST', body: JSON.stringify(body) }),
    logout: () => req<{ ok: boolean }>('/auth/logout', { method: 'POST' }),
    changePassword: (current: string, next: string) =>
      req<{ ok: boolean }>('/auth/password', { method: 'POST', body: JSON.stringify({ current, new: next }) }),
    tokens: () => req<ApiTokenRow[]>('/auth/tokens'),
    createToken: (name: string, expires_days?: number) =>
      req<ApiTokenRow & { token: string }>('/auth/tokens', { method: 'POST', body: JSON.stringify({ name, expires_days }) }),
    revokeToken: (id: string) => req<void>(`/auth/tokens/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  },
  // Answered by an auth provider with these features (components/people)
  people: {
    list: () => req<PeopleView>('/auth/provider/people'),
    invite: (body: { email: string; role: string }) =>
      req<{ token: string }>('/auth/provider/people/invite', { method: 'POST', body: JSON.stringify(body) }),
    change: (id: string, body: { role?: string; disabled?: boolean; projects?: Record<string, string> }) =>
      req<unknown>(`/auth/provider/people/${id}`, { method: 'PATCH', body: JSON.stringify(body) }),
    remove: (id: string) => req<void>(`/auth/provider/people/${id}`, { method: 'DELETE' }),
    reset: (id: string) => req<{ token: string }>(`/auth/provider/people/${id}/reset`, { method: 'POST' }),
    cancelLink: (id: string) => req<void>(`/auth/provider/links/${id}`, { method: 'DELETE' }),
    connections: () => req<ConnectionAccessView>('/auth/provider/connections'),
    setConnection: (id: string, restricted: boolean, users: string[]) =>
      req<unknown>(`/auth/provider/connections/${id}`, { method: 'PUT', body: JSON.stringify({ restricted, users }) }),
    audit: (q: URLSearchParams) => req<AuditView>(`/auth/provider/audit?${q}`),
  },
  settings: {
    get: () => req<SettingsView>('/settings/'),
    save: (values: Record<string, unknown>) =>
      req<SettingsView>('/settings/', { method: 'PUT', body: JSON.stringify({ values }) }),
    restart: () => req<{ restarting: boolean }>('/settings/restart', { method: 'POST' }),
  },
  plugins: {
    get: () => req<PluginsView>('/plugins/'),
    refresh: () => req<PluginsView>('/plugins/catalog/refresh', { method: 'POST' }),
    install: (id: string, version?: string) =>
      req<PluginsView>('/plugins/install', { method: 'POST', body: JSON.stringify({ id, version }) }),
    upload: async (file: File) => {
      const fd = new FormData(); fd.append('file', file)
      const r = await fetch(`${BASE}/plugins/upload`, { method: 'POST', body: fd })
      checkSignedIn('/plugins/upload', r)
      if (!r.ok) throw new Error(`API ${r.status}: ${await r.text()}`)
      return r.json() as Promise<PluginsView>
    },
    act: (id: string, action: 'enable' | 'disable' | 'rollback' | 'remove') =>
      req<PluginsView>(`/plugins/${encodeURIComponent(id)}/${action}`, { method: 'POST' }),
    safeMode: (on: boolean) => req<PluginsView>('/plugins/safe-mode', { method: 'PUT', body: JSON.stringify({ on }) }),
    licence: (text: string) => req<PluginsView>('/plugins/licence', { method: 'PUT', body: JSON.stringify({ text }) }),
    removeLicence: () => req<PluginsView>('/plugins/licence', { method: 'DELETE' }),
    restart: () => req<{ restarting: boolean }>('/plugins/restart', { method: 'POST' }),
  },

  persist: {
    tables:  () => req<PersistedData>('/persist/tables'),
    drop:    (tables: string[]) => req<{ dropped: string[]; refused: { table: string; reason: string }[] }>(
      '/persist/drop', { method: 'POST', body: JSON.stringify({ tables }) }),
    compact: () => req<{ before_bytes: number; after_bytes: number }>('/persist/compact', { method: 'POST' }),
  },

  reports: {
    list:    () => req<ReportsData>('/reports/'),
    viewer:  () => req<ReportViewer>('/reports/viewer'),
    drop:    (reports: string[]) => req<{ dropped: string[]; refused: { report: string; reason: string }[] }>(
      '/reports/drop', { method: 'POST', body: JSON.stringify({ reports }) }),
    update:  (name: string, fields: { title?: string; folder?: string; description?: string; tags?: string[] }) =>
      req<{ ok: boolean }>(`/reports/${encodeURIComponent(name)}`, { method: 'PATCH', body: JSON.stringify(fields) }),
    compact: () => req<{ before_bytes: number; after_bytes: number }>('/reports/compact', { method: 'POST' }),
  },

  diagnostics: () => req<{ install: 'docker' | 'desktop' | 'source'; version: string; text: string }>('/diagnostics/'),

  projects: {
    list:   ()           => req<Project[]>('/projects/'),
    get:    (id: string) => req<Project>(`/projects/${id}`),
    /** The project's working copy: unsaved edits included, everyone's (src/live). */
    live:   (id: string) => req<Project & Snapshot & { access?: { edit: boolean; run: boolean } }>(`/projects/${id}/live`),
    ops:    (id: string, client: string, ops: OpItem[], since: number) =>
      req<OpsAnswer>(`/projects/${id}/ops`, { method: 'POST', body: JSON.stringify({ client, ops, since }) }),
    discard: (id: string) => req<Project & Snapshot>(`/projects/${id}/discard`, { method: 'POST' }),
    lock:   (id: string, flow_id: string, node_id: string) =>
      req<unknown>(`/projects/${id}/lock`, { method: 'POST', body: JSON.stringify({ flow_id, node_id }) }),
    unlock: (id: string, flow_id: string, node_id: string, force = false) =>
      req<unknown>(`/projects/${id}/unlock${force ? '?force=true' : ''}`, { method: 'POST', body: JSON.stringify({ flow_id, node_id }) }),
    create: (name: string, description?: string) =>
      req<Project>('/projects/', { method: 'POST', body: JSON.stringify({ name, description }) }),
    save: (id: string, payload: object) =>
      req<Project & { unsaved: boolean; persist_dropped?: string[]; persist_refused?: { table: string; reason: string }[];
                      reports_dropped?: string[]; reports_refused?: { report: string; reason: string }[] }>(
        `/projects/${id}`, { method: 'PUT', body: JSON.stringify(payload) }),
    leftBehind: (id: string, flows: object[]) =>
      req<{ tables: LeftBehindTable[]; reports: LeftBehindReport[] }>(`/projects/${id}/left-behind`, { method: 'POST', body: JSON.stringify({ flows }) }),
    delete: (id: string, dropPersisted = false, dropReports = false) =>
      req<{ dropped_tables: string[]; dropped_reports: string[] }>(
        `/projects/${id}?drop_persisted=${dropPersisted}&drop_reports=${dropReports}`, { method: 'DELETE' }),
    deletePreview: (id: string, flowId?: string) =>
      req<DeletePreview>(`/projects/${id}/delete-preview${flowId ? `?flow_id=${encodeURIComponent(flowId)}` : ''}`),
    trash:   () => req<TrashedProject[]>('/projects/trash/'),
    restore: (id: string) => req<Project>(`/projects/trash/${id}/restore`, { method: 'POST' }),
    purge:   (id: string) => req<void>(`/projects/trash/${id}`, { method: 'DELETE' }),
    fromExample: (example: string, name?: string) =>
      req<Project>('/projects/from-example', { method: 'POST', body: JSON.stringify({ example, name }) }),
    exportBundle: (id: string, flowId?: string) =>
      req<FlowBundle>(`/projects/${id}/export${flowId ? `?flow_id=${encodeURIComponent(flowId)}` : ''}`),
    importPreview: (bundle: FlowBundle) =>
      req<ImportPreview>('/projects/import/preview', { method: 'POST', body: JSON.stringify({ bundle }) }),
    importBundle: (bundle: FlowBundle, connection_map: Record<string, string | null>, project_id?: string) =>
      req<Project>('/projects/import', { method: 'POST', body: JSON.stringify({ bundle, connection_map, project_id }) }),
  },

  library: {
    list: (includeDeprecated = true) =>
      req<LibraryEntry[]>(`/function-library/?include_deprecated=${includeDeprecated}`),
    create: (e: { name: string; code: string; description?: string; imports?: string; tags?: string[] }) =>
      req<LibraryEntry>('/function-library/', { method: 'POST', body: JSON.stringify(e) }),
    edit: (id: string, e: Partial<Pick<LibraryEntry, 'name' | 'code' | 'description' | 'imports' | 'tags'>>) =>
      req<LibraryEntry>(`/function-library/${id}`, { method: 'PUT', body: JSON.stringify(e) }),
    deprecate: (id: string, note: string, deprecated = true) =>
      req<LibraryEntry>(`/function-library/${id}/deprecate`, { method: 'POST', body: JSON.stringify({ note, deprecated }) }),
    remove: (id: string) => req<void>(`/function-library/${id}`, { method: 'DELETE' }),
    functionsIn: (functions: string, provenance: Record<string, any> = {}) =>
      req<{ functions: FlowFunction[]; error?: string }>('/function-library/functions',
        { method: 'POST', body: JSON.stringify({ functions, provenance }) }),
    proposeImports: (code: string, flow_imports: string) =>
      req<{ imports: string }>('/function-library/propose-imports', { method: 'POST', body: JSON.stringify({ code, flow_imports }) }),
    insert: (b: { functions: string; imports: string; provenance: Record<string, any>; entry_id: string;
                  on_conflict?: 'ask' | 'replace' | 'rename'; new_name?: string }) =>
      req<LibraryResult>('/function-library/insert', { method: 'POST', body: JSON.stringify(b) }),
    updateCopy: (b: { functions: string; imports: string; provenance: Record<string, any>; name: string }) =>
      req<LibraryResult>('/function-library/update-copy', { method: 'POST', body: JSON.stringify(b) }),
    exportAll: () => req<object>('/function-library/export'),
    importAll: (data: object) =>
      req<{ functions_added: number; functions_skipped: number; custom_processors_added: number }>(
        '/function-library/import', { method: 'POST', body: JSON.stringify(data) }),
  },

  connections: {
    list:   () => req<Connection[]>('/connections/'),
    create: (data: object) =>
      req<Connection>('/connections/', { method: 'POST', body: JSON.stringify(data) }),
    update: (id: string, data: object) =>
      req<Connection>(`/connections/${id}`, { method: 'PUT', body: JSON.stringify(data) }),
    delete: (id: string) => req<void>(`/connections/${id}`, { method: 'DELETE' }),
    test:   (id: string) =>
      req<{ ok: boolean; error?: string }>(`/connections/${id}/test`, { method: 'POST' }),
    exportAll: (variables = true) => req<ConnectionBundle>(`/connections/export?variables=${variables}`),
    importPreview: (bundle: ConnectionBundle) =>
      req<ConnectionImportPreview>('/connections/import/preview', { method: 'POST', body: JSON.stringify({ bundle }) }),
    importAll: (bundle: ConnectionBundle, on_conflict: Record<string, string>, variables: boolean) =>
      req<ConnectionImportResult>('/connections/import', { method: 'POST', body: JSON.stringify({ bundle, on_conflict, variables }) }),
  },

  metadata: {
    listVars:  (scope = 'global') => req<Variable[]>(`/metadata/variables?scope=${scope}`),
    createVar: (data: object) =>
      req<Variable>('/metadata/variables', { method: 'POST', body: JSON.stringify(data) }),
    deleteVar: (id: string) => req<void>(`/metadata/variables/${id}`, { method: 'DELETE' }),
  },

  execute: {
    // Send the full live flow state so the backend always runs what's on screen,
    // not a potentially stale on-disk version.
    run: (project_id: string, flow_id: string, flow_state: object, start_from_node?: string, resume_from_node?: string) =>
      req<{ status: string }>('/execute/run', {
        method: 'POST',
        body: JSON.stringify({ project_id, flow_id, flow_state, start_from_node, resume_from_node }),
      }),
    /** Stop a running flow (the Stop button). false: it wasn't running. */
    cancel: (project_id: string, flow_id: string) =>
      req<{ cancelled: boolean }>('/execute/cancel', { method: 'POST', body: JSON.stringify({ project_id, flow_id }) }),
    /** Values the flow keeps between runs (set_state in node code). */
    state: (project_id: string, flow_id: string) =>
      req<{ state: { key: string; value: unknown; updated_at: string }[] }>(
        `/execute/state/${encodeURIComponent(project_id)}/${encodeURIComponent(flow_id)}`),
    clearState: (project_id: string, flow_id: string, key?: string) =>
      req<{ removed: number }>(`/execute/state/${encodeURIComponent(project_id)}/${encodeURIComponent(flow_id)}`
        + (key ? `?key=${encodeURIComponent(key)}` : ''), { method: 'DELETE' }),
    flushPersist: (table_name: string, target = 'local') =>
      req<{ flushed: string }>('/execute/flush-persist', {
        method: 'POST',
        body: JSON.stringify({ table_name, target }),
      }),
    inspectFrame: (project_id: string, node_id: string, limit = 500) =>
      req<{ schema: object[]; rows: object[]; total: number }>(
        `/execute/frame/${project_id}/${node_id}?limit=${limit}`
      ),
    clearCache: (project_id: string, flow_id: string) =>
      req<void>(`/execute/clear-cache?project_id=${project_id}&flow_id=${flow_id}`, { method: 'POST' }),
    estimate: (project_id: string, node_ids: string[]) =>
      req<{ rows: number; load_bytes: number; room: number | null; room_why: string;
            inputs: { node_id: string; rows: number; load_bytes: number }[] }>(
        `/execute/estimate/${encodeURIComponent(project_id)}?node_ids=${node_ids.map(encodeURIComponent).join(',')}`),
    running: (project_id: string) =>
      req<{ flow_ids: string[] }>(`/execute/running?project_id=${encodeURIComponent(project_id)}`),
  },

  runs: {
    list: (project_id?: string, limit = 50) =>
      req<RunRow[]>(`/runs/${project_id ? `?project_id=${project_id}&limit=${limit}` : `?limit=${limit}`}`),
  },

  frameColumns: (project_id: string, node_id: string) =>
    req<{ ran: boolean; columns: { name: string; dtype: string }[] }>(
      `/metadata/frame-columns?project_id=${encodeURIComponent(project_id)}&node_id=${encodeURIComponent(node_id)}`),

  capabilities: () => req<{
    engines: { name: string; label: string; description: string; tier: string;
               language: string; needs_target_connection: boolean; source: string;
               available: boolean; unavailable_reason?: string }[]
    plugins: { name: string; loaded: boolean; error?: string }[]
    templates?: { kind: string; name: string; code: string; description: string; source: string }[]
    examples?: { name: string; description: string; source: string }[]
    connection_types?: ConnectionType[]
    database_types?: DatabaseType[]
    plugin_api?: string
    helpers?: HelperDoc[]
    snippets?: Snippet[]
    features: Record<string, boolean>
  }>('/capabilities/'),

  toCode: (body: { engine: string; node_data: object; project_id?: string; parent_ids: string[] }) =>
    req<{ code: string }>('/capabilities/to-code', { method: 'POST', body: JSON.stringify(body) }),

  buildFlow: (flow_state: object) =>
    req<{ nodes: { node_id: string; label: string; code: string }[]; errors: any[] }>(
      '/agent/build-flow', { method: 'POST', body: JSON.stringify({ flow_state }) }),

  customProcessors: {
    list: () => req<any[]>('/custom-processors/'),
    create: (data: object) =>
      req<any>('/custom-processors/', { method: 'POST', body: JSON.stringify(data) }),
    delete: (id: string) => req<void>(`/custom-processors/${id}`, { method: 'DELETE' }),
  },

  explore: {
    sources: () =>
      req<{ frames: ExploreFrame[]; persisted: ExplorePersisted[]; connections: { name: string; dialect: string; browser?: BrowserSettings }[] }>(
        '/explore/sources'),
    /** Every visible object, or one schema's, or a search across schemas (run in the database). */
    tables: (connection: string, opts: { schema?: string; q?: string } = {}) =>
      req<{ tables: ExploreTable[]; truncated: boolean }>(`/explore/tables?${new URLSearchParams(
        { connection, ...(opts.schema != null ? { schema: opts.schema } : {}), ...(opts.q ? { q: opts.q } : {}) })}`),
    schemas: (connection: string) =>
      req<{ schemas: { schema: string; count: number | null }[]; settings: BrowserSettings }>(
        `/explore/schemas?${new URLSearchParams({ connection })}`),
    browserSettings: (connection: string, settings: Partial<BrowserSettings>) =>
      req<{ settings: BrowserSettings }>('/explore/browser-settings', { method: 'PUT', body: JSON.stringify({ connection, settings }) }),
    schema: (source: ExploreSource) =>
      req<{ fields: ExploreField[]; rows?: number | null }>(
        `/explore/schema?${new URLSearchParams(source as Record<string, string>)}`),
    query: (source: ExploreSource, payload: object) =>
      req<ExploreQueryResult>('/explore/query', { method: 'POST', body: JSON.stringify({ source, payload }) }),
    node: (source: ExploreSource, payload: object, mode: 'dataset' | 'chart', engine?: 'sql' | 'pandas') =>
      req<{ node: { label: string; engine: string; code: string; target_connection?: string }; notes: string[] }>(
        '/explore/node', { method: 'POST', body: JSON.stringify({ source, payload, mode, engine }) }),
    /** Save the chart as a live report's draft (published from the viewer's Drafts). */
    report: (source: ExploreSource, payload: object, chart: object, name: string, folder?: string, description?: string) =>
      req<{ draft: string; code: string; notes: string[] }>(
        '/explore/report', { method: 'POST', body: JSON.stringify({ source, payload, chart, name, folder, description }) }),
    drillConfig: (source: ExploreSource) =>
      req<{ config: ExploreDrillConfig | null }>(`/explore/drill-config?${new URLSearchParams(source as Record<string, string>)}`),
    saveDrillConfig: (source: ExploreSource, config: ExploreDrillConfig | null) =>
      req<{ config: ExploreDrillConfig | null }>('/explore/drill-config',
        { method: 'PUT', body: JSON.stringify({ source, config }) }),
    drill: (source: ExploreSource, payload: object, row: Record<string, unknown>) =>
      req<{ rows: Record<string, unknown>[]; truncated: boolean; sql: string; applied: string[];
            unmapped: string[]; connection: string; dialect: string }>(
        '/explore/drill', { method: 'POST', body: JSON.stringify({ source, payload, row }) }),
  },

  agent: {
    generate: (project_id: string, request: string, node_type: 'processor' | 'chart' | 'report', upstream_node_id?: string, engine: string = 'pandas') =>
      req<{ code: string | null; error: string | null; provider: string | null; had_context: boolean }>('/agent/generate', {
        method: 'POST',
        body: JSON.stringify({ project_id, request, node_type, upstream_node_id, engine }),
      }),
    listProviders: () =>
      req<AgentProvider[]>('/agent/providers'),
    createProvider: (data: object) =>
      req<AgentProvider>('/agent/providers', { method: 'POST', body: JSON.stringify(data) }),
    updateProvider: (id: string, data: object) =>
      req<AgentProvider>(`/agent/providers/${id}`, { method: 'PUT', body: JSON.stringify(data) }),
    activateProvider: (id: string) =>
      req<{ ok: boolean }>(`/agent/providers/${id}/activate`, { method: 'POST' }),
    testProvider: (id: string) =>
      req<{ ok: boolean; error?: string; sample?: string }>(`/agent/providers/${id}/test`, { method: 'POST' }),
    deleteProvider: (id: string) =>
      req<void>(`/agent/providers/${id}`, { method: 'DELETE' }),
  },
  // Desktop edition only (features.desktop): data locations, first run, logs
  desktop: {
    info: () => req<DesktopInfo>('/desktop/'),
    welcomeSeen: () => req<void>('/desktop/welcome-seen', { method: 'POST' }),
    showWelcomeAgain: () => req<void>('/desktop/welcome-seen', { method: 'DELETE' }),
    log: (name: string) =>
      req<{ name: string; size: number; truncated: boolean; text: string }>(`/desktop/logs/${encodeURIComponent(name)}`),
    open: (folder: 'data' | 'projects' | 'logs') =>
      req<void>('/desktop/open', { method: 'POST', body: JSON.stringify({ folder }) }),
  },
}

export interface DesktopInfo {
  version: string
  data_dir: string
  projects_dir: string
  logs_dir: string
  secret_key: string
  database: string
  logs: { name: string; size: number }[]
  welcome_seen: boolean
}
