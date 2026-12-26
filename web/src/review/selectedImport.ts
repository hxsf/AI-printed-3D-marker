import { archiveSha256, sameIdentity } from './api'
import type { CadIdentity, SessionReview, TrialCandidate } from './api'
import { activeProvider, revokeProvider } from './providerAccess'
import type { ProviderScope } from './providerAccess'

export interface SelectedRoot {
  kind: 'rect-pocket-v1'
  input_sha256: string
  preview_id: string
  source_commit_id: string
  input_revision: number
  manifest_sha256: string
  cad_identity: CadIdentity
  depth_mm: number
  max_depth_mm: number
  floor_area_mm2: number
}

// Only these non-secret fields may survive a lost PUT. Never persist a file,
// its name, its bytes, the workbench token or the provider key.
export interface ImportTicket extends ProviderScope {
  submissionId: string
  sha256: string
  version: string
}

const uuid = (value: unknown) => typeof value === 'string' && /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/.test(value)
const digest = (value: unknown) => typeof value === 'string' && /^[a-f0-9]{64}$/.test(value)
const hundredths = (value: number) => Math.round(value * 100)
const scaled = (value: number, scale = 100) => Number.isFinite(value) &&
  Math.abs(value * scale - Math.round(value * scale)) < 1e-7

export function validRoot(root?: SelectedRoot): root is SelectedRoot {
  const cad = root?.cad_identity
  return !!root && !!cad && root.kind === 'rect-pocket-v1' &&
    uuid(root.preview_id) && root.input_revision === 1 &&
    digest(root.input_sha256) && digest(root.manifest_sha256) &&
    typeof root.source_commit_id === 'string' && /^[a-f0-9]{40}$/.test(root.source_commit_id) &&
    cad.version === root.kind && cad.part_id === 'Body' &&
    typeof cad.model_uid === 'string' && cad.model_uid.startsWith('local-pocket-') &&
    uuid(cad.model_uid.slice('local-pocket-'.length)) &&
    typeof cad.preview_id === 'string' && /^preview-[a-f0-9]{64}$/.test(cad.preview_id) && digest(cad.geometry_sha256) &&
    scaled(root.depth_mm) && root.depth_mm >= .1 && hundredths(root.depth_mm) < hundredths(root.max_depth_mm) &&
    scaled(root.max_depth_mm) && root.max_depth_mm >= 2 && root.max_depth_mm <= 49 &&
    scaled(root.floor_area_mm2, 10000) && root.floor_area_mm2 >= 1 && root.floor_area_mm2 <= 198 * 198
}

export function rootKey(root: SelectedRoot) {
  const cad = root.cad_identity
  return [root.kind, root.input_sha256, root.preview_id, root.source_commit_id, root.input_revision,
    root.manifest_sha256, cad.model_uid, cad.preview_id, cad.part_id, cad.version, cad.geometry_sha256,
    root.depth_mm, root.max_depth_mm, root.floor_area_mm2].join('/')
}

// The Git tree is owned by the session. The geometry is owned by the
// kernel's independent CAD identity. Neither identifier can stand in for the other.
export function boundRoot(session?: SessionReview, expected?: string) {
  if (!session?.projectId || !uuid(session.id) || !uuid(session.projectId)) return
  const { status, selectedSource } = session
  const root = status.selected_root
  if (!validRoot(root) || (expected && expected !== session.projectId + '/' + rootKey(root)) ||
      status.selected_import_available || status.selected_create_available || status.id !== session.id ||
      status.current_preview_id !== root.preview_id || status.input_revision !== root.input_revision ||
      selectedSource?.preview_id !== root.preview_id || !selectedSource.source ||
      selectedSource.source.source_commit_id !== root.source_commit_id || selectedSource.source.parent_commit_id !== null ||
      !status.model_uid || selectedSource.source.model_uid !== status.model_uid) return
  const preview = session.previews.find(p => p.id === root.preview_id)
  if (!preview?.cad_identity || preview.session_id !== session.id || preview.binding_status !== 'bound' ||
      preview.model_uid !== status.model_uid || preview.base_preview_id !== null || preview.attempt_id !== status.current_attempt_id ||
      preview.input_revision !== root.input_revision || preview.source_commit_id !== root.source_commit_id ||
      preview.snapshot?.manifest_sha256 !== root.manifest_sha256 || !sameIdentity(preview.cad_identity, root.cad_identity) ||
      preview.parameters?.units !== 'mm' || preview.parameters.pocket_depth_mm !== root.depth_mm ||
      !Array.isArray(preview.snapshot.artifacts) || !preview.snapshot.artifacts.some(a => a?.name === 'model.brep' &&
        a.sha256 === root.cad_identity.geometry_sha256 && a.download_url === '/v1/previews/' + preview.id + '/artifacts/model.brep')) return
  const attempt = session.attempts[preview.attempt_id]
  if (!attempt || attempt.session_id !== session.id || attempt.id !== preview.attempt_id ||
      attempt.input_revision !== root.input_revision || attempt.base_preview_id !== null || attempt.state !== 'completed') return
  return root
}

