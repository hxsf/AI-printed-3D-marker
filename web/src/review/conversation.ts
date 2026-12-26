import { activeProvider, managedFileToken, revokeProvider } from './providerAccess'
import { useEffect, useRef, useState } from 'react'
import { usePreference } from '../workbench/preferences'
import { writeError, json, RequestError } from './api'
import type { Annotation, Point, Preview, SessionReview } from './api'
import type { EdgeLoop, ExactSection } from './cadReview'
import type { PlaneBasis } from './cutPlanes'
import type { CameraPose } from './modelData'
import type { SectionViewState } from './sectionDrawing'
import { discardUpload, fcstdFile, fcstdType, fileProblem, freecadFile, sameFiles, uploadFile, validFile } from './messageFiles'
import type { FileAction, FileReceipt } from './messageFiles'
import { useResource } from './useResource'
import type { InkCapture, InkSource } from './ReviewInk'

export interface ModelAttachmentView { pose?: CameraPose; point?: Point }

export interface SectionFrameCapture {
  section_id: string
  revision: number
  name: string
  plane: PlaneBasis
  view: Pick<SectionViewState, 'x' | 'y' | 'zoom' | 'flipped'>
  brep_sha256: string
}

export interface SectionCapture extends SectionFrameCapture {
  edge_ordinal: number
  endpoint?: 'start' | 'end'
}

type SourceInput =
  | { kind: 'annotation'; annotation_id: string; view?: ModelAttachmentView }
  | { kind: 'edge_loop'; loop_id: string; edge_id: string; view?: ModelAttachmentView }
  | ({ kind: 'section_contour' } & SectionCapture)
  | ({ kind: 'view_ink' } & InkCapture)

export type AttachmentSource =
  | { kind: 'annotation'; annotation: Annotation; view?: ModelAttachmentView }
  | { kind: 'edge_loop'; ring: EdgeLoop; view?: ModelAttachmentView }
  | ({ kind: 'section_contour'; section?: ExactSection } & SectionCapture)
  | InkSource

interface AttachmentOf<Source> { id: string; preview_id: string; source: Source }
export type Attachment = AttachmentOf<AttachmentSource>

export interface SourceContext {
  base_preview_id: string | null
  source_commit_id: string | null
  expected_input_revision: number
  clarification_of?: string
  correction_of?: string
}

export type SourceDispatch =
  | { status: 'accepted'; attempt_id: string; base_preview_id: string | null; source_commit_id: string | null; decision?: 'provider_parameter' | 'provider_source' | 'freecad_file' | 'fcstd_import' | 'fcstd_parameter' }
  | { status: 'accepted'; attempt_id: string; decision: 'local_initial'; missing?: string[] | string
      base_preview_id?: null; source_commit_id?: null }
  | { status: 'disabled' | 'no_action' }

type LocalRecipe = 'square-washer-v1' | 'rect-pocket-create-v1'

export interface Message {
  id: number
  session_id: string
  submission_id: string
  role: 'user'
  text: string
  attachments: Attachment[]
  files?: FileReceipt[]
  source_context?: SourceContext
  source_dispatch?: SourceDispatch
  local_initial?: LocalRecipe
}

export interface Submission {
  file_action?: FileAction
  submission_id: string
  text: string
  attachments: AttachmentOf<SourceInput>[]
  files?: FileReceipt[]
  source_context?: SourceContext
  local_initial?: LocalRecipe
}

type DraftAttachment = { checked: boolean; version?: string } & (
  { annotation: Annotation; view?: ModelAttachmentView } |
  { ring: EdgeLoop; previewId: string; view?: ModelAttachmentView } |
  { contour: SectionCapture; id: string; previewId: string } |
  { ink: InkCapture; id: string; previewId: string }
)

export interface Pending {
  providerVersion?: string
  sourceAnswer?: { sessionId: string; decision: 'provider_source' | 'fcstd_parameter' }
  payload: Submission
  textVersion?: string
  versions: Record<string, string | null>
}

export interface Draft {
  message: string
  replyingTo?: string
  separateRequest?: boolean
  correction?: { candidate: string; parent: string; commit: string; providerVersion: string; restored: string }
  attachments: DraftAttachment[]
  textVersion?: string
  localQuestion?: string
  // Opaque selection marker only. Never persist the File, bytes, path or local name.
  file?: { id: string; checked: boolean }
  pending?: Pending
}

export const emptyDraft: Draft = { message: '', attachments: [] }

export interface SourceAsk {
  id: string
  binding?: {
    base: Preview | null; original: Message; context: SourceContext; question: string
    decision: NonNullable<Pending['sourceAnswer']>['decision']
  }
}

