import { useRef, useState } from 'react'
import { ChevronDown, GitCompare, Layers2, Printer } from 'lucide-react'
import { assetUrl, writeError, json, matchesAcceptance, RequestError } from './api'
import type { Preview, SessionAttempt, SessionEvent, SessionReview } from './api'
import { AgentReplies, OperationLog, PreviewCard } from './ConversationCards'
import type { Density } from './ConversationCards'
import type { Attachment, Message } from './conversation'
import { diffReport } from './geometricDiff'
import type { Materials, OpenMaterialSection } from './previewMaterials'

export function isSampleWall(attachment: Attachment, previews: Preview[]) {
  if (attachment.source.kind !== 'annotation') return false
  const reference = attachment.source.annotation.reference
  return reference.kind === 'face' && reference.preview_id === attachment.preview_id &&
    previews.some(preview => preview.id === attachment.preview_id && preview.sample_recess_wall === reference.entity_id)
}

function attemptStatus(attempt: SessionAttempt, events: SessionEvent[]) {
  switch (attempt.state) {
    case 'superseded': return '已被接替'
    case 'failed': return '构建失败'
    case 'completed': return '已归档'
    case 'awaiting_input': return '等待补答'
    case 'running': return attempt.sample_recess_edit?.archived_preview_id ? '已归档 · 补充剖面中' : events.some(event => event.payload.stage === 'cad_build') ? '正在构建' : '已接收 · 启动中'
  }
}

