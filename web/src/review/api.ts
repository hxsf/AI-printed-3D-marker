import type { PreviewMaterial } from './previewMaterials'
import type { ModelJob } from './modelJob'
import type { SelectedRoot } from './selectedImport'

export type Point = [number, number, number]
export type EntityKind = 'face' | 'edge' | 'part'

export interface Reference {
  preview_id: string
  kind: EntityKind
  entity_id: string
}

export interface CadIdentity {
  model_uid: string
  preview_id: string
  part_id: string
  version: string
  geometry_sha256: string
}

export interface CadReference extends CadIdentity {
  kind: 'face' | 'edge'
  element_id: string
}

interface Locator {
  element_id: string
  glb_node: number
  description?: { geometry_type: string; bbox_mm?: { min: Point; max: Point } }
  reference: CadReference
}

export interface GeometryIndex {
  schema: 'cad-geometry-index/v1'
  identity: CadIdentity
  units?: string
  parts?: string[]
  faces: Locator[]
  edges: Locator[]
}

export interface Preview {
  id: string
  session_id: string
  model_uid?: string
  attempt_id: string
  input_revision: number
  binding_status: 'bound' | 'legacy_unverified'
  cad_identity: CadIdentity | null
  base_preview_id: string | null
  source_commit_id?: string
  parameters?: {
    edited_recess_depth_mm?: number; side_mm?: number; thickness_mm?: number; hole_diameter_mm?: number; pocket_depth_mm?: number; units?: string
    part_labels?: Record<string, string>
    boxes?: Record<string, { Length: number; Width: number; Height: number; xyz_mm: number[] }>
    through_holes_mm?: { x_mm: number; y_mm: number; diameter_mm: number }[]
  }
  sample_recess_wall?: string
  geometry_refs: Omit<Reference, 'preview_id'>[]
  snapshot: { manifest_sha256?: string; artifacts: { name: string; download_url: string; sha256: string; byte_length: number }[] } | null
}

// A trial is a review-only receipt. It deliberately cannot stand in for
// a Preview at approval, slicing, source-edit or annotation call sites.
export interface TrialCandidate {
  request_id: string
  candidate_id: string
  parent: { identity: CadIdentity; manifest_sha256: string }
  identity: CadIdentity
  manifest_sha256: string
  before_mm: number
  after_mm: number
  gap_mm?: number
  overlap_mm3?: number
  left_top_mm?: number
  added_mm3?: number
  pocket_depth_mm?: number
  floor_z_mm?: number
  removed_mm3?: number
  artifacts: NonNullable<Preview['snapshot']>['artifacts']
  native_file?: { name: 'model.FCStd'; media_type: 'application/octet-stream'; byte_length: number; sha256: string }
}

export const previewSourcePath = (id: string) => `/v1/previews/${encodeURIComponent(id)}/source-version`

export interface Section {
  schema: 'cad-section/v1'
  identity: CadIdentity
  plane: {
    equation: string
    origin: Point
    normal: Point
    horizontal_axis: Point
    vertical_axis: Point
  }
  edges: { geometry_type: string; start_mm: Point; end_mm: Point }[]
}

export interface Annotation {
  id: string
  reference: Reference
  text: string
}

export interface SessionSource { id: string; name: string; fixtureReplay?: boolean; projectId?: string }
export interface SessionEvent {
  id: number
  session_id: string
  attempt_id: string
  preview_id: string | null
  kind: string
  payload: { input_revision?: number; submission_id?: string; request_sha256?: string; message_id?: number; message?: string; outcome?: string; stage?: "cad_build" | "model_comment" | "scripted_reply" | "scripted_tool" | "source_tool"; previous_attempt_id?: string; material?: PreviewMaterial
    source_edit?: { base_preview_id: string; target_part: string; target_pick?: number | null
      model_intent?: string | null; added_mm3?: number | null; removed_mm3?: number | null }
  }
}

