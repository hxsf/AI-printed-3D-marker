import type { PreviewMaterial } from './previewMaterials'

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
    units?: string
    part_labels?: Record<string, string>
    boxes?: Record<string, { Length: number; Width: number; Height: number; xyz_mm: number[] }>
  }
  geometry_refs: Omit<Reference, 'preview_id'>[]
  snapshot: { manifest_sha256?: string; artifacts: { name: string; download_url: string; sha256: string; byte_length: number }[] } | null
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

export interface SessionSource {
  id: string; name: string; projectId?: string; readOnlyStep?: boolean
  archiveStart?: boolean
  sourceCopy?: { binding: import('./projectDirectory').FrozenStart; file: import('./messageFiles').FileReceipt }
}
export interface EditScope { parts: string[]; add: string[] }
export interface PartChange {
  part_id: string
  type: 'added' | 'modified'
  added_mm3: number | null
  removed_mm3: number | null
}

export interface SessionEvent {
  id: number
  session_id: string
  attempt_id: string
  preview_id: string | null
  kind: string
  payload: { reason?: string; status?: string; input_revision?: number; submission_id?: string; request_sha256?: string; message_id?: number; message?: string; outcome?: string; stage?: string; previous_attempt_id?: string; material?: PreviewMaterial
    source_edit?: { base_preview_id: string; target_part: string | null; target_pick?: number | null; part_changes?: PartChange[]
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
  build_review?: 'draft' | 'incomplete' | 'reply'
  archived_worker_build?: boolean
  acceptance_event?: SessionEvent
  submission_id?: string
  parameter_edit?: { parameter_id: string; value: number; result_preview_id: string | null }
  source_dialogue?: {
    message_id?: number
    clarification_of?: string
    clarification?: { need: 'source_question'; message: string; after_build_preview_id?: string; edit_scope?: EditScope }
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
  recoverable_question_id?: string
  state: 'idle' | 'running'
}

export interface SessionReview extends SessionSource {
  previews: Preview[]
  events: SessionEvent[]
  attempts: Record<string, SessionAttempt>
  status: SessionState
  beforeRevision?: number
  eventCursor: number
  messageCursor?: number
}

export interface ReviewProject { project: string; sessions: SessionReview[] }

// A question may follow a successful build. Only its owning message can
// expose that specific result while the turn remains open for an answer.
export function archivedAttempt(session: SessionReview, preview: Preview, messageId?: number) {
  const run = session.attempts[preview.attempt_id]
  if (!run || run.id !== preview.attempt_id || run.session_id !== session.id ||
      preview.session_id !== session.id || run.input_revision !== preview.input_revision ||
      run.base_preview_id !== preview.base_preview_id) return
  if (run.state === 'completed') return run
  const question = run.source_dialogue?.clarification
  if (run.state !== 'awaiting_input' || !messageId || run.source_dialogue?.message_id !== messageId ||
      question?.need !== 'source_question' || question.after_build_preview_id !== preview.id ||
      session.status.id !== session.id || !preview.model_uid || preview.model_uid !== session.status.model_uid ||
      preview.binding_status !== 'bound' || !preview.snapshot || !preview.cad_identity) return
  if (preview.base_preview_id !== null && !session.previews.some(parent =>
    parent.id === preview.base_preview_id && parent.session_id === session.id &&
    parent.model_uid === preview.model_uid && parent.input_revision < preview.input_revision &&
    parent.binding_status === 'bound' && parent.snapshot && parent.cad_identity)) return
  return run
}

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
  if (error.code !== 'project_busy' || !error.activeSessionId) return errorMessage(error)
  const id = error.activeSessionId
  let name = id.slice(0, 8)
  if (projectId) {
    const member = await json<{ session_id: string; project_id: string; name: string }>(
      '/v1/projects/' + encodeURIComponent(projectId) + '/sessions/' + encodeURIComponent(id),
      AbortSignal.timeout(4000)).catch(() => null)
    if (member?.project_id === projectId && member.session_id === id) name = member.name
  }
  return '提交时「' + name + '」占用此项目。输入已保留，未执行。请在结束后核对版本再重试。'
}

export async function loadProject(signal: AbortSignal, previous?: ReviewProject,
  target?: { project: string; sessions: SessionSource[] }, pushed?: SessionEvent[], older = false): Promise<ReviewProject> {
  const session = new URLSearchParams(location.search).get('session')
  const catalog = previous ?? target ?? (session
    ? { project: 'AI-printed-3D-marker', sessions: [{ id: session, name: '模型评审' }] }
    : await json<{ project: string; sessions: SessionSource[] }>('/workbench-sessions.json', signal))
  if (!Array.isArray(catalog.sessions)) throw new Error('找不到工作台会话配置')
  const sessions = await Promise.all(catalog.sessions.map(source =>
    loadSession(source, signal, previous?.sessions.find(item => item.id === source.id),
      catalog.sessions.length === 1 ? pushed : undefined, older)))
  return previous && sessions.every((session, i) => session === previous.sessions[i])
    ? previous : { project: catalog.project, sessions }
}

interface ReviewPage {
  status: SessionState
  attempts: SessionAttempt[]
  previews: Preview[]
  events: SessionEvent[]
  before_revision: number | null
  event_cursor: number
  message_cursor?: number
  has_more_events: boolean
}

function checkEvents(session: string, events: SessionEvent[], after: number) {
  if (events.some((event, i) => event.session_id !== session || !Number.isSafeInteger(event.id) ||
      event.id <= (i ? events[i - 1].id : after))) throw new Error('会话事件顺序或来源不符')
}

function mergeEvents(prior: SessionEvent[], events: SessionEvent[]) {
  if (!events.length) return prior
  if ((prior.at(-1)?.id ?? 0) < events[0].id) return prior.concat(events)
  // Pinned parents and late events may also appear in an earlier page.
  return [...new Map([...events, ...prior].map(e => [e.id, e])).values()].sort((a, b) => a.id - b.id)
}

async function loadSession(source: SessionSource, signal: AbortSignal, previous: SessionReview | undefined,
  pushed: SessionEvent[] | undefined, older: boolean): Promise<SessionReview> {
  if (older && previous && !previous.beforeRevision) return previous
  // Progress already comes from the durable stream. Changes to ownership or
  // state go through a single batch read with their authoritative receipts.
  if (previous && pushed?.length && pushed.every(e =>
    e.kind === 'progress' && previous.attempts[e.attempt_id]?.state === 'running')) {
    checkEvents(source.id, pushed, previous.eventCursor)
    return { ...previous, events: mergeEvents(previous.events, pushed), eventCursor: pushed.at(-1)!.id }
  }

  const path = `/v1/sessions/${encodeURIComponent(source.id)}/review-history`
  let current = previous
  while (true) {
    const query = !current ? '' : older ? `?before_revision=${current.beforeRevision}` : `?after=${current.eventCursor}`
    const page = await json<ReviewPage>(path + query, signal)
    const { status, before_revision: before, event_cursor: cursor } = page
    const after = !older && current ? current.eventCursor : 0
    const messageCursor = page.message_cursor ?? 0
    if (status.id !== source.id || page.previews.some(p => p.session_id !== source.id) ||
        page.attempts.some(a => a.session_id !== source.id) ||
        !Number.isSafeInteger(messageCursor) || messageCursor < 0 ||
        !Number.isSafeInteger(cursor) || cursor < after || (page.events.at(-1)?.id ?? 0) > cursor ||
        (page.has_more_events && (older || cursor <= after)) ||
        (before !== null && (!Number.isSafeInteger(before) || before < 1 ||
          (current?.beforeRevision && before >= current.beforeRevision)))) {
      throw new Error('会话历史来源或游标不符，已停止打开')
    }
    checkEvents(source.id, page.events, after)
    if (current && !older && !page.events.length && !page.previews.length &&
        messageCursor === current.messageCursor &&
        status.input_revision === current.status.input_revision && status.state === current.status.state &&
        status.current_attempt_id === current.status.current_attempt_id &&
        status.current_preview_id === current.status.current_preview_id &&
        status.recoverable_question_id === current.status.recoverable_question_id &&
        page.attempts.every(a => current!.attempts[a.id]?.state === a.state &&
          current!.attempts[a.id]?.build_review === a.build_review &&
          current!.attempts[a.id]?.archived_worker_build === a.archived_worker_build)) return current

    const prior = current
    const byId = new Map(prior?.previews.map(p => [p.id, p]))
    const incoming = page.previews.map(p => byId.get(p.id) ?? p)
    const previews = !incoming.length && prior ? prior.previews
      : [...new Map([...incoming, ...byId.values()].map(p => [p.id, p])).values()]
        .sort((a, b) => a.input_revision - b.input_revision)
    const updates = Object.fromEntries(page.attempts.map(a => [a.id, a]))
    const combined = older ? { ...updates, ...prior?.attempts } : { ...prior?.attempts, ...updates }
    const attempts = Object.fromEntries(Object.values(combined)
      .sort((a, b) => a.input_revision - b.input_revision).map(a => [a.id, a]))
    const readOnlyStep = source.readOnlyStep || previews.some(p => p.input_revision === 1 &&
      !p.source_commit_id && p.cad_identity?.version === 'step-frozen-v1')
    current = { ...source, readOnlyStep, previews, attempts, events: mergeEvents(prior?.events ?? [], page.events),
      status: older && prior ? prior.status : status, eventCursor: older && prior ? prior.eventCursor : cursor,
      messageCursor: Math.max(prior?.messageCursor ?? 0, messageCursor),
      beforeRevision: !prior || older ? before ?? undefined : prior.beforeRevision }
    if (!page.has_more_events) return current
  }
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
  const path = name === 'model.stl' ? `${previewPath(preview.id)}/model.stl` : `${previewPath(preview.id)}/artifacts/${name}`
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