export function livePocket(session: SessionReview) {
  const s = session.status
  return s.id === session.id && s.state === 'idle' && !s.worker_job && s.pcb_trial_available === true &&
    s.selected_agent_mode === 'responses-v1'
}

function blankPocket(session?: SessionReview) {
  return !!session?.projectId && uuid(session.projectId) && uuid(session.id) && livePocket(session) &&
    (session.status.selected_pocket_continuation === undefined || session.status.selected_pocket_continuation === 'live-v1') &&
    !session.status.selected_root &&
    session.status.input_revision === 0 && session.status.current_preview_id === null &&
    session.status.current_attempt_id === null && !session.previews.length && !Object.keys(session.attempts).length
}

export function canImport(session?: SessionReview) {
  return session?.status.selected_import_available === true && !session.status.selected_create_available && blankPocket(session)
}

export function canCreate(session?: SessionReview) {
  return session?.status.selected_create_available === true && !session.status.selected_import_available && blankPocket(session)
}

export interface PocketLineage {
  root_id: string; parent_id: string
  before_mm: number; step_mm: number | null; after_mm: number | null; total_mm: number | null
}

// R is generation zero. Only a geometry result consumes a generation.
export const pocketGenerationLimit = 8

const shortPocketText = (text: string) => typeof text === 'string' && text.length <= 512 &&
  new TextEncoder().encode(text).byteLength <= 512

// A bare reply is only meaningful after an authenticated operand_mm question.
// Use the same decimal grammar as the root question and compare integer hundredths.
export function pocketOperand(text: string) {
  if (!shortPocketText(text)) return
  const number = text.trim().replace(/。+$/, '').replace(/(?:mm|毫米)$/, '').trim()
  const match = /^(\d{1,2})(?:\.(\d{1,2}))?$/.exec(number)
  if (!match) return
  const step = Number(match[1]) * 100 + Number((match[2] ?? '').padEnd(2, '0'))
  if (step > 0) return step
}

export function pocketChange(root: SelectedRoot, before: number, step?: number) {
  if (!step || !Number.isSafeInteger(step) || step < 1 || !scaled(before) || before <= root.depth_mm) return
  const after = hundredths(before) + step
  if (after > hundredths(root.max_depth_mm)) return
  return { step_mm: step / 100, after_mm: after / 100, total_mm: (after - hundredths(root.depth_mm)) / 100 }
}

// A malformed target must not fall back to a checked root face. This broader
// guard only vetoes sends. The whole sentence below is required for admission.
export function mentionsPocketTarget(text: string) {
  return typeof text === 'string' && /(?:改到|改为|改成|调到|设为|偏移)/.test(text) && /(?:槽|\d|毫米|mm)/.test(text)
}

const commandText = (text: string) => text.trim().replace(/。$/, '').trimEnd()

// Keep the original sentence on the wire. Compare the server's edit against
// the requested endpoint in hundredths of a millimetre.
export function pocketTarget(text: string) {
  if (typeof text !== 'string' || text.length > 512) return
  const match = /^(?:请)?(?:把|将)?(?:这个|该)?槽(?:的深度|深度?)\s*(?:改到|改为)\s*(\d{1,2}(?:\.\d{1,2})?)\s*(?:毫米|mm)$/.exec(commandText(text))
  if (match && shortPocketText(text)) return pocketOperand(match[1])
}

export function pocketTargetChange(root: SelectedRoot, before: number, target: number) {
  return pocketChange(root, before, target - hundredths(before))
}