// A typed answer stays with its question even if another tab advances the
// session. Only a lost receipt may be recovered against an older attempt.
function resolveSourceAsk(session: SessionReview | undefined, messages: Message[], draft: Draft,
  ready: boolean, current?: string): SourceAsk | undefined {
  if (!session || draft.correction || draft.separateRequest || (draft.pending && !draft.pending.sourceAnswer)) return
  const retry = draft.pending?.sourceAnswer
  const frozen = draft.pending?.payload.source_context
  const id = frozen?.clarification_of ?? draft.replyingTo ?? current
  if (!id) return
  const unresolved = { id }
  const attempt = session.attempts[id]
  if (!ready || session.status.id !== session.id || !attempt || attempt.session_id !== session.id ||
      attempt.source_dialogue?.clarification?.need !== 'source_question' || attempt.state !== 'awaiting_input')
    return unresolved
  if (!retry && (id !== current || attempt.input_revision !== session.status.input_revision ||
      messages.some(m => m.source_context?.clarification_of === id && m.source_dispatch?.status === 'accepted')))
    return unresolved
  const original = messages.find(m => m.id === attempt.source_dialogue?.message_id)
  const dispatch = original?.source_dispatch
  const ctx = original?.source_context
  if (!original || original.session_id !== session.id ||
      !ctx || ctx.base_preview_id !== attempt.base_preview_id || ctx.expected_input_revision + 1 !== attempt.input_revision ||
      dispatch?.status !== 'accepted' || dispatch.attempt_id !== id || dispatch.base_preview_id !== ctx.base_preview_id ||
      dispatch.source_commit_id !== ctx.source_commit_id ||
      (dispatch.decision !== 'provider_source' && dispatch.decision !== 'fcstd_parameter')) return unresolved
  const base = ctx.base_preview_id === null ? null : session.previews.find(p =>
    p.id === ctx.base_preview_id && p.session_id === session.id && p.binding_status === 'bound')
  if (base === undefined) return unresolved
  if (base === null) {
    // Creating has an explicit null target. A missing archive cannot become a new model.
    if (dispatch.decision !== 'provider_source' || ctx.source_commit_id !== null || original.attachments.length ||
        (!retry && (session.previews.length || session.status.current_preview_id !== null))) return unresolved
  } else {
    if (dispatch.decision === 'provider_source' ? !base.source_commit_id || base.source_commit_id !== ctx.source_commit_id
          : ctx.source_commit_id !== null || base.source_commit_id || !original.attachments.length ||
            base.cad_identity?.version !== 'fcstd-frozen-v1') return unresolved
    if (original.attachments.some(item => item.preview_id !== base.id || item.source.kind !== 'annotation' ||
        item.source.annotation.id !== item.id || !boundReference(base, item.source.annotation.reference))) return unresolved
  }
  if (retry && (retry.sessionId !== session.id || retry.decision !== dispatch.decision ||
      frozen?.base_preview_id !== ctx.base_preview_id || frozen.source_commit_id !== ctx.source_commit_id ||
      frozen.expected_input_revision !== attempt.input_revision || frozen.clarification_of !== id || frozen.correction_of))
    return unresolved
  return { id, binding: { base, original, question: attempt.source_dialogue.clarification.message, decision: dispatch.decision, context: {
    base_preview_id: ctx.base_preview_id, source_commit_id: ctx.source_commit_id,
    expected_input_revision: attempt.input_revision, clarification_of: id,
  } } }
}

// Reconnect a question through its own accepted message, not the last text
// in the conversation. Plain chat and file uploads may have followed it.
function localDispatch(message: Message) {
  const dispatch = message.source_dispatch
  const context = message.source_context
  if (dispatch?.status !== 'accepted' || dispatch.decision !== 'local_initial' ||
      !dispatch.attempt_id || dispatch.base_preview_id != null || dispatch.source_commit_id != null ||
      message.files?.length || message.attachments.length ||
      context?.base_preview_id !== null || context.source_commit_id !== null ||
      !Number.isSafeInteger(context.expected_input_revision) || context.expected_input_revision < 0 ||
      context.clarification_of === dispatch.attempt_id ||
      (dispatch.missing != null && typeof dispatch.missing !== 'string' && (!Array.isArray(dispatch.missing) ||
        dispatch.missing.some(field => typeof field !== 'string')))) return
  return dispatch
}

export function localInitialReceipt(session: SessionReview | undefined, message: Message) {
  const dispatch = localDispatch(message)
  if (!session || !dispatch || message.session_id !== session.id) return
  const attempt = session.attempts[dispatch.attempt_id]
  if (!attempt || attempt.id !== dispatch.attempt_id || attempt.session_id !== session.id ||
      attempt.base_preview_id !== null || attempt.input_revision !== message.source_context!.expected_input_revision + 1 ||
      session.events.some(event => event.attempt_id === attempt.id && event.payload.message_id !== undefined &&
        event.payload.message_id !== message.id)) return
  return { attempt, missing: typeof dispatch.missing === 'string' ? [dispatch.missing] : dispatch.missing }
}