export interface SessionAttempt {
  id: string
  session_id: string
  base_preview_id: string | null
  input_revision: number
  goal: string
  state: 'running' | 'superseded' | 'completed' | 'failed' | 'awaiting_input'
  worker_job?: ModelJob
  acceptance_event?: SessionEvent
  submission_id?: string
  parameter_edit?: { parameter_id: string; value: number; result_preview_id: string | null }
  source_dialogue?: {
    message_id?: number
    clarification_of?: string
    clarification?: { need: 'source_question' | 'source_targets' | 'source_opening_value' | 'source_bore_value' | 'source_washer_diameter' | 'source_washer_command' | 'source_washer_parameter' | 'source_washer_thickness' | 'source_pocket_depth' | 'source_pocket_increment' | 'source_layout' | 'source_unchanged'; message: string }
  }
  sample_recess_edit?: {
    message_id: number; attachment_id: string; depth_mm: number | null; scripted_replay?: boolean; archived_preview_id?: string
    clarification?: { need: 'target' | 'depth' | 'valid_depth'; message: string }; clarification_of?: string
  }
}

export function matchesAcceptance(event: SessionEvent | undefined, attempt: SessionAttempt): event is SessionEvent {
  return Boolean(event && Number.isSafeInteger(event.id) && event.id > 0 &&
    event.session_id === attempt.session_id && event.attempt_id === attempt.id && event.preview_id === null &&
    event.payload.input_revision === attempt.input_revision &&
    (event.kind === 'attempt_started' || event.kind === 'attempt_corrected' || event.kind === 'attempt_resumed'))
}

export interface SessionState {
  id: string
  model_uid?: string
  input_revision: number
  current_attempt_id: string | null
  current_preview_id: string | null
  state: 'idle' | 'running'
  worker_job?: ModelJob
  recent_worker_claim_rejection?: 'worker_owner_mismatch'
  recent_worker_claim_rejection_ttl_ms?: number
  sample_recess_edit_available?: boolean
  local_initial_available?: boolean
  pcb_trial_available?: boolean
  pcb_trial_history_available?: boolean
  selected_agent_mode?: 'responses-v1'
  selected_import_available?: boolean
  selected_create_available?: boolean
  selected_native_available?: boolean
  selected_pocket_continuation?: 'live-v1' | 'resume-v1'
  selected_root?: SelectedRoot
  scripted_replay?: boolean
}

export interface SessionReview extends SessionSource {
  selectedSource?: { preview_id: string; source: {
    model_uid: string; source_commit_id: string; parent_commit_id: string | null
  } | null }
  claimRejectionUntil?: number
  previews: Preview[]
  events: SessionEvent[]
  attempts: Record<string, SessionAttempt>
  status: SessionState
}

export interface ReviewProject { project: string; sessions: SessionReview[] }

export class RequestError extends Error {
  constructor(readonly code: string, message: string, readonly status?: number, readonly activeSessionId?: string) {
    super(message)
  }
}

