import { activeProvider, managedFileToken, nativeAccess, revokeProvider, subscribeNative } from './providerAccess'
import { continuationChoice, nativeFile, nativeTarget, pocketArchive, postNativeConfirmation, saveNativeFile } from './nativeDownload'
import type { NativeAction, NativeTarget } from './nativeDownload'
import { boundRoot, canImport, importPocket, importProblem, ImportError, isNativeFile, livePocket,
  matchesPocketCandidate, matchesPocketLineage, pocketChange, pocketCommand, pocketGenerationLimit, pocketOperand,
  mentionsPocketTarget, pocketIncrement, pocketTarget, pocketTargetChange, rootKey } from './selectedImport'
import type { ImportTicket, PocketLineage, SelectedRoot } from './selectedImport'
import { creationBusy, creationError, creationHistory, matchesCreateReceipt, postCreation, prepareCreation } from './pocketCreate'
import type { CreateBinding, CreateDispatch, CreateDraft, CreateRequest } from './pocketCreate'
import { useEffect, useRef, useState } from 'react'
import { usePreference } from '../workbench/preferences'
import { archiveSha256, writeError, json, RequestError, sameIdentity } from './api'
import type { Annotation, Point, Preview, SessionReview, TrialCandidate } from './api'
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
  | CreateDispatch
  | { status: 'accepted'; attempt_id: string; base_preview_id: string | null; source_commit_id: string | null; decision?: 'provider_parameter' | 'provider_source' | 'freecad_file' | 'fcstd_import' | 'fcstd_parameter' }
  | { status: 'accepted'; attempt_id: string; decision: 'local_initial'; missing?: string[] | string
      base_preview_id?: null; source_commit_id?: null }
  | { status: 'disabled' | 'no_action' }

export interface TrialOrigin {
  kind: 'candidate'
  request_id: string
  candidate_id: string
  manifest_sha256: string
}

export function candidateOrigin(candidate: TrialCandidate): TrialOrigin {
  const { request_id, candidate_id, manifest_sha256 } = candidate
  return { kind: 'candidate', request_id, candidate_id, manifest_sha256 }
}

export function sameOrigin(origin?: TrialOrigin, candidate?: TrialCandidate | TrialOrigin) {
  return origin?.kind === 'candidate' && !!candidate && origin.request_id === candidate.request_id &&
    origin.candidate_id === candidate.candidate_id && origin.manifest_sha256 === candidate.manifest_sha256
}

interface TrialRequest { project_id: string; manifest_sha256: string; reply_to?: string; origin?: TrialOrigin }
interface TrialReceipt { request_id: string; root_message_id: number; origin?: TrialOrigin; reply_to?: string | null }
// The immutable message receipt owns the root. Check any identity fields
// repeated by the status read against that receipt and its session.
export interface TrialState {
  request_id: string
  root_message_id?: number
  session_id?: string
  project_id?: string
  message_id?: number
  manifest_sha256?: string
  status: 'awaiting_input' | 'queued' | 'running' | 'preview_only' | 'rejected'
  source_context?: SourceContext
  origin?: TrialOrigin
  reply_to?: string | null
  lineage?: PocketLineage
  decision?: { kind: string; missing?: string[]; operand_mm?: number; driver_id?: string; op?: string }
  question?: string
  confirmation_required?: boolean
  confirmation?: {
    status: 'confirmed'; confirmation_id: string; submission_id: string; session_id: string; project_id: string
    request_id: string; candidate_id: string; manifest_sha256: string; write_supported: false; selected?: boolean
  }
  write_supported?: boolean
  candidate?: TrialCandidate
  missing?: string[]
  reason?: string
}
// This index belongs to one reviewed history. Never accept paths or generation
// counts from a status response, a saved draft, or another session.
const pocketChains = Symbol('reviewed pocket chains')
export type PocketChain = readonly {
  trial: TrialState; candidate: TrialCandidate; message: Message; question?: Message
}[]
type PocketHistory = { root: SelectedRoot; importKey: string; rootSha?: string; paths: Map<string, PocketChain> }
export type TrialStates = Record<string, TrialState | null> & { [pocketChains]?: PocketHistory }
export type TrialConfirmation = NonNullable<TrialState['confirmation']>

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
  pcb_trial?: TrialReceipt
}

export interface Submission {
  file_action?: FileAction
  submission_id: string
  text: string
  attachments: AttachmentOf<SourceInput>[]
  files?: FileReceipt[]
  source_context?: SourceContext
  local_initial?: LocalRecipe
  pcb_trial?: TrialRequest
  pocket_create?: CreateRequest
}

type DraftAttachment = { checked: boolean; version?: string } & (
  { annotation: Annotation; view?: ModelAttachmentView } |
  { ring: EdgeLoop; previewId: string; view?: ModelAttachmentView } |
  { contour: SectionCapture; id: string; previewId: string } |
  { ink: InkCapture; id: string; previewId: string }
)

export interface Pending {
  create?: CreateBinding
  providerVersion?: string
  sourceAnswer?: { sessionId: string; decision: 'provider_source' | 'fcstd_parameter' }
  selectedAgentMode?: 'responses-v1'
  restartOnEdit?: boolean
  trial?: { sessionId: string; root?: number; face?: string; origin?: TrialOrigin; replyTo?: string; partDesign?: boolean
    importKey?: string; pocketChoice?: string; question?: PocketReply; target?: { text: string; submissionId: string } }
  viewedOther?: boolean
  payload: Submission
  textVersion?: string
  versions: Record<string, string | null>
}

interface QuestionMessage { messageId: number; submissionId: string }
interface PocketReply extends QuestionMessage { answer: string }
interface PocketQuestion extends QuestionMessage {
  origin: TrialOrigin
  choice: string
  paused?: boolean
}

export interface Draft {
  message: string
  replyingTo?: string
  separateRequest?: boolean
  correction?: { candidate: string; parent: string; commit: string; providerVersion: string; restored: string }
  attachments: DraftAttachment[]
  textVersion?: string
  localQuestion?: string
  // A local pin can stop a stale send, never authorize one.
  importRoot?: string
  create?: CreateDraft
  createdBy?: string
  // Opaque selection marker only. Never persist the File, bytes, path or local name.
  file?: { id: string; checked: boolean; native?: boolean; ticket?: ImportTicket }
  pending?: Pending
  selectedQuestion?: { requestId: string; version: string; importKey?: string; pocket?: PocketQuestion }
  trialReply?: string
  trialOrigin?: TrialOrigin
  // A local digest can veto a stale choice. Only the server attests a selection.
  pocketChoice?: string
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
          : ctx.source_commit_id !== null || base.source_commit_id || !base.parameters?.boxes ||
            base.cad_identity?.version !== 'fcstd-frozen-v1') return unresolved
    if (original.attachments.some(item => item.preview_id !== base.id || item.source.kind !== 'annotation' ||
        item.source.annotation.id !== item.id || item.source.annotation.reference.preview_id !== base.id)) return unresolved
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
      message.files?.length || message.attachments.length || message.pcb_trial ||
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
      status.scripted_replay || status.selected_agent_mode || status.pcb_trial_available ||
      status.selected_root || status.selected_create_available || status.selected_import_available ||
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
  if (draft.file?.native) return !problem && draft.file.checked && !draft.pending && !draft.message &&
    !draft.attachments.length && !draft.trialReply && !draft.trialOrigin && !draft.pocketChoice && !draft.selectedQuestion &&
    !draft.importRoot && !draft.create && !draft.createdBy
  if (draft.pending) return true
  if (draft.file?.checked) return !problem
  return Boolean(draft.message.trim() || draft.attachments.some(item => item.checked))
}

const requestId = /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/i

function trialFace(preview: Preview, attachment: Attachment, imported?: SelectedRoot) {
  const { source } = attachment
  if (source.kind !== 'annotation' || source.annotation.id !== attachment.id ||
      attachment.preview_id !== preview.id) return
  const ref = source.annotation.reference
  const point = source.view?.point
  const model = preview.cad_identity?.model_uid
  const pocket = model === 'public-freecad-partdesign' || (imported && imported.preview_id === preview.id)
  if (pocket && !requestId.test(attachment.id)) return
  const part = pocket ? 'Body/' : model === 'public-review-fixture-r1' ? 'left/' : model === 'public-freecad-pcb' ? 'Board/' : undefined
  if (!part) return
  return ref.preview_id === preview.id && ref.kind === 'face' && ref.entity_id.startsWith(part) &&
    preview.geometry_refs.some(item => item.kind === ref.kind && item.entity_id === ref.entity_id) &&
    Array.isArray(point) && point.length === 3 && point.every(Number.isFinite) ? ref.entity_id : undefined
}

// A continuation keeps the original R pick. P can reuse the same face
// number; its deeper floor point must never stand in for that pick.
function pocketPick(root: SelectedRoot, pick?: Attachment) {
  const source = pick?.source
  if (source?.kind === 'annotation' && source.view?.point &&
      Math.abs(source.view.point[2] + root.depth_mm) <= .001) return source
}

const asksOperand = (missing?: string[]) =>
  Array.isArray(missing) && missing.length === 1 && missing[0] === 'operand_mm'

// After consumption the API may mark H stale and omit its live prompt. The
// immutable ask decision and the empty geometry edge must still be present.
function pocketAsk(state: TrialState, rootId: string, before?: number) {
  const { decision, lineage, origin } = state
  return !!origin && state.reply_to == null && state.candidate === undefined && state.confirmation === undefined &&
    state.confirmation_required === undefined && state.write_supported === false &&
    decision?.kind === 'ask' && Object.keys(decision).length === 2 && asksOperand(decision.missing) &&
    lineage?.root_id === rootId && lineage.parent_id === origin.candidate_id && Number.isFinite(lineage.before_mm) &&
    (before === undefined || lineage.before_mm === before) && lineage.step_mm === null &&
    lineage.after_mm === null && lineage.total_mm === null &&
    (state.status === 'awaiting_input' ? asksOperand(state.missing) && state.question === '请补充槽的加深量（毫米）。'
      : state.status === 'rejected' && state.reason === 'stale_selection' &&
        (!state.missing?.length || asksOperand(state.missing)))
}

function reviewedChain(trials: TrialStates, trial: TrialState, importKey?: string) {
  const history = trials[pocketChains]
  if (!history || importKey !== history.importKey) return
  const path = history.paths.get(trial.request_id)
  if (path?.at(-1)?.trial === trial && path.every(link =>
    trials[link.trial.request_id] === link.trial && link.trial.candidate === link.candidate)) return path
}

// The last item may still need confirmation and is downloadable even at the
// limit. A source for a new message must additionally be confirmed and below it.
export function reviewedNative(target: NativeTarget, trials: TrialStates, trial: TrialState): NativeTarget | undefined {
  const chain = reviewedChain(trials, trial, rootKey(target.root))
  if (chain && trials[pocketChains]?.rootSha === target.rootSha &&
      trial.project_id === target.projectId && trial.session_id === target.sessionId) return { ...target, chain }
}

function pocketSource(trials: TrialStates, trial: TrialState, importKey?: string) {
  const chain = reviewedChain(trials, trial, importKey)
  if (chain && chain.length < pocketGenerationLimit && trial.status === 'preview_only' &&
      trial.confirmation_required === false &&
      matchesConfirmation(trial.confirmation, trial.session_id, trial.project_id, trial.candidate)) return chain
}

