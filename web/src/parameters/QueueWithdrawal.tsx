import { useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react'
import { json, matchesAcceptance } from '../review/api'
import type { SessionAttempt, SessionEvent, SessionReview, SessionState } from '../review/api'
import { previewName } from '../review/names'
import { membersPath, readFrozen } from '../review/projectDirectory'
import type { Member } from '../review/projectDirectory'
import { draftKey, lockSubmission, ownsSubmission, protectSubmission, readRecords, submissionClaims } from './draftStorage'
import { matchesBuild } from './useParameterWorkspace'
import type { ParameterDraft } from './useParameterWorkspace'

export function queued(status: SessionState, attempt: SessionAttempt) {
  return status.id === attempt.session_id && status.state === 'running' && attempt.state === 'running' &&
    status.current_attempt_id === attempt.id && Number.isSafeInteger(attempt.input_revision) &&
    status.input_revision === attempt.input_revision && status.worker_job?.phase === 'queued' &&
    status.worker_job.can_stop === true && attempt.worker_job?.phase === 'queued' && attempt.worker_job.can_stop === true
}

function subscribe(changed: () => void) {
  const storage = (event: StorageEvent) => { if (!event.key || event.key === draftKey) changed() }
  window.addEventListener('storage', storage)
  window.addEventListener(draftKey, changed)
  return () => {
    window.removeEventListener('storage', storage)
    window.removeEventListener(draftKey, changed)
  }
}

// The draft must carry the original request and the actual acceptance. A
// matching dimension, the latest preview or the current job alone is useless.
function evidence(session: SessionReview, attempt: SessionAttempt) {
  const id = attempt.submission_id
  if (!id || !session.projectId || attempt.session_id !== session.id || !queued(session.status, attempt) ||
      attempt.parameter_edit?.result_preview_id !== null) return
  const rows = Object.entries(readRecords<ParameterDraft>(draftKey)).filter(([, d]) =>
    d?.build?.id === attempt.id || d?.build?.submissionId === id)
  if (rows.length !== 1) return
  const [key, draft] = rows[0]
  const build = draft.build
  const source = build?.source
  if (!build?.parameter || source?.kind !== 'archive' || source.draftId !== key || draft.id !== key ||
      !draft.originalValues || !Number.isFinite(draft.originalValues[build.parameter.parameter_id]) ||
      !source.origin || source.origin !== draft.sourcePreviewId || draft.sessionId !== session.id ||
      source.source_project_id !== session.projectId || source.source_session_id !== session.id ||
      source.preview_id !== draft.previewId || draft.previewId !== build.base ||
      !matchesBuild(attempt, session.id, build) || !build.requestSha256 || !/^[0-9a-f]{64}$/.test(build.requestSha256)) return
  const preview = session.previews.find(p => p.id === build.base)
  if (!preview || preview.session_id !== session.id || preview.binding_status !== 'bound' ||
      !preview.source_commit_id || preview.source_commit_id !== source.source_commit_id ||
      !preview.snapshot?.manifest_sha256 || preview.snapshot.manifest_sha256 !== source.manifest_sha256) return
  const event = session.events.find(e => e.id === build.acceptanceEventId)
  if (!event) return
  for (const row of [event, attempt.acceptance_event]) {
    if (!matchesAcceptance(row, attempt) || row.kind !== 'attempt_started' || row.payload.message_id !== undefined ||
        row.payload.previous_attempt_id !== undefined || row.payload.submission_id !== id ||
        row.payload.request_sha256 !== build.requestSha256) return
  }
  return { source, preview, eventId: event.id, key: JSON.stringify(build) }
}

type Evidence = NonNullable<ReturnType<typeof evidence>>

// Re-read the frozen source, acceptance and both live job views on each
// explicit step. The stop endpoint arbitrates a Worker reservation after GET.
async function verify(session: SessionReview, attempt: SessionAttempt, saved: Evidence, lifetime: AbortSignal) {
  if (!session.projectId) return false
  const signal = AbortSignal.any([lifetime, AbortSignal.timeout(8000)])
  const sid = encodeURIComponent(session.id)
  const path = `/v1/sessions/${sid}`
  const [member, preview, events, status, current] = await Promise.all([
    json<Member>(`${membersPath(session.projectId)}/${sid}`, signal),
    readFrozen(saved.source, signal),
    json<SessionEvent[]>(`${path}/events?after=${saved.eventId - 1}`, signal),
    json<SessionState>(path, signal),
    json<SessionAttempt>(`/v1/attempts/${encodeURIComponent(attempt.id)}`, signal),
  ])
  return !signal.aborted && member.project_id === session.projectId && member.session_id === session.id &&
    current.id === attempt.id && evidence({ ...session, status, events, previews: [preview] }, current)?.key === saved.key
}

type Props = { session: SessionReview; attempt: SessionAttempt; pending: boolean; stop: () => void; refresh: () => void }

export function QueueWithdrawal(props: Props) {
  const { session, attempt } = props
  const owner = ownsSubmission(attempt)
  const saved = useSyncExternalStore(subscribe, () => owner ? undefined : evidence(session, attempt)?.key)
  if (!attempt.submission_id || (!owner && (!saved || !navigator.locks || submissionClaims(session.id).length))) return null
  return <Withdrawal key={saved ?? attempt.submission_id} {...props} owner={owner} submission={attempt.submission_id}/>
}

function Withdrawal({ session, attempt, pending, stop, refresh, owner, submission }: Props & {
  owner: boolean; submission: string
}) {
  const [control, setControl] = useState<AbortController>()
  const [checking, setChecking] = useState(false)
  const [error, setError] = useState('')
  const lifetime = useRef<AbortController>(undefined)
  useLayoutEffect(() => {
    const controller = new AbortController()
    lifetime.current = controller
    if (owner) void protectSubmission(submission).then(ok => {
      if (ok && !controller.signal.aborted) setControl(controller)
    })
    return () => controller.abort()
  }, [owner, submission])
  const saved = !owner && evidence(session, attempt)

  async function act() {
    const signal = lifetime.current?.signal
    if (!signal || signal.aborted || pending || checking) return
    if (owner) {
      if (control && ownsSubmission(attempt)) stop()
      return
    }
    if (!saved || submissionClaims(session.id).length) return
    setChecking(true)
    setError('')
    try {
      if (!await verify(session, attempt, saved, signal) || submissionClaims(session.id).length) throw new Error()
      if (signal.aborted) return
      if (control) return stop()
      const lease = new AbortController()
      if (await lockSubmission(submission, AbortSignal.any([signal, lease.signal]))) {
        if (!signal.aborted) setControl(lease)
      } else if (!signal.aborted) {
        setError('另一个标签页正在控制此任务。请回到该标签页取消排队。')
      }
    } catch {
      if (!signal.aborted) {
        control?.abort()
        setControl(undefined)
        setError('无法核对原排队任务，请刷新后重试。')
        refresh()
      }
    } finally {
      if (!signal.aborted) setChecking(false)
    }
  }

  if (owner ? !control : !saved) return null
  const field = attempt.parameter_edit!
  const label = field.parameter_id === 'side_mm' ? '边长' : field.parameter_id === 'thickness_mm' ? '厚度'
    : field.parameter_id === 'hole_diameter_mm' ? '孔径' : undefined
  return <>
    {saved && <>
      <span>{previewName(saved.preview)}{label && ` → ${label} ${field.value} mm`}</span>
      <span>请求 {submission.slice(0, 8)}</span>
    </>}
    <button type="button" className="sample-section-button" disabled={checking || pending} onClick={act}>
      {pending ? '正在取消…' : checking ? '正在核对…' : control ? '取消排队' : '恢复排队控制'}
    </button>
    {error && <small role="alert" className="error-text">{error}</small>}
  </>
}
