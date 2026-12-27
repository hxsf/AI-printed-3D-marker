import { activeProvider, managedFileToken, revokeProvider } from './providerAccess'
import { useEffect, useRef, useState } from 'react'
import { useChatDrafts } from './chatDrafts'
import { writeError, json, matchesCadReference, RequestError, sameIdentity } from './api'
import type { Annotation, EditScope, Point, Preview, SessionReview } from './api'
import type { EdgeLoop, ExactSection } from './cadReview'
import type { PlaneBasis } from './cutPlanes'
import type { CameraPose, Selection } from './modelData'
import type { SectionViewState } from './sectionDrawing'
import { discardUpload, fcstdFile, fcstdType, fileProblem, freecadFile, sameFiles, uploadFile, validFile } from './messageFiles'
import type { FileAction, FileReceipt } from './messageFiles'
import { useResource } from './useResource'
import { useQuestionResume } from './useQuestionResume'
import type { InkCapture, InkSource } from './ReviewInk'

export interface ModelAttachmentView { pose?: CameraPose; point?: Point; mesh_hit?: Selection['mesh_hit'] }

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
  approved_scope?: EditScope
  correction_of?: string
}

export type SourceDispatch =
  | {
      status: 'accepted'; attempt_id: string; base_preview_id: string | null; source_commit_id: string | null
      decision?: 'provider_source' | 'freecad_file' | 'fcstd_import' | 'fcstd_parameter'
      context_sources?: { project_note: boolean; preferences: boolean }
    }
  | { status: 'disabled' | 'no_action' }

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
}

export interface Submission {
  file_action?: FileAction
  submission_id: string
  text: string
  attachments: AttachmentOf<SourceInput>[]
  files?: FileReceipt[]
  source_context?: SourceContext
}

type DraftAttachment = { checked: boolean; version?: string } & (
  { annotation: Annotation; view?: ModelAttachmentView } |
  { ring: EdgeLoop; id?: string; previewId: string; view?: ModelAttachmentView } |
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
  correction?: {
    candidate: string; parent: string; commit: string; providerVersion: string; restored: string
    displaced?: DraftAttachment[]
  }
  attachments: DraftAttachment[]
  textVersion?: string
  // Opaque selection marker only. Never persist the File, bytes, path or local name.
  file?: { id: string; checked: boolean }
  pending?: Pending
}

export const emptyDraft: Draft = { message: '', attachments: [] }

export interface SourceAsk {
  id: string
  resume?: ReturnType<typeof useQuestionResume>
  binding?: {
    base: Preview | null; original: Message; picks: Attachment[]; context: SourceContext; question: string
    failedAnswer?: Message
    editScope?: EditScope
    decision: NonNullable<Pending['sourceAnswer']>['decision']
  }
}

// A question can offer a scope on its exact managed parent. It grants nothing
// until the user checks it for a new answer. Names stay in the server's order.
export function validScope(base: Preview, scope: EditScope) {
  if (base.binding_status !== 'bound' || !base.source_commit_id ||
      base.cad_identity?.version !== 'managed-freecad-v1' ||
      !Array.isArray(scope.parts) || !Array.isArray(scope.add)) return false
  const parts = new Set(base.geometry_refs.filter(ref => ref.kind === 'part').map(ref => ref.entity_id))
  const names = [...scope.parts, ...scope.add]
  return names.length > 0 && names.every(name => typeof name === 'string' && !!name.trim()) && names.length === new Set(names).size &&
    scope.parts.every(name => parts.has(name)) && scope.add.every(name => !parts.has(name))
}

