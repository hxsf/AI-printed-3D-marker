import { request } from './api'
import type { Preview, RequestError, SessionReview } from './api'
import type { Draft, Message, Pending, SourceContext, Submission } from './conversation'
import { activeProvider, nativeAccess } from './providerAccess'
import type { ProviderScope } from './providerAccess'
import { boundRoot, canCreate, livePocket, rootKey, validRoot } from './selectedImport'
import type { SelectedRoot } from './selectedImport'

const labels = {
  stock_length_mm: '板长', stock_width_mm: '板宽', stock_thickness_mm: '板厚',
  pocket_length_mm: '槽长', pocket_width_mm: '槽宽', pocket_depth_mm: '槽深',
}
type Field = keyof typeof labels
export interface CreateRequest { project_id: string; reply_to?: string }
export type CreateDispatch = {
  status: 'pocket_create'; request_id: string; project_id: string; reply_to: string | null
} & (
  | { action: 'ask'; missing: Field[]; question: string }
  | { action: 'ready'; attempt_id: string; selected_root: SelectedRoot }
)
export interface CreateDraft extends ProviderScope {
  // Only a locally acknowledged question has a known provider generation.
  question?: { pin: string; version: string }
  restart?: boolean
}
export interface CreateBinding extends ProviderScope {
  preceding?: string
  submissionId: string
  text: string
  replyTo?: string
}
export interface CreationHistory {
  valid: boolean
  question?: { pin: string; requestId: string }
  ready?: { message: Message; preview?: Preview; preceding?: string }
}

const uuid = (v: unknown) => typeof v === 'string' && /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/.test(v)
const only = (value: object, ...keys: string[]) => Object.keys(value).every(key => keys.includes(key))
const validText = (text: string) => typeof text === 'string' && !!text.trim() && text.length <= 512 &&
  new TextEncoder().encode(text).byteLength <= 512
const blank = (context?: SourceContext) => context?.base_preview_id === null && context.source_commit_id === null &&
  context.expected_input_revision === 0 && only(context, 'base_preview_id', 'source_commit_id', 'expected_input_revision')
const empty = (items: unknown) => Array.isArray(items) && !items.length

export function creationQuestion(fields: Field[]) {
  return '请补充' + fields.map(key => labels[key]).join('、') + '（毫米）。'
}

function validDispatch(d: CreateDispatch, project: string) {
  if (!uuid(d.request_id) || d.project_id !== project ||
      !(d.reply_to === null || (uuid(d.reply_to) && d.reply_to !== d.request_id))) return false
  const common = ['status', 'request_id', 'project_id', 'reply_to', 'action']
  if (d.action === 'ask') {
    return only(d, ...common, 'missing', 'question') && Array.isArray(d.missing) &&
      d.missing.length > 0 && new Set(d.missing).size === d.missing.length &&
      d.missing.every(key => typeof key === 'string' && Object.hasOwn(labels, key)) &&
      typeof d.question === 'string' && !!d.question.trim() && d.question.length <= 512 &&
      (d.missing.length > 1 || d.question === creationQuestion(d.missing))
  }
  return d.action === 'ready' && only(d, ...common, 'attempt_id', 'selected_root') &&
    uuid(d.attempt_id) && validRoot(d.selected_root) && Object.keys(d.selected_root).length === 10 &&
    Object.keys(d.selected_root.cad_identity).length === 5 && d.selected_root.cad_identity.model_uid === 'local-pocket-' + d.request_id
}

function createRow(message: Message, sid: string, project: string) {
  const d = message.source_dispatch
  if (d?.status === 'pocket_create' && Number.isSafeInteger(message.id) && message.id > 0 &&
      message.role === 'user' && message.session_id === sid && uuid(message.submission_id) && validText(message.text) &&
      empty(message.attachments) && (message.files === undefined || empty(message.files)) && message.pcb_trial === undefined &&
      blank(message.source_context) && validDispatch(d, project)) return d
}

function validPayload(payload: Submission, project: string) {
  const target = payload.pocket_create
  return !!target && only(payload, 'submission_id', 'text', 'attachments', 'source_context', 'pocket_create') &&
    uuid(payload.submission_id) && validText(payload.text) && empty(payload.attachments) && blank(payload.source_context) &&
    target.project_id === project && only(target, 'project_id', 'reply_to') &&
    (target.reply_to === undefined || uuid(target.reply_to))
}