// A persisted draft can narrow eligibility but cannot manufacture a question.
// Require the latest reviewed message, its authenticated choice and its parent.
export function pocketQuestion(draft: Draft, messages: Message[], trials: TrialStates, root: SelectedRoot) {
  // A new final depth needs the explicit continuation button, even when
  // the most recent question happens to be about that same candidate.
  if (pocketTarget(draft.message) !== undefined) return
  const row = messages.at(-1)
  const receipt = row?.pcb_trial
  const state = receipt && trials[receipt.request_id]
  if (!row || !receipt || !requestId.test(row.submission_id) || !state?.origin ||
      state.status !== 'awaiting_input' || !exactOrigin(state.origin) ||
      !exactOrigin(receipt.origin) || !sameOrigin(receipt.origin, state.origin) || receipt.reply_to != null ||
      state.message_id !== row.id || state.session_id !== row.session_id || state.request_id !== receipt.request_id ||
      state.root_message_id !== receipt.root_message_id || state.manifest_sha256 !== root.manifest_sha256) return
  const parent = trials[state.origin.request_id]
  const importKey = rootKey(root)
  if (!parent?.candidate || !pocketSource(trials, parent, importKey) ||
      parent.root_message_id !== state.root_message_id || parent.project_id !== state.project_id ||
      parent.session_id !== state.session_id ||
      !sameOrigin(state.origin, parent.candidate) || !pocketAsk(state, root.preview_id, parent.candidate.after_mm)) return
  const saved = draft.selectedQuestion
  const pin = saved?.pocket
  const binding = saved?.requestId === receipt.request_id && saved.importKey === importKey &&
    pin?.messageId === row.id && pin.submissionId === row.submission_id && exactOrigin(pin.origin) &&
    sameOrigin(pin.origin, state.origin) && typeof pin.choice === 'string' && pin.choice.endsWith('/' + saved.version)
    ? pin : undefined
  return { requestId: receipt.request_id, parent: parent.candidate, binding }
}

// A direction answer can arrive after a reload, with no editor focus.
// Bind just this send to the adjacent question, never to a recent result.
function candidateAnswer(draft: Draft, messages: Message[], trials: TrialStates, imported?: SelectedRoot) {
  if (draft.pending || draft.trialOrigin || draft.trialReply) return
  if (imported) {
    const question = pocketQuestion(draft, messages, trials, imported)
    const pin = question?.binding
    if (pin && !pin.paused) return { trialReply: question.requestId, trialOrigin: pin.origin, pocketChoice: pin.choice }
    return
  }
  if (draft.file?.checked || draft.attachments.some(item => item.checked)) return
  const id = messages.at(-1)?.pcb_trial?.request_id
  const question = id && trials[id]
  if (!question || question.status !== 'awaiting_input' || !question.origin) return
  const answers = question.missing?.includes('direction')
    ? /^\s*(?:沿)?装配\s*X\s*[正负]方向[。！]?\s*$/i.test(draft.message)
    : question.missing?.some(item => item.endsWith('_mm')) && /^\s*[-+]?\d|(?:包络|间隙|位移|沿装配).*\d/.test(draft.message)
  if (answers) {
    return { trialReply: question.request_id, trialOrigin: question.origin }
  }
}

// The API still resolves the point against the archived BREP. Send only the
// saved annotation and its pick, never a client-supplied driver or measurement.
function trialTarget(preview: Preview, project: string, draft: Draft, messages: Message[], trials: TrialStates,
  imported?: SelectedRoot, choice?: string) {
  const selected = draft.attachments.filter(item => item.checked)
  const manifest = preview.snapshot?.manifest_sha256
  const partDesign = !!imported || preview.cad_identity?.model_uid === 'public-freecad-partdesign' || undefined
  const importKey = imported && rootKey(imported)
  if (imported && (preview.id !== imported.preview_id || manifest !== imported.manifest_sha256 ||
      preview.source_commit_id !== imported.source_commit_id || preview.input_revision !== imported.input_revision ||
      !preview.cad_identity || !sameIdentity(preview.cad_identity, imported.cad_identity))) return
  if (partDesign && ((draft.trialOrigin && (!imported || !choice || choice !== draft.pocketChoice ||
      !exactOrigin(draft.trialOrigin))) || preview.cad_identity?.part_id !== 'Body' ||
      preview.cad_identity.version !== (imported ? 'rect-pocket-v1' : 'partdesign-v1'))) return
  if (draft.pocketChoice && (!draft.trialOrigin || !imported || !choice)) return
  const target = imported && pocketTarget(draft.message)
  if (imported && !draft.trialOrigin && mentionsPocketTarget(draft.message)) return
  if (target !== undefined && draft.trialReply) return
  if (!preview.source_commit_id || !manifest || !/^[a-f0-9]{64}$/.test(manifest) ||
      draft.file?.checked || !draft.message.trim()) return
  const trial: TrialRequest = { project_id: project, manifest_sha256: manifest }
  let question: PocketReply | undefined
  const context: SourceContext = { base_preview_id: preview.id, source_commit_id: preview.source_commit_id,
    expected_input_revision: preview.input_revision }
  if (selected.length) {
    if (draft.trialReply || draft.trialOrigin || selected.length !== 1) return
    const face = trialFace(preview, draftAttachment(selected[0]), imported)
    if (face) return { context, trial, binding: { sessionId: preview.session_id, face, partDesign, importKey } }
    return
  }

  // A bare answer can only follow the immediately preceding question. A
  // correction must name a particular request through its own reply button.
  const requested = draft.trialReply ?? draft.trialOrigin?.request_id
  const previous = requested ? messages.find(row => row.pcb_trial?.request_id === requested) : messages.at(-1)
  const receipt = previous?.pcb_trial
  if (!previous || !receipt || !requestId.test(receipt.request_id)) return
  const state = trials[receipt.request_id]
  if (!state || !matchesTrial(state, project, previous) ||
      (state.manifest_sha256 !== undefined && state.manifest_sha256 !== manifest)) return
  if (partDesign && !draft.trialOrigin && (state.status !== 'awaiting_input' || state.origin || state.manifest_sha256 !== manifest ||
      state.session_id !== preview.session_id || state.project_id !== project || state.message_id !== previous.id ||
      state.root_message_id !== receipt.root_message_id || !state.source_context || state.write_supported !== false ||
      state.missing?.length !== 1 || state.missing[0] !== 'operand_mm')) return
  if (draft.trialOrigin && !draft.trialReply) {
    // An explicit edit can reference any verified candidate. It is not a
    // correction of the most recent turn, even if both end at the same X.
    if (state.status !== 'preview_only' || !state.candidate || !sameOrigin(draft.trialOrigin, state.candidate)) return
    if (imported && (!pocketCommand(draft.message) || !pocketSource(trials, state, importKey) ||
        (target !== undefined && !pocketTargetChange(imported, state.candidate.after_mm, target)) ||
        !matchesCandidate(state, previous, imported))) return
    trial.origin = candidateOrigin(state.candidate)
  } else if (state.status === 'awaiting_input') {
    const answer = /^\s*[-+]?\d/.test(draft.message) || (!partDesign && /(?:包络|间隙|位移|沿装配).*\d/.test(draft.message))
    if (previous !== messages.at(-1) || (!draft.trialReply && (state.origin || !answer))) return
    if (draft.trialOrigin && !sameOrigin(draft.trialOrigin, state.origin)) return
    if (state.origin) {
      const parent = trials[state.origin.request_id]?.candidate
      if (!parent || !sameOrigin(state.origin, parent)) return
      if (imported) {
        const h = pocketQuestion(draft, messages, trials, imported)
        const step = pocketOperand(draft.message)
        if (!h?.binding || h.binding.paused || h.binding.choice !== choice || h.requestId !== draft.trialReply ||
            !pocketChange(imported, parent.after_mm, step)) return
        question = { messageId: previous.id, submissionId: previous.submission_id, answer: draft.message }
      }
      trial.origin = candidateOrigin(parent)
    }
    trial.reply_to = receipt.request_id
  } else {
    if (draft.trialOrigin || !draft.trialReply || state.reason === 'stale_selection' ||
        !['preview_only', 'rejected'].includes(state.status)) return
    trial.reply_to = receipt.request_id
  }
  const root = messages.find(row => row.id === receipt.root_message_id)
  const matches = (row: Message) => row.session_id === preview.session_id &&
    row.source_context?.base_preview_id === preview.id && row.source_context.source_commit_id === context.source_commit_id &&
    row.source_context.expected_input_revision === preview.input_revision && !row.source_context.clarification_of &&
    !row.files?.length && (!row.source_dispatch || ['disabled', 'no_action'].includes(row.source_dispatch.status))
  if (!root || root.pcb_trial?.root_message_id !== root.id || !requestId.test(root.pcb_trial.request_id) ||
      !matches(root) || !matches(previous) || root.id > previous.id || (root !== previous && previous.attachments.length) ||
      root.attachments.length !== 1 || !trialFace(preview, root.attachments[0], imported)) return
  if (partDesign && (root.pcb_trial.origin || (imported && choice && !pocketPick(imported, root.attachments[0])))) return
  return { context, trial, binding: { sessionId: preview.session_id, root: root.id, partDesign, importKey,
    ...(choice && { pocketChoice: choice }), ...(question && { question }),
    replyTo: partDesign ? trial.reply_to : undefined } }
}