export async function request(path: string, signal?: AbortSignal, body?: unknown, auth?: Record<string, string>) {
  const response = await fetch(path, body === undefined ? { signal } : {
    signal,
    method: 'POST',
    redirect: auth ? 'error' : undefined,
    headers: { ...auth, 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
  if (!response.ok) {
    const error = await response.json().catch(() => null)
    throw new RequestError(error?.error?.code ?? 'http_error',
      error?.error?.message ?? `请求失败（HTTP ${response.status}）`, response.status, error?.error?.active_session_id)
  }
  return response
}

export async function json<T>(path: string, signal?: AbortSignal, body?: unknown, auth?: Record<string, string>): Promise<T> {
  return (await request(path, signal, body, auth)).json()
}

export async function writeError(error: unknown, projectId?: string) {
  if (!(error instanceof RequestError)) return errorMessage(error)
  if (error.code === 'worker_job_pending') return '此会话的重建尚未结算。请稍后核对版本再重试。'
  if (error.code !== 'project_busy' || !error.activeSessionId) return errorMessage(error)
  const id = error.activeSessionId
  let name = id.slice(0, 8)
  if (projectId) {
    const member = await json<{ session_id: string; project_id: string; name: string }>(
      '/v1/projects/' + encodeURIComponent(projectId) + '/sessions/' + encodeURIComponent(id),
      AbortSignal.timeout(4000)).catch(() => null)
    if (member?.project_id === projectId && member.session_id === id) name = member.name
  }
  return '提交时「' + name + '」占用此项目。输入已保留，未排队。请在结束后核对版本再重试。'
}

export async function loadProject(signal: AbortSignal, previous?: ReviewProject,
  target?: { project: string; sessions: SessionSource[] }, pushed?: SessionEvent[]): Promise<ReviewProject> {
  const session = new URLSearchParams(location.search).get('session')
  const catalog = previous ?? target ?? (session
    ? { project: 'AI-printed-3D-marker', sessions: [{ id: session, name: '模型评审' }] }
    : await json<{ project: string; sessions: SessionSource[] }>('/workbench-sessions.json', signal))
  if (!Array.isArray(catalog.sessions)) throw new Error('找不到工作台会话配置')
  const sessions = await Promise.all(catalog.sessions.map(source =>
    loadSession(source, signal, previous?.sessions.find(item => item.id === source.id),
      catalog.sessions.length === 1 ? pushed : undefined)))
  return previous && sessions.every((session, i) => session === previous.sessions[i])
    ? previous : { project: catalog.project, sessions }
}

async function loadSession(source: SessionSource, signal: AbortSignal, previous?: SessionReview,
  pushed?: SessionEvent[]): Promise<SessionReview> {
  const root = `/v1/sessions/${encodeURIComponent(source.id)}`
  const updates = pushed ?? []
  let cursor = previous?.events.at(-1)?.id ?? 0
  while (!pushed) {
    const page = await json<SessionEvent[]>(`${root}/events?after=${cursor}`, signal)
    updates.push(...page)
    if (page.length < 1000) break
    cursor = page[page.length - 1].id
  }
  if (updates.some((event, i) => event.session_id !== source.id || !Number.isSafeInteger(event.id) ||
      event.id <= (i ? updates[i - 1].id : previous?.events.at(-1)?.id ?? 0))) {
    throw new Error('会话事件顺序或来源不符')
  }
  // Charge the entire round trip to the hint's lifetime. A deferred response
  // or a slow preview/attempt read cannot renew an old rejection.
  const requested = performance.now()
  const [status, listed] = await Promise.all([
    json<SessionState>(root, signal),
    !previous || updates.some(event => event.kind === 'preview')
      ? json<Preview[]>(`${root}/previews`, signal).then(fresh => fresh.map(preview =>
        previous?.previews.find(saved => saved.id === preview.id) ?? preview))
      : Promise.resolve(previous.previews),
  ])
  // An import can finish between the events read and the status read. Never
  // reuse an empty list or an older binding merely because there was no event.
  const rootChanged = JSON.stringify(status.selected_root) !== JSON.stringify(previous?.status.selected_root)
  const binding = status.selected_root
  const savedSource = previous?.selectedSource
  const previews = binding && previous && listed === previous.previews &&
      (rootChanged || !listed.some(p => p.id === binding.preview_id))
    ? await json<Preview[]>(root + '/previews', signal) : listed
  const ttl = status.recent_worker_claim_rejection_ttl_ms ?? 0
  const claimRejectionUntil = status.recent_worker_claim_rejection === 'worker_owner_mismatch' &&
    Number.isSafeInteger(ttl) && ttl > 0 && ttl <= 5000 ? requested + ttl : undefined
  if (previous && !updates.length &&
      status.input_revision === previous.status.input_revision && status.state === previous.status.state &&
      status.current_attempt_id === previous.status.current_attempt_id &&
      status.worker_job?.phase === previous.status.worker_job?.phase &&
      status.current_preview_id === previous.status.current_preview_id &&
      status.sample_recess_edit_available === previous.status.sample_recess_edit_available &&
      status.local_initial_available === previous.status.local_initial_available &&
      status.pcb_trial_available === previous.status.pcb_trial_available &&
      status.pcb_trial_history_available === previous.status.pcb_trial_history_available &&
      status.selected_agent_mode === previous.status.selected_agent_mode &&
      status.selected_import_available === previous.status.selected_import_available &&
      status.selected_create_available === previous.status.selected_create_available &&
      status.selected_native_available === previous.status.selected_native_available &&
      status.selected_pocket_continuation === previous.status.selected_pocket_continuation &&
      !rootChanged && (!binding || (listed === previews && savedSource?.source && savedSource.preview_id === binding.preview_id &&
        savedSource.source.source_commit_id === binding.source_commit_id && savedSource.source.parent_commit_id === null &&
        savedSource.source.model_uid === status.model_uid && status.model_uid === previous.status.model_uid)) &&
      status.scripted_replay === previous.status.scripted_replay &&
      !Object.values(previous.attempts).some(attempt => needsRefresh(attempt) && attempt.id !== status.current_attempt_id)) {
    // The live claim hint can change without an event or a job transition.
    return claimRejectionUntil === previous.claimRejectionUntil
      ? previous : { ...previous, status, claimRejectionUntil }
  }
  const attemptIds = new Set(updates.map(event => event.attempt_id))
  if (!previous) previews.forEach(preview => attemptIds.add(preview.attempt_id))
  for (const attempt of Object.values(previous?.attempts ?? {})) {
    if (needsRefresh(attempt)) attemptIds.add(attempt.id)
  }
  if (status.current_attempt_id) attemptIds.add(status.current_attempt_id)
  const attempts = { ...previous?.attempts, ...Object.fromEntries(await Promise.all([...attemptIds].map(async id =>
    [id, await json<SessionAttempt>(`/v1/attempts/${encodeURIComponent(id)}`, signal)] as const))) }
  if (previews.some(preview => preview.session_id !== source.id) ||
    Object.entries(attempts).some(([id, attempt]) => attempt.session_id !== source.id || attempt.id !== id)) {
    throw new Error('读取到不匹配的会话或执行记录，已停止打开')
  }
  const selectedSource = binding && typeof binding.preview_id === 'string' && previews.some(p => p.id === binding.preview_id) &&
      /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/.test(binding.preview_id)
    ? await json<SessionReview['selectedSource']>(previewSourcePath(binding.preview_id), signal).catch(() => undefined)
    : undefined
  return { ...source, status, selectedSource, claimRejectionUntil, previews, attempts, events: [...previous?.events ?? [], ...updates] }
}

// /complete can follow the final attempt event immediately before a new turn.
function needsRefresh(attempt: SessionAttempt) {
  return attempt.state === 'running' || attempt.worker_job?.phase === 'settling'
}

function previewPath(id: string) {
  return `/v1/previews/${encodeURIComponent(id)}`
}

export async function cadQuery<T extends { schema: string }>(
  preview: Preview, schema: T['schema'], body: unknown, signal: AbortSignal,
): Promise<T> {
  // The local CAD worker serves two jobs at once. An open split can briefly use both slots.
  for (let attempt = 0; ; attempt += 1) {
    signal.throwIfAborted()
    try {
      const reply = await json<{ preview_id: string; cad_identity: CadIdentity; result: T & { identity?: CadIdentity } }>(
        `${previewPath(preview.id)}/cad-review`, signal, body,
      )
      const identity = preview.cad_identity
      if (!identity || reply.preview_id !== preview.id || !sameIdentity(reply.cad_identity, identity) ||
          reply.result.schema !== schema || (reply.result.identity && !sameIdentity(reply.result.identity, identity))) {
        throw new RequestError('invalid_reference', 'CAD 结果与当前归档快照不匹配')
      }
      return reply.result
    } catch (error) {
      if (!(error instanceof RequestError) || error.code !== 'cad_busy' || attempt === 8) throw error
      await new Promise<void>((resolve, reject) => {
        const timer = window.setTimeout(() => {
          signal.removeEventListener('abort', stop)
          resolve()
        }, Math.min(350 * (attempt + 1), 1000))
        function stop() {
          clearTimeout(timer)
          reject(signal.reason)
        }
        if (signal.aborted) stop()
        else signal.addEventListener('abort', stop, { once: true })
      })
    }
  }
}

export function assetUrl(preview: Preview, name: string) {
  const artifact = preview.snapshot?.artifacts.find(item => item.name === name)
  const path = `${previewPath(preview.id)}/artifacts/${name}`
  return artifact?.download_url === path ? path : undefined
}

function requireAsset(preview: Preview, name: string) {
  const path = assetUrl(preview, name)
  if (!path) throw new RequestError('missing_asset', `快照缺少 ${name}`)
  return path
}

export const archiveContextMessage = '无法校验归档。请在本机打开 http://127.0.0.1，或使用浏览器信任的 HTTPS 地址。'
export const archiveContextAvailable = () => globalThis.isSecureContext && Boolean(globalThis.crypto?.subtle)

export async function archiveSha256(bytes: ArrayBuffer) {
  if (!archiveContextAvailable()) throw new RequestError('secure_context_required', archiveContextMessage)
  return Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256', bytes)),
    byte => byte.toString(16).padStart(2, '0')).join('')
}

export async function loadVerifiedArtifact(preview: Preview, name: string, signal: AbortSignal) {
  const path = requireAsset(preview, name)
  const artifact = preview.snapshot!.artifacts.find(item => item.name === name)!
  return loadVerifiedBytes(path, artifact, signal)
}

export async function loadVerifiedBytes(path: string, artifact: { byte_length: number; sha256: string }, signal: AbortSignal) {
  const bytes = await (await request(path, signal)).arrayBuffer()
  const digest = await archiveSha256(bytes)
  signal.throwIfAborted()
  if (bytes.byteLength !== artifact.byte_length || digest !== artifact.sha256) {
    throw new RequestError('invalid_asset', '下载资产与归档摘要不符')
  }
  return bytes
}

export async function loadIndex(preview: Preview, signal: AbortSignal): Promise<GeometryIndex> {
  const bytes = await loadVerifiedArtifact(preview, 'geometry-index.json', signal)
  return JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bytes))
}