// Worker descendants keep the root model UID and a distinct CAD preview.
export function workerPocket(preview: Preview) {
  const cad = preview.cad_identity
  if (preview.binding_status !== 'bound' || cad?.part_id !== 'Body') return false
  return preview.base_preview_id === null
    ? cad.version === 'rect-pocket-v1' && cad.model_uid === 'local-pocket-' + preview.attempt_id
    : !!preview.base_preview_id && cad.version === 'rect-pocket-v2' && cad.model_uid.startsWith('local-pocket-')
}

function localInitialContext(session: SessionReview, messages: Message[]): SourceContext | undefined {
  const { status } = session
  if (status.local_initial_available !== true || status.id !== session.id || session.fixtureReplay ||
      status.scripted_replay ||
      status.current_preview_id !== null || session.previews.length || status.state !== 'idle' ||
      !Number.isSafeInteger(status.input_revision) || status.input_revision < 0) return
  const context: SourceContext = {
    base_preview_id: null, source_commit_id: null, expected_input_revision: status.input_revision,
  }
  if (!status.current_attempt_id) return context
  const current = session.attempts[status.current_attempt_id]
  if (!current || current.id !== status.current_attempt_id || current.input_revision !== status.input_revision ||
      current.session_id !== session.id) return
  const question = messages.find(row => row.source_dispatch?.status === 'accepted' &&
    row.source_dispatch.attempt_id === current.id)
  const receipt = question && localInitialReceipt(session, question)
  if (current.state === 'awaiting_input' || receipt?.missing?.length) {
    if (!receipt || current.worker_job || status.worker_job ||
        (current.state !== 'awaiting_input' && current.state !== 'completed')) return
    context.clarification_of = current.id
  }
  return context
}

export function draftAttachment(item: DraftAttachment): Attachment {
  if ('annotation' in item) return {
    id: item.annotation.id, preview_id: item.annotation.reference.preview_id,
    source: { kind: 'annotation', annotation: item.annotation, view: item.view },
  }
  if ('ring' in item) return {
    id: `${item.previewId}/${item.ring.loop_id}`, preview_id: item.previewId,
    source: { kind: 'edge_loop', ring: item.ring, view: item.view },
  }
  if ('ink' in item) return { id: item.id, preview_id: item.previewId, source: { kind: 'view_ink', ...item.ink } }
  return { id: item.id, preview_id: item.previewId, source: { kind: 'section_contour', ...item.contour } }
}

export const inkLabel = (drawing: InkCapture['drawing']) => ({ lasso: '圈选', brush: '画笔', text: '文字', arrow: '箭头' })[drawing]

export function attachmentLabel(source: AttachmentSource) {
  switch (source.kind) {
    case 'view_ink': return `${inkLabel(source.drawing)} · ${source.text ?? (source.frame.kind === 'model' ? '模型原视图' : source.frame.name)}`
    case 'annotation': return source.annotation.text
    case 'edge_loop': return `CAD 边环 · ${source.ring.edge_references.length} 条边`
    case 'section_contour': return `剖面${source.endpoint ? '端点' : '轮廓'} · ${source.name} · 修订 ${source.revision}`
  }
}

function freezeInput(attachment: Attachment): AttachmentOf<SourceInput> {
  const { id, preview_id, source } = attachment
  switch (source.kind) {
    case 'annotation': return { id, preview_id, source: {
      kind: source.kind, annotation_id: source.annotation.id, view: source.view,
    } }
    case 'edge_loop': {
      const edge = source.ring.edge_references[0]
      return { id, preview_id, source: { kind: source.kind, loop_id: source.ring.loop_id,
        edge_id: `${edge.part_id}/${edge.element_id}`, view: source.view } }
    }
    case 'section_contour':
    case 'view_ink': {
      const { section: _section, ...capture } = source
      return { id, preview_id, source: capture }
    }
  }
}

export function canSend(draft: Draft, problem?: string) {
  if (draft.correction) return !draft.file && Boolean(draft.pending || draft.message.trim())
  if (draft.pending) return true
  if (draft.file?.checked) return !problem
  return Boolean(draft.message.trim() || draft.attachments.some(item => item.checked))
}

function boundReference(base: Preview, ref: Annotation['reference']) {
  return ref.preview_id === base.id && base.geometry_refs.some(r =>
    r.kind === ref.kind && r.entity_id === ref.entity_id)
}

