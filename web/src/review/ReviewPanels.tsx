import { useEffect, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import { Check, Download, FileText, GitCommitHorizontal, MessageSquare, Paperclip, Send, X } from 'lucide-react'
import type { Annotation, Preview, SessionReview } from './api'
import { matchesAcceptance, previewSourcePath } from './api'
import { elementName, previewName } from './names'
import { IconButton } from '../workbench/controls'
import { readDeclaration } from '../parameters/api'
import type { Declaration } from '../parameters/api'
import { activeProvider } from './providerAccess'
import { useResource } from './useResource'
import { downloadFile, downloadName } from './messageFiles'
import type { FileReceipt } from './messageFiles'
import { attachmentLabel, canSend, draftAttachment } from './conversation'
import type { Attachment, Draft, Message, SourceContext } from './conversation'
import { ParameterProposal, proposalForMessage } from './ParameterProposal'
import { PreviewCard, SessionRun } from './ConversationCards'
import type { Density } from './ConversationCards'
import { isSampleWall, SampleRecessEdit } from './SampleRecessEdit'
import { baseFor } from './geometricDiff'
import type { Materials, OpenMaterialSection } from './previewMaterials'

function AttachmentChip({ item, reveal, edit, origin }: {
  item: Attachment
  origin: string
  reveal: (item: Attachment) => void
  edit?: { checked: boolean; check: (checked: boolean) => void; remove: () => void }
}) {
  const title = attachmentLabel(item.source)
  return <div className="attachment-chip">
    {edit && <input type="checkbox" checked={edit.checked} aria-label={`附带标注 ${title}`}
      onChange={event => edit.check(event.target.checked)}/>}
    <button type="button" aria-label={title} title={`${title} · ${origin}`} onClick={() => reveal(item)}>
      <span>{title}</span><small className="attachment-origin">{origin.split(' · ')[0]}</small>
    </button>
    {edit && <IconButton label={`移除草稿附件 ${title}`} onClick={edit.remove}><X size={13}/></IconButton>}
  </div>
}

const densityOptions: [Density, string][] = [['brief', '简洁'], ['summary', '要点'], ['detail', '详尽']]

export function ConversationDensity({ density, setDensity }: {
  density: Density; setDensity: (density: Density) => void
}) {
  return <div className="segments density" role="group" aria-label="对话操作详情"
    onDragStart={event => event.preventDefault()}>
    {densityOptions.map(([value, label]) => <button type="button" key={value}
      aria-pressed={density === value} onClick={() => setDensity(value)}>{label}</button>)}
  </div>
}

function SentFile({ message, file }: { message: Message; file: FileReceipt }) {
  const [error, setError] = useState('')
  const name = downloadName(file)
  return <div className="sent-file">
    <button type="button" className="attachment-chip" title={name} aria-label={`下载附件 ${name}`}
      onClick={async () => {
        setError('')
        try { await downloadFile(message.session_id, message.id, file) }
        catch (e) { setError(e instanceof Error ? e.message : '下载失败，请重试。') }
      }}><FileText size={14}/><span>{name}</span><Download size={14}/></button>
    {error && <small role="alert" className="compose-status error-text">{error}</small>}
  </div>
}

function messageCaption(message: Message) {
  const text = message.text.trim()
  const lead = text.match(/^[^\r\n。！？!?]+[。！？!?]?/)?.[0]
  return lead || text || (message.attachments[0] ? attachmentLabel(message.attachments[0].source) : message.files?.[0] ? downloadName(message.files[0]) : '已发送消息')
}

// A selected washer also gives plain chat a disabled receipt. Limit this hint
// to explicit thickness edits. Never parse a value or infer a dispatch here.
function savedThicknessTarget(message: Message, session?: SessionReview) {
  const context = message.source_context
  if (message.source_dispatch?.status !== 'disabled' || !session || message.session_id !== session.id ||
      !context?.base_preview_id || !context.source_commit_id || context.clarification_of ||
      message.attachments.length || message.files?.length) return
  const text = message.text.trim().replace(/^(?:请\s*)?(?:把|将)?\s*/, '')
  // Include the documented assignment and offset forms. A mention inside
  // a question or a negated sentence is not a request to open a draft.
  const change = /(?:^|[，,]\s*)(?:我?想)?(?:厚度\s*(?:(?:改|调整?|设置?|变)(?:为|成|到|至|一下)|增加|减少)|(?:修改|调整|设置)(?:一下)?厚度|加厚|减薄)/
  const direct = /^(?:厚度?|thickness(?:_mm)?)\s*(?:[:：]|[+-]?=)?\s*\d/i
  const named = /^(?:set|change|adjust|increase|decrease)\s+(?:the\s+)?thickness(?:_mm)?\b/i
  if (/[?？]$/.test(text) || !(change.test(text) || direct.test(text) || named.test(text))) return
  return session.previews.find(preview => preview.id === context.base_preview_id &&
    preview.source_commit_id === context.source_commit_id && preview.session_id === session.id &&
    preview.binding_status === 'bound' && preview.cad_identity?.part_id === 'square-washer')
}

type OpenDraft = (declaration: Declaration) => void

// Several restored messages may name the same immutable archive. Share just
// the in-flight read, never a previous answer about rebuild availability.
const pendingDeclarations = new WeakMap<Preview, Promise<Declaration>>()
function messageDeclaration(preview: Preview) {
  const pending = pendingDeclarations.get(preview)
  if (pending) return pending
  const request = readDeclaration(preview.id, AbortSignal.timeout(10_000))
    .finally(() => pendingDeclarations.delete(preview))
  pendingDeclarations.set(preview, request)
  return request
}

function SavedThicknessReply({ preview, offline, open }: {
  preview: Preview; offline: boolean; open?: OpenDraft
}) {
  const { data } = useResource(open && preview.id, () => messageDeclaration(preview))
  const manual = open && data?.manual_rebuild_available === true && data.profile === 'cad-source-parameters/v1' &&
    data.parameters.some(parameter => parameter.id === 'thickness_mm' && parameter.unit === 'mm')
  return <>
    <div className="conversation-reply" role="status">
      消息已保存，未启动建模。{offline ? '发送时本标签页未启用在线模型。' : '发送时无法通过对话修改参数。'}
      解锁「模型设置」不会自动重发。
      <br/>{previewName(preview)}。{manual && '可手动修改厚度（thickness_mm）。'}
    </div>
    {manual && <button type="button" className="sample-section-button" onClick={() => open(data)}>
      打开修订 {preview.input_revision} 的参数草稿
    </button>}
  </>
}

export function Conversation({
  session, sessions, switchSession, previewId, density, open, reveal, draft, changeDraft, file, fileError, selectFile, messages, send, status, historyError, retryHistory, namePreview, openSection, openDiff, prepareSlice, refreshProject, readError, sliceControls, materials, openMaterial, draftFor, proposalContext,
}: {
  session?: SessionReview; sessions: SessionReview[]; switchSession: (id: string) => void
  materials: Materials; openMaterial: OpenMaterialSection
  previewId?: string; density: Density
  open: (preview: Preview) => void; reveal: (item: Attachment) => void
  draft: Draft; changeDraft: (update: (draft: Draft) => Draft) => void
  file?: File; fileError?: string; selectFile: (file?: File, checked?: boolean) => void
  messages: Message[]; send: () => Promise<Message | undefined>; status?: { sending?: boolean; error?: string }
  proposalContext: () => SourceContext | undefined
  draftFor: (preview: Preview) => OpenDraft | undefined
  historyError?: string; retryHistory: () => void
  namePreview: (id: string) => string
  openSection: (preview: Preview) => void; openDiff: (preview: Preview) => void; prepareSlice?: (preview: Preview) => void; refreshProject: () => void; readError?: string; sliceControls?: ReactNode
}) {
  const scroll = useRef<HTMLDivElement>(null)
  const composer = useRef<HTMLTextAreaElement>(null)
  const picker = useRef<HTMLInputElement>(null)
  const fileName = file?.name ?? 'STEP 文件'
  const [jumped, setJumped] = useState<{ session?: string; id: number }>()
  const [hint, setHint] = useState<{ session?: string; text: string }>()
  const [offlineSends, setOfflineSends] = useState(() => new Set<Message>())
  const newest = messages.at(-1)?.id
  const anchorId = (id: number) => `user-message-${session?.id}-${id}`
  const selected = jumped?.session === session?.id ? jumped?.id : newest

  async function submitMessage() {
    // Only a first send in this tab gives us local context. History and
    // uncertain retries must not inherit the current tab's authorization.
    const offline = !draft.pending && !activeProvider()
    const receipt = await send()
    if (offline && receipt && savedThicknessTarget(receipt, session)) {
      setOfflineSends(previous => new Set(previous).add(receipt))
    }
  }

  function jump(id: number) {
    const target = document.getElementById(anchorId(id))
    if (!target || !scroll.current) return
    setJumped({ session: session?.id, id })
    setHint(undefined)
    target.focus({ preventScroll: true })
    scroll.current.scrollTop += target.getBoundingClientRect().top - scroll.current.getBoundingClientRect().top - 8
  }

  function answerWith(attachment: Attachment) {
    if (attachment.source.kind !== 'annotation') return
    const { annotation, view } = attachment.source
    const selected = { annotation, view, checked: true, version: crypto.randomUUID() }
    changeDraft(value => {
      const index = value.attachments.findIndex(item => 'annotation' in item && item.annotation.id === annotation.id)
      const attachments = [...value.attachments]
      if (index < 0) attachments.push(selected)
      else attachments[index] = selected
      return { ...value, attachments }
    })
    composer.current?.focus({ preventScroll: true })
  }
  useEffect(() => {
    if (newest && scroll.current) scroll.current.scrollTop = scroll.current.scrollHeight
  }, [newest, session?.id])
  const attempts = Object.values(session?.attempts ?? {})
  // Offline first builds can have a plain message receipt. Use the API's
  // original acceptance binding, never message text, order or the latest job.
  const accepted = new Map<number, string>()
  for (const event of session?.events ?? []) {
    const attempt = session?.attempts[event.attempt_id]
    if (attempt?.worker_job && event.payload.message_id && matchesAcceptance(event, attempt)) {
      accepted.set(event.payload.message_id, attempt.id)
    }
  }
  function acceptedAttempt(message: Message) {
    if (!message.source_dispatch) return accepted.get(message.id)
    return message.source_dispatch.status === 'accepted' ? message.source_dispatch.attempt_id : undefined
  }
  const messageAttemptIds = new Set(messages.map(acceptedAttempt))
  const parameterRuns = attempts.filter(attempt => attempt.worker_job && attempt.parameter_edit &&
    (attempt.id === session?.status.current_attempt_id || attempt.worker_job.phase === 'cancelled') &&
    !messageAttemptIds.has(attempt.id) && !attempt.source_dialogue?.message_id)
  const turns = attempts.filter(attempt => !messageAttemptIds.has(attempt.id) &&
    !attempt.sample_recess_edit && !attempt.parameter_edit && !attempt.source_dialogue?.message_id)
  const otherCandidates = session?.previews.filter(preview => {
    const attempt = session.attempts[preview.attempt_id]
    return materials.has(preview.id) && ((attempt?.parameter_edit && !attempt.source_dialogue?.message_id) ||
      (attempt?.sample_recess_edit && !session.status.sample_recess_edit_available))
  })
  return <div className="conversation">
    {sessions.length > 1 && <label className="session-select">当前会话
      <select value={session?.id ?? ''} onChange={event => switchSession(event.target.value)}>
        {sessions.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
      </select>
    </label>}
    <div className="conversation-flow">
      <div className="conversation-scroll" ref={scroll}>
        {session?.fixtureReplay && <div className="fixture-label"><MessageSquare size={13}/>公开样件回放</div>}
        {!turns.length && !messages.length && !parameterRuns.length && !historyError && <div className="panel-empty">暂无对话记录</div>}
        {turns.map(attempt => {
          const { id } = attempt
          const events = session?.events.filter(event => event.attempt_id === id) ?? []
          const previews = session?.previews.filter(preview => preview.attempt_id === id) ?? []
          return <article className="turn" key={id}>
            {!attempt.worker_job && <div className="conversation-user">{attempt.goal}</div>}
            <SessionRun session={session} attempt={attempt} events={events} density={density}
              refresh={refreshProject} readError={readError}/>
            {events.map(event => {
              const preview = event.kind === 'preview' && previews.find(preview => preview.id === event.preview_id)
              return preview && <PreviewCard key={preview.id} preview={preview}
                active={preview.id === previewId} onOpen={() => open(preview)}
                materials={materials.get(preview.id)} openMaterial={openMaterial}/>
            })}
            {previews.filter(preview => !events.some(event => event.kind === 'preview' && event.preview_id === preview.id))
              .map(preview => <PreviewCard key={preview.id} preview={preview}
                active={preview.id === previewId} onOpen={() => open(preview)}
                materials={materials.get(preview.id)} openMaterial={openMaterial}/>)}
          </article>
        })}
        {messages.map(message => {
          const acceptedId = acceptedAttempt(message)
          const sourceIds = new Set(attempts.filter(attempt => attempt.source_dialogue?.message_id === message.id ||
            attempt.id === acceptedId).map(attempt => attempt.id))
          if (acceptedId) sourceIds.add(acceptedId)
          const sourceEvents = session?.events.filter(event => sourceIds.has(event.attempt_id)) ?? []
          const sourcePreviews = session?.previews.filter(preview => sourceIds.has(preview.attempt_id)) ?? []
          const question = acceptedId ? session?.attempts[acceptedId] : undefined
          const bound = proposalForMessage(session, message, question, sourceEvents)
          const savedTarget = !sourceIds.size && savedThicknessTarget(message, session)
          return <article className="turn sent-message" key={message.id} id={anchorId(message.id)} tabIndex={-1} aria-label="已发送消息">
          {message.text.trim() && <div className="conversation-user">{message.text}</div>}
          {message.attachments.length > 0 && <div className="attachment-list sent-attachments" aria-label="已发送附件">
            {message.attachments.map(item => <AttachmentChip key={item.id} item={item} reveal={reveal} origin={namePreview(item.preview_id)}/>)}
          </div>}
          {message.files?.map(item => <SentFile key={item.version} message={message} file={item}/>)}
          {savedTarget && <SavedThicknessReply preview={savedTarget} offline={offlineSends.has(message)}
            open={draftFor(savedTarget)}/>}
          {bound && <ParameterProposal key={bound.proposal.proposal_id} bound={bound}
            previewId={previewId} context={proposalContext} projectId={session?.projectId} refresh={refreshProject}
            blocked={Boolean(status?.sending || draft.pending || historyError || readError)}/>}
          <SessionRun session={session} attempt={bound?.build ?? question}
            events={bound ? sourceEvents.filter(e => e.attempt_id !== acceptedId || e.payload.stage !== 'scripted_reply') : sourceEvents}
            density={density} refresh={refreshProject} readError={readError}/>
          {sourcePreviews.map(preview => <PreviewCard key={preview.id} preview={preview}
            active={preview.id === previewId} onOpen={() => open(preview)}
            materials={materials.get(preview.id)} openMaterial={openMaterial}/>)}
          {!sourceIds.size && session?.status.sample_recess_edit_available && message.attachments
            .filter(item => isSampleWall(item, session.previews))
            .map(item => <SampleRecessEdit key={item.id} session={session} message={message} attachment={item}
              density={density} previewId={previewId} open={open} openSection={openSection} openDiff={openDiff} prepareSlice={prepareSlice} refresh={refreshProject}
              readError={readError} materials={materials} openMaterial={openMaterial} answer={() => answerWith(item)}/>)}
        </article>})}
        {parameterRuns.map(attempt => <article className="turn" key={attempt.id}>
          <SessionRun manual session={session} attempt={attempt} density={density} refresh={refreshProject} readError={readError}
            events={session?.events.filter(event => event.attempt_id === attempt.id) ?? []}/>
        </article>)}
        {otherCandidates?.map(preview => <article className="turn" key={preview.id}>
          <PreviewCard preview={preview} active={preview.id === previewId} onOpen={() => open(preview)}
            materials={materials.get(preview.id)} openMaterial={openMaterial}/>
        </article>)}
        {sliceControls}
        {readError && session && <div className="panel-empty" role="alert">无法更新执行状态 <button type="button" onClick={refreshProject}>重试</button></div>}
        {historyError && <div className="panel-empty" role="alert">无法读取消息记录 <button type="button" onClick={retryHistory}>重试</button></div>}
      </div>
      {messages.length > 0 && <nav className="message-scale" aria-label="用户消息刻度">
        <div className="message-ticks">
          {messages.map(message => {
            const caption = messageCaption(message)
            const show = () => setHint({ session: session?.id, text: caption })
            return <button type="button" key={message.id} className="message-tick"
              aria-label={`跳到消息：${caption}`} aria-controls={anchorId(message.id)}
              aria-current={selected === message.id || undefined}
              onClick={() => jump(message.id)} onMouseEnter={show} onFocus={show}
              onMouseLeave={() => setHint(undefined)} onBlur={() => setHint(undefined)}/>
          })}
        </div>
      </nav>}
      {hint && hint.session === session?.id && <div className="message-tick-hint" role="tooltip">{hint.text}</div>}
    </div>
    <div className="conversation-draft">
      {draft.attachments.length > 0 && <div className="attachment-list" aria-label="标注附件">
        {draft.attachments.map(item => {
          const attachment = draftAttachment(item)
          return <AttachmentChip key={attachment.id} item={attachment} reveal={reveal} origin={namePreview(attachment.preview_id)} edit={{
            checked: item.checked,
            check: checked => {
              const version = crypto.randomUUID()
              changeDraft(draft => ({ ...draft, attachments: draft.attachments.map(entry =>
                draftAttachment(entry).id === attachment.id ? { ...entry, checked, version } : entry) }))
            },
            remove: () => changeDraft(draft => ({ ...draft, attachments: draft.attachments.filter(entry =>
              draftAttachment(entry).id !== attachment.id) })),
          }}/>
        })}
      </div>}
      {/* Keep the textarea's native undo history and the file picker scoped to this session. */}
      <form key={session?.id} className="compose" onSubmit={event => { event.preventDefault(); void submitMessage() }}>
        {draft.file && <div className="attachment-chip compose-file">
          <input type="checkbox" checked={draft.file.checked} aria-label={`附带文件 ${fileName}`}
            disabled={!file} onChange={event => selectFile(file, event.target.checked)}/>
          <span title={fileName}>{fileName}</span>
          <IconButton type="button" label={`移除文件 ${fileName}`} onClick={() => selectFile()}><X size={13}/></IconButton>
        </div>}
        <textarea ref={composer} rows={2} value={draft.message} placeholder="描述你想改什么…" aria-label="对话草稿" disabled={!session}
          onChange={event => {
            const message = event.target.value
            const textVersion = crypto.randomUUID()
            changeDraft(draft => ({ ...draft, message, textVersion }))
          }}/>
        <input hidden ref={picker} type="file" accept=".step,.stp" aria-label="选择 STEP 文件"
          onChange={event => {
            const picked = event.currentTarget.files?.[0]
            event.currentTarget.value = ''
            if (picked) selectFile(picked)
          }}/>
        <IconButton type="button" label="添加文件" disabled={!session} onClick={() => picker.current?.click()}>
          <Paperclip size={17}/></IconButton>
        <IconButton type="submit" label={draft.pending && !status?.sending ? '重试上次发送' : '发送消息'}
          disabled={!session || status?.sending || !canSend(draft, fileError)}>
          <Send size={18}/></IconButton>
      </form>
      {fileError && <small className="compose-status error-text" role="alert">{fileError}</small>}
      {status?.sending && <small className="compose-status" role="status">正在发送…</small>}
      {status?.error && <small className="compose-status error-text" role="alert">发送失败。{status.error}</small>}
      {draft.pending && !status?.sending && <small className="compose-status">可重试上次提交，之后的编辑仍保留在草稿。</small>}
    </div>
  </div>
}

export function History({ sessions, current, open, materials, openMaterial }: {
  sessions: SessionReview[]; current?: string; open: (preview: Preview) => void
  materials: Materials; openMaterial: OpenMaterialSection
}) {
  return <div className="history">
    {sessions.flatMap(session => [...session.previews].reverse().map(preview => {
      const base = baseFor(preview, session.previews)
      return <div className="history-item" key={preview.id}>
        <PreviewCard preview={preview} active={current === preview.id} onOpen={() => open(preview)}
          materials={materials.get(preview.id)} openMaterial={openMaterial}/>
        <details>
          <summary>{session.name} · {previewName(preview)}</summary>
          <dl>
            <dt>预览 ID</dt><dd>{preview.id}</dd>
            {preview.base_preview_id && <><dt>基准</dt><dd>{base ? previewName(base) : '基准预览不可用'}</dd></>}
            <dt>源 Commit ID</dt><dd>{preview.source_commit_id ?? '未记录'}</dd>
          </dl>
          {preview.source_commit_id && <a href={previewSourcePath(preview.id)} target="_blank" rel="noreferrer">查看源码清单</a>}
        </details>
      </div>
    }))}
  </div>
}

export function AnnotationList({ annotations, error, retry, selected, open }: {
  annotations?: Annotation[]; error?: string; retry: () => void; selected?: string
  open: (annotation: Annotation) => void
}) {
  if (error) return <div className="panel-empty" role="alert">{error} <button onClick={retry}>重试</button></div>
  if (!annotations) return <div className="panel-empty">正在读取标注…</div>
  if (!annotations.length) return <div className="panel-empty">此预览暂无已保存标注</div>
  return <div className="saved-list">{annotations.map(annotation => <button type="button" key={annotation.id}
    aria-pressed={selected === annotation.id} onClick={() => open(annotation)}>
    <FileText size={16}/>
    <span>{annotation.text}<small>{elementName(annotation.reference)}</small></span>
    {selected === annotation.id && <Check size={15}/>}
  </button>)}</div>
}

export function SnapshotDetails({ preview }: { preview?: Preview }) {
  return preview?.cad_identity && <div className="snapshot-label">
    <GitCommitHorizontal size={15}/><span>{previewName(preview)}</span>
  </div>
}