export function matchesCreateReceipt(receipt: Message, sid: string, payload: Submission) {
  const target = payload.pocket_create
  if (!target || !uuid(sid) || !uuid(target.project_id) || !validPayload(payload, target.project_id) ||
      receipt.submission_id !== payload.submission_id || receipt.text !== payload.text) return false
  const dispatch = createRow(receipt, sid, target.project_id)
  return !!dispatch && dispatch.reply_to === (target.reply_to ?? null)
}

// The first messages must be a sequence of Hs followed by at most one R.
// Subsequent selected-face messages have their own independent reply chain.
export function creationHistory(session: SessionReview, messages: Message[], pin?: string, createdBy?: string): CreationHistory {
  const project = session.projectId
  const invalid = { valid: false }
  if (!project || !uuid(project) || !uuid(session.id)) return invalid
  const result: CreationHistory = { valid: true }
  const requests = new Set<string>(), submissions = new Set<string>()
  let previous = 0
  for (const message of messages) {
    if (message.id <= previous || submissions.has(message.submission_id)) return invalid
    previous = message.id
    submissions.add(message.submission_id)
    if (result.ready) {
      if (message.source_dispatch?.status === 'pocket_create' || requests.has(message.pcb_trial?.request_id ?? '')) return invalid
      continue
    }
    const d = createRow(message, session.id, project)
    if (!d || requests.has(d.request_id) || (d.reply_to !== null && d.reply_to !== result.question?.requestId)) return invalid
    requests.add(d.request_id)
    if (d.action === 'ask') {
      result.question = { requestId: d.request_id, pin: JSON.stringify([message.id, message.submission_id, message.text,
        d.request_id, d.reply_to, d.missing, d.question]) }
    } else {
      const root = boundRoot(session, pin)
      const preview = root && rootKey(root) === rootKey(d.selected_root) && d.attempt_id === session.status.current_attempt_id
        ? session.previews.find(row => row.id === root.preview_id) : undefined
      result.ready = { message, preview, preceding: result.question?.pin }
      result.question = undefined
    }
  }
  return createdBy && result.ready?.message.submission_id !== createdBy ? invalid : result
}

const stale = '无法核对新建请求、空白项目或原会话。请先查看历史，草稿已保留。'

function frozenCreation(pending: Pending, scope: ProviderScope, preceding?: string) {
  const { create, payload } = pending
  return create?.sessionId === scope.sessionId && create.projectId === scope.projectId && !pending.trial &&
    pending.selectedAgentMode === 'responses-v1' && !!pending.providerVersion && validPayload(payload, scope.projectId) &&
    create.preceding === preceding && create.text === payload.text && create.submissionId === payload.submission_id &&
    create.replyTo === payload.pocket_create?.reply_to
}

// After a lost response the host may restart in history-only mode. Read the
// attested archive without consuming a newer draft, resending, or unlocking.
export function reviewedCreation(session: SessionReview | undefined, history: CreationHistory | undefined, draft: Draft) {
  const ready = history?.ready
  if (!ready?.preview) return
  if (!draft.pending?.create && !draft.create) return ready
  if (session?.projectId && session.status.pcb_trial_history_available === true &&
      session.status.pcb_trial_available !== true && draft.pending?.create &&
      frozenCreation(draft.pending, { sessionId: session.id, projectId: session.projectId }, ready.preceding) &&
      matchesCreateReceipt(ready.message, session.id, draft.pending.payload)) return ready
}