// This is a composer hint and a send guard. The server resolves the saved
// annotation IDs again against the bound snapshot, never these display names.
export function checkedReferences(base: Preview, checked: DraftAttachment[]) {
  const refs: Annotation['reference'][] = []
  for (const item of checked) {
    if (!('annotation' in item)) return
    const ref = item.annotation.reference
    if (ref.preview_id !== base.id || !base.geometry_refs.some(r =>
      r.kind === ref.kind && r.entity_id === ref.entity_id)) return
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
  if (added && reply.decision === 'fcstd_parameter') return '导入件请沿用原标注，直接补充文字。'
  if (!draft.message.trim() && !added) return checked.length ? '已沿用原标注，请补充文字或勾选新标注。' : '请回答追问。'
}

function prepare(draft: Draft, sourceContext?: SourceContext, target?: ReturnType<typeof trialTarget>,
  selectedVersion?: string): Pending {
  const selected = draft.attachments.filter(item => item.checked)
  const attachments = selected.map(item => freezeInput(draftAttachment(item)))
  const versions = Object.fromEntries(attachments.map((item, index) => [item.id, selected[index].version ?? null]))
  const submissionId = crypto.randomUUID()
  return { payload: { submission_id: submissionId, text: draft.message,
    attachments: target ? structuredClone(attachments) : attachments,
    ...(target ? { source_context: target.context, pcb_trial: target.trial }
      : sourceContext && !draft.file?.checked ? { source_context: { ...sourceContext } } : {}) },
    trial: target?.trial.origin
      ? { ...target.binding, origin: { ...target.trial.origin }, replyTo: target.trial.reply_to,
        ...(target.binding.importKey && pocketTarget(draft.message) !== undefined &&
          { target: { text: draft.message, submissionId } }) }
      : target?.binding,
    ...(target?.binding.partDesign && selectedVersion
      ? { selectedAgentMode: 'responses-v1', providerVersion: selectedVersion }
      : { providerVersion: !target && sourceContext && !attachments.length && !draft.file?.checked
        ? activeProvider()?.version : undefined }),
    textVersion: draft.textVersion, versions }
}

// Never interpolate remote diagnostics, even when an upstream body is malformed.
function selectedFailure(error: unknown) {
  if (!(error instanceof RequestError) || !error.status || error.status >= 500) {
    return '连接中断或回执无法核实，结果未知。请先查看历史，重试将沿用原提交。'
  }
  switch (error.code) {
    case 'provider_off': return '本机未启用模型设置。请检查选区服务的启动方式，草稿已保留。'
    case 'provider_locked': return '访问口令无效或设置已清除。请在模型设置中重新解锁并核对配置。'
    case 'provider_changed': return '模型设置已更改。请先查看历史，再重新解锁并核对配置。'
    case 'selected_agent_unavailable': return '本会话的选区模型服务不可用。请检查本机宿主和会话，草稿已保留。'
    case 'stale_selection': return '试算来源已失效。草稿已保留，请重新选择。'
    case 'outside_driver_range': return '加深量超出可调范围。请按候选当前槽深核对余厚，草稿已保留。'
    case 'invalid_selected_decision': return '模型提案未通过选区和参数校验，未启动试算。请核对要求。'
    case 'unsupported_selected_request': return '当前选区不支持这项修改，未启动试算。请修改要求。'
    case 'selected_provider_uncertain':
      return '模型请求已尝试，结果未知。请先查看历史。重试只查原提交，编辑正文后再发送会发起新请求，可能重复计费。'
    case 'selected_provider_failed': {
      const reason = error.message
      if (/超时/.test(reason)) return '模型请求超时，未启动试算。请检查服务后再发送。'
      if (/认证|授权|权限/.test(reason)) return '模型服务认证失败。请核对 Key 和模型权限，草稿已保留。'
      if (/输出上限|max_output_tokens/.test(reason)) return '模型达到输出上限，未完成提案。请精简要求。'
      if (/格式|输出未完成/.test(reason)) return '模型响应格式错误或输出不完整，未启动试算。'
      if (/拒绝|拒答/.test(reason)) return '模型或服务拒绝了请求，未启动试算。请核对模型和要求。'
      if (/HTTPS/.test(reason)) return '模型连接失败。请检查 HTTPS 地址和证书，草稿已保留。'
      return '模型请求失败，未启动试算。请核对设置和草稿。'
    }
    default: return '本地服务未接受选区请求。草稿已保留，请核对历史和来源。'
  }
}

// The response may have been lost *after* acceptance. Do not require a
// question to still be the newest message, or rebuild the body from the draft.
function matchesPartDesignRetry(pending: Pending, preview: Preview | undefined, imported?: SelectedRoot, choice?: string) {
  const { trial, payload } = pending
  const request = payload.pcb_trial
  const context = payload.source_context
  const only = (object: object, ...names: string[]) => Object.keys(object).every(name => names.includes(name))
  if (!trial?.partDesign || !request || !context || !preview || context.clarification_of ||
      !requestId.test(payload.submission_id) || !only(payload, 'submission_id', 'text', 'attachments', 'source_context', 'pcb_trial') ||
      !only(request, 'project_id', 'manifest_sha256', 'reply_to', ...(choice ? ['origin'] : [])) ||
      !only(context, 'base_preview_id', 'source_commit_id', 'expected_input_revision') ||
      (imported ? trial.importKey !== rootKey(imported) || !preview.cad_identity ||
        !sameIdentity(preview.cad_identity, imported.cad_identity) || preview.id !== imported.preview_id
        : trial.importKey !== undefined || preview.cad_identity?.model_uid !== 'public-freecad-partdesign') || payload.files ||
      !Array.isArray(payload.attachments) || typeof payload.text !== 'string' || !payload.text.trim() ||
      request.manifest_sha256 !== preview.snapshot?.manifest_sha256 || request.reply_to !== trial.replyTo ||
      context.base_preview_id !== preview.id || context.source_commit_id !== preview.source_commit_id ||
      context.expected_input_revision !== preview.input_revision) return false
  if (imported && (trial.target || mentionsPocketTarget(payload.text))) {
    if (!choice || !trial.target || trial.target.text !== payload.text || trial.target.submissionId !== payload.submission_id ||
        request.reply_to !== undefined || pocketTarget(payload.text) === undefined) return false
  }
  if (choice || trial.pocketChoice || request.origin || trial.origin) {
    return !!imported && !!choice && trial.pocketChoice === choice && !trial.face &&
      pending.selectedAgentMode === 'responses-v1' && !!pending.providerVersion &&
      choice.endsWith('/' + pending.providerVersion) && !!trial.root &&
      exactOrigin(request.origin) && exactOrigin(trial.origin) && sameOrigin(trial.origin, request.origin) &&
      (request.reply_to === undefined ? !trial.question && pocketCommand(payload.text)
        : requestId.test(request.reply_to) && request.reply_to !== request.origin.request_id &&
          !!trial.question && trial.question.messageId > trial.root && requestId.test(trial.question.submissionId) &&
          trial.question.submissionId !== payload.submission_id && trial.question.answer === payload.text &&
          !!pocketOperand(payload.text)) &&
      trial.sessionId === preview.session_id && !payload.attachments.length
  }
  if (request.reply_to) return !!trial.root && requestId.test(request.reply_to) && !payload.attachments.length
  const item = payload.attachments[0]
  const point = item?.source.kind === 'annotation' && item.source.view?.point
  return payload.attachments.length === 1 && item.preview_id === preview.id && item.source.kind === 'annotation' &&
    requestId.test(item.id) && item.id === item.source.annotation_id && trial.face?.startsWith('Body/') &&
    only(item, 'id', 'preview_id', 'source') && only(item.source, 'kind', 'annotation_id', 'view') &&
    preview.geometry_refs.some(ref => ref.kind === 'face' && ref.entity_id === trial.face) &&
    Array.isArray(point) && point.length === 3 && point.every(Number.isFinite)
}

function matchesCandidateRetry(pending: Pending, preview: Preview | undefined, trials: TrialStates, choice?: string,
  messages: Message[] = []) {
  const { trial, payload } = pending
  const request = payload.pcb_trial
  const context = payload.source_context
  if (!trial?.origin || !request?.origin || !preview || !context || !sameOrigin(trial.origin, request.origin)) return false
  const parent = trials[request.origin.request_id]
  if (trial.partDesign && (!choice || trial.pocketChoice !== choice || !parent ||
      parent.session_id !== preview.session_id || parent.project_id !== request.project_id ||
      !pocketSource(trials, parent, trial.importKey))) return false
  if (trial.target) {
    const root = trials[pocketChains]?.root
    const depth = pocketTarget(payload.text)
    if (!trial.partDesign || !root || !parent?.candidate || depth === undefined ||
        !pocketTargetChange(root, parent.candidate.after_mm, depth)) return false
  }
  if (trial.partDesign && request.reply_to) {
    const h = trials[request.reply_to]
    const index = messages.findIndex(row => row.id === trial.question?.messageId)
    const row = messages[index]
    const next = messages[index + 1]
    if (!parent?.candidate || !h?.origin || !row || !trial.question || row.submission_id !== trial.question.submissionId ||
        row.pcb_trial?.request_id !== request.reply_to || row.pcb_trial.reply_to != null ||
        !exactOrigin(row.pcb_trial.origin) || h.message_id !== row.id || h.root_message_id !== trial.root ||
        !matchesTrial(h, request.project_id, row) || !sameOrigin(request.origin, h.origin) ||
        !pocketAsk(h, preview.id, parent.candidate.after_mm) ||
        (next ? next.submission_id !== payload.submission_id || next.text !== payload.text ||
          !matchesTrialReceipt(next, payload, trial) : h.status !== 'awaiting_input')) return false
  }
  const only = (object: object, ...names: string[]) => Object.keys(object).every(name => names.includes(name))
  return !!parent && parent.root_message_id === trial.root && sameOrigin(request.origin, parent.candidate) &&
    request.reply_to === trial.replyTo && request.manifest_sha256 === preview.snapshot?.manifest_sha256 &&
    trial.sessionId === preview.session_id && context.base_preview_id === preview.id &&
    context.source_commit_id === preview.source_commit_id && context.expected_input_revision === preview.input_revision &&
    !payload.attachments.length && only(payload, 'submission_id', 'text', 'attachments', 'source_context', 'pcb_trial') &&
    only(context, 'base_preview_id', 'source_commit_id', 'expected_input_revision') &&
    only(request, 'project_id', 'manifest_sha256', 'origin', 'reply_to') &&
    only(request.origin, 'kind', 'request_id', 'candidate_id', 'manifest_sha256')
}

function matchesTrialReceipt(receipt: Message, payload: Submission, binding?: Pending['trial']) {
  const trial = receipt.pcb_trial
  if (!payload.pcb_trial) return !trial
  if (!trial || binding?.sessionId !== receipt.session_id || !Number.isSafeInteger(receipt.id) || receipt.id < 1 ||
      !requestId.test(trial.request_id) || !Number.isSafeInteger(trial.root_message_id) ||
      (receipt.source_dispatch && !['disabled', 'no_action'].includes(receipt.source_dispatch.status))) return false
  if (trial.origin && !sameOrigin(trial.origin, payload.pcb_trial.origin)) return false
  if (binding.pocketChoice && (!exactOrigin(trial.origin) || (trial.reply_to ?? undefined) !== payload.pcb_trial.reply_to ||
      binding.replyTo !== payload.pcb_trial.reply_to ||
      (binding.replyTo && (!binding.question || binding.question.messageId >= receipt.id)))) return false
  if (payload.pcb_trial.reply_to || payload.pcb_trial.origin) return trial.root_message_id === binding.root &&
    trial.request_id !== payload.pcb_trial.origin?.request_id && trial.request_id !== payload.pcb_trial.reply_to &&
    trial.root_message_id < receipt.id && !payload.attachments.length
  const sent = payload.attachments[0]?.source
  const saved = receipt.attachments[0]?.source
  return trial.root_message_id === receipt.id && payload.attachments.length === 1 &&
    sent.kind === 'annotation' && saved?.kind === 'annotation' && sent.annotation_id === saved.annotation.id &&
    saved.annotation.reference.kind === 'face' && saved.annotation.reference.entity_id === binding.face &&
    saved.annotation.reference.preview_id === payload.source_context?.base_preview_id &&
    JSON.stringify(sent.view?.point) === JSON.stringify(saved.view?.point)
}

function checkedReceipt(receipt: Message, sessionId: string, pending: Pending) {
  const { payload, trial: binding, sourceAnswer } = pending
  if (payload.pocket_create || receipt.source_dispatch?.status === 'pocket_create') {
    if (binding || !matchesCreateReceipt(receipt, sessionId, payload)) throw new Error('收到不匹配的建根回执')
    return
  }
  const expected = payload.source_context
  const actual = receipt.source_context
  if (receipt.session_id !== sessionId || receipt.submission_id !== payload.submission_id ||
      !matchesTrialReceipt(receipt, payload, binding) ||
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
      (expected && !payload.pcb_trial && !['accepted', 'disabled', 'no_action'].includes(receipt.source_dispatch?.status ?? '')) ||
      (receipt.source_dispatch?.status === 'accepted' && (!actual || (payload.local_initial
        ? !localDispatch(receipt) || receipt.local_initial !== payload.local_initial
        : receipt.source_dispatch.decision === 'local_initial' || !receipt.source_dispatch.attempt_id ||
          receipt.source_dispatch.base_preview_id !== actual.base_preview_id ||
          receipt.source_dispatch.source_commit_id !== actual.source_commit_id)))) {
    throw new Error('收到不匹配的消息回执')
  }
}

const messagesPath = (sessionId: string) => `/v1/sessions/${encodeURIComponent(sessionId)}/messages`
export const trialPath = (sid: string, id: string) =>
  `/v1/sessions/${encodeURIComponent(sid)}/pcb-trials/${encodeURIComponent(id)}`

function matchesTrial(state: TrialState, project: string, message: Message) {
  const receipt = message.pcb_trial
  return receipt && state.request_id === receipt.request_id &&
    (!receipt.origin || sameOrigin(receipt.origin, state.origin)) &&
    (!state.origin || (state.origin.kind === 'candidate' && requestId.test(state.origin.request_id) &&
      state.origin.request_id !== state.request_id && /^preview-[a-f0-9]{64}$/.test(state.origin.candidate_id) &&
      /^[a-f0-9]{64}$/.test(state.origin.manifest_sha256))) &&
    (state.root_message_id === undefined || state.root_message_id === receipt.root_message_id) &&
    (state.session_id === undefined || state.session_id === message.session_id) &&
    (state.project_id === undefined || state.project_id === project) &&
    (state.message_id === undefined || state.message_id === message.id) &&
    (!state.source_context || (!state.source_context.clarification_of && !message.source_context?.clarification_of &&
      state.source_context.base_preview_id === message.source_context?.base_preview_id &&
      state.source_context.source_commit_id === message.source_context?.source_commit_id &&
      state.source_context.expected_input_revision === message.source_context?.expected_input_revision))
}

// Live POST and cold history must attest to the same immutable selection.
function matchesConfirmation(saved: TrialState['confirmation'], sid?: string, project?: string,
  candidate?: TrialCandidate, submission?: string): saved is TrialConfirmation {
  return !!sid && !!project && !!candidate && saved?.status === 'confirmed' &&
    saved.write_supported === false && (saved.selected === undefined || saved.selected === true) &&
    saved.request_id === candidate.request_id &&
    saved.candidate_id === candidate.candidate_id && saved.manifest_sha256 === candidate.manifest_sha256 &&
    saved.session_id === sid && saved.project_id === project &&
    typeof saved.confirmation_id === 'string' && typeof saved.submission_id === 'string' &&
    (candidate.identity?.version !== 'rect-pocket-v2' || (saved.confirmation_id !== saved.submission_id &&
      saved.confirmation_id === saved.confirmation_id.toLowerCase() && saved.submission_id === saved.submission_id.toLowerCase())) &&
    requestId.test(saved.confirmation_id) &&
    requestId.test(saved.submission_id) && (submission === undefined || submission === saved.submission_id)
}

function exactOrigin(origin?: TrialOrigin): origin is TrialOrigin {
  return !!origin && origin.kind === 'candidate' && Object.keys(origin).length === 4 &&
    typeof origin.request_id === 'string' && requestId.test(origin.request_id) &&
    typeof origin.candidate_id === 'string' && /^preview-[a-f0-9]{64}$/.test(origin.candidate_id) &&
    typeof origin.manifest_sha256 === 'string' && /^[a-f0-9]{64}$/.test(origin.manifest_sha256)
}

function matchesCandidate(state: TrialState, message: Message, imported?: SelectedRoot) {
  const c = state.candidate
  const origin = state.origin
  const target = imported && pocketTarget(message.text)
  if (target !== undefined && (!origin || state.reply_to != null)) return false
  if (imported && (origin !== undefined || message.pcb_trial?.origin !== undefined || message.pcb_trial?.reply_to != null)) {
    if (!exactOrigin(origin) || !exactOrigin(message.pcb_trial?.origin) || !sameOrigin(message.pcb_trial.origin, origin) ||
        (state.reply_to ?? null) !== (message.pcb_trial.reply_to ?? null) ||
        state.write_supported !== false || !requestId.test(message.submission_id) ||
        message.attachments.length || message.files?.length ||
        state.manifest_sha256 !== imported.manifest_sha256) return false
    if (state.status === 'awaiting_input' || state.decision?.kind === 'ask') {
      return pocketCommand(message.text) === 'ask' && pocketAsk(state, imported.preview_id)
    }
    // Legacy relative results can lack a decision. A target always needs
    // a direct edit, with the same step in the text, decision and lineage.
    if (state.reply_to != null || ((target !== undefined || state.decision) && state.status !== 'rejected')) {
      const edge = state.lineage
      const expected = edge && (target !== undefined ? pocketTargetChange(imported, edge.before_mm, target)
        : pocketChange(imported, edge.before_mm, state.reply_to != null ? pocketOperand(message.text) : pocketIncrement(message.text)))
      if (state.reply_to != null && (!requestId.test(state.reply_to) || state.reply_to === origin.request_id ||
          state.reply_to === state.request_id)) return false
      if (!expected || edge.step_mm !== expected.step_mm || edge.after_mm !== expected.after_mm ||
          edge.total_mm !== expected.total_mm || edge.root_id !== imported.preview_id || edge.parent_id !== origin.candidate_id ||
          (target !== undefined && !state.decision) ||
          (state.decision && (state.decision.kind !== 'edit' || state.decision.driver_id !== 'Pocket.Length' ||
            state.decision.op !== 'add' || state.decision.operand_mm !== expected.step_mm))) return false
    } else if (state.status !== 'rejected' && pocketCommand(message.text) !== 'edit') return false
  }
  if (state.status !== 'preview_only') return c === undefined
  const identity = c?.identity
  const digest = /^[a-f0-9]{64}$/
  const names = ['model.glb', 'model.stl', 'model.brep', 'geometry-index.json']
  const r1 = identity?.model_uid === 'public-review-fixture-r1'
  const pocket = identity?.model_uid === 'public-freecad-partdesign'
  const confirmationMatches = state.confirmation_required === true ? state.confirmation === undefined :
    state.confirmation_required === false && matchesConfirmation(state.confirmation, state.session_id, state.project_id, c)
  return c && identity && state.write_supported === false && confirmationMatches &&
    state.session_id === message.session_id && state.message_id === message.id && state.source_context &&
    state.project_id && state.root_message_id === message.pcb_trial?.root_message_id &&
    c.parent?.identity?.version === (imported ? (origin ? 'rect-pocket-v2' : imported.kind)
      : pocket ? 'partdesign-v1' : r1 ? 'r1-native-v1' : origin ? 'pcb-v2' : 'pcb-v1') &&
    c.parent.identity.model_uid === identity.model_uid &&
    c.parent.identity.part_id === identity.part_id && digest.test(c.parent.identity.geometry_sha256) &&
    digest.test(state.manifest_sha256 ?? '') && Number.isFinite(c.before_mm) &&
    (origin ? c.parent.manifest_sha256 === origin.manifest_sha256 && c.parent.identity.preview_id === origin.candidate_id &&
      c.candidate_id !== origin.candidate_id : c.parent.manifest_sha256 === state.manifest_sha256 &&
        c.before_mm === (imported ? imported.depth_mm : pocket ? 15 : r1 ? 10 : 20)) &&
    c.request_id === state.request_id && /^preview-[a-f0-9]{64}$/.test(c.candidate_id) &&
    c.candidate_id === identity.preview_id && digest.test(identity.geometry_sha256) && digest.test(c.manifest_sha256) &&
    Number.isFinite(c.after_mm) && (imported
      ? state.manifest_sha256 === imported.manifest_sha256 && matchesPocketCandidate(imported, c, origin) &&
        matchesPocketLineage(imported, c, state.lineage, origin) && (!origin || !!pocketArchive(imported, c))
      : pocket
      ? !origin && identity.part_id === 'Body' && identity.version === 'partdesign-v2' &&
        c.after_mm > 15 && c.after_mm <= 17 && Math.abs(c.after_mm * 100 - Math.round(c.after_mm * 100)) < 1e-6 &&
        typeof c.pocket_depth_mm === 'number' && Math.abs(c.pocket_depth_mm - c.after_mm) < 1e-5 &&
        typeof c.floor_z_mm === 'number' && Math.abs(c.floor_z_mm + c.after_mm) < 1e-5 &&
        typeof c.removed_mm3 === 'number' && Number.isFinite(c.removed_mm3) && c.removed_mm3 > 0 &&
        identity.geometry_sha256 !== c.parent.identity.geometry_sha256 && c.candidate_id !== c.parent.identity.preview_id
      : r1
      ? !origin && identity.part_id === 'fixture-assembly' && identity.version === 'r1-native-v2' &&
        c.after_mm > 10 && c.after_mm <= 11 && typeof c.left_top_mm === 'number' && typeof c.added_mm3 === 'number' &&
        Math.abs(c.left_top_mm - c.after_mm - 3) < 1e-6 && Math.abs(c.added_mm3 - 64 * (c.after_mm - 10)) < 1e-6
      : identity.model_uid === 'public-freecad-pcb' && identity.part_id === 'pcb-assembly' && identity.version === 'pcb-v2' &&
        c.after_mm >= 12 && c.after_mm < c.before_mm && typeof c.gap_mm === 'number' &&
        Math.abs(c.gap_mm + c.after_mm - 18) < 1e-6 && c.gap_mm >= 1 - 1e-7 && c.overlap_mm3 === 0) &&
    Array.isArray(c.artifacts) &&
    c.artifacts.length === names.length && names.every(name => {
      const a = c.artifacts.find(item => item.name === name)
      return a && a.download_url === trialPath(message.session_id, state.request_id) + '/artifacts/' + name &&
        Number.isSafeInteger(a.byte_length) && a.byte_length > 0 && typeof a.sha256 === 'string' && digest.test(a.sha256) &&
        (name !== 'model.brep' || a.sha256 === identity.geometry_sha256)
    })
}

function checkedTrial(state: TrialState, project: string, message: Message, imported?: SelectedRoot) {
  if (!imported && !state.origin && message.pcb_trial?.origin) state = { ...state, origin: message.pcb_trial.origin }
  if (!matchesTrial(state, project, message) || !matchesCandidate(state, message, imported) ||
      !['awaiting_input', 'queued', 'running', 'preview_only', 'rejected'].includes(state.status) ||
      (state.missing !== undefined && (!Array.isArray(state.missing) || state.missing.some(item => typeof item !== 'string')))) {
    throw new RequestError('invalid_reference', '试算回执与原消息不匹配')
  }
  return state
}

// Detect collisions before visiting any descendants. The same saved receipt
// can occur in both the local delivery list and a fresh history read.
function conflictingPocketRows(records: Message[]) {
  const seen = new Map<string, Message>()
  const conflicts = new Set<number>()
  // JSON object member order is immaterial across POST and history reads.
  const canonical = (message: Message) => JSON.stringify(message, (_, value) =>
    value && typeof value === 'object' && !Array.isArray(value)
      ? Object.fromEntries(Object.keys(value).sort().map(key => [key, value[key]])) : value)
  for (const row of records) {
    for (const key of ['message/' + row.id, row.submission_id && 'submission/' + row.submission_id,
      row.pcb_trial && 'request/' + row.pcb_trial.request_id]) {
      if (!key) continue
      const previous = seen.get(key)
      if (!previous) {
        seen.set(key, row)
        continue
      }
      if (previous === row || (previous.id === row.id && canonical(previous) === canonical(row))) break
      conflicts.add(previous.id)
      conflicts.add(row.id)
    }
  }
  return conflicts
}

function pocketMessage(row: Message) {
  return row.role === 'user' && Number.isSafeInteger(row.id) && row.id > 0 &&
    typeof row.submission_id === 'string' && requestId.test(row.submission_id)
}

// Resolve the parent by request, never by X, geometry digest or arrival order.
// A child stays inaccessible until its entire chain leads to the current root.
function reviewedTrials(session: SessionReview, project: string, messages: Message[], states: TrialStates,
  records = messages) {
  const verified: TrialStates = {}
  const preview = session.previews.find(p => p.id === session.status.current_preview_id)
  const imported = session.status.selected_root ? boundRoot(session) : undefined
  const conflicts = imported && conflictingPocketRows(records)
  const roots = new Map<number, Message>()
  const rootSha = imported && preview?.snapshot?.artifacts.find(item => item?.name === 'model.FCStd')?.sha256
  const history = imported && { root: imported, importKey: rootKey(imported), rootSha, paths: new Map<string, PocketChain>() }
  if (history) verified[pocketChains] = history
  for (const [index, row] of messages.entries()) {
    if (!conflicts?.has(row.id)) roots.set(row.id, row)
    const id = row.pcb_trial?.request_id
    if (!id || !requestId.test(id)) continue
    const state = states[id]
    if (state === undefined) continue
    verified[id] = null
    if (!state || conflicts?.has(row.id) || session.projectId !== project || session.status.id !== session.id ||
        row.session_id !== session.id || !matchesTrial(state, project, row)) continue
    const { candidate, origin } = state
    if (session.status.selected_root && (!imported || !matchesCandidate(state, row, imported))) continue
    const pocket = !!imported || preview?.cad_identity?.model_uid === 'public-freecad-partdesign'
    if (pocket && ((!imported && origin) || (state.status === 'awaiting_input' &&
        (state.write_supported !== false || state.missing?.length !== 1 || state.missing[0] !== 'operand_mm')))) continue
    if (candidate || (origin && (imported || state.reason !== 'stale_selection')) || (pocket && state.status === 'awaiting_input')) {
      const root = roots.get(state.root_message_id ?? -1)
      if (state.session_id !== session.id || state.project_id !== project || state.message_id !== row.id ||
          row.source_dispatch?.status === 'accepted' || row.files?.length ||
          !preview?.cad_identity || preview.session_id !== session.id || preview.binding_status !== 'bound' ||
          preview.base_preview_id !== null || !preview.source_commit_id ||
          preview.input_revision !== session.status.input_revision || preview.id !== state.source_context?.base_preview_id ||
          preview.input_revision !== state.source_context.expected_input_revision ||
          preview.source_commit_id !== state.source_context.source_commit_id ||
          preview.snapshot?.manifest_sha256 !== state.manifest_sha256 ||
          !root || root.session_id !== session.id || root.pcb_trial?.root_message_id !== root.id ||
          !requestId.test(root.pcb_trial.request_id) || root.source_context?.clarification_of ||
          root.source_dispatch?.status === 'accepted' || root.files?.length ||
          root.source_context?.base_preview_id !== preview.id || root.source_context.source_commit_id !== preview.source_commit_id ||
          root.source_context.expected_input_revision !== preview.input_revision ||
          root.attachments.length !== 1 || !trialFace(preview, root.attachments[0], imported)) continue
      if (imported && (root.id > row.id || root.pcb_trial.origin || root.pcb_trial.reply_to != null ||
          (root !== row && row.attachments.length) ||
          (!origin && state.reply_to != null && state.reply_to !== root.pcb_trial.request_id))) continue
      let ancestors: PocketChain = []
      let question: Message | undefined
      if (origin) {
        const parent = verified[origin.request_id]
        if (!parent?.candidate || !sameOrigin(origin, parent.candidate) || state.root_message_id !== parent.root_message_id ||
            (candidate && (candidate.before_mm !== parent.candidate.after_mm ||
              !sameIdentity(parent.candidate.identity, candidate.parent.identity)))) continue
        if (imported) {
          const path = pocketSource(verified, parent, history?.importKey)
          if (!path || !pocketMessage(row) || !parent.message_id || parent.message_id >= row.id ||
              (state.lineage && state.lineage.before_mm !== parent.candidate.after_mm) ||
              (state.decision?.kind === 'ask' && !pocketAsk(state, preview.id, parent.candidate.after_mm))) continue
          ancestors = path
          if (state.reply_to != null) {
            // The adjacent question never consumes a geometry generation.
            const previous = messages[index - 1]
            const h = verified[state.reply_to]
            if (!h?.origin || previous?.pcb_trial?.request_id !== state.reply_to || h.message_id !== previous.id ||
                previous.id >= row.id || previous.submission_id === row.submission_id ||
                !sameOrigin(origin, h.origin) || h.root_message_id !== state.root_message_id ||
                !pocketAsk(h, preview.id, parent.candidate.after_mm) ||
                state.lineage?.before_mm !== parent.candidate.after_mm) continue
            question = previous
          }
        }
      } else if (candidate && !sameIdentity(preview.cad_identity, candidate.parent.identity)) continue
      if (history && imported && candidate?.native_file && pocketMessage(root) && pocketMessage(row) &&
          pocketPick(imported, root.attachments[0])) {
        const chain = [...ancestors, { trial: state, candidate, message: row, question }]
        if (nativeFile({ sessionId: session.id, projectId: project, root: imported, rootSha, chain }, candidate)) {
          history.paths.set(id, chain)
        } else if (origin) continue
      }
    }
    verified[id] = state
  }
  return verified
}

// Bind every confirmed ancestor and its incoming question, if any. Only the
// resulting digest, never this evidence or the archive, enters a draft.
function pocketSources(session: SessionReview, messages: Message[], trials: TrialStates, pin?: string) {
  const mode = session.status.selected_pocket_continuation
  const target = nativeTarget(session, pin)
  const result: [string, string][] = []
  if (!target || !livePocket(session) || (mode !== 'live-v1' && mode !== 'resume-v1')) return result
  const importKey = rootKey(target.root)
  const rows = new Map(messages.map(row => [row.id, row]))
  for (const trial of Object.values(trials)) {
    if (!trial?.candidate) continue
    const chain = pocketSource(trials, trial, importKey)
    if (!chain || !nativeFile(reviewedNative(target, trials, trial), trial.candidate)) continue
    const root = rows.get(trial.root_message_id!)
    const pick = root?.attachments[0]
    const source = pocketPick(target.root, pick)
    if (!root || !pick || !source || !pocketMessage(root)) continue
    // Keep the original one-generation proof byte-compatible.
    const [first, ...rest] = chain.map(({ trial: state, candidate: c, message, question }) => {
      const assets = c.artifacts.map(a => [a.name, a.byte_length, a.sha256]).sort()
      return [state.message_id, message.submission_id, c.request_id, c.candidate_id, c.manifest_sha256,
        c.identity.geometry_sha256, c.after_mm, assets, c.native_file!.sha256, c.native_file!.byte_length,
        state.confirmation!.confirmation_id, state.confirmation!.submission_id,
        ...(state.origin ? [message.text] : []),
        ...(question ? [state.reply_to, question.id, question.submission_id, question.text] : [])]
    })
    result.push([trial.request_id, JSON.stringify([mode, target.projectId, session.id, importKey, target.rootSha,
      root.id, root.submission_id, root.pcb_trial?.request_id, pick.id, source.annotation.reference.entity_id, source.view?.point,
      ...first, ...rest])])
  }
  return result
}

// Persist only an idempotency key, never an authorization or a trusted result.
// Losing an acknowledgement must not turn a second click into a new selection.
export function confirmationId(sid: string, project: string, candidate: TrialCandidate) {
  const key = 'marker-workbench/trial-confirm/' + JSON.stringify([sid, project, candidate.request_id,
    candidate.candidate_id, candidate.manifest_sha256])
  const next = crypto.randomUUID()
  try {
    const previous = localStorage.getItem(key)
    if (previous && requestId.test(previous)) return previous
    localStorage.setItem(key, next)
  } catch { /* The mounted card also retains this key when storage is disabled. */ }
  return next
}

export async function confirmTrial(sid: string, project: string, candidate: TrialCandidate, submission: string,
  action?: NativeAction) {
  const { request_id, candidate_id, manifest_sha256 } = candidate
  const body = { submission_id: submission, project_id: project, candidate_id, manifest_sha256 }
  let receipt: TrialState['confirmation']
  if (candidate.identity.version === 'rect-pocket-v2') {
    if (!action || action.target.projectId !== project || action.target.sessionId !== sid) {
      throw new Error('无法核对本机取件授权。')
    }
    receipt = await postNativeConfirmation(action, candidate, submission)
  } else {
    receipt = await json<TrialState['confirmation']>(
      trialPath(sid, request_id) + '/confirm', AbortSignal.timeout(15_000), body)
  }
  if (!matchesConfirmation(receipt, sid, project, candidate, submission)) {
    throw new Error('无法核对私有选定回执。')
  }
  return receipt
}

export function downloadNative(action: NativeAction, candidate: TrialCandidate, receipt: TrialState['confirmation']) {
  const selected = action.target.chain?.at(-1)?.trial.confirmation
  if (!matchesConfirmation(receipt, action.target.sessionId, action.target.projectId, candidate, selected?.submission_id)) {
    throw new Error('无法核对私有选定回执。')
  }
  return saveNativeFile(action, candidate, receipt.confirmation_id)
}

// Only read statuses named by immutable receipts in this project/session.
// Refreshing a status must never open a model or change the composer target.
function useTrialStates(sessionId: string | undefined, project: string | undefined, messages: Message[], revision = '',
  imported?: SelectedRoot) {
  const scope = sessionId && project ? project + '/' + sessionId + '/' + revision : undefined
  const [result, setResult] = useState<{ scope: string; states: TrialStates }>()
  const rows = scope ? messages.filter(row => row.session_id === sessionId && row.pcb_trial &&
    requestId.test(row.pcb_trial.request_id) && Number.isSafeInteger(row.pcb_trial.root_message_id) &&
    row.pcb_trial.root_message_id > 0 && row.pcb_trial.root_message_id <= row.id) : []
  const keys = rows.map(row => [row.id, row.pcb_trial!.request_id, row.pcb_trial!.root_message_id].join('/')).join(',')
  useEffect(() => {
    if (!scope || !project) {
      setResult(undefined)
      return
    }
    const controller = new AbortController()
    const timers = new Set<number>()
    for (const row of rows) {
      const id = row.pcb_trial!.request_id
      const known = result?.scope === scope && result.states[id]
      if (known && matchesTrial(known, project, row) && known.status !== 'queued' && known.status !== 'running') continue
      const update = (state: TrialState | null) =>
        setResult(old => ({ scope, states: { ...(old?.scope === scope ? old.states : {}), [id]: state } }))
      const read = async () => {
        let delay = 1800
        try {
          const state = checkedTrial(await json<TrialState>(trialPath(row.session_id, id),
            AbortSignal.any([controller.signal, AbortSignal.timeout(10_000)])), project, row, imported)
          if (controller.signal.aborted) return
          update(state)
          if (state.status !== 'queued' && state.status !== 'running') return
          delay = 700
        } catch (error) {
          if (controller.signal.aborted) return
          update(null)
          if (error instanceof RequestError && (error.code === 'invalid_reference' ||
              (error.status && error.status < 500))) return
        }
        const timer = window.setTimeout(() => { timers.delete(timer); void read() }, delay)
        timers.add(timer)
      }
      void read()
    }
    return () => { controller.abort(); timers.forEach(timer => clearTimeout(timer)) }
  }, [scope, keys])
  function rememberConfirmation(candidate: TrialCandidate, receipt: TrialConfirmation) {
    if (!scope || !matchesConfirmation(receipt, sessionId, project, candidate)) return
    setResult(previous => {
      const row = previous?.states[candidate.request_id]
      if (previous?.scope !== scope || row?.candidate !== candidate || !row.confirmation_required) return previous
      return { scope, states: { ...previous.states,
        [candidate.request_id]: { ...row, confirmation_required: false, confirmation: receipt } } }
    })
  }
  return { states: result && result.scope === scope ? result.states : {}, rememberConfirmation }
}

async function readHistory(sessionId: string, signal: AbortSignal) {
  const records: Message[] = []
  let after = 0
  while (true) {
    const batch = await json<Message[]>(`${messagesPath(sessionId)}?after=${after}`, signal)
    if (!Array.isArray(batch) || batch.some((item, index) => {
      if (item.session_id !== sessionId || item.files?.some(file => !validFile(file, sessionId))) return true
      // Do not let display deduplication replace an H or R. Candidate
      // conflicts are handled per branch by reviewedTrials using raw rows.
      const prior = batch[index - 1] ?? records.at(-1)
      if (item.source_dispatch?.status !== 'pocket_create' && prior?.source_dispatch?.status !== 'pocket_create') return false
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

export function useConversation(session?: SessionReview, projectId?: string, importScope = false, blankProject = false) {
  const sessionId = session?.id
  const pcbEnabled = session?.status.pcb_trial_available === true
  const readable = pcbEnabled || session?.status.pcb_trial_history_available === true
  // Retain browser drafts created before message submission was implemented.
  const [drafts, setDrafts] = usePreference<Record<string, Draft>>('drafts-v1', {})
  const [received, setReceived] = useState<Record<string, Message[]>>({})
  const [activity, setActivity] = useState<Record<string, {
    sending?: boolean; error?: string; imported?: SelectedRoot; created?: Message; pocketBlocked?: boolean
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
      const retained = rows?.filter(({ source_dispatch: d }) => d?.status !== 'pocket_create' &&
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
  const stored = sessionId ? drafts[sessionId] ?? emptyDraft : emptyDraft
  const imported = boundRoot(session, stored.importRoot)
  const pcbRevision = session && readable
    ? [session.status.current_preview_id, session.status.input_revision, pcbEnabled, session.status.selected_native_available,
      session.status.selected_pocket_continuation, imported && rootKey(imported)].join('/') : ''
  const records = [...(history.data ?? []), ...(sessionId ? received[sessionId] ?? [] : [])]
  const messages = [...new Map(records.map(item => [item.id, item])).values()].sort((a, b) => a.id - b.id)
  const sourceAsk = resolveSourceAsk(session, messages, stored, !!history.data && !history.error, asking)
  // A POST can beat the session poll. Do not let a quick answer slip through
  // as plain chat or attach to a previous question during that interval.
  const syncingInitial = blankProject && session?.status.local_initial_available === true &&
    ((!history.data && session.status.current_attempt_id && session.attempts[session.status.current_attempt_id]?.state === 'awaiting_input') ||
      messages.some(row => row.source_context?.expected_input_revision === session.status.input_revision && localDispatch(row)))
  const localInitial = blankProject && session && !syncingInitial && !history.error && (history.data || !session.status.current_attempt_id)
    ? localInitialContext(session, messages) : undefined
  // A provisional ready response can be compared with the session, but must
  // never serve as the independent history receipt for its own retry.
  const provisional = status?.created && !messages.some(row => row.submission_id === status.created?.submission_id)
    ? status.created : undefined
  const creation = session && history.data &&
    (provisional || stored.createdBy || messages.some(item => item.source_dispatch?.status === 'pocket_create'))
    ? creationHistory(session, provisional ? [...messages, provisional] : messages, stored.importRoot, stored.createdBy)
    : undefined
  const { states, rememberConfirmation } = useTrialStates(sessionId, readable ? projectId : undefined, messages, pcbRevision, imported)
  const trials = session && projectId && readable && history.data ? reviewedTrials(session, projectId, messages, states, records) : {}
  const sources = importScope && session && imported && !history.error
    ? pocketSources(session, messages, trials, stored.importRoot) : []
  // Adding a late sibling must not interrupt a send. Reuse a digest across
  // revisions only for an unchanged proof that is still in this session.
  const digests = useResource(sources.length ? sessionId : undefined, async () =>
    new Map(await Promise.all(sources.map(async ([, proof]) =>
      [proof, await archiveSha256(new TextEncoder().encode(proof).buffer)] as const))), JSON.stringify(sources)).data
  const pins = digests && Object.fromEntries(sources.flatMap(([id, proof]) => {
    const pin = digests.get(proof)
    return pin ? [[id, pin] as const] : []
  }))
  const answer = candidateAnswer(stored, messages, trials, imported)
  const draft = answer ? { ...stored, ...answer } : stored
  // Receipt arrival precedes the trial read. Only a verified H can activate a
  // reply; discard the provisional binding for a direct edit or stale question.
  const saved = stored.selectedQuestion
  const phase = saved?.pocket ? trials[saved.requestId]?.status : undefined
  useEffect(() => {
    if (!sessionId || !saved?.pocket || !phase || phase === 'awaiting_input' || stored.pending) return
    updateDraft(sessionId, value => value.selectedQuestion === saved && !value.pending
      ? { ...value, selectedQuestion: undefined } : value)
  }, [sessionId, saved, phase, stored.pending])
  // A local warning applies only to the checked draft, status, parent and
  // grant. Never erase an uncertain submission or an API failure.
  const questionPin = saved?.pocket?.origin && pins?.[saved.pocket.origin.request_id]
  useEffect(() => {
    if (!sessionId || (!stored.selectedQuestion?.pocket && !stored.create) || stored.pending) return
    const clearWarning = () => setActivity(previous => previous[sessionId]?.pocketBlocked
      ? { ...previous, [sessionId]: {} } : previous)
    clearWarning()
    return subscribeNative(clearWarning)
  }, [sessionId, stored, phase, questionPin])
  const continuation = useRef<{ controller: AbortController; request: string; choice: string }>(undefined)
  function guardContinuation(visible: boolean) {
    const work = continuation.current
    if (work && (!visible || !sessionId || !projectId || draft.file?.checked || draft.attachments.some(item => item.checked) ||
        continuationChoice({ sessionId, projectId }, pins?.[work.request]) !== work.choice)) work.controller.abort()
  }
  const selection = sessionId ? local.current.get(sessionId) : undefined
  const file = selection && selection.id === draft.file?.id ? selection.file : undefined
  const pendingFile = draft.pending?.payload.files?.[0]
  const ticket = draft.file?.ticket
  const allowImport = Boolean(importScope && session && !draft.importRoot && !draft.create && !draft.createdBy &&
    !status?.imported && history.data && !history.error &&
    (session.status.selected_pocket_continuation === undefined || session.status.selected_pocket_continuation === 'live-v1') &&
    !messages.length && (canImport(session) || (ticket && imported && livePocket(session) &&
      ticket.sessionId === sessionId && ticket.projectId === projectId && ticket.sha256 === imported.input_sha256)))
  const importOwner = useRef<string | undefined>(undefined)
  importOwner.current = allowImport && canSend(draft) && draft.file?.native ? projectId + '/' + sessionId : undefined
  const nativeProblem = !draft.file?.native ? undefined : status?.imported
    ? session?.status.selected_root && (!imported || rootKey(imported) !== rootKey(status.imported))
      ? '导入回执与当前根版不符，已停止打开。请核对历史。' : undefined
    : !allowImport ? '此会话不支持导入 FCStd 文件或当前不可用。请核对原项目和本机服务。'
    : importProblem(file) ?? (!canSend(draft) ? '请单独发送 FCStd 文件，先移除文字和其他选区。' : undefined)
  const problem = (sessionId && pickerErrors[sessionId]) ||
    (draft.file?.native ? nativeProblem : draft.file && pendingFile?.file_id !== draft.file.id ? fileProblem(file) : undefined)

  function updateDraft(id: string, update: (draft: Draft) => Draft) {
    setDrafts(previous => {
      const current = previous[id] ?? emptyDraft
      const next = update(current)
      if (id === sessionId && sourceAsk && !current.pending && !next.pending && !next.separateRequest &&
          !next.correction && !next.replyingTo && next.attachments.some(item => item.checked)) {
        return { ...previous, [id]: { ...next, replyingTo: sourceAsk.id } }
      }
      // Only a deliberate text edit can release an unrecoverable submission.
      if (current.pending?.selectedAgentMode && current.pending.restartOnEdit && next.textVersion !== current.textVersion) {
        return { ...previous, [id]: { ...next, pending: undefined } }
      }
      return { ...previous, [id]: next }
    })
  }

  function hasDraftAttachment(session: string, id: string) {
    return drafts[session]?.attachments.some(item => draftAttachment(item).id === id) ?? false
  }

  function selectFile(next?: File, checked = true) {
    if (!sessionId || status?.imported || (draft.file?.native && inFlight.current.has(sessionId))) return
    // Only the explicitly scoped pocket experiment owns its separate import ticket.
    const native = next && isNativeFile(next) && Boolean(importScope || ticket)
    const rejected = next && ((native && (draft.pending || (draft.file && !draft.file.native))) ||
        (!native && draft.file?.native && (allowImport || ticket))
        ? '请先处理上次提交或移除原附件，FCStd 文件必须单独发送。'
      : !native && file && !fileProblem(file) && fileProblem(next))
    setPickerErrors(previous => ({ ...previous, [sessionId]: rejected ? (file ? '未替换原附件。' : '') + rejected : undefined }))
    if (rejected) return
    // A lost import reuses its frozen ticket even when the file must be
    // reselected. Ordinary replacements each receive a fresh identity.
    if (selection?.started && draft.pending?.payload.files?.[0]?.file_id !== selection.id) {
      discardUpload(sessionId, selection.id)
    }
    const id = native && ticket ? ticket.submissionId : crypto.randomUUID()
    if (next) local.current.set(sessionId, { id, file: next })
    else local.current.delete(sessionId)
    updateDraft(sessionId, value => ({ ...value, file: next ? { id, checked, ...(native && { native, ticket }) } : undefined }))
    if (!draft.pending && !inFlight.current.has(sessionId)) {
      setActivity(previous => ({ ...previous, [sessionId]: {} }))
    }
  }

  async function sendImport() {
    if (!allowImport || !sessionId || !projectId || !file || !selection || !draft.file?.native) return
    const id = sessionId
    inFlight.current.add(id)
    setActivity(previous => ({ ...previous, [id]: { sending: true } }))
    try {
      const root = await importPocket({ sessionId: id, projectId }, selection.id, file, ticket, frozen => {
        if (importOwner.current !== projectId + '/' + id || local.current.get(id) !== selection) return false
        updateDraft(id, value => value.file?.id === selection.id
          ? { ...value, file: { ...value.file, ticket: frozen } } : value)
        return true
      })
      setActivity(previous => ({ ...previous, [id]: { imported: root } }))
    } catch (error) {
      if (error instanceof ImportError && (error.outcome === 'rejected' || (!ticket && error.outcome === 'local'))) {
        updateDraft(id, value => value.file?.id === selection.id
          ? { ...value, file: { ...value.file, ticket: undefined } } : value)
      }
      const detail = error instanceof ImportError ? error.message : '无法读取或校验本地文件，未提交导入。'
      setActivity(previous => ({ ...previous, [id]: { error: detail } }))
    } finally {
      inFlight.current.delete(id)
    }
  }

  function finishImport() {
    if (!sessionId || !ticket || ticket.sessionId !== sessionId || ticket.projectId !== projectId ||
        !status?.imported || !imported || rootKey(status.imported) !== rootKey(imported)) return false
    local.current.delete(sessionId)
    updateDraft(sessionId, value => value.file?.id === ticket.submissionId
      ? { ...value, file: undefined, importRoot: ticket.projectId + '/' + rootKey(imported) } : value)
    setActivity(previous => ({ ...previous, [sessionId]: {} }))
    return true
  }

  function finishCreate() {
    const current = creation?.ready
    const pending = draft.pending
    const receipt = status?.created
    if (!sessionId || !projectId || !importScope || !session || !livePocket(session) ||
        !imported || !receipt || !current?.preview ||
        pending?.create?.sessionId !== sessionId || pending.create.projectId !== projectId ||
        receipt.source_dispatch?.status !== 'pocket_create' || receipt.source_dispatch.action !== 'ready' ||
        receipt.id !== current.message.id || receipt.source_dispatch.attempt_id !== current.preview.attempt_id ||
        rootKey(receipt.source_dispatch.selected_root) !== rootKey(imported) ||
        !matchesCreateReceipt(current.message, sessionId, pending.payload)) return
    if (provisional) setReceived(previous => ({ ...previous, [sessionId]: [...(previous[sessionId] ?? []), receipt] }))
    updateDraft(sessionId, value => value.pending?.payload.submission_id === receipt.submission_id
      ? { ...value, pending: undefined, create: undefined, importRoot: projectId + '/' + rootKey(imported),
        createdBy: receipt.submission_id, message: value.textVersion === pending.textVersion ? '' : value.message }
      : value)
    setActivity(previous => ({ ...previous, [sessionId]: {} }))
    return current.preview
  }

  async function send(sourceContext?: SourceContext, pcbPreview?: Preview, fileAction?: Submission['file_action']) {
    if (!sessionId || inFlight.current.has(sessionId) || !canSend(draft, problem)) return
    if (draft.file?.native) {
      await sendImport()
      return
    }
    const id = sessionId
    function stop(error: string) {
      const pocketBlocked = !!(draft.selectedQuestion?.pocket || draft.create) && !draft.pending
      setActivity(previous => ({ ...previous, [id]: { error, pocketBlocked } }))
      return undefined
    }
    const hasCreation = messages.some(row => row.source_dispatch?.status === 'pocket_create')
    let create: Pending | undefined
    if (session?.status.selected_create_available || draft.create || draft.pending?.create || draft.pending?.payload.pocket_create ||
        (!session?.status.selected_root && hasCreation)) {
      if (pcbPreview || sourceContext?.base_preview_id || sourceContext?.source_commit_id || sourceContext?.clarification_of ||
          sourceContext?.expected_input_revision) return stop('新建根件只能从空白项目开始，草稿已保留。')
      const plan = prepareCreation(session, projectId, importScope && !!history.data && !history.error, messages, draft)
      if ('error' in plan) {
        if (plan.restart) updateDraft(id, value => value.pending
          ? { ...value, pending: { ...value.pending, restartOnEdit: true } } : value)
        return stop(plan.error)
      }
      create = plan
    } else if ((draft.createdBy || hasCreation) && !creation?.ready?.preview) {
      return stop('无法核对新建根件的回执，请先查看原会话和历史。草稿已保留。')
    }
    const root = !create && session?.status.selected_root ? boundRoot(session, draft.importRoot) : undefined
    if (!create && (session?.status.selected_root || draft.importRoot || draft.pocketChoice || draft.pending?.trial?.importKey || draft.selectedQuestion?.importKey ||
        session?.previews.some(row => !workerPocket(row) && (row.cad_identity?.version === 'rect-pocket-v1' ||
          row.cad_identity?.model_uid?.startsWith('local-pocket-')))) &&
        (!session || !root || !livePocket(session) || !importScope)) {
      return stop('无法核对可编辑副本和本机会话。当前仅可查看历史，草稿已保留。')
    }
    const namedTarget = root && !draft.pending && mentionsPocketTarget(draft.message)
    const targetDepth = namedTarget ? pocketTarget(draft.message) : undefined
    if (namedTarget && targetDepth === undefined && (!draft.trialOrigin || draft.message.includes('槽'))) {
      return stop('请只指定一个最终槽深，例如「把槽深改到6毫米」，最多两位小数。草稿已保留。')
    }
    if (targetDepth !== undefined && (!draft.trialOrigin || draft.trialReply)) {
      return stop('要指定最终槽深，请在已确认的候选上点击「从此候选续改」。草稿已保留。')
    }
    if (root && pcbPreview?.id !== root.preview_id) {
      return stop(draft.pocketChoice ? '请返回原会话的重建根版，核对指定候选。续改草稿已保留。'
        : '请先选中此会话的重建根版，再标注槽底或补答当前追问。草稿已保留。')
    }
    const origin = draft.pending ? draft.pending.payload.pcb_trial?.origin : draft.trialOrigin
    const chosen = draft.pending ? draft.pending.trial?.pocketChoice : draft.pocketChoice
    const choice = root && projectId && origin ? continuationChoice({ sessionId: id, projectId }, pins?.[origin.request_id]) : undefined
    const question = root && !draft.pending ? pocketQuestion(draft, messages, trials, root) : undefined
    const replying = question?.binding && !question.binding.paused && draft.trialReply === question.requestId &&
      sameOrigin(origin, question.parent) && chosen === question.binding.choice
    if (root && !draft.pending) {
      if (question && !replying && !(origin && pocketCommand(draft.message))) {
        if (!question.binding || (origin && sameOrigin(origin, question.parent) && choice !== question.binding.choice)) {
          return stop('无法核对追问时的来源或模型设置。请重新选择候选并发送完整要求，草稿已保留。')
        }
        return stop('这条追问针对 ' + question.parent.after_mm + ' mm 候选，请选回该候选再补答。草稿已保留。')
      }
      if (origin && !replying && !pocketCommand(draft.message)) {
        return stop('未找到匹配的候选追问。请明确说明要再加深多少毫米，草稿已保留。')
      }
      if (!origin && /^\s*[-+.]?\d/.test(draft.message)) {
        const latest = messages.at(-1)?.pcb_trial?.request_id
        if (latest && draft.selectedQuestion?.requestId === latest && draft.selectedQuestion.pocket && !trials[latest]) {
          return stop('尚未核对原候选的试算状态。草稿已保留，核对后请重新发送。')
        }
        if (!latest || draft.selectedQuestion?.requestId !== latest || draft.selectedQuestion.pocket ||
            trials[latest]?.status !== 'awaiting_input' || trials[latest]?.origin ||
            draft.attachments.some(item => item.checked) || draft.file?.checked) {
          return stop('未找到匹配的加深量追问。请核对原会话和候选，草稿已保留。')
        }
      }
    }
    if (root && (origin || chosen)) {
      if (!choice || choice !== chosen) {
        if (draft.pending && choice) {
          updateDraft(id, value => value.pending ? { ...value, pending: { ...value.pending, restartOnEdit: true } } : value)
          return stop('续改来源或授权已变化，无法重试。请先核对历史。若需新提交，请编辑正文并重新选择候选。')
        }
        if (choice) return stop('续改来源或授权已变化。请核对历史并重新选择候选，草稿已保留。')
        return stop('续改来源或授权已变化。请解锁原会话并核对已确认的候选，草稿已保留。')
      }
      if ((draft.trialReply && !replying) || draft.file?.checked || draft.attachments.some(item => item.checked)) {
        return stop('请先取消指定回复、附件或新选区。续改仅使用已选候选的原槽底，草稿已保留。')
      }
      if (targetDepth !== undefined && origin) {
        const parent = trials[origin.request_id]?.candidate
        if (!parent || !sameOrigin(origin, parent)) return stop('无法核对续改来源，请重新选择候选。草稿已保留。')
        if (!pocketTargetChange(root, parent.after_mm, targetDepth)) {
          return stop('最终槽深须大于所选候选的 ' + parent.after_mm + ' mm，且不超过 ' + root.max_depth_mm + ' mm。草稿已保留。')
        }
      }
      if (question && replying) {
        const step = pocketOperand(draft.message)
        if (!step) return stop('请只补充一个正的加深量，单位为毫米，最多两位小数。草稿已保留。')
        if (!pocketChange(root, question.parent.after_mm, step)) {
          return stop('加深量超出可调范围。请按候选当前槽深核对余厚，草稿已保留。')
        }
      }
    } else if (session?.status.selected_pocket_continuation === 'resume-v1') {
      return stop('恢复模式仅支持从已私有选定的盲槽候选续改，请先选择来源。草稿已保留。')
    }
    const target = !draft.pending && pcbEnabled && projectId && pcbPreview?.session_id === id
      ? trialTarget(pcbPreview, projectId, draft, messages, trials, root, choice) : undefined
    const retry = draft.pending?.payload.pcb_trial
    const retryPocket = draft.pending?.trial?.partDesign || (retry && session?.previews.some(row =>
      row.id === draft.pending?.payload.source_context?.base_preview_id &&
      row.cad_identity?.model_uid === 'public-freecad-partdesign'))
    // Never downgrade a selected pocket or its answer to a plain/provider
    // message when the host, visible editor or bound version no longer agrees.
    const selectedPocket = !draft.pending && session?.previews.some(row =>
      row.cad_identity?.model_uid === 'public-freecad-partdesign' &&
      (draft.attachments.some(item => item.checked && 'annotation' in item &&
        (item.annotation.reference.preview_id === row.id || row.id === session.status.current_preview_id)) ||
       (/^\s*[-+]?\d/.test(draft.message) && messages.some(message =>
         message.pcb_trial && message.source_context?.base_preview_id === row.id))))
    const mode = session?.status.selected_agent_mode
    const frozen = draft.pending?.selectedAgentMode
    const pocket = create || target?.binding.partDesign || retryPocket
    const authorized = pocket && projectId ? activeProvider({ sessionId: id, projectId }) : undefined
    const answer = target?.trial.reply_to && target.trial.reply_to === draft.selectedQuestion?.requestId
      ? draft.selectedQuestion : undefined
    const selected = mode || frozen || authorized || answer || (retryPocket && draft.pending?.providerVersion)
    if (selected && (!pcbEnabled || mode !== 'responses-v1' || (draft.pending && frozen !== mode))) {
      return stop('本机选区模型服务或模式已变化。请先核对历史和原会话，草稿已保留。')
    }
    if ((retry && (retry.project_id !== projectId || draft.pending?.trial?.sessionId !== id)) ||
        (pocket && projectId !== session?.projectId) ||
        (selectedPocket && !target?.binding.partDesign) ||
        (draft.pending && retryPocket && (!pcbEnabled || !matchesPartDesignRetry(draft.pending, pcbPreview, root, choice))) ||
        (root && target?.trial.reply_to && answer?.importKey !== rootKey(root)) ||
        (draft.pending && (retry?.origin || draft.pending.trial?.origin) &&
          (!pcbEnabled || !matchesCandidateRetry(draft.pending, pcbPreview, trials, choice, messages))) ||
        (!draft.pending && (draft.trialReply || draft.trialOrigin) && !target)) {
      return stop('无法核对试算来源或本地宿主。草稿已保留，请检查原版、候选和勾选的附件。')
    }
    if (mode && !pocket) return stop(root
      ? '请在' + (hasCreation ? '新建根件' : '重建副本的根版') + '勾选一处已保存的槽底面，或直接补答当前选区追问。草稿已保留。'
      : '请在原版勾选一处已保存的槽底面，或直接补答当前选区追问。草稿已保留。')
    const submission = draft.pending?.payload.submission_id
    const known = (frozen || draft.pending?.payload.local_initial || draft.pending?.sourceAnswer) && submission ? messages.find(message =>
      message.session_id === id && message.submission_id === submission) : undefined
    if (mode && !known) {
      if (!authorized) return stop(draft.pending || target?.trial.reply_to
        ? '本会话未解锁或设置已清除。请先查看历史。若配置仍在，只需重新解锁，重新保存会更换版本。'
        : '本会话未解锁或设置已清除。请在「模型设置」中解锁并核对配置，草稿已保留。')
      if (draft.pending && draft.pending.providerVersion !== authorized.version) {
        updateDraft(id, value => value.pending
          ? { ...value, pending: { ...value.pending, restartOnEdit: true } } : value)
        return stop('模型设置已更改，不能用新设置重试。请先查看历史，编辑正文后可发起新提交。')
      }
      if (target?.trial.reply_to && answer?.version !== authorized.version) {
        return stop('无法核对追问时的模型设置。请核对历史，在原版重新选择槽底并发送完整要求。')
      }
    }
    const grant = activeProvider()
    const reply = sourceAsk?.binding
    if (draft.separateRequest && !draft.pending && !grant?.managed)
      return stop('请先在「模型设置」中解锁工作台，再发送新要求。草稿已保留。')
    if (sourceAsk || draft.pending?.sourceAnswer) {
      if (!grant?.managed || (draft.pending && grant.version !== draft.pending.providerVersion && !known))
        return stop('请在「模型设置」中解锁原配置再补答，草稿已保留。')
      if (!reply || !sourceContext || sourceContext.clarification_of !== sourceAsk?.id ||
          sourceContext.base_preview_id !== reply.context.base_preview_id || create || target || fileAction)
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
      if (!base || create || target || fileAction || sourceContext?.base_preview_id !== pin.parent ||
          sourceContext.source_commit_id !== pin.commit || sourceContext.clarification_of ||
          !session?.previews.some(p => p.id === pin.candidate && p.session_id === id &&
            p.base_preview_id === pin.parent && p.binding_status === 'bound') ||
          !checkedReferences(base, draft.attachments.filter(item => item.checked))) {
        return stop('请回到纠偏所指的父版，只勾选该版标注。草稿已保留。')
      }
      sourceContext = { ...sourceContext, correction_of: pin.candidate }
    }
    const pending = create ?? draft.pending ?? prepare(draft, sourceContext, target, authorized?.version)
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
      if (draft.pending || create || target || !draft.file?.checked || !(fcstd ? fcstdFile(file) : freecadFile(file)) || !session ||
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
    // Imported files expose a typed edit only for a single, deliberately
    // checked owner. No annotation means ordinary chat, never a guessed part.
    if (!draft.pending && !create && !target && grant?.managed && !draft.file?.checked &&
        session?.previews.some(p => p.cad_identity?.version === 'fcstd-frozen-v1' && p.parameters?.boxes)) {
      const base = session.previews.find(p => p.id === sourceContext?.base_preview_id)
      const [pick] = payload.attachments
      if (!payload.text.trim() || !payload.attachments.some(p => p.source.kind === 'annotation')) {
        delete pending.providerVersion
        delete payload.source_context
      } else if (!base || base.session_id !== id || base.binding_status !== 'bound' ||
          base.cad_identity?.version !== 'fcstd-frozen-v1' || !base.parameters?.boxes ||
          sourceContext?.source_commit_id !== null || payload.attachments.length !== 1 ||
          pick.preview_id !== base.id || pick.source.kind !== 'annotation') {
        return stop('请打开要修改的导入版本，只勾选该版一个长方体的面或边标注。草稿已保留。')
      } else {
        pending.providerVersion = grant.version
      }
    }
    // A checked tag can constrain an explicit native target, never select
    // a different version or promote unmarked history on its own.
    if (!draft.pending && !create && !target && grant?.managed && !draft.file?.checked &&
        payload.text.trim() && payload.attachments.some(item => item.source.kind === 'annotation') &&
        session?.previews.some(p => p.cad_identity?.version === 'managed-freecad-v1' &&
          (p.id === sourceContext?.base_preview_id || payload.attachments.some(item => item.preview_id === p.id)))) {
      const base = session.previews.find(p => p.id === sourceContext?.base_preview_id)
      if (!base || base.session_id !== id || base.binding_status !== 'bound' ||
          base.cad_identity?.version !== 'managed-freecad-v1' || !base.source_commit_id ||
          base.source_commit_id !== sourceContext?.source_commit_id ||
          !checkedReferences(base, draft.attachments.filter(item => item.checked))) {
        return stop('请勾选当前 FreeCAD 修订中的面、边或零件标注。草稿已保留。')
      }
      pending.providerVersion = grant.version
    }
    // Opt in before the first POST only. The API alone interprets dimensions
    // and decides whether to ask or queue work. Never retry in another mode.
    if (!draft.pending && draft.localQuestion && activeProvider()) {
      return stop('原追问来自本地建模，模型设置已变化。草稿已保留，请核对后重新输入。')
    }
    if (!draft.pending && !create && !target && !sourceContext && !activeProvider() &&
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
    const work = choice && origin ? { controller: new AbortController(), request: origin.request_id, choice } : undefined
    if (work) continuation.current = work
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
      const provider = pending.selectedAgentMode ? authorized : (payload.pcb_trial || payload.local_initial) ? undefined : activeProvider()
      if (payload.file_action && (!fileAccess || managedFileToken() !== fileAccess)) {
        throw new Error('工作台已锁定，请重新解锁并重试。')
      }
      const headers: Record<string, string> | undefined = payload.file_action && fileAccess
        ? { 'x-workbench-access': fileAccess }
        : provider && provider.version === pending.providerVersion ? {
        'x-workbench-access': provider.token, 'x-provider-version': provider.version,
        ...(pending.selectedAgentMode && { 'x-selected-agent': pending.selectedAgentMode }),
      } : undefined
      const timeout = AbortSignal.timeout(10 * 60_000)
      const signal = work ? AbortSignal.any([work.controller.signal, nativeAccess()!.signal, timeout])
        : create ? AbortSignal.any([nativeAccess()!.signal, timeout]) : timeout
      const receipt = known ?? (create ? await postCreation(messagesPath(id), signal, payload, headers)
        : await json<Message>(messagesPath(id), signal, payload, headers))
      if (work || create) signal.throwIfAborted()
      posted = true
      checkedReceipt(receipt, id, pending)
      if (create && session && projectId) {
        const next = creationHistory(session, known ? messages : [...messages, receipt])
        if (!next.valid || (!next.ready && !next.question)) throw new Error('建根回执与原会话不符')
        // A ready receipt only starts the readback. Keep the exact pending
        // body and draft until the session independently attests this root.
        if (next.ready) {
          setActivity(previous => ({ ...previous, [id]: { created: receipt } }))
        } else {
          if (!known) setReceived(previous => ({ ...previous, [id]: [...(previous[id] ?? []), receipt] }))
          const question = { pin: next.question!.pin, version: pending.providerVersion! }
          updateDraft(id, value => ({ ...value, pending: undefined, create: { sessionId: id, projectId, question },
            message: value.textVersion === textVersion ? '' : value.message }))
          setActivity(previous => ({ ...previous, [id]: {} }))
        }
        return receipt
      }
      if (work) {
        const parent = trials[work.request]
        if (!parent?.message_id || parent.message_id >= receipt.id ||
            messages.some(row => row !== known && (row.id === receipt.id ||
              row.pcb_trial?.request_id === receipt.pcb_trial?.request_id))) {
          throw new Error('续改回执与已有消息冲突。请核对原提交。')
        }
      }
      // Older message receipts only include a request and a root. Require
      // the associated status to attest the exact origin before clearing.
      if (payload.pcb_trial?.origin && !receipt.pcb_trial?.origin) {
        const state = checkedTrial(await json<TrialState>(trialPath(id, receipt.pcb_trial!.request_id),
          AbortSignal.timeout(10_000)), payload.pcb_trial.project_id, receipt)
        if (!sameOrigin(payload.pcb_trial.origin, state.origin)) throw new Error('无法核对候选来源，重试将沿用原提交。')
      }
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
        trialReply: value.trialReply === payload.pcb_trial?.reply_to ? undefined : value.trialReply,
        selectedQuestion: pending.selectedAgentMode && receipt.pcb_trial && pending.providerVersion
          ? (payload.pcb_trial?.reply_to ? undefined : { requestId: receipt.pcb_trial.request_id,
            version: pending.providerVersion, importKey: pending.trial?.importKey,
            ...(pending.trial?.pocketChoice && payload.pcb_trial?.origin && { pocket: {
              origin: payload.pcb_trial.origin, choice: pending.trial.pocketChoice,
              messageId: receipt.id, submissionId: receipt.submission_id, paused: value.pending?.viewedOther,
            } }) })
          : value.selectedQuestion,
        trialOrigin: value.trialOrigin && sameOrigin(value.trialOrigin, payload.pcb_trial?.origin) ? undefined : value.trialOrigin,
        pocketChoice: value.pocketChoice === pending.trial?.pocketChoice ? undefined : value.pocketChoice,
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
        const busy = create && creationBusy(error)
        const uncertain = pending.selectedAgentMode && (error.code === 'selected_provider_uncertain' ||
          (create && (error.status === 409 || error.status === 429)))
        // The user can inspect another candidate while a retry is awaiting
        // its provider reservation. Keep that pause with the frozen body.
        updateDraft(id, value => ({ ...value, pending: uncertain
          ? { ...pending, ...(value.pending?.viewedOther && { viewedOther: true }), restartOnEdit: !busy }
          : undefined }))
      }
      let detail: string
      if (pending.selectedAgentMode) {
        if (error instanceof RequestError && ['provider_off', 'provider_locked', 'provider_changed'].includes(error.code)) {
          revokeProvider(authorized)
        }
        detail = (create && error instanceof RequestError && creationError(error)) || selectedFailure(error)
      } else if (pending.sourceAnswer && error instanceof RequestError && error.code === 'source_clarification_stale') {
        detail = '追问或模型配置已失效，请核对会话后点「另发新要求」。草稿已保留。'
      } else if (pending.sourceAnswer && error instanceof RequestError &&
          ['provider_off', 'provider_locked', 'provider_changed'].includes(error.code)) {
        revokeProvider(grant)
        detail = '原模型设置已锁定或变化。请重新解锁并核对原追问，草稿已保留。'
      } else if (payload.local_initial && error instanceof RequestError &&
          (error.code === 'revision_conflict' || error.code === 'source_clarification_stale')) {
        detail = '会话修订或首件追问已变化。请核对当前会话后再发送，草稿已保留。'
      } else if (payload.pcb_trial && error instanceof RequestError && error.code === 'stale_selection') {
        detail = '试算来源已失效。草稿已保留，请重新选择。'
      } else if (payload.pcb_trial?.origin && !posted && error instanceof RequestError && error.code === 'bad_input') {
        detail = '本地服务未接受这条续改请求。草稿和指定候选已保留。'
      } else if (payload.files && error instanceof RequestError && error.code === 'invalid_reference') {
        detail = '附件已失效或引用不匹配，请核对标注并重新选择文件。'
      } else {
        detail = await writeError(error, projectId)
      }
      setActivity(previous => ({ ...previous, [id]: { error: detail } }))
    } finally {
      if (work && continuation.current === work) continuation.current = undefined
      inFlight.current.delete(id)
    }
  }

  return { draft: imported ? draft : stored, answeringCandidate: Boolean(answer), file, problem, selectFile, updateDraft, hasDraftAttachment,
    messages, trials, send, status, localInitial, sourceAsk, allowImport, finishImport, creation, finishCreate, rememberConfirmation, pins, guardContinuation,
    historyLoaded: !!history.data, historyError: history.error, retryHistory: history.retry }
}
