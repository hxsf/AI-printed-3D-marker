import { useRef, useState } from 'react'
import { ChevronDown, GitCompare, Layers2, Printer } from 'lucide-react'
import { assetUrl, errorMessage, json } from './api'
import type { Preview, SessionAttempt, SessionEvent, SessionReview } from './api'
import { OperationLog, PreviewCard } from './ConversationCards'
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
    case 'running':
      if (attempt.sample_recess_edit?.archived_preview_id) return '已归档 · 补充剖面中'
      if (events.some(event => event.payload.stage === 'cad_build')) return '正在构建'
      return events.some(event => event.payload.stage) ? '正在准备' : '已接收 · 启动中'
  }
}

export function SampleRecessEdit({ session, message, attachment, density, previewId, open, openSection, openDiff, prepareSlice, refresh, readError, materials, openMaterial }: {
  materials: Materials; openMaterial: OpenMaterialSection
  session: SessionReview; message: Message; attachment: Attachment; density: Density; previewId?: string
  open: (preview: Preview) => void; openSection: (preview: Preview) => void; openDiff: (preview: Preview) => void; prepareSlice?: (preview: Preview) => void; refresh: () => void; readError?: string
}) {
  const { status, previews } = session
  const [accepted, setAccepted] = useState<SessionAttempt>()
  const awaitingHistory = accepted && accepted.session_id === session.id &&
    (accepted.input_revision > status.input_revision ||
      (accepted.id === status.current_attempt_id && status.state === 'running' && !session.attempts[accepted.id]))
  const local = awaitingHistory ? accepted : undefined
  const currentId = local?.id ?? status.current_attempt_id
  const revision = local?.input_revision ?? status.input_revision
  const attempts = Object.values({ ...session.attempts, ...(local && { [local.id]: local }) })
    .filter(attempt => attempt.sample_recess_edit?.message_id === message.id &&
      attempt.sample_recess_edit.attachment_id === attachment.id)
    .sort((a, b) => a.input_revision - b.input_revision)
  const active = attempts.find(attempt => attempt.id === currentId && attempt.state === 'running')
  const activeDepth = active?.sample_recess_edit?.depth_mm
  const defaultDepth = activeDepth ?? attempts.at(-1)?.sample_recess_edit?.depth_mm ?? 2.1
  const [depth, setDepth] = useState<string>()
  const [pending, setPending] = useState(false)
  const [error, setError] = useState<string>()
  const inFlight = useRef(false)
  const number = Number(depth ?? defaultDepth)
  const invalid = !(number > 0 && number < 6) || number === 1.8 || number === activeDepth

  async function submit() {
    if (inFlight.current || invalid || (status.state === 'running' && !active)) return
    inFlight.current = true
    setPending(true)
    setError(undefined)
    try {
      const receipt = active
        ? await json<SessionAttempt>(`/v1/attempts/${active.id}/correct-sample-recess`, undefined,
          { input_revision: active.input_revision, depth_mm: number })
        : await json<SessionAttempt>(`/v1/sessions/${session.id}/sample-recess-edits`, undefined,
          { expected_input_revision: revision, message_id: message.id, attachment_id: attachment.id, depth_mm: number })
      const event = receipt.acceptance_event
      if (event && event.attempt_id === receipt.id && event.payload.input_revision === receipt.input_revision) {
        setAccepted(receipt)
      }
      setDepth(undefined)
    } catch (error) {
      setError(errorMessage(error))
    } finally {
      inFlight.current = false
      setPending(false)
      refresh()
    }
  }

  return <details className="sample-edit" open={attempts.length > 0 || undefined}>
    <summary><ChevronDown size={14}/>样件演示 · 修改孔深</summary>
    <div className="sample-edit-body">
      {status.scripted_replay && <small>本地脚本回放 · 未接入真实 LLM</small>}
      {attempts.map(attempt => {
        const events = session.events.filter(event => event.attempt_id === attempt.id)
        const candidate = previews.find(preview => preview.attempt_id === attempt.id)
        const receipt = events.find(event => ['attempt_started', 'attempt_corrected', 'attempt_resumed'].includes(event.kind)) ??
          (accepted?.id === attempt.id ? accepted.acceptance_event : undefined)
        const label = attempt.state === 'running' && attempt.input_revision < revision
          ? '已被接替' : attemptStatus(attempt, events)
        const dialogue = attempt.sample_recess_edit?.scripted_replay
          ? events.filter(event => event.payload.stage && event.payload.message)
          : []
        return <div className="sample-edit-attempt" key={attempt.id}>
          <div className="sample-edit-state" role={attempt.id === currentId ? 'status' : undefined} data-acceptance-event-id={receipt?.id}>
            <strong>{attempt.sample_recess_edit?.depth_mm} mm</strong><span>{label}</span>
          </div>
          {dialogue.length > 0 && <div aria-live="polite">
            {dialogue.map(event => <p key={event.id} className="conversation-reply">{event.payload.message}</p>)}
          </div>}
          <OperationLog events={events.filter(event => !dialogue.includes(event) && (density === 'detail' || event !== receipt))} density={density} summary={label}/>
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
            {prepareSlice && (attempt.state === 'completed' || attempts.some(item =>
              item.state === 'completed' && item.sample_recess_edit?.archived_preview_id === candidate.id)) && <button type="button" className="sample-section-button"
              onClick={() => prepareSlice(candidate)}><Printer size={14}/>准备此版本切片</button>}
          </>}
        </div>
      })}
      <form className="sample-edit-controls" onSubmit={event => { event.preventDefault(); void submit() }}>
        <label>孔深（mm）
          <input type="number" step="any" min="0" max="6" required
            value={depth ?? defaultDepth}
            onFocus={event => event.target.select()}
            onChange={event => setDepth(event.target.value)}/>
        </label>
        <button type="submit" disabled={pending || invalid || Boolean(readError) || (status.state === 'running' && !active)}>
          {active ? '提交纠偏' : '构建候选'}
        </button>
      </form>
      <small>范围 0–6 mm，不含端点与原孔深 1.8 mm</small>
      {pending && <small role="status">等待 API 确认…</small>}
      {error && <small className="error-text" role="alert">{error}</small>}
    </div>
  </details>
}