export function pocketIncrement(text: string) {
  if (!shortPocketText(text)) return
  const direct = /^再(?:加)?深\s*(\d+(?:\.\d{1,2})?)\s*(?:毫米|mm)$/.exec(commandText(text))
  if (direct && /[1-9]/.test(direct[1])) return hundredths(Number(direct[1]))
}

export function pocketCommand(text: string) {
  // A new branch must carry its own intent. A bare quantity cannot name a parent.
  if (!shortPocketText(text)) return
  if (/^(?:请)?(?:把)?(?:这个槽|该槽)?再(?:加)?深\s*(?:一点|一些)$/.test(commandText(text))) return 'ask'
  if (pocketIncrement(text) !== undefined || pocketTarget(text) !== undefined) return 'edit'
}

type Origin = Pick<TrialCandidate, 'request_id' | 'candidate_id' | 'manifest_sha256'>

// Check the claimed edge first. reviewedTrials also resolves its actual earlier
// parent, which can arrive after this record when history is read in parallel.
export function matchesPocketCandidate(root: SelectedRoot, candidate: TrialCandidate, origin?: Origin) {
  const { identity, parent, after_mm: after, pocket_depth_mm: depth, floor_z_mm: floor, removed_mm3: removed } = candidate
  const before = candidate.before_mm
  const step = hundredths(after) - hundredths(before)
  if (origin) {
    const p = parent?.identity
    if (!p || !uuid(origin.request_id) || origin.request_id === candidate.request_id ||
        p.version !== 'rect-pocket-v2' || p.model_uid !== root.cad_identity.model_uid || p.part_id !== 'Body' ||
        !digest(p.geometry_sha256) || p.geometry_sha256 === root.cad_identity.geometry_sha256 ||
        p.geometry_sha256 === identity.geometry_sha256 || p.preview_id === candidate.candidate_id ||
        p.preview_id === root.cad_identity.preview_id || p.preview_id !== origin.candidate_id ||
        typeof p.preview_id !== 'string' || !/^preview-[a-f0-9]{64}$/.test(p.preview_id) ||
        !digest(origin.manifest_sha256) || parent.manifest_sha256 !== origin.manifest_sha256 ||
        parent.manifest_sha256 === root.manifest_sha256 || parent.manifest_sha256 === candidate.manifest_sha256 ||
        !scaled(before) || hundredths(before) <= hundredths(root.depth_mm)) return false
  } else if (!sameIdentity(parent.identity, root.cad_identity) || parent.manifest_sha256 !== root.manifest_sha256 ||
      before !== root.depth_mm) return false
  return identity.preview_id === candidate.candidate_id &&
    identity.model_uid === root.cad_identity.model_uid && identity.part_id === 'Body' && identity.version === 'rect-pocket-v2' &&
    typeof identity.preview_id === 'string' && digest(identity.geometry_sha256) && digest(candidate.manifest_sha256) &&
    identity.geometry_sha256 !== root.cad_identity.geometry_sha256 && candidate.candidate_id !== root.cad_identity.preview_id &&
    candidate.manifest_sha256 !== root.manifest_sha256 &&
    scaled(after) && step > 0 && hundredths(after) <= hundredths(root.max_depth_mm) &&
    typeof depth === 'number' && Math.abs(depth - after) <= 1e-5 &&
    typeof floor === 'number' && Math.abs(floor + after) <= 1e-5 &&
    typeof removed === 'number' && removed > 0 && Math.abs(removed - root.floor_area_mm2 * step / 100) <= 1e-4
}

export function matchesPocketLineage(root: SelectedRoot, candidate: TrialCandidate, edge?: PocketLineage, origin?: Origin) {
  if (edge === undefined) return !origin
  const after = hundredths(candidate.after_mm)
  return !!edge && edge.root_id === root.preview_id && edge.parent_id === (origin?.candidate_id ?? root.preview_id) &&
    edge.before_mm === candidate.before_mm && edge.after_mm === candidate.after_mm &&
    edge.step_mm === (after - hundredths(candidate.before_mm)) / 100 &&
    edge.total_mm === (after - hundredths(root.depth_mm)) / 100
}

