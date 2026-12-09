import { useEffect, useRef } from 'react'
import { Box, Check, ChevronDown, FileText, GitCommitHorizontal, MessageSquare, Play, Send, X } from 'lucide-react'
import type { Annotation, Preview, SessionReview } from './api'
import { elementName, previewName } from './names'
import { IconButton } from '../workbench/controls'
import { attachmentLabel, draftAttachment } from './conversation'
import type { Attachment, Draft, Message } from './conversation'

export type Density = 'brief' | 'summary' | 'detail'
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

function PreviewCard({ preview, onOpen, active }: { preview: Preview; onOpen: () => void; active: boolean }) {
  return <button type="button" className="preview-card" data-current={active || undefined}
    aria-label={`打开预览 ${previewName(preview)}`} onClick={onOpen}>
    <span className="preview-symbol"><Box size={21} strokeWidth={1.55}/></span>
    <span>{previewName(preview)}<small>查看预览</small></span>
    <Play className="preview-play" size={14}/>
  </button>
}

export function Conversation({
  session, sessions, switchSession, previewId, density, setDensity, open, reveal, draft, changeDraft, messages, send, status, historyError, retryHistory, namePreview,
}: {
  session?: SessionReview; sessions: SessionReview[]; switchSession: (id: string) => void
  previewId?: string; density: Density; setDensity: (density: Density) => void
  open: (preview: Preview) => void; reveal: (item: Attachment) => void
  draft: Draft; changeDraft: (update: (draft: Draft) => Draft) => void
  messages: Message[]; send: () => void; status?: { sending?: boolean; error?: string }
  historyError?: string; retryHistory: () => void
  namePreview: (id: string) => string
}) {
  const scroll = useRef<HTMLDivElement>(null)
  const newest = messages.at(-1)?.id
  useEffect(() => {
    if (newest && scroll.current) scroll.current.scrollTop = scroll.current.scrollHeight
  }, [newest, session?.id])
  const turnIds = session ? Object.keys(session.goals) : []
  const eventLabels: Record<string, string> = {
    attempt_started: '开始执行', checkpoint: '保存检查点', preview: '归档模型预览',
    attempt_finished: '执行结束', progress: '进展', supplement: '补充说明',
  }
  return <div className="conversation">
    {sessions.length > 1 && <label className="session-select">当前会话
      <select value={session?.id ?? ''} onChange={event => switchSession(event.target.value)}>
        {sessions.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
      </select>
    </label>}
    <div className="segments density" aria-label="对话操作详情">
      {densityOptions.map(([value, label]) => <button type="button" key={value}
        aria-pressed={density === value} onClick={() => setDensity(value)}>{label}</button>)}
    </div>
    <div className="conversation-scroll" ref={scroll}>
      {session?.fixtureReplay && <div className="fixture-label"><MessageSquare size={13}/>公开样件回放</div>}
      {!turnIds.length && !messages.length && !historyError && <div className="panel-empty">暂无对话记录</div>}
      {turnIds.map(id => {
        const events = session?.events.filter(event => event.attempt_id === id) ?? []
        const previews = session?.previews.filter(preview => preview.attempt_id === id) ?? []
        const outcome = events.find(event => event.kind === 'attempt_finished')?.payload.outcome
        return <article className="turn" key={id}>
          <div className="conversation-user">{session?.goals[id]}</div>
          <details className="operation-log" key={density} open={density !== 'brief'}>
            <summary><ChevronDown size={14}/>{density === 'brief'
              ? outcome === 'failed' ? '执行失败' : previews.length ? '预览已归档' : '执行记录'
              : density === 'summary' ? '操作要点' : '操作记录'}</summary>
            <ul>{events.filter(event => density === 'detail' || ['attempt_started', 'preview', 'attempt_finished'].includes(event.kind))
              .map(event => <li key={event.id}><span>{eventLabels[event.kind] ?? event.kind}</span>
                {event.payload.outcome === 'failed' && <span className="error-text">失败</span>}
                {density === 'detail' && <small>#{event.id}</small>}</li>)}</ul>
          </details>
          {events.map(event => {
            if (event.payload.message) {
              return <div className="conversation-reply" key={event.id}>{event.payload.message}</div>
            }
            const preview = event.kind === 'preview' && previews.find(preview => preview.id === event.preview_id)
            return preview && <PreviewCard key={preview.id} preview={preview}
              active={preview.id === previewId} onOpen={() => open(preview)}/>
          })}
          {previews.filter(preview => !events.some(event => event.kind === 'preview' && event.preview_id === preview.id))
            .map(preview => <PreviewCard key={preview.id} preview={preview}
              active={preview.id === previewId} onOpen={() => open(preview)}/>)}
        </article>
      })}
      {messages.map(message => <article className="turn sent-message" key={message.id} aria-label="已发送消息">
        {message.text.trim() && <div className="conversation-user">{message.text}</div>}
        {message.attachments.length > 0 && <div className="attachment-list sent-attachments" aria-label="已发送附件">
          {message.attachments.map(item => <AttachmentChip key={item.id} item={item} reveal={reveal} origin={namePreview(item.preview_id)}/>)}
        </div>}
      </article>)}
      {historyError && <div className="panel-empty" role="alert">无法读取消息记录 <button type="button" onClick={retryHistory}>重试</button></div>}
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
      <form className="compose" onSubmit={event => { event.preventDefault(); send() }}>
        <textarea rows={2} value={draft.message} placeholder="描述你想改什么…" aria-label="对话草稿" disabled={!session}
          onChange={event => {
            const message = event.target.value
            const textVersion = crypto.randomUUID()
            changeDraft(draft => ({ ...draft, message, textVersion }))
          }}/>
        <IconButton type="submit" label={draft.pending && !status?.sending ? '重试上次发送' : '发送消息'}
          disabled={!session || status?.sending || (!draft.pending && !draft.message.trim() && !draft.attachments.some(item => item.checked))}>
          <Send size={18}/></IconButton>
      </form>
      {status?.sending && <small className="compose-status" role="status">正在发送…</small>}
      {status?.error && <small className="compose-status error-text" role="alert">发送失败。{status.error}</small>}
      {draft.pending && !status?.sending && <small className="compose-status">可重试上次提交，之后的编辑仍保留在草稿。</small>}
    </div>
  </div>
}

export function History({ sessions, current, open }: {
  sessions: SessionReview[]; current?: string; open: (preview: Preview) => void
}) {
  return <div className="history">
    {sessions.flatMap(session => [...session.previews].reverse().map(preview =>
      <div className="history-item" key={preview.id}>
        <PreviewCard preview={preview} active={current === preview.id} onOpen={() => open(preview)}/>
        <details>
          <summary>{session.name} · {preview.cad_identity?.version ?? '历史预览'}</summary>
          <dl>
            <dt>预览 ID</dt><dd>{preview.id}</dd>
            <dt>Commit ID</dt><dd>未发布</dd>
            <dt>SemVer</dt><dd>未发布</dd>
          </dl>
        </details>
      </div>))}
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
