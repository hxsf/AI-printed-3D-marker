import { useEffect, useRef, useState } from 'react'
import { usePreference } from '../workbench/preferences'
import { errorMessage, json, RequestError } from './api'
import type { Annotation, Point } from './api'
import type { EdgeLoop, ExactSection } from './cadReview'
import type { PlaneBasis } from './cutPlanes'
import type { CameraPose } from './modelData'
import type { SectionViewState } from './sectionDrawing'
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
}

export type SourceDispatch =
  | { status: 'accepted'; attempt_id: string; base_preview_id: string; source_commit_id: string }
  | { status: 'disabled' | 'no_action' }

export interface Message {
  id: number
  session_id: string
  submission_id: string
  role: 'user'
  text: string
  attachments: Attachment[]
  source_context?: SourceContext
  source_dispatch?: SourceDispatch
}

interface Submission {
  submission_id: string
  text: string
  attachments: AttachmentOf<SourceInput>[]
  source_context?: SourceContext
}

type DraftAttachment = { checked: boolean; version?: string } & (
  { annotation: Annotation; view?: ModelAttachmentView } |
  { ring: EdgeLoop; previewId: string; view?: ModelAttachmentView } |
  { contour: SectionCapture; id: string; previewId: string } |
  { ink: InkCapture; id: string; previewId: string }
)

interface Pending {
  payload: Submission
  textVersion?: string
  versions: Record<string, string | null>
}

export interface Draft {
  message: string
  attachments: DraftAttachment[]
  textVersion?: string
  pending?: Pending
}

export const emptyDraft: Draft = { message: '', attachments: [] }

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

function prepare(draft: Draft, sourceContext?: SourceContext): Pending {
  const selected = draft.attachments.filter(item => item.checked)
  const attachments = selected.map(item => freezeInput(draftAttachment(item)))
  const versions = Object.fromEntries(attachments.map((item, index) => [item.id, selected[index].version ?? null]))
  return { payload: { submission_id: crypto.randomUUID(), text: draft.message, attachments,
    ...(sourceContext ? { source_context: { ...sourceContext } } : {}) },
    textVersion: draft.textVersion, versions }
}

function checkedReceipt(receipt: Message, sessionId: string, payload: Submission) {
  const expected = payload.source_context
  const actual = receipt.source_context
  if (receipt.session_id !== sessionId || receipt.submission_id !== payload.submission_id ||
      receipt.text !== payload.text || receipt.attachments.length !== payload.attachments.length ||
      receipt.attachments.some((item, i) => item.id !== payload.attachments[i].id ||
        item.preview_id !== payload.attachments[i].preview_id || item.source.kind !== payload.attachments[i].source.kind) ||
      Boolean(expected) !== Boolean(actual) || (expected && actual &&
        (actual.base_preview_id !== expected.base_preview_id || actual.source_commit_id !== expected.source_commit_id ||
          actual.expected_input_revision !== expected.expected_input_revision || actual.clarification_of !== expected.clarification_of)) ||
      (expected && !['accepted', 'disabled', 'no_action'].includes(receipt.source_dispatch?.status ?? '')) ||
      (receipt.source_dispatch?.status === 'accepted' && (!actual ||
        receipt.source_dispatch.base_preview_id !== actual.base_preview_id ||
        receipt.source_dispatch.source_commit_id !== actual.source_commit_id || !receipt.source_dispatch.attempt_id))) {
    throw new Error('收到不匹配的消息回执')
  }
}

const messagesPath = (sessionId: string) => `/v1/sessions/${encodeURIComponent(sessionId)}/messages`

async function readHistory(sessionId: string, signal: AbortSignal) {
  const records: Message[] = []
  let after = 0
  while (true) {
    const batch = await json<Message[]>(`${messagesPath(sessionId)}?after=${after}`, signal)
    if (!batch.length) return records
    records.push(...batch)
    after = batch[batch.length - 1].id
  }
}

export function useConversation(sessionId?: string) {
  // Retain browser drafts created before message submission was implemented.
  const [drafts, setDrafts] = usePreference<Record<string, Draft>>('drafts-v1', {})
  const [received, setReceived] = useState<Record<string, Message[]>>({})
  const [activity, setActivity] = useState<Record<string, { sending?: boolean; error?: string }>>({})
  const inFlight = useRef(new Set<string>())
  const history = useResource(sessionId, signal => readHistory(sessionId!, signal))
  useEffect(() => {
    if (!sessionId || history.error === undefined) return
    const timer = window.setTimeout(history.retry, 1800)
    return () => window.clearTimeout(timer)
  }, [sessionId, history.error, history.retry])
  const draft = sessionId ? drafts[sessionId] ?? emptyDraft : emptyDraft
  const messages = [...new Map([
    ...(history.data ?? []), ...(sessionId ? received[sessionId] ?? [] : []),
  ].map(item => [item.id, item])).values()].sort((a, b) => a.id - b.id)

  function updateDraft(id: string, update: (draft: Draft) => Draft) {
    setDrafts(previous => ({ ...previous, [id]: update(previous[id] ?? emptyDraft) }))
  }

  function hasDraftAttachment(session: string, id: string) {
    return drafts[session]?.attachments.some(item => draftAttachment(item).id === id) ?? false
  }

  async function send(sourceContext?: SourceContext) {
    if (!sessionId || inFlight.current.has(sessionId)) return
    const id = sessionId
    const pending = draft.pending ?? prepare(draft, sourceContext)
    const { payload, textVersion, versions } = pending
    if (!payload.text.trim() && !payload.attachments.length) return
    inFlight.current.add(id)
    setActivity(previous => ({ ...previous, [id]: { sending: true } }))
    updateDraft(id, value => ({ ...value, pending }))
    try {
      const receipt = await json<Message>(messagesPath(id), AbortSignal.timeout(10 * 60_000), payload)
      checkedReceipt(receipt, id, payload)
      const accepted = new Set(receipt.attachments.map(item => item.id))
      setReceived(previous => ({ ...previous, [id]: [...(previous[id] ?? []), receipt] }))
      updateDraft(id, value => ({
        ...value,
        message: value.textVersion === textVersion ? '' : value.message,
        attachments: value.attachments.filter(item => {
          const attachment = draftAttachment(item)
          return !accepted.has(attachment.id) || versions[attachment.id] !== (item.version ?? null)
        }),
        pending: undefined,
      }))
      setActivity(previous => ({ ...previous, [id]: {} }))
      return receipt
    } catch (error) {
      // A rejected payload may be corrected. An unknown outcome keeps the same submission ID.
      if (error instanceof RequestError && error.status && error.status >= 400 && error.status < 500) {
        updateDraft(id, value => ({ ...value, pending: undefined }))
      }
      setActivity(previous => ({ ...previous, [id]: { error: errorMessage(error) } }))
    } finally {
      inFlight.current.delete(id)
    }
  }

  return { draft, updateDraft, hasDraftAttachment, messages, send, status: sessionId ? activity[sessionId] : undefined,
    historyError: history.error, retryHistory: history.retry }
}