export function loadGlb(preview: Preview, signal: AbortSignal) {
  return loadVerifiedArtifact(preview, 'model.glb', signal)
}

export function sameRevision(a: CadIdentity, b: CadIdentity) {
  return a.model_uid === b.model_uid && a.preview_id === b.preview_id &&
    a.version === b.version && a.geometry_sha256 === b.geometry_sha256
}

export function sameIdentity(a: CadIdentity, b: CadIdentity) {
  return a.part_id === b.part_id && sameRevision(a, b)
}

export function matchesCadReference(preview: Preview, cad: CadReference, api?: Reference) {
  const identity = preview.cad_identity
  const entity = `${cad.part_id}/${cad.element_id}`
  return Boolean(identity && sameRevision(cad, identity) &&
    (!api || (api.preview_id === preview.id && api.kind === cad.kind && api.entity_id === entity)) &&
    preview.geometry_refs.some(ref => ref.kind === cad.kind && ref.entity_id === entity))
}

export async function loadSection(preview: Preview, signal: AbortSignal) {
  const section = await json<Section>(requireAsset(preview, 'section.json'), signal)
  if (section.schema !== 'cad-section/v1' || !preview.cad_identity ||
      !sameIdentity(section.identity, preview.cad_identity)) {
    throw new RequestError('invalid_reference', '剖面与当前快照不匹配')
  }
  return section
}

