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
  reference: CadReference
}

export interface GeometryIndex {
  schema: 'cad-geometry-index/v1'
  identity: CadIdentity
  faces: Locator[]
  edges: Locator[]
}

export interface Preview {
  id: string
  session_id: string
  attempt_id: string
  binding_status: 'bound' | 'legacy_unverified'
  cad_identity: CadIdentity | null
  base_preview_id: string | null
  geometry_refs: Omit<Reference, 'preview_id'>[]
  snapshot: { artifacts: { name: string; download_url: string }[] } | null
}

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

export interface SessionSource { id: string; name: string; fixtureReplay?: boolean }
export interface SessionEvent {
  id: number
  attempt_id: string
  preview_id: string | null
  kind: string
  payload: { message?: string; goal?: string; outcome?: string }
}

export interface SessionReview extends SessionSource {
  previews: Preview[]
  events: SessionEvent[]
  goals: Record<string, string>
}

export interface ReviewProject { project: string; sessions: SessionReview[] }

export class RequestError extends Error {
  constructor(readonly code: string, message: string) {
    super(message)
  }
}

async function request(path: string, signal?: AbortSignal, body?: unknown) {
  const response = await fetch(path, body === undefined ? { signal } : {
    signal,
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
  if (!response.ok) {
    const error = await response.json().catch(() => null)
    throw new RequestError(error?.error?.code ?? 'http_error',
      error?.error?.message ?? `请求失败（HTTP ${response.status}）`)
  }
  return response
}

async function json<T>(path: string, signal?: AbortSignal, body?: unknown): Promise<T> {
  return (await request(path, signal, body)).json()
}

export async function loadProject(signal: AbortSignal): Promise<ReviewProject> {
  const session = new URLSearchParams(location.search).get('session')
  const catalog = session
    ? { project: 'AI-printed-3D-marker', sessions: [{ id: session, name: '模型评审' }] }
    : await json<{ project: string; sessions: SessionSource[] }>('/workbench-sessions.json', signal)
  if (!Array.isArray(catalog.sessions)) throw new Error('找不到工作台会话配置')
  return { project: catalog.project, sessions: await Promise.all(catalog.sessions.map(async source => {
    const root = `/v1/sessions/${encodeURIComponent(source.id)}`
    const events: SessionEvent[] = []
    const [previews] = await Promise.all([
      json<Preview[]>(`${root}/previews`, signal),
      (async () => {
        let cursor = 0
        while (true) {
          const page = await json<SessionEvent[]>(`${root}/events?after=${cursor}`, signal)
          events.push(...page)
          if (page.length < 1000) break
          cursor = page[page.length - 1].id
        }
      })(),
    ])
    const attemptIds = [...new Set([
      ...events.map(event => event.attempt_id),
      ...previews.map(preview => preview.attempt_id),
    ])]
    const goals = Object.fromEntries(await Promise.all(attemptIds.map(async id => {
      const attempt = await json<{ goal: string }>(`/v1/attempts/${encodeURIComponent(id)}`, signal)
      return [id, attempt.goal] as const
    })))
    return { ...source, previews, events, goals }
  })) }
}

function previewPath(id: string) {
  return `/v1/previews/${encodeURIComponent(id)}`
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

export function loadIndex(preview: Preview, signal: AbortSignal) {
  return json<GeometryIndex>(requireAsset(preview, 'geometry-index.json'), signal)
}

export async function loadGlb(preview: Preview, signal: AbortSignal) {
  return (await request(requireAsset(preview, 'model.glb'), signal)).arrayBuffer()
}

export function sameIdentity(a: CadIdentity, b: CadIdentity) {
  return a.model_uid === b.model_uid && a.preview_id === b.preview_id &&
    a.part_id === b.part_id && a.version === b.version && a.geometry_sha256 === b.geometry_sha256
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
      !sameIdentity(resolved.cad_reference, preview.cad_identity) ||
      resolved.cad_reference.kind !== reference.kind ||
      `${resolved.cad_reference.part_id}/${resolved.cad_reference.element_id}` !== reference.entity_id) {
    throw new RequestError('invalid_reference', '几何引用与归档快照不匹配')
  }
}

export function saveAnnotation(reference: Reference, text: string) {
  return json<Annotation>(`${previewPath(reference.preview_id)}/annotations`, undefined, { reference, text })
}

export function errorMessage(error: unknown) {
  return error instanceof Error ? error.message : '请求未完成'
}