function sameScope(a?: EditScope, b?: EditScope) {
  if (!a || !b) return !a && !b
  return (['parts', 'add'] as const).every(k => Array.isArray(a[k]) && Array.isArray(b[k]) &&
    a[k].length === b[k].length && a[k].every((name, i) => name === b[k][i]))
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
  const revision = session.status.input_revision
  const recovering = id === session.status.recoverable_question_id
  if (!ready || id !== current || session.status.id !== session.id || session.status.state !== 'idle' ||
      !attempt || attempt.id !== id || attempt.session_id !== session.id ||
      attempt.source_dialogue?.clarification?.need !== 'source_question' || attempt.state !== 'awaiting_input')
    return unresolved
  if ((recovering ? attempt.input_revision >= revision : attempt.input_revision !== revision) ||
      messages.some(m => m.source_context?.clarification_of === id && m.source_dispatch?.status === 'accepted' &&
        (!recovering || m.source_context.expected_input_revision >= revision)))
    return unresolved
  const original = messages.find(m => m.id === attempt.source_dialogue?.message_id)
  const dispatch = original?.source_dispatch
  const ctx = original?.source_context
  if (!original || original.session_id !== session.id ||
      !ctx || ctx.base_preview_id !== attempt.base_preview_id || ctx.expected_input_revision + 1 !== attempt.input_revision ||
      dispatch?.status !== 'accepted' || dispatch.attempt_id !== id || dispatch.base_preview_id !== ctx.base_preview_id ||
      dispatch.source_commit_id !== ctx.source_commit_id ||
      (dispatch.decision !== 'provider_source' && dispatch.decision !== 'fcstd_parameter')) return unresolved
  // A question asked after a successful build names that exact output.
  // The original message still belongs to its input, including every pick.
  const after = attempt.source_dialogue.clarification.after_build_preview_id
  const target = after === undefined ? ctx.base_preview_id : after
  const base = target === null ? null : session.previews.find(p =>
    p.id === target && p.session_id === session.id && p.binding_status === 'bound')
  if (base === undefined) return unresolved
  if (after !== undefined) {
    if (!after || !base?.snapshot || base.attempt_id !== id || attempt.id !== id ||
        base.input_revision !== attempt.input_revision || base.base_preview_id !== attempt.base_preview_id ||
        base.id === attempt.base_preview_id) return unresolved
    // An imported document remains a native property edit, never a source project.
    const frozenDocument = base.cad_identity?.version === 'fcstd-frozen-v1'
    if (dispatch.decision === 'fcstd_parameter'
      ? !ctx.base_preview_id || ctx.source_commit_id !== null || base.source_commit_id != null || !frozenDocument
      : !base.source_commit_id || frozenDocument) return unresolved
  } else if (base === null) {
    // Creating has an explicit null target. A missing archive cannot become a new model.
    if (dispatch.decision !== 'provider_source' || ctx.source_commit_id !== null || original.attachments.length ||
        (!retry && (session.previews.length || session.status.current_preview_id !== null))) return unresolved
  } else {
    if (dispatch.decision === 'provider_source' ? !base.source_commit_id || base.source_commit_id !== ctx.source_commit_id
          : ctx.source_commit_id !== null || base.source_commit_id ||
            base.cad_identity?.version !== 'fcstd-frozen-v1') return unresolved
    if (!savedPicksMatch(base, original.attachments)) return unresolved
  }
  const commit = base?.source_commit_id ?? null
  const scope = attempt.source_dialogue.clarification.edit_scope
  const editScope = base && scope && dispatch.decision === 'provider_source' && validScope(base, scope)
    ? scope : undefined
  if (retry && (retry.sessionId !== session.id || retry.decision !== dispatch.decision ||
      frozen?.base_preview_id !== target || frozen.source_commit_id !== commit ||
      frozen.expected_input_revision !== revision || frozen.clarification_of !== id || frozen.correction_of ||
      (frozen.approved_scope && !sameScope(frozen.approved_scope, editScope))))
    return unresolved
  const picks = after === undefined ? original.attachments : []
  // Recover the original question only when the API links it to this failed
  // answer. An older failed answer or a missing POST receipt cannot reopen it.
  let failedAnswer: Message | undefined
  if (recovering) {
    const failedId = session.status.current_attempt_id
    const failed = failedId && session.attempts[failedId]
    if (!failed || failed.id !== failedId || failed.session_id !== session.id || failed.state !== 'failed' ||
        failed.input_revision !== revision || failed.base_preview_id !== target ||
        failed.source_dialogue?.clarification_of !== id) return unresolved
    failedAnswer = messages.find(m => m.id === failed.source_dialogue?.message_id)
    const answer = failedAnswer?.source_context
    const accepted = failedAnswer?.source_dispatch
    if (!failedAnswer || failedAnswer.session_id !== session.id ||
        answer?.clarification_of !== id || answer.expected_input_revision + 1 !== revision ||
        answer.base_preview_id !== target || answer.source_commit_id !== commit || answer.correction_of ||
        accepted?.status !== 'accepted' || accepted.attempt_id !== failedId || accepted.decision !== dispatch.decision ||
        accepted.base_preview_id !== target || accepted.source_commit_id !== commit ||
        (base ? !savedPicksMatch(base, failedAnswer.attachments) : failedAnswer.attachments.length > 0) ||
        picks.some((item, i) => item.id !== failedAnswer?.attachments[i]?.id)) return unresolved
  }
  return { id, binding: { base, original, picks, failedAnswer, editScope, question: attempt.source_dialogue.clarification.message, decision: dispatch.decision, context: {
    base_preview_id: target, source_commit_id: commit,
    expected_input_revision: revision, clarification_of: id,
  } } }
}