export const isNativeFile = (file: File) => /\.fcstd$/i.test(file.name)
export function importProblem(file?: File) {
  if (!file) return '文件未保留，请重新选择同一个 FCStd 文件或移除。'
  if (!isNativeFile(file)) return '请单独选择一个 FreeCAD 文件（.FCStd）。'
  if (file.size < 1 || file.size > 32768) return 'FCStd 文件必须非空且不超过 32 KiB。'
}

export class ImportError extends Error {
  constructor(message: string, readonly outcome: 'local' | 'rejected' | 'unknown' = 'local') { super(message) }
}

export async function importPocket(scope: ProviderScope, submissionId: string, file: File,
  previous: ImportTicket | undefined, freeze: (ticket: ImportTicket) => boolean) {
  const { sessionId, projectId } = scope
  if (!uuid(sessionId) || !uuid(projectId) || !uuid(submissionId) ||
      (previous && (previous.sessionId !== sessionId || previous.projectId !== projectId ||
        previous.submissionId !== submissionId))) throw new ImportError('导入目标已变化。请返回原项目和会话。')
  const issue = importProblem(file)
  if (issue) throw new ImportError(issue)
  const grant = activeProvider(scope)
  if (!grant) throw new ImportError('请在本会话的「模型设置」中解锁并核对配置。导入不会调用模型。')
  if (previous && previous.version !== grant.version) throw new ImportError('模型设置已更改，无法沿用新设置重试导入。请先核对历史。')
  const bytes = await file.arrayBuffer()
  const sha256 = await archiveSha256(bytes)
  if (bytes.byteLength !== file.size || (previous && previous.sha256 !== sha256)) {
    throw new ImportError('文件与原提交的摘要不符。请重新选择原文件。')
  }
  if (activeProvider(scope) !== grant || !freeze({ sessionId, projectId, submissionId, sha256, version: grant.version })) {
    throw new ImportError('会话、文件或设置已变化，未提交导入。')
  }
  const unknown = '导入结果未知。请先核对历史，重试将沿用原文件和提交号。'
  try {
    const response = await fetch('/v1/sessions/' + sessionId + '/selected-imports/' + submissionId, {
      method: 'PUT', mode: 'same-origin', redirect: 'error', cache: 'no-store', signal: AbortSignal.timeout(90000),
      headers: { 'Content-Type': 'application/x-extension-fcstd', 'X-Content-SHA256': sha256,
        'x-workbench-access': grant.token, 'x-provider-version': grant.version, 'x-selected-agent': 'responses-v1' },
      body: bytes,
    })
    if (response.status === 200 || response.status === 201) {
      const receipt = await response.json()
      if (receipt.submission_id !== submissionId || receipt.session_id !== sessionId || receipt.project_id !== projectId ||
          !validRoot(receipt.selected_root) || receipt.selected_root.input_sha256 !== sha256) {
        throw new ImportError('导入回执与文件或会话不符，结果未知。请核对历史。', 'unknown')
      }
      return receipt.selected_root as SelectedRoot
    }
    const code = (await response.json().catch(() => null))?.error?.code
    if (response.status === 403 || code === 'provider_changed' || code === 'provider_locked') {
      revokeProvider(grant)
      throw new ImportError('导入权限或模型设置已失效，请检查本机会话并重新解锁。')
    }
    if (response.status === 413 || response.status === 415) throw new ImportError('本机服务不接受此文件类型或大小。', 'rejected')
    if (response.status === 422 && code === 'unsupported_fcstd') {
      throw new ImportError('不支持此 FCStd 结构。仅支持单个料块上的矩形盲槽，未创建可编辑副本。', 'rejected')
    }
    if (response.status === 409 || response.status === 429) {
      if (['project_busy', 'import_pending', 'selected_import_pending', 'selected_import_busy'].includes(code) ||
          response.status === 429) {
        throw new ImportError('本机导入正忙，请稍后用原提交重试。', 'unknown')
      }
      throw new ImportError('导入身份冲突或结果未知。请先核对原会话，重试会沿用原提交。', 'unknown')
    }
    if (response.status >= 400 && response.status < 500) throw new ImportError('本机服务拒绝导入，请检查文件和会话。')
    throw new ImportError(unknown, 'unknown')
  } catch (error) {
    if (error instanceof ImportError) throw error
    throw new ImportError(unknown, 'unknown')
  }
}