export function readAnnotations(previewId: string, signal: AbortSignal) {
  return json<Annotation[]>(`${previewPath(previewId)}/annotations`, signal)
}

export async function checkReference(preview: Preview, reference: Reference) {
  if (preview.id !== reference.preview_id || !preview.cad_identity ||
      !preview.geometry_refs.some(item => item.kind === reference.kind && item.entity_id === reference.entity_id)) {
    throw new RequestError('invalid_reference', '几何引用不属于当前预览')
  }
  if (reference.kind === 'part') return
  const resolved = await json<{ api_reference: Reference; cad_reference: CadReference }>(
    `${previewPath(preview.id)}/resolve`, undefined, reference,
  )
  if (resolved.api_reference.preview_id !== reference.preview_id ||
      resolved.api_reference.kind !== reference.kind ||
      resolved.api_reference.entity_id !== reference.entity_id ||
      !matchesCadReference(preview, resolved.cad_reference, reference)) {
    throw new RequestError('invalid_reference', '几何引用与归档快照不匹配')
  }
}

export function saveAnnotation(reference: Reference, text: string) {
  return json<Annotation>(`${previewPath(reference.preview_id)}/annotations`, undefined, { reference, text })
}

export function errorMessage(error: unknown) {
  return error instanceof Error ? error.message : '请求未完成'
}