export function SampleRecessEdit({ session, message, attachment, density, previewId, open, openSection, openDiff, prepareSlice, refresh, readError, materials, openMaterial, answer }: {
  materials: Materials; openMaterial: OpenMaterialSection
  session: SessionReview; message: Message; attachment: Attachment; density: Density; previewId?: string
  open: (preview: Preview) => void; openSection: (preview: Preview) => void; openDiff: (preview: Preview) => void; prepareSlice?: (preview: Preview) => void; refresh: () => void; answer: () => void; readError?: string
}) {
  const { status, previews } = session
  const [receipts, setReceipts] = useState<SessionAttempt[]>([])
  const unpolled = receipts.filter(item => item.session_id === session.id &&
    (item.input_revision > status.input_revision ||
      (item.id === status.current_attempt_id && status.state === 'running' && !session.attempts[item.id])))
  const newest = unpolled.at(-1)
  const revision = newest?.input_revision ?? status.input_revision
  const currentId = newest?.id ?? status.current_attempt_id
  const attempts = Object.values({ ...Object.fromEntries(unpolled.map(item => [item.id, item])), ...session.attempts })
    .filter(attempt => attempt.sample_recess_edit?.message_id === message.id &&
      attempt.sample_recess_edit.attachment_id === attachment.id)
    .sort((a, b) => a.input_revision - b.input_revision)
  const related = attempts.find(attempt => attempt.id === currentId && attempt.state === 'running')
  const current = session.attempts[currentId ?? '']
  const active = related ?? (status.scripted_replay && current?.state === 'running' &&
    current.sample_recess_edit?.scripted_replay && current.base_preview_id === attachment.preview_id &&
    current.sample_recess_edit.message_id < message.id ? current : undefined)
  const activeDepth = active?.sample_recess_edit?.depth_mm
  const defaultDepth = activeDepth ?? attempts.at(-1)?.sample_recess_edit?.depth_mm ?? 2.1
  const [depth, setDepth] = useState<string>()
  const [pending, setPending] = useState(false)
  const [error, setError] = useState<string>()
  const inFlight = useRef(false)
  const textMode = Boolean(status.scripted_replay && !depth)
  const number = textMode ? null : Number(depth ?? defaultDepth)
  const currentEdit = current?.sample_recess_edit
  const question = current?.state === 'awaiting_input' && current.input_revision === revision &&
    current.base_preview_id === attachment.preview_id && currentEdit?.attachment_id === attachment.id &&
    currentEdit.clarification ? currentEdit : undefined
  const answering = Boolean(question && question.message_id < message.id && textMode)
  const invalid = number === null ? !message.text.trim() || Boolean(active?.sample_recess_edit?.message_id === message.id ||
      (question && question.message_id >= message.id))
    : !(number > 0 && number < 6) || number === 1.8 || number === activeDepth

  async function submit() {
    if (inFlight.current || invalid || (status.state === 'running' && !active)) return
    inFlight.current = true
    setPending(true)
    setError(undefined)
    try {
      const receipt = active
        ? await json<SessionAttempt>(`/v1/attempts/${active.id}/correct-sample-recess`, undefined,
          { input_revision: active.input_revision, depth_mm: number,
            ...(active.sample_recess_edit?.message_id !== message.id ? { source: { message_id: message.id, attachment_id: attachment.id } } : {}) })
        : await json<SessionAttempt>(`/v1/sessions/${session.id}/sample-recess-edits`, undefined,
          { expected_input_revision: revision, message_id: message.id, attachment_id: attachment.id, depth_mm: number })
      if (receipt.session_id !== session.id || receipt.base_preview_id !== attachment.preview_id ||
          receipt.input_revision !== revision + 1 || receipt.sample_recess_edit?.message_id !== message.id ||
          receipt.sample_recess_edit.attachment_id !== attachment.id || receipt.sample_recess_edit.depth_mm !== number ||
          (answering && receipt.sample_recess_edit.clarification_of !== currentId) ||
          !matchesAcceptance(receipt.acceptance_event, receipt)) {
        throw new Error('CAD 接收回执与本次请求不匹配')
      }
      setReceipts([...unpolled, receipt])
      setDepth(undefined)
    } catch (error) {
      setError(answering && error instanceof RequestError && error.status === 409 && error.code === 'agent_busy'
        ? '补答已保存。Agent 正忙，稍后再点「提交补答」。'
        : await writeError(error, session.projectId))
    } finally {
      inFlight.current = false
      setPending(false)
      refresh()
    }
  }

  return <div className="sample-edit">
    {attempts.map(attempt => {
      const events = session.events.filter(event => event.attempt_id === attempt.id)
      const candidate = previews.find(preview => preview.attempt_id === attempt.id)
      const acceptance = events.find(event => matchesAcceptance(event, attempt)) ??
        receipts.find(receipt => receipt.id === attempt.id)?.acceptance_event
      const label = attempt.state === 'running' && attempt.input_revision < revision
        ? '已被接替' : attemptStatus(attempt, events)
      return <div className="sample-edit-attempt" key={attempt.id}>
        {attempt.sample_recess_edit?.scripted_replay && <small>本地脚本回放 · 未接入真实 LLM</small>}
        <div className="sample-edit-state" role={attempt.id === currentId ? 'status' : undefined} data-acceptance-event-id={acceptance?.id}>
          <strong>{attempt.sample_recess_edit?.depth_mm == null ? "按消息执行" : `${attempt.sample_recess_edit.depth_mm} mm`}</strong><span>{label}</span>
        </div>
        <AgentReplies events={events}/>
        {attempt.id === currentId && question?.message_id === message.id && events.some(event =>
          event.payload.stage === 'scripted_reply' && event.payload.message === question.clarification?.message) &&
          <button type="button" className="sample-section-button" onClick={answer}>补答</button>}
        <OperationLog events={events} density={density} summary="运行过程"/>
        {candidate && <>
          <PreviewCard preview={candidate} onOpen={() => open(candidate)}
            active={candidate.id === previewId}
            materials={materials.get(candidate.id)} openMaterial={openMaterial}
            caption={candidate.id === status.current_preview_id ? '当前候选' : '历史候选'}/>
          {assetUrl(candidate, diffReport) && <button type="button" className="sample-section-button"
            onClick={() => openDiff(candidate)}><GitCompare size={14}/>审查变更</button>}
          <button type="button" className="sample-section-button" onClick={() => openSection(candidate)}>
            <Layers2 size={14}/>打开孔位精确剖面
          </button>
          {prepareSlice && attempt.state === 'completed' && <button type="button" className="sample-section-button"
            onClick={() => prepareSlice(candidate)}><Printer size={14}/>准备此版本切片</button>}
        </>}
      </div>
    })}
    <details className="sample-edit-command" open={attempts.length > 0 || answering || undefined}>
      <summary><ChevronDown size={14}/>样件演示 · 修改孔深</summary>
      <div className="sample-edit-body">
        <form className="sample-edit-controls" onSubmit={event => { event.preventDefault(); void submit() }}>
          <label>孔深（mm）
            <input type="number" step="any" min="0" max="6" required={!status.scripted_replay}
              value={depth ?? (status.scripted_replay ? "" : defaultDepth)}
              onFocus={event => event.target.select()}
              onChange={event => setDepth(event.target.value)}/>
          </label>
          <button type="submit" disabled={pending || invalid || Boolean(readError) || (status.state === 'running' && !active)}>
            {active ? '提交纠偏' : answering ? '提交补答' : '构建候选'}
          </button>
        </form>
        <small>{status.scripted_replay ? "留空按消息执行，例如「孔深改为 2.10 mm」" : "范围 0–6 mm，不含端点与原孔深 1.8 mm"}</small>
        {pending && <small role="status">等待 API 确认…</small>}
        {error && <small className="error-text" role="alert">{error}</small>}
      </div>
    </details>
  </div>
}