export function draftAttachment(item: DraftAttachment): Attachment {
  if ('annotation' in item) return {
    id: item.annotation.id, preview_id: item.annotation.reference.preview_id,
    source: { kind: 'annotation', annotation: item.annotation, view: item.view },
  }
  if ('ring' in item) return {
    id: item.id ?? `${item.previewId}/${item.ring.loop_id}`, preview_id: item.previewId,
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
    case 'section_contour': {
      const { section: _section, ...capture } = source
      return { id, preview_id, source: capture }
    }
    case 'view_ink': {
      // Re-send only capture fields. The API resolves native anchors and the
      // frozen drawing itself; neither is valid input to a later request.
      const { section: _section, anchors, ...capture } = source
      return { id, preview_id, source: { ...capture, anchors: anchors?.map(anchor =>
        anchor?.kind === 'model' ? { kind: anchor.kind, reference: anchor.reference } : anchor) } }
    }
  }
}

export function canSend(draft: Draft, problem?: string) {
  if (draft.correction) return !draft.file && Boolean(draft.pending || draft.message.trim())
  if (draft.pending) return true
  if (draft.file?.checked) return !problem
  return Boolean(draft.message.trim() || draft.attachments.some(item => item.checked))
}

// A reply, cancellation or failed build advances the revision without
// necessarily creating a model. A reserved copy still owns its exact start.
export function canStartFile(session: SessionReview) {
  const status = session.status
  return status.id === session.id && status.state === 'idle' && !session.readOnlyStep && !session.archiveStart &&
    status.current_preview_id === null && !session.previews.length &&
    Number.isSafeInteger(status.input_revision) && status.input_revision >= 0 &&
    (!session.sourceCopy || status.input_revision === 0)
}

function boundReference(base: Preview, ref: Annotation['reference']) {
  return ref.preview_id === base.id && base.geometry_refs.some(r =>
    r.kind === ref.kind && r.entity_id === ref.entity_id)
}

export function validLoop(preview: Preview, loop: EdgeLoop) {
  const edges = loop.edge_references
  return Boolean(loop.loop_id && edges?.length && edges.every(ref =>
    ref.kind === 'edge' && ref.part_id === edges[0].part_id && matchesCadReference(preview, ref)))
}

// Fresh sections carry the kernel digest. The API resolves that digest again
// on send. A saved pick must also match the exact drawing on its receipt.
function boundSection(base: Preview, frame: SectionFrameCapture, section: ExactSection | undefined, saved: boolean) {
  return Boolean(base.cad_identity && frame.section_id && /^[a-f0-9]{64}$/.test(frame.brep_sha256) &&
    (section ? sameIdentity(base.cad_identity, section.identity) && section.section_id === frame.section_id &&
      section.revision === frame.revision && section.brep?.sha256 === frame.brep_sha256 : !saved))
}