export function checkedReferences(base: Preview, checked: DraftAttachment[]) {
  const refs: Annotation['reference'][] = []
  for (const item of checked) {
    if (!('annotation' in item)) return
    const ref = item.annotation.reference
    if (!boundReference(base, ref)) return
    refs.push(ref)
  }
  return refs
}

export function addedPicks(reply: NonNullable<SourceAsk['binding']>, checked: DraftAttachment[]) {
  const original = new Set(reply.original.attachments.map(item => item.id))
  return checked.map(draftAttachment).filter(item => !original.has(item.id))
}

export function answerProblem(reply: NonNullable<SourceAsk['binding']>, draft: Draft) {
  if (draft.pending) return
  const checked = draft.attachments.filter(item => item.checked)
  if (draft.file?.checked || (!reply.base && checked.length)) return '请移除附件后补答。'
  if (reply.base && !checkedReferences(reply.base, checked)) return '只能追加原版的面、边或零件标注。'
  const added = addedPicks(reply, checked).length
  if (added + reply.original.attachments.length > 16) return '原标注与新增标注合计最多 16 个。'
  if (!draft.message.trim() && !added) return checked.length ? '已沿用原标注，请补充文字或勾选新标注。' : '请回答追问。'
}

function prepare(draft: Draft, sourceContext?: SourceContext): Pending {
  const selected = draft.attachments.filter(item => item.checked)
  const attachments = selected.map(item => freezeInput(draftAttachment(item)))
  const versions = Object.fromEntries(attachments.map((item, index) => [item.id, selected[index].version ?? null]))
  const submissionId = crypto.randomUUID()
  const grant = activeProvider()
  // The single Worker only offers text to the provider. Keep marked messages
  // as chat instead of silently handing the text to an offline command.
  const bind = sourceContext && !draft.file?.checked && !(grant && !grant.managed && attachments.length)
  return { payload: { submission_id: submissionId, text: draft.message,
    attachments, ...(bind && { source_context: { ...sourceContext } }) },
    providerVersion: bind && !attachments.length ? grant?.version : undefined,
    textVersion: draft.textVersion, versions }
}

function checkedReceipt(receipt: Message, sessionId: string, pending: Pending) {
  const { payload, sourceAnswer } = pending
  const expected = payload.source_context
  const actual = receipt.source_context
  if (receipt.session_id !== sessionId || receipt.submission_id !== payload.submission_id ||
      !sameFiles(sessionId, payload.files, receipt.files) ||
      (payload.file_action
        ? receipt.source_dispatch?.status !== 'accepted' ||
          receipt.source_dispatch.decision !== (payload.file_action === 'import_fcstd' ? 'fcstd_import' : 'freecad_file') ||
          receipt.files?.[0]?.media_type !== (payload.file_action === 'import_fcstd' ? fcstdType : 'text/x-python')
        : (payload.files && receipt.source_dispatch) ||
          (receipt.source_dispatch?.status === 'accepted' &&
            (receipt.source_dispatch.decision === 'freecad_file' || receipt.source_dispatch.decision === 'fcstd_import'))) ||
      receipt.text !== payload.text || receipt.attachments.length !== payload.attachments.length ||
      receipt.attachments.some((item, i) => item.id !== payload.attachments[i].id ||
        item.preview_id !== payload.attachments[i].preview_id || item.source.kind !== payload.attachments[i].source.kind) ||
      Boolean(expected) !== Boolean(actual) || (expected && actual &&
        (actual.base_preview_id !== expected.base_preview_id || actual.source_commit_id !== expected.source_commit_id ||
          actual.expected_input_revision !== expected.expected_input_revision || actual.clarification_of !== expected.clarification_of ||
          actual.correction_of !== expected.correction_of)) ||
      (expected?.correction_of && (receipt.source_dispatch?.status !== 'accepted' ||
        receipt.source_dispatch.decision !== 'provider_source')) ||
      (sourceAnswer && (receipt.source_dispatch?.status !== 'accepted' ||
        receipt.source_dispatch.decision !== sourceAnswer.decision)) ||
      (expected?.base_preview_id && expected.source_commit_id === null && pending.providerVersion &&
        (receipt.source_dispatch?.status !== 'accepted' || receipt.source_dispatch.decision !== 'fcstd_parameter')) ||
      (expected && !['accepted', 'disabled', 'no_action'].includes(receipt.source_dispatch?.status ?? '')) ||
      (receipt.source_dispatch?.status === 'accepted' && (!actual || (payload.local_initial
        ? !localDispatch(receipt) || receipt.local_initial !== payload.local_initial
        : receipt.source_dispatch.decision === 'local_initial' || !receipt.source_dispatch.attempt_id ||
          receipt.source_dispatch.base_preview_id !== actual.base_preview_id ||
          receipt.source_dispatch.source_commit_id !== actual.source_commit_id)))) {
    throw new Error('收到不匹配的消息回执')
  }
}