// New text is interpreted only by the host. Never rebuild a lost POST from a
// changed draft, nor authorize a detached amount using the newest history row.
export function prepareCreation(session: SessionReview | undefined, project: string | undefined, scoped: boolean,
  messages: Message[], draft: Draft): Pending | { error: string; restart?: boolean } {
  const { pending, create } = draft
  if (!session || !project || !scoped || project !== session.projectId ||
      (create && (create.sessionId !== session.id || create.projectId !== project)) ||
      !(canCreate(session) || (pending?.create && livePocket(session) &&
        session.status.selected_pocket_continuation === 'live-v1' && boundRoot(session)))) return { error: stale }
  if (draft.file || draft.attachments.length || draft.trialReply || draft.trialOrigin || draft.selectedQuestion ||
      draft.pocketChoice || draft.importRoot || draft.createdBy) {
    return { error: '请移除文件、选区和指定回复，只用文字描述新根件。草稿已保留。' }
  }

  const scope = { sessionId: session.id, projectId: project }
  const grant = activeProvider(scope), access = nativeAccess()
  if (!grant || !access || access.signal.aborted || access.sessionId !== scope.sessionId ||
      access.projectId !== project || access.token !== grant.token) {
    return { error: '请在本会话的「模型设置」中解锁并核对配置，草稿已保留。' }
  }
  const known = pending && messages.find(row => row.submission_id === pending.payload.submission_id)
  if (known && (known !== messages.at(-1) || !matchesCreateReceipt(known, session.id, pending.payload))) {
    return { error: stale }
  }
  const history = creationHistory(session, known ? messages.slice(0, -1) : messages)
  if (!history.valid || history.ready) return { error: stale }
  const { question } = history
  if (pending) {
    if (!frozenCreation(pending, scope, question?.pin)) return { error: stale }
    // An independently read, exact receipt can settle an old POST locally.
    // It cannot supply permission or a new generation for a follow-up.
    if (!known && pending.providerVersion !== grant.version) {
      return { error: '模型设置已更改。请先查看历史，不能用新设置重试。编辑正文后可重新描述。', restart: true }
    }
  }
  const text = pending?.payload.text ?? draft.message
  if (!validText(text)) return { error: '请用不超过 512 字节的文字描述板和顶面居中的矩形盲槽。' }
  const reply = !create?.restart && create?.question
  if ((reply && (reply.version !== (pending?.providerVersion ?? grant.version) || reply.pin !== question?.pin)) ||
      (!reply && question && !create?.restart)) {
    return { error: '无法核对原追问或模型设置。请在原会话核对历史，或选择「重新描述」后发送完整要求。' }
  }
  if (!reply && /^\s*[-+.]?\d+(?:\.\d+)?\s*(?:mm|毫米)?\s*。?\s*$/i.test(text)) {
    return { error: '未找到匹配的建根追问。请完整描述板和槽的尺寸，草稿已保留。' }
  }
  const replyTo = reply ? question?.requestId : undefined
  if (pending) return pending.payload.pocket_create?.reply_to === replyTo ? pending : { error: stale }
  const submissionId = crypto.randomUUID()
  return {
    create: { ...scope, preceding: question?.pin, submissionId, text, replyTo },
    selectedAgentMode: 'responses-v1', providerVersion: grant.version,
    versions: {}, textVersion: draft.textVersion,
    payload: { submission_id: submissionId, text, attachments: [],
      source_context: { base_preview_id: null, source_commit_id: null, expected_input_revision: 0 },
      pocket_create: { project_id: project, ...(replyTo && { reply_to: replyTo }) } },
  }
}

export async function postCreation(path: string, signal: AbortSignal, payload: Submission, headers?: Record<string, string>) {
  if (!headers) throw new Error('无法核对本机会话')
  const response = await request(path, signal, payload, headers)
  if (response.status !== 200 && response.status !== 201) throw new Error('无法核对建根回执')
  return await response.json() as Message
}

export function creationBusy(error: RequestError) {
  return error.status === 429 || (error.status === 409 && [
    'project_busy', 'worker_job_pending', 'selected_import_busy', 'selected_import_pending', 'import_pending',
  ].includes(error.code))
}

// Keep selection-specific diagnostics out of the blank project. Provider
// authorization and unknown transport outcomes use the common send policy.
export function creationError(error: RequestError) {
  if (!error.status || error.status < 400 || error.status >= 500 ||
      ['provider_off', 'provider_changed', 'provider_locked', 'selected_provider_uncertain'].includes(error.code)) return
  if (error.code === 'selected_provider_failed') return '模型请求未完成，请核对本机设置和要求。草稿已保留。'
  if (error.code === 'unsupported_selected_request') {
    return '未能新建根件。目前只支持在板顶面居中开一个矩形盲槽，暂不支持偏移。请用毫米标明板和槽的尺寸。草稿已保留。'
  }
  if (error.code === 'selected_agent_unavailable' || error.code === 'stale_selection') return stale
  if (creationBusy(error)) return '本机服务正忙，请稍后再试。重试将沿用原提交。'
  if (error.status === 409 || error.status === 429) return '无法确认本次新建结果。请核对原会话和历史，重试将沿用原提交。'
  if (error.status === 422 || error.code === 'bad_input') {
    return '未能新建根件。请核对板长、板宽、板厚和顶面居中矩形盲槽的长、宽、深，单位为毫米。草稿已保留。'
  }
  return '本机服务未接受新建请求。请核对权限和原会话，草稿已保留。'
}