function boundPick(base: Preview, { id, preview_id, source }: Attachment, saved = false) {
  if (base.id !== preview_id) return false
  switch (source.kind) {
    case 'annotation': return source.annotation.id === id && boundReference(base, source.annotation.reference)
    case 'edge_loop': return validLoop(base, source.ring)
    case 'section_contour':
      return boundSection(base, source, source.section, saved) && source.edge_ordinal > 0 &&
        (!source.section || source.section.edges.some(edge => edge.brep_edge_ordinal === source.edge_ordinal &&
          (!source.endpoint || !edge.closed)))
    case 'view_ink': {
      const frame = source.frame
      return frame.kind === 'section' ? boundSection(base, frame, source.section, saved)
        : base.snapshot?.artifacts.some(asset => asset.name === 'model.glb' && asset.sha256 === frame.glb_sha256) &&
          !source.anchors?.some(a => a && (a.kind !== 'model' || !boundReference(base, a.reference)))
    }
  }
}

export function checkedReferences(base: Preview, checked: DraftAttachment[]) {
  const picks = checked.map(draftAttachment)
  if (picks.every(item => boundPick(base, item))) return picks
}

export function savedPicksMatch(base: Preview, picks: Attachment[]) {
  return picks.every(item => boundPick(base, item, true))
}

export function recallPicks(picks: Attachment[], version: string): DraftAttachment[] {
  return picks.map(({ id, preview_id: previewId, source }) => {
    const mark = { id, previewId, checked: true, version }
    switch (source.kind) {
      case 'annotation': return { ...mark, annotation: source.annotation, view: source.view }
      case 'edge_loop': return { ...mark, ring: source.ring, view: source.view }
      case 'section_contour': return { ...mark, contour: source }
      case 'view_ink': return { ...mark, ink: source }
    }
  })
}

export function addedPicks(reply: NonNullable<SourceAsk['binding']>, checked: DraftAttachment[]) {
  const original = new Set(reply.picks.map(item => item.id))
  return checked.map(draftAttachment).filter(item => !original.has(item.id))
}

// Count the actual UTF-8 wire text and the union sent in a clarification.
// A pending submission is frozen; edits to the next draft do not block its receipt.
export function messageLimit(draft: Draft, reply?: NonNullable<SourceAsk['binding']>) {
  if (draft.pending) return
  const bytes = new TextEncoder().encode(draft.message).byteLength
  if (bytes > 32 * 1024) return `文字最多 32 KiB，当前为 ${bytes} 字节，请缩短后发送。`
  const checked = draft.attachments.filter(item => item.checked)
  const marks = reply ? reply.picks.length + addedPicks(reply, checked).length : checked.length
  const count = marks + (draft.file?.checked ? 1 : 0)
  if (count > 16) return `标注和文件合计最多 16 个，当前已选 ${count} 个${reply ? '（含沿用标注）' : ''}。`
}

export function answerProblem(reply: NonNullable<SourceAsk['binding']>, draft: Draft) {
  if (draft.pending) return
  const checked = draft.attachments.filter(item => item.checked)
  if (draft.file?.checked || (!reply.base && checked.length)) return '请移除附件后补答。'
  if (reply.base && !checkedReferences(reply.base, checked)) return '只能追加同一修订上的有效标注。'
  const added = addedPicks(reply, checked).length
  if (!draft.message.trim() && !added) return checked.length ? '已沿用原标注，请补充文字或勾选新标注。' : '请回答追问。'
}

function prepare(draft: Draft, sourceContext?: SourceContext): Pending {
  const selected = draft.attachments.filter(item => item.checked)
  const attachments = selected.map(item => freezeInput(draftAttachment(item)))
  const versions = Object.fromEntries(attachments.map((item, index) => [item.id, selected[index].version ?? null]))
  const submissionId = crypto.randomUUID()
  const grant = activeProvider()
  const bind = sourceContext && grant && !draft.file?.checked
  return { payload: { submission_id: submissionId, text: draft.message,
    attachments, ...(bind && { source_context: { ...sourceContext } }) },
    providerVersion: bind && !attachments.length ? grant?.version : undefined,
    textVersion: draft.textVersion, versions }
}