const messagesPath = (sessionId: string) => `/v1/sessions/${encodeURIComponent(sessionId)}/messages`

async function readHistory(sessionId: string, signal: AbortSignal) {
  const records: Message[] = []
  let after = 0
  while (true) {
    const batch = await json<Message[]>(`${messagesPath(sessionId)}?after=${after}`, signal)
    if (!Array.isArray(batch) || batch.some((item, index) => {
      if (item.session_id !== sessionId || item.files?.some(file => !validFile(file, sessionId))) return true
      const prior = batch[index - 1] ?? records.at(-1)
      return !Number.isSafeInteger(item.id) || item.id <= (prior?.id ?? after) ||
        typeof item.text !== 'string' || !Array.isArray(item.attachments)
    })) {
      throw new Error('历史消息或附件与会话不符')
    }
    if (!batch.length) return records
    records.push(...batch)
    after = batch[batch.length - 1].id
  }
}

export function useConversation(session?: SessionReview, projectId?: string, blankProject = false) {
  const sessionId = session?.id
  // Retain browser drafts created before message submission was implemented.
  const [drafts, setDrafts] = usePreference<Record<string, Draft>>('drafts-v1', {})
  const [received, setReceived] = useState<Record<string, Message[]>>({})
  const [activity, setActivity] = useState<Record<string, {
    sending?: boolean; error?: string
  }>>({})
  const status = sessionId ? activity[sessionId] : undefined
  const inFlight = useRef(new Set<string>())
  const [pickerErrors, setPickerErrors] = useState<Record<string, string | undefined>>({})
  const local = useRef(new Map<string, { id: string; file: File; started?: boolean }>())
  const current = session?.status.current_attempt_id ? session.attempts[session.status.current_attempt_id] : undefined
  const asking = current?.state === 'awaiting_input' && current.source_dialogue?.clarification?.need === 'source_question'
    ? current.id : undefined
  const history = useResource(sessionId, signal => readHistory(sessionId!, signal), asking)
  // After leaving this session, only a fresh history read can attest a
  // question. An earlier POST must not mask a stale or missing message.
  useEffect(() => () => {
    if (sessionId) setReceived(previous => {
      const rows = previous[sessionId]
      const retained = rows?.filter(({ source_dispatch: d }) =>
        !(d?.status === 'accepted' && (d.decision === 'provider_source' || d.decision === 'fcstd_parameter')))
      return retained && retained.length !== rows.length
        ? { ...previous, [sessionId]: retained }
        : previous
    })
  }, [sessionId])
  useEffect(() => {
    if (!sessionId || history.error === undefined) return
    const timer = window.setTimeout(history.retry, 1800)
    return () => window.clearTimeout(timer)
  }, [sessionId, history.error, history.retry])
  const draft = sessionId ? drafts[sessionId] ?? emptyDraft : emptyDraft
  const records = [...(history.data ?? []), ...(sessionId ? received[sessionId] ?? [] : [])]
  const messages = [...new Map(records.map(item => [item.id, item])).values()].sort((a, b) => a.id - b.id)
  const sourceAsk = resolveSourceAsk(session, messages, draft, !!history.data && !history.error, asking)
  // A POST can beat the session poll. Do not let a quick answer slip through
  // as plain chat or attach to a previous question during that interval.
  const syncingInitial = blankProject && session?.status.local_initial_available === true &&
    ((!history.data && session.status.current_attempt_id && session.attempts[session.status.current_attempt_id]?.state === 'awaiting_input') ||
      messages.some(row => row.source_context?.expected_input_revision === session.status.input_revision && localDispatch(row)))
  const localInitial = blankProject && session && !syncingInitial && !history.error && (history.data || !session.status.current_attempt_id)
    ? localInitialContext(session, messages) : undefined
  const selection = sessionId ? local.current.get(sessionId) : undefined
  const file = selection && selection.id === draft.file?.id ? selection.file : undefined
  const pendingFile = draft.pending?.payload.files?.[0]
  const problem = (sessionId && pickerErrors[sessionId]) ||
    (draft.file && pendingFile?.file_id !== draft.file.id ? fileProblem(file) : undefined)

  function updateDraft(id: string, update: (draft: Draft) => Draft) {
    setDrafts(previous => {
      const current = previous[id] ?? emptyDraft
      const next = update(current)
      if (id === sessionId && sourceAsk && !current.pending && !next.pending && !next.separateRequest &&
          !next.correction && !next.replyingTo && next.attachments.some(item => item.checked)) {
        return { ...previous, [id]: { ...next, replyingTo: sourceAsk.id } }
      }
      return { ...previous, [id]: next }
    })
  }

  function hasDraftAttachment(session: string, id: string) {
    return drafts[session]?.attachments.some(item => draftAttachment(item).id === id) ?? false
  }

  function selectFile(next?: File, checked = true) {
    if (!sessionId) return
    const rejected = next && file && !fileProblem(file) && fileProblem(next)
    setPickerErrors(previous => ({ ...previous, [sessionId]: rejected ? (file ? '未替换原附件。' : '') + rejected : undefined }))
    if (rejected) return
    if (selection?.started && draft.pending?.payload.files?.[0]?.file_id !== selection.id) {
      discardUpload(sessionId, selection.id)
    }
    const id = crypto.randomUUID()
    if (next) local.current.set(sessionId, { id, file: next })
    else local.current.delete(sessionId)
    updateDraft(sessionId, value => ({ ...value, file: next ? { id, checked } : undefined }))
    if (!draft.pending && !inFlight.current.has(sessionId)) {
      setActivity(previous => ({ ...previous, [sessionId]: {} }))
    }
  }

  async function send(sourceContext?: SourceContext, fileAction?: Submission['file_action']) {
    if (!sessionId || inFlight.current.has(sessionId) || !canSend(draft, problem)) return
    const id = sessionId
    function stop(error: string) {
      setActivity(previous => ({ ...previous, [id]: { error } }))
      return undefined
    }
    const submission = draft.pending?.payload.submission_id
    let known = submission ? messages.find(message =>
      message.session_id === id && message.submission_id === submission) : undefined
    const grant = activeProvider()
    const reply = sourceAsk?.binding
    if (draft.separateRequest && !draft.pending && !grant?.managed)
      return stop('请先在「模型设置」中解锁工作台，再发送新要求。草稿已保留。')
    if (sourceAsk || draft.pending?.sourceAnswer) {
      if (!grant?.managed || (draft.pending && grant.version !== draft.pending.providerVersion && !known))
        return stop('请在「模型设置」中解锁原配置再补答，草稿已保留。')
      if (!reply || !sourceContext || sourceContext.clarification_of !== sourceAsk?.id ||
          sourceContext.base_preview_id !== reply.context.base_preview_id || fileAction)
        return stop('请核对原会话的追问，或另发新要求。草稿已保留。')
      const issue = answerProblem(reply, draft)
      if (issue) return stop(issue + '草稿已保留。')
    }
    const pin = draft.correction
    if (pin && !draft.pending) {
      const base = session?.previews.find(p => p.id === pin.parent && p.session_id === id &&
        p.source_commit_id === pin.commit && p.binding_status === 'bound')
      if (!grant?.managed || grant.version !== pin.providerVersion)
        return stop('模型设置已变化。请重新解锁，或取消纠偏后重新选择。草稿已保留。')
      if (!base || fileAction || sourceContext?.base_preview_id !== pin.parent ||
          sourceContext.source_commit_id !== pin.commit || sourceContext.clarification_of ||
          !session?.previews.some(p => p.id === pin.candidate && p.session_id === id &&
            p.base_preview_id === pin.parent && p.binding_status === 'bound') ||
          !checkedReferences(base, draft.attachments.filter(item => item.checked))) {
        return stop('请回到纠偏所指的父版，只勾选该版标注。草稿已保留。')
      }
      sourceContext = { ...sourceContext, correction_of: pin.candidate }
    }
    const pending = draft.pending ?? prepare(draft, sourceContext)
    const { payload, textVersion, versions } = pending
    if (reply && !draft.pending) {
      // Preserve the original pick numbers and camera snapshots. Rechecking
      // one of them must not change its position or replace its saved view.
      const marks = new Map(reply.original.attachments.map(item => [item.id, freezeInput(item)]))
      for (const item of payload.attachments) if (!marks.has(item.id)) marks.set(item.id, item)
      payload.attachments = [...marks.values()]
      pending.sourceAnswer = { sessionId: id, decision: reply.decision }
      pending.providerVersion = grant?.version
    }
    if (fileAction) {
      const fcstd = fileAction === 'import_fcstd'
      if (draft.pending || !draft.file?.checked || !(fcstd ? fcstdFile(file) : freecadFile(file)) || !session ||
          session.id !== id || session.status.state !== 'idle' || session.status.input_revision !== 0 ||
          session.previews.length || payload.attachments.length || payload.text.trim() ||
          sourceContext?.base_preview_id || sourceContext?.source_commit_id || sourceContext?.clarification_of) {
        return stop(fcstd ? '请在空白会话单独选择 FCStd，再点只读导入。' : '请在空白会话单独选择 model.py，再点构建。')
      }
      payload.file_action = fileAction
      payload.text = fcstd ? '导入 FreeCAD 只读基线' : '从 model.py 构建 FreeCAD 首版'
      payload.source_context = { base_preview_id: null, source_commit_id: null, expected_input_revision: 0 }
    }
    const fileAccess = managedFileToken()
    if ((payload.file_action || (!draft.pending && draft.file?.checked && (freecadFile(file) || fcstdFile(file)))) && !fileAccess) {
      return stop('请先在模型设置中解锁受管工作台。导入或构建原文件无需模型 Key。')
    }
    // Bind checked geometry to the visible archive. Its quantity or part
    // name never selects a tool. The server validates native field access.
    if (!draft.pending && grant?.managed && !draft.file?.checked) {
      const base = session?.previews.find(p => p.id === sourceContext?.base_preview_id)
      const imported = base?.cad_identity?.version === 'fcstd-frozen-v1' && !base.source_commit_id
      const tagged = payload.attachments.some(item => item.source.kind === 'annotation')
      if (imported && (!tagged || (!payload.text.trim() && !reply))) {
        // Store plain chat without a target. A reply may add a pick without text.
        delete pending.providerVersion
        delete payload.source_context
      } else if (tagged && (payload.text.trim() || reply)) {
        if (!base || base.session_id !== id || base.binding_status !== 'bound' ||
            (imported ? sourceContext?.source_commit_id !== null :
              !base.source_commit_id || base.source_commit_id !== sourceContext?.source_commit_id) ||
            !checkedReferences(base, draft.attachments.filter(item => item.checked))) {
          return stop('请打开目标修订，只勾选该版的面、边或零件标注。草稿已保留。')
        }
        pending.providerVersion = grant.version
      }
    }
    // Opt in before the first POST only. The API alone interprets dimensions
    // and decides whether to ask or queue work. Never retry in another mode.
    if (!draft.pending && draft.localQuestion && grant) {
      return stop('原追问来自本地建模，模型设置已变化。草稿已保留，请核对后重新输入。')
    }
    if (!draft.pending && !sourceContext && !grant &&
        !draft.file?.checked && !payload.attachments.length &&
        (session?.status.local_initial_available || draft.localQuestion)) {
      const question = localInitial?.clarification_of
      const answeringPocket = !!question && messages.some(row =>
        row.local_initial === 'rect-pocket-create-v1' && localDispatch(row)?.attempt_id === question)
      // Require a creation verb and the complete feature name. The API
      // parses the whole instruction before it can enqueue any CAD work.
      const reply = payload.text.trim()
      const newPocket = reply.length <= 512 && !/[?？]/.test(reply) &&
        /^(?:请|麻烦)?\s*(?:帮我|给我|我想要|我想|我要)?\s*(?:做|制作|画|创建|新建|生成|设计)/.test(reply) &&
        /板[\s\S]*顶面居中\s*(?:开|加工|挖)[\s\S]*矩形盲槽/.test(reply) &&
        /(?:矩形盲槽|毫米|mm)[。.!！]?$/.test(reply)
      const named = newPocket || /方(?:形)?垫片|square[ -]washer/i.test(payload.text)
      const scalar = /^[+\-.]?[0-9０-９][0-9０-９.\s]*(?:mm|毫米)?。?$/i.test(reply)
      const pocketField = /^(?:板[长宽厚]|槽[长宽深]).*[0-9]/.test(reply)
      const washerField = /^(?:请\s*)?(?:把|将)?\s*(?:边长|厚度?|(?:中心|中间)?(?:开|通孔|圆孔|孔|直径)|[øφ⌀]).*[0-9０-９]/i.test(reply)
      const dimension = scalar || (answeringPocket ? pocketField : washerField)
      const pocket = newPocket || (answeringPocket && dimension)
      if (syncingInitial && (named || dimension || pocketField)) {
        return stop('正在核对上次建模请求，草稿已保留。请等会话更新后再发送。')
      }
      if (draft.localQuestion && (named || dimension || pocketField) && draft.localQuestion !== question) {
        return stop('原追问或模型设置已变化。草稿已保留，请核对后清空并重新输入。')
      }
      if (pocket) {
        if (!localInitial || (question && !answeringPocket)) {
          return stop('请先核对空白项目和当前首件追问，草稿已保留。')
        }
        payload.local_initial = 'rect-pocket-create-v1'
        payload.source_context = { ...localInitial }
        pending.providerVersion = undefined
      } else if (localInitial && (named || (question && dimension))) {
        payload.local_initial = 'square-washer-v1'
        payload.source_context = { ...localInitial }
      }
    }
    let posted = false
    inFlight.current.add(id)
    setActivity(previous => ({ ...previous, [id]: { sending: true } }))
    try {
      if (!draft.pending && draft.file?.checked) {
        if (!selection || !file) throw new Error('请重新选择文件。')
        selection.started = true
        const uploaded = await uploadFile(id, selection.id, file, fileAccess)
        if (local.current.get(id) !== selection) {
          setActivity(previous => ({ ...previous, [id]: {} }))
          return
        }
        selection.started = false
        payload.files = [uploaded]
      }
      // Only a complete, immutable submission may become an uncertain POST.
      updateDraft(id, value => ({ ...value, pending }))
      // Never send an unresolved draft to a newly configured endpoint.
      const provider = payload.local_initial ? undefined : activeProvider()
      if (!known && pending.providerVersion && provider?.version !== pending.providerVersion) {
        // Recover a lost response by ID, without a second POST in another mode.
        known = (await readHistory(id, AbortSignal.timeout(30_000))).find(m => m.submission_id === payload.submission_id)
        if (!known) {
          updateDraft(id, value => ({ ...value, pending: undefined }))
          return stop('模型设置已变化，未查到上次回执。没有重发，请核对会话和草稿。')
        }
      }
      if (payload.file_action && (!fileAccess || managedFileToken() !== fileAccess)) {
        throw new Error('工作台已锁定，请重新解锁并重试。')
      }
      const headers: Record<string, string> | undefined = payload.file_action && fileAccess
        ? { 'x-workbench-access': fileAccess }
        : provider && provider.version === pending.providerVersion ? {
          'x-workbench-access': provider.token, 'x-provider-version': provider.version,
        } : undefined
      const receipt = known ?? await json<Message>(messagesPath(id), AbortSignal.timeout(10 * 60_000), payload, headers)
      posted = true
      checkedReceipt(receipt, id, pending)
      const sent = payload.files?.[0]
      if (sent && local.current.get(id)?.id === sent.file_id) local.current.delete(id)
      const accepted = new Set(receipt.attachments.map(item => item.id))
      setReceived(previous => ({ ...previous, [id]: [...(previous[id] ?? []), receipt] }))
      updateDraft(id, value => ({
        ...value,
        file: sent && value.file?.id === sent.file_id ? undefined : value.file,
        message: value.textVersion === textVersion ? '' : value.message,
        correction: value.correction?.candidate === payload.source_context?.correction_of ? undefined : value.correction,
        replyingTo: undefined, separateRequest: undefined,
        localQuestion: value.textVersion === textVersion ? undefined : value.localQuestion,
        attachments: value.attachments.filter(item => {
          const attachment = draftAttachment(item)
          return !accepted.has(attachment.id) || versions[attachment.id] !== (item.version ?? null)
        }),
        pending: undefined,
      }))
      setActivity(previous => ({ ...previous, [id]: {} }))
      return receipt
    } catch (error) {
      if (!draft.pending && draft.file?.checked && !payload.files && local.current.get(id) !== selection) {
        setActivity(previous => ({ ...previous, [id]: {} }))
        return
      }
      // A rejected payload may be corrected. An unknown outcome keeps the same submission ID.
      if (!posted && error instanceof RequestError && error.status && error.status >= 400 && error.status < 500) {
        if (selection && payload.files?.[0]?.file_id === selection.id) selection.started = true
        updateDraft(id, value => ({ ...value, pending: undefined }))
      }
      let detail: string
      if (pending.sourceAnswer && error instanceof RequestError && error.code === 'source_clarification_stale') {
        detail = '追问或模型配置已失效，请核对会话后点「另发新要求」。草稿已保留。'
      } else if (pending.sourceAnswer && error instanceof RequestError &&
          ['provider_off', 'provider_locked', 'provider_changed'].includes(error.code)) {
        revokeProvider(grant)
        detail = '原模型设置已锁定或变化。请重新解锁并核对原追问，草稿已保留。'
      } else if (payload.local_initial && error instanceof RequestError &&
          (error.code === 'revision_conflict' || error.code === 'source_clarification_stale')) {
        detail = '会话修订或首件追问已变化。请核对当前会话后再发送，草稿已保留。'
      } else if (payload.files && error instanceof RequestError && error.code === 'invalid_reference') {
        detail = '附件已失效或引用不匹配，请核对标注并重新选择文件。'
      } else {
        detail = await writeError(error, projectId)
      }
      setActivity(previous => ({ ...previous, [id]: { error: detail } }))
    } finally {
      inFlight.current.delete(id)
    }
  }

  return { draft, file, problem, selectFile, updateDraft, hasDraftAttachment,
    messages, send, status, localInitial, sourceAsk,
    historyError: history.error, retryHistory: history.retry }
}