function checkedReceipt(receipt: Message, sessionId: string, pending: Pending) {
  const { payload, sourceAnswer } = pending
  const expected = payload.source_context
  const actual = receipt.source_context
  if (!Number.isSafeInteger(receipt.id) || receipt.id <= 0 || receipt.role !== 'user' ||
      receipt.session_id !== sessionId || receipt.submission_id !== payload.submission_id ||
      (sourceAnswer && sourceAnswer.sessionId !== sessionId) ||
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
          actual.correction_of !== expected.correction_of || !sameScope(actual.approved_scope, expected.approved_scope))) ||
      (expected?.correction_of && (receipt.source_dispatch?.status !== 'accepted' ||
        receipt.source_dispatch.decision !== 'provider_source')) ||
      (sourceAnswer && (receipt.source_dispatch?.status !== 'accepted' ||
        receipt.source_dispatch.decision !== sourceAnswer.decision)) ||
      (expected?.base_preview_id && expected.source_commit_id === null && pending.providerVersion &&
        (receipt.source_dispatch?.status !== 'accepted' || receipt.source_dispatch.decision !== 'fcstd_parameter')) ||
      (expected && !['accepted', 'disabled', 'no_action'].includes(receipt.source_dispatch?.status ?? '')) ||
      (receipt.source_dispatch?.status === 'accepted' && (!actual || !receipt.source_dispatch.attempt_id ||
          receipt.source_dispatch.base_preview_id !== actual.base_preview_id ||
          receipt.source_dispatch.source_commit_id !== actual.source_commit_id))) {
    throw new Error('收到不匹配的消息回执')
  }
}

const messagesPath = (sessionId: string) => `/v1/sessions/${encodeURIComponent(sessionId)}/messages`

async function readHistory(sessionId: string, signal: AbortSignal, previous: Message[] = []) {
  const records = previous.slice()
  let after = records.at(-1)?.id ?? 0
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

export function useConversation(session?: SessionReview, projectId?: string) {
  const sessionId = session?.id
  const { drafts, update: setDrafts, recoveries } = useChatDrafts(sessionId)
  const [received, setReceived] = useState<Record<string, Message[]>>({})
  const [activity, setActivity] = useState<Record<string, {
    sending?: boolean; checking?: boolean; notice?: string; error?: string
  }>>({})
  const status = sessionId ? activity[sessionId] : undefined
  const inFlight = useRef(new Set<string>())
  const [pickerErrors, setPickerErrors] = useState<Record<string, string | undefined>>({})
  const local = useRef(new Map<string, { id: string; file: File; started?: boolean }>())
  const current = session?.status.current_attempt_id ? session.attempts[session.status.current_attempt_id] : undefined
  const asking = current?.state === 'awaiting_input' && current.source_dialogue?.clarification?.need === 'source_question'
    ? current.id : session?.status.recoverable_question_id
  // A tab notice is a wake-up, never a receipt. It carries no draft, files or
  // grant. The review snapshot repairs missed notices and cross-device writes.
  const channel = useRef<BroadcastChannel>(undefined)
  const [notice, setNotice] = useState<{ session: string; id: number }>()
  useEffect(() => {
    if (!sessionId || typeof BroadcastChannel === 'undefined') return
    let bus: BroadcastChannel
    try { bus = new BroadcastChannel('marker-workbench/messages-v1') } catch { return }
    channel.current = bus
    bus.onmessage = ({ data }) => {
      if (data?.session !== sessionId || !Number.isSafeInteger(data.id) || data.id <= 0) return
      setNotice(old => old?.session === sessionId && old.id >= data.id ? old : { session: sessionId, id: data.id })
    }
    return () => { channel.current = undefined; bus.close() }
  }, [sessionId])
  const latest = Math.max(session?.messageCursor ?? 0, notice?.session === sessionId ? notice?.id ?? 0 : 0)
  // Only a complete server page advances the read cursor. A notification or
  // POST receipt can skip an earlier submission from another sender.
  const cursor = useRef<{ id: string; rows: Message[] }>(undefined)
  const history = useResource(sessionId, async signal => {
    const id = sessionId!
    const rows = await readHistory(id, signal, cursor.current?.id === id ? cursor.current.rows : [])
    signal.throwIfAborted()
    cursor.current = { id, rows }
    return rows
  }, `${session?.status.input_revision}:${asking ?? ''}:${latest}`)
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
  // A lost answer receipt may already be in history after the question
  // closed. Let the retry collect it locally without reauthorizing or posting.
  const knownAnswer = draft.pending?.sourceAnswer && messages.some(message =>
    message.session_id === sessionId && message.submission_id === draft.pending?.payload.submission_id)
  const sourceAsk = knownAnswer ? undefined : resolveSourceAsk(session, messages, draft, !!history.data && !history.error, asking)
  const resumable = sourceAsk?.binding && sourceAsk.id === asking && session?.projectId === projectId
  const resume = useQuestionResume(sessionId, resumable ? asking : undefined,
    sourceAsk?.binding?.failedAnswer ? session?.status.input_revision : undefined)
  if (sourceAsk && resumable) sourceAsk.resume = resume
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

  function applyReceipt(id: string, pending: Pending, receipt: Message, checked: boolean) {
    const { payload, textVersion, versions } = pending
    checkedReceipt(receipt, id, pending)
    if (channel.current) {
      try { channel.current.postMessage({ session: id, id: receipt.id }) } catch { /* Snapshot catches up. */ }
    }
    const sent = payload.files?.[0]
    if (sent && local.current.get(id)?.id === sent.file_id) local.current.delete(id)
    const accepted = new Set(receipt.attachments.map(item => item.id))
    setReceived(previous => ({ ...previous, [id]: [...(previous[id] ?? []), receipt] }))
    // Edits, replacement uploads and new selections made during the request
    // belong to the next draft. A file build never consumes its accompanying text.
    updateDraft(id, value => value.pending?.payload.submission_id !== payload.submission_id ? value : ({
      ...value,
      file: sent && value.file?.id === sent.file_id ? undefined : value.file,
      message: !payload.file_action && value.textVersion === textVersion ? '' : value.message,
      correction: value.correction?.candidate === payload.source_context?.correction_of ? undefined : value.correction,
      replyingTo: undefined, separateRequest: undefined,
      attachments: value.attachments.filter(item => {
        const attachment = draftAttachment(item)
        return !accepted.has(attachment.id) || versions[attachment.id] !== (item.version ?? null)
      }),
      pending: undefined,
    }))
    setActivity(previous => ({ ...previous, [id]: checked ? { notice: '已核对原回执，消息已保存，没有重发。' } : {} }))
    return receipt
  }

  // Pure lookup, including when the active model changed or a question closed.
  // No authorization renewal, upload, retry or fallback to POST on a miss.
  async function checkReceipt() {
    const id = sessionId
    const pending = draft.pending
    if (!id || !pending || inFlight.current.has(id)) return
    if (session?.projectId !== projectId) {
      setActivity(previous => ({ ...previous, [id]: { error: '请重新打开原项目核对回执，草稿已保留。' } }))
      return
    }
    inFlight.current.add(id)
    setActivity(previous => ({ ...previous, [id]: { checking: true } }))
    try {
      const submission = pending.payload.submission_id
      const receipt = messages.find(m => m.session_id === id && m.submission_id === submission) ??
        await json<Message | null>(messagesPath(id) + '/receipt/' + encodeURIComponent(submission), AbortSignal.timeout(30_000))
      if (receipt) return applyReceipt(id, pending, receipt, true)
      setActivity(previous => ({ ...previous, [id]: {
        notice: '暂未查到回执，原提交仍可能被受理。未重发，草稿已保留。',
      } }))
    } catch {
      setActivity(previous => ({ ...previous, [id]: { error: '无法核对原回执，未重发。请稍后再查。' } }))
    } finally {
      inFlight.current.delete(id)
    }
  }

  function abandonRetry() {
    const id = sessionId
    const pending = draft.pending
    if (!id || !pending || inFlight.current.has(id)) return
    // The uploaded ID may already be bound. Keep the local File, not the
    // ambiguous upload ID, for a future user-initiated new submission.
    const saved = pending.payload.files?.[0]
    const reuse = saved && selection?.id === saved.file_id && draft.file?.id === saved.file_id
      ? { id: crypto.randomUUID(), file: selection.file } : undefined
    if (reuse) local.current.set(id, reuse)
    updateDraft(id, value => value.pending?.payload.submission_id !== pending.payload.submission_id ? value : ({
      ...value, pending: undefined, replyingTo: undefined,
      separateRequest: pending.sourceAnswer || asking ? true : value.separateRequest,
      file: reuse && value.file && value.file.id === saved?.file_id ? { ...value.file, id: reuse.id } : value.file,
    }))
    setActivity(previous => ({ ...previous, [id]: {
      notice: '已停止本地重试，草稿已保留。原提交仍可能被受理，再发送将作为新消息。',
    } }))
  }

  async function send(sourceContext?: SourceContext, fileAction?: Submission['file_action'], approval?: EditScope) {
    const copy = fileAction === 'build_freecad' && !draft.file && session?.status.input_revision === 0
      ? session.sourceCopy : undefined
    if (!sessionId || inFlight.current.has(sessionId) || (!copy && !canSend(draft, problem))) return
    const id = sessionId
    function stop(error: string) {
      setActivity(previous => ({ ...previous, [id]: { error } }))
      return undefined
    }
    if (session?.projectId !== projectId) return stop('会话归属已变化。请重新打开项目，草稿已保留。')
    const previous = draft.pending
    const grant = activeProvider()
    if (previous && (messages.some(m => m.session_id === id && m.submission_id === previous.payload.submission_id) ||
        (!previous.sourceAnswer && previous.providerVersion && previous.providerVersion !== grant?.version)))
      return checkReceipt()
    const reply = sourceAsk?.binding
    const limit = !fileAction && messageLimit(draft, reply)
    if (limit) return stop(limit)
    if (draft.separateRequest && !draft.pending && !fileAction && !grant)
      return stop('请先在「模型设置」中解锁工作台，再发送新要求。草稿已保留。')
    // Only the explicit control for the current question can grant a fresh
    // scope. A retry uses its existing payload, never a checkbox or user text.
    if (sourceContext?.approved_scope || (approval && (previous || approval !== reply?.editScope)))
      return stop('本次修改范围已变化，请重新核对追问。草稿已保留。')
    if (sourceAsk || draft.pending?.sourceAnswer) {
      if (!grant) return stop('请在「模型设置」中解锁原配置再补答，草稿已保留。')
      if (!sourceAsk?.resume?.ready()) return stop('请先核对并恢复原追问，或另发新要求。草稿已保留。')
      if (!reply || !sourceContext || sourceContext.clarification_of !== sourceAsk?.id ||
          sourceContext.base_preview_id !== reply.context.base_preview_id ||
          sourceContext.source_commit_id !== reply.context.source_commit_id ||
          sourceContext.expected_input_revision !== reply.context.expected_input_revision || fileAction)
        return stop('请核对原会话的追问，或另发新要求。草稿已保留。')
      const issue = answerProblem(reply, draft)
      if (issue) return stop(issue + '草稿已保留。')
      if (approval) {
        sourceContext = { ...reply.context, approved_scope: { parts: [...approval.parts], add: [...approval.add] } }
      }
    }
    const pin = draft.correction
    if (pin && !draft.pending) {
      const base = session?.previews.find(p => p.id === pin.parent && p.session_id === id &&
        p.source_commit_id === pin.commit && p.binding_status === 'bound')
      if (!grant || grant.version !== pin.providerVersion)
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
    // Only an API-confirmed resume can rebind an outstanding answer to a
    // new provider generation. Its submission ID and frozen payload stay intact.
    const pending = draft.pending?.sourceAnswer
      ? { ...draft.pending, providerVersion: grant?.version } : draft.pending ?? prepare(draft, sourceContext)
    const { payload } = pending
    if (reply && !draft.pending) {
      // Preserve the original pick numbers and camera snapshots. Rechecking
      // one of them must not change its position or replace its saved view.
      const marks = new Map(reply.picks.map(item => [item.id, freezeInput(item)]))
      for (const item of payload.attachments) if (!marks.has(item.id)) marks.set(item.id, item)
      payload.attachments = [...marks.values()]
      pending.sourceAnswer = { sessionId: id, decision: reply.decision }
      pending.providerVersion = grant?.version
    }
    if (fileAction) {
      const fcstd = fileAction === 'import_fcstd'
      if (draft.pending || (!copy && (!draft.file?.checked || !(fcstd ? fcstdFile(file) : freecadFile(file)))) || !session ||
          session.id !== id || !canStartFile(session) || (session.sourceCopy && !copy) ||
          payload.attachments.length ||
          (sourceContext && (sourceContext.expected_input_revision !== session.status.input_revision ||
            sourceContext.base_preview_id || sourceContext.source_commit_id || sourceContext.clarification_of ||
            sourceContext.correction_of))) {
        return stop('请确认会话尚无模型，未指定其他起点，也未勾选标注。')
      }
      payload.file_action = fileAction
      delete pending.providerVersion
      if (copy) payload.files = [copy.file]
      // The file action sends only its own caption, never the unsent draft.
      payload.text = copy ? '从源码版本 ' + copy.binding.source_commit_id.slice(0, 10) + ' 构建独立 FreeCAD 首版' : fcstd ? '导入 FreeCAD 只读基线' : '从附件构建 FreeCAD 首版'
      payload.source_context = {
        base_preview_id: null, source_commit_id: null, expected_input_revision: session.status.input_revision,
      }
    }
    const fileAccess = managedFileToken()
    if ((payload.file_action || (!draft.pending && draft.file?.checked && (freecadFile(file) || fcstdFile(file)))) && !fileAccess) {
      return stop('请先在模型设置中解锁受管工作台。导入或构建原文件无需模型 Key。')
    }
    // Bind checked geometry to the visible archive. Its quantity or part
    // name never selects a tool. The server validates native field access.
    if (!draft.pending && !fileAction && grant && !session?.readOnlyStep && !draft.file?.checked) {
      const base = session?.previews.find(p => p.id === sourceContext?.base_preview_id)
      const imported = base?.cad_identity?.version === 'fcstd-frozen-v1' && !base.source_commit_id
      const tagged = payload.attachments.length > 0
      if (imported && !payload.text.trim() && !reply) {
        // Save marks alone without requesting an action. Explicit questions
        // about this revision can start without picks and acquire them on reply.
        delete pending.providerVersion
        delete payload.source_context
      } else if (tagged && (payload.text.trim() || reply)) {
        if (!base || base.session_id !== id || base.binding_status !== 'bound' ||
            (imported ? sourceContext?.source_commit_id !== null :
              !base.source_commit_id || base.source_commit_id !== sourceContext?.source_commit_id) ||
            !checkedReferences(base, draft.attachments.filter(item => item.checked))) {
          return stop('请打开目标修订，只勾选该版的有效标注。草稿已保留。')
        }
        pending.providerVersion = grant.version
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
      const provider = activeProvider()
      if (pending.providerVersion && provider?.version !== pending.providerVersion) {
        return stop('模型设置已变化，没有重发。请核对原回执。')
      }
      if (payload.file_action && (!fileAccess || managedFileToken() !== fileAccess)) {
        throw new Error('工作台已锁定，请重新解锁并重试。')
      }
      const headers: Record<string, string> | undefined = payload.file_action && fileAccess
        ? { 'x-workbench-access': fileAccess }
        : provider && provider.version === pending.providerVersion ? {
          'x-workbench-access': provider.token, 'x-provider-version': provider.version,
        } : undefined
      const receipt = await json<Message>(messagesPath(id), AbortSignal.timeout(10 * 60_000), payload, headers)
      posted = true
      return applyReceipt(id, pending, receipt, false)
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
        sourceAsk?.resume?.invalidate()
        detail = '请核对原追问和模型设置，草稿已保留。'
      } else if (pending.sourceAnswer && error instanceof RequestError &&
          ['provider_off', 'provider_locked', 'provider_changed'].includes(error.code)) {
        revokeProvider(grant)
        detail = '原模型设置已锁定或变化。请重新解锁并核对原追问，草稿已保留。'
      } else if (session?.sourceCopy && payload.files?.[0]?.file_id === session.sourceCopy.file.file_id &&
          error instanceof RequestError && ['invalid_reference', 'archive_unavailable'].includes(error.code)) {
        detail = '无法核对原版源码。请回到来源会话选择可用版本。'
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
    messages, send, checkReceipt, abandonRetry, status: { ...status, recoveries }, sourceAsk,
    historyError: history.error, retryHistory: history.retry }
}
