import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { writeError, matchesAcceptance, RequestError } from '../review/api'
import type { Preview, SessionAttempt, SessionReview } from '../review/api'
import { draftKey, inputKey, ownsSubmission, protectSubmission, readRecords, releaseSubmission,
  rememberSubmission, saveRecord } from './draftStorage'
import { parseParameter, readParameterAttempt, readParameterSession, submitParameter } from './api'
import type { Parameter, ParameterRequest } from './api'

interface TrackedBuild {
  id: string
  revision: number
  token: string
  submissionId?: string
  base: string
  parameter: { parameter_id: string; value: number }
  acceptanceEventId?: number
  requestSha256?: string
  source?: ParameterRequest['source']
}

export interface ParameterDraft {
  id: string
  sessionId: string
  sourcePreviewId: string
  previewId: string
  originalValues: Record<string, number>
  build?: TrackedBuild
  held?: boolean
}

export interface ParameterInput {
  token: string
  parameterId: string
  text: string
  value?: number
  due: number
  pending?: ParameterRequest
  phase: 'waiting' | 'sending' | 'accepted' | 'invalid' | 'error' | 'held'
  error?: string
}

type SavedInput = Pick<ParameterInput, 'parameterId' | 'text' | 'pending'> & { invalid?: string; unchanged?: boolean }

// Reject incomplete local records before opening their editors. Leave the
// storage untouched so a damaged draft cannot erase another tab's evidence.
function storedDrafts() {
  const rows = Object.entries(readRecords<ParameterDraft>(draftKey))
  return Object.fromEntries(rows.filter(([id, draft]) => {
    if (draft?.id !== id || !draft.sessionId || !draft.sourcePreviewId || !draft.previewId || !draft.originalValues) return false
    const build = draft.build
    return !build || (build.id && build.parameter?.parameter_id && Number.isFinite(build.parameter.value))
  }))
}

function savedInput(input?: ParameterInput): SavedInput | undefined {
  if (!input || input.phase === 'accepted') return
  return { text: input.text, parameterId: input.parameterId, pending: input.pending,
    unchanged: input.phase === 'held' || undefined, invalid: input.phase === 'invalid' ? input.error : undefined }
}

export const draftId = (previewId: string) => `parameters-${previewId}`

export interface DraftChoice {
  draft: ParameterDraft
  preview?: Preview
  input?: ParameterInput
}

function indexDrafts(drafts: Record<string, ParameterDraft>) {
  const groups = new Map<string, ParameterDraft[]>()
  const numbers: Record<string, number> = {}
  for (const draft of Object.values(drafts)) {
    const key = `${draft.sessionId}/${draft.sourcePreviewId}`
    const group = groups.get(key) ?? []
    group.push(draft)
    numbers[draft.id] = group.length
    groups.set(key, group)
  }
  return { groups, numbers }
}

export function matchesBuild(attempt: SessionAttempt, sessionId: string, build: TrackedBuild) {
  // Never infer ownership from a revision and a matching target. Unkeyed
  // historical builds may only follow the attempt ID they already recorded.
  return Boolean(build.parameter) && !attempt.source_dialogue && !attempt.sample_recess_edit && attempt.submission_id === build.submissionId &&
    (!build.submissionId || (matchesAcceptance(attempt.acceptance_event, attempt) &&
      attempt.acceptance_event.id === build.acceptanceEventId && attempt.acceptance_event.payload.submission_id === build.submissionId)) &&
    attempt.session_id === sessionId && attempt.id === build.id && attempt.input_revision === build.revision &&
    attempt.base_preview_id === build.base && attempt.parameter_edit?.parameter_id === build.parameter.parameter_id &&
    attempt.parameter_edit?.value === build.parameter.value
}

function receipt(attempt: SessionAttempt, session: string, request: ParameterRequest, token: string) {
  const { submissionId, base, parameter, expectedRevision, previous } = request
  const event = attempt.acceptance_event
  const build = { id: attempt.id, revision: expectedRevision + 1, submissionId, token, base, parameter,
    acceptanceEventId: event?.id, requestSha256: event?.payload.request_sha256, source: request.source }
  if (submissionId && attempt.id && matchesBuild(attempt, session, build) &&
      event?.kind === (previous ? 'attempt_corrected' : 'attempt_started') &&
      event.payload.previous_attempt_id === previous) return build
}

function resumeBinding(session: SessionReview, draft: ParameterDraft, initial: TrackedBuild) {
  let build = initial
  for (const event of session.events) {
    if (event.kind !== 'attempt_resumed' || event.payload.previous_attempt_id !== build.id) continue
    const attempt = session.attempts[event.attempt_id]
    if (!attempt || event.payload.submission_id !== build.submissionId || !matchesAcceptance(event, attempt)) continue
    const resumed = { ...build, id: attempt.id, revision: build.revision + 1, acceptanceEventId: event.id }
    if (matchesBuild(attempt, draft.sessionId, resumed)) build = resumed
  }
  return build
}

function requestSource(session: SessionReview, draft: ParameterDraft): ParameterRequest['source'] {
  const base = session.previews.find(p => p.id === draft.previewId && p.session_id === draft.sessionId)
  if (!session.projectId || base?.binding_status !== 'bound' || !base.source_commit_id || !base.snapshot?.manifest_sha256) return
  return { kind: 'archive', draftId: draft.id, origin: draft.sourcePreviewId, source_project_id: session.projectId,
    source_session_id: session.id, preview_id: base.id, source_commit_id: base.source_commit_id,
    manifest_sha256: base.snapshot.manifest_sha256 }
}

export function useParameterWorkspace(sessions: SessionReview[], refresh: () => void, focused: string | null) {
  const [drafts, setDrafts] = useState(storedDrafts)
  const { groups, numbers } = useMemo(() => indexDrafts(drafts), [drafts])
  // Never restore a timer or POST on reload. Uncertain requests retain their
  // original identity so a GET can resolve them or an explicit retry can replay.
  const [inputs, setInputs] = useState<Record<string, ParameterInput>>(() => Object.fromEntries(
    Object.entries(readRecords<SavedInput>(inputKey))
      .filter(([, input]) => input && typeof input.text === 'string' && input.parameterId)
      .map(([id, { text, parameterId, invalid, unchanged, pending }]) => [id, {
        text, parameterId, pending, phase: unchanged ? 'held' : invalid ? 'invalid' : 'error', due: 0, token: crypto.randomUUID(),
        error: unchanged ? undefined : invalid ?? '上次输入尚未应用。请核对版本后重试。' }])))
  const draftsRef = useRef(drafts)
  const inputsRef = useRef(inputs)
  const timers = useRef(new Map<string, number>())
  // Serialize writes per session. Only the submitting draft must defer
  // processing receipts while its request is in flight.
  const writes = useRef(new Map<string, string>())
  const project = useRef(sessions)
  const reload = useRef(refresh)
  project.current = sessions
  reload.current = refresh

  function writeDraft(draft: ParameterDraft) {
    saveRecord(draftKey, draft.id, draftsRef.current[draft.id], draft)
    draftsRef.current = { ...draftsRef.current, [draft.id]: draft }
    setDrafts(draftsRef.current)
  }

  function writeInput(id: string, input?: ParameterInput) {
    const next = { ...inputsRef.current }
    saveRecord(inputKey, id, savedInput(next[id]), savedInput(input))
    if (input) next[id] = input
    else delete next[id]
    inputsRef.current = next
    setInputs(next)
  }

  useEffect(() => {
    for (const draft of Object.values(draftsRef.current)) {
      const initial = draft.build
      const session = sessions.find(item => item.id === draft.sessionId)
      if (!session || writes.current.get(draft.sessionId) === draft.id) continue
      const input = inputsRef.current[draft.id]
      if (input?.phase === 'error' && input.pending) {
        const pending = input.pending
        const candidate = Object.values(session.attempts).find(a => a.input_revision === pending.expectedRevision + 1)
        const accepted = candidate && receipt(candidate, draft.sessionId, pending, input.token)
        if (accepted && pending.base === draft.previewId) {
          writeDraft({ ...draft, build: accepted, held: undefined })
          mark(draft.id, input, 'accepted')
          continue
        }
      }
      if (!initial) continue
      const build = resumeBinding(session, draft, initial)
      const attempt = session.attempts[build.id]
      if (!attempt || !matchesBuild(attempt, draft.sessionId, build)) continue

      const selected = input ? input.token === build.token : !draft.held
      if (attempt.state === 'running') {
        if (attempt.submission_id && ownsSubmission(attempt)) void protectSubmission(attempt.submission_id)
        if (build !== initial) writeDraft({ ...draft, build })
        continue
      }
      // A poll can straddle the transaction that resumes a worker. Wait for
      // the corresponding event before deciding that the job was displaced.
      if (attempt.state === 'superseded' &&
          (session.status.input_revision <= build.revision ||
            !session.events.some(event => event.attempt_id === session.status.current_attempt_id))) continue
      if (build.submissionId) releaseSubmission(build.submissionId)
      if (attempt.state === 'completed' && selected) {
        const previewId = attempt.parameter_edit?.result_preview_id
        const next = session.previews.find(preview => preview.id === previewId)
        if (previewId && !next) continue
        if (next && next.session_id === draft.sessionId && next.attempt_id === build.id &&
            next.input_revision === build.revision && next.base_preview_id === build.base &&
            next.binding_status === 'bound') {
          writeDraft({ ...draft, previewId: next.id, build: undefined, held: undefined })
          writeInput(draft.id)
          continue
        }
      }
      writeDraft({ ...draft, build: undefined, held: undefined })
      if (selected) {
        // A queued withdrawal shares the failed attempt state, but never ran
        // CAD. Keep the last applied preview and discard only this input.
        if (attempt.state === 'failed' && attempt.worker_job?.phase === 'cancelled') {
          writeInput(draft.id)
          continue
        }
        const detail = attempt.state === 'failed' ? 'CAD 重建失败，已保留上次成功版本'
          : attempt.state === 'superseded' ? '本次重建已被接替，已保留上次成功版本'
            : '重建回执与归档不匹配，已保留上次成功版本'
        writeInput(draft.id, { token: build.token, parameterId: build.parameter.parameter_id,
          text: String(build.parameter.value), value: build.parameter.value, due: 0, phase: 'error', error: detail })
      }
    }
  }, [sessions, drafts, inputs])

  // Stop an unsent edit when leaving its draft. Moving between its model and
  // its own cuts keeps the same owner. Already submitted builds remain tracked.
  useLayoutEffect(() => {
    for (const [id, input] of Object.entries(inputsRef.current)) {
      if (input.phase !== 'waiting') continue
      const sameSession = sessions.some(s => s.id === draftsRef.current[id]?.sessionId)
      if (sameSession && id === focused) continue
      clearTimeout(timers.current.get(id))
      timers.current.delete(id)
      mark(id, input, 'error', `已切换${sameSession ? '草稿' : '会话'}，输入未提交。请核对版本后重试。`)
    }
  }, [sessions, focused])

  useEffect(() => () => { for (const timer of timers.current.values()) clearTimeout(timer) }, [])

  // Keep the original shortcut stable. Additional drafts need distinct IDs
  // even before either has a child. Cut IDs also include this prefix.
  function newId(preview: Preview) {
    const first = draftId(preview.id)
    return draftsRef.current[first] || readRecords(draftKey)[first] ? `parameters-new-${crypto.randomUUID()}` : first
  }

  function choices(preview?: Preview): DraftChoice[] {
    if (!preview) return []
    const session = sessions.find(item => item.id === preview.session_id)
    const group = groups.get(`${preview.session_id}/${preview.id}`) ?? []
    return group.map(draft => ({
      draft, input: inputs[draft.id],
      preview: session?.previews.find(item => item.id === draft.previewId && item.binding_status === 'bound'),
    }))
  }

  function open(id: string, preview: Preview, parameters: Parameter[]) {
    const existing = draftsRef.current[id]
    if (existing) return existing.id === id && existing.sourcePreviewId === preview.id &&
      existing.sessionId === preview.session_id ? existing : undefined
    const draft: ParameterDraft = { id, sessionId: preview.session_id, sourcePreviewId: preview.id, previewId: preview.id,
      originalValues: Object.fromEntries(parameters.map(parameter => [parameter.id, parameter.value])) }
    writeDraft(draft)
    return draft
  }

  function mark(id: string, input: ParameterInput, phase: ParameterInput['phase'], error?: string, pending?: ParameterRequest) {
    if (inputsRef.current[id]?.token === input.token) writeInput(id, { ...input, phase, error, pending })
  }

  async function flush(id: string) {
    const input = inputsRef.current[id]
    const original = draftsRef.current[id]
    if (!input || input.phase !== 'waiting' || input.value === undefined || input.due > Date.now() ||
        !original || writes.current.has(original.sessionId)) return
    const owner = project.current.find(item => item.id === original.sessionId)
    if (!owner) return
    writes.current.set(original.sessionId, id)
    let pending = input.pending
    try {
      const state = await readParameterSession(original.sessionId)
      // Focus can change during the read, even if the user then comes back.
      if (inputsRef.current[id] !== input) return
      const draft = draftsRef.current[id]
      const session = project.current.find(session => session.id === draft.sessionId)
      if (!session) throw new Error('已切换会话，输入未提交。请核对版本后重试。')
      const tracked = draft.build && resumeBinding(session, draft, draft.build)
      const running = !pending && state.state === 'running'
      if (running) {
        const active = tracked && tracked.id === state.current_attempt_id && tracked.revision === state.input_revision
          ? session.attempts[tracked.id] ?? await readParameterAttempt(tracked.id) : undefined
        if (inputsRef.current[id] !== input) return
        if (!tracked || !active || !matchesBuild(active, draft.sessionId, tracked) || !ownsSubmission(active) ||
            !active.submission_id || !await protectSubmission(active.submission_id)) {
          throw new Error('此会话正在处理另一项工作，结束后可重试')
        }
        if (inputsRef.current[id] !== input) return
      }
      const parameter = { parameter_id: input.parameterId, value: input.value }
      if (running && tracked?.parameter.parameter_id === parameter.parameter_id && tracked.parameter.value === parameter.value) {
        writeDraft({ ...draft, build: { ...tracked, token: input.token }, held: undefined })
        mark(id, input, 'accepted')
        return
      }
      pending ??= { submissionId: input.token, expectedRevision: state.input_revision, parameter, source: requestSource(session, draft),
        base: running ? tracked!.base : draft.previewId, previous: running ? tracked!.id : undefined }
      mark(id, input, 'sending', undefined, pending)
      if (!input.pending) rememberSubmission(draft.sessionId, pending.submissionId, running ? tracked?.submissionId : undefined)
      let build: TrackedBuild
      try {
        build = await sendChecked(draft.sessionId, pending, input.token)
      } catch (error) {
        if (!running || !(error instanceof RequestError) ||
            !['stale_attempt', 'agent_not_managed', 'revision_conflict'].includes(error.code)) throw error
        // Completion can win the same transaction race as a correction.
        const settled = await readParameterSession(draft.sessionId)
        if (inputsRef.current[id]?.token !== input.token) return
        if (settled.state !== 'idle' || settled.input_revision !== state.input_revision ||
            settled.current_attempt_id !== state.current_attempt_id) throw error
        if (!project.current.some(item => item.id === draft.sessionId)) throw error
        pending = { submissionId: crypto.randomUUID(), expectedRevision: settled.input_revision, source: requestSource(session, draftsRef.current[id]),
          base: draftsRef.current[id].previewId, parameter }
        mark(id, input, 'sending', undefined, pending)
        rememberSubmission(draft.sessionId, pending.submissionId)
        build = await sendChecked(draft.sessionId, pending, input.token)
      }
      rememberSubmission(draft.sessionId, pending.submissionId)
      writeDraft({ ...draftsRef.current[id], build, held: inputsRef.current[id]?.token !== input.token })
      mark(id, input, 'accepted')
    } catch (error) {
      const rejected = error instanceof RequestError && (error.status ?? 0) < 500 && error.code !== 'project_busy'
      mark(id, input, 'error', await writeError(error, owner.projectId), rejected ? undefined : pending)
    } finally {
      writes.current.delete(original.sessionId)
      reload.current()
      for (const other of Object.values(draftsRef.current)) {
        const next = inputsRef.current[other.id]
        if (other.sessionId === original.sessionId && next?.phase === 'waiting' && next.due <= Date.now()) {
          void flush(other.id)
        }
      }
    }
  }

  function change(id: string, parameter: Parameter, text: string, immediate = false) {
    clearTimeout(timers.current.get(id))
    const parsed = parseParameter(text, parameter)
    const draft = draftsRef.current[id]
    if (draft.build && !draft.held) writeDraft({ ...draft, held: true })
    const due = Date.now() + (immediate ? 0 : 440)
    const stays = parsed.value === parameter.value
    const previous = inputsRef.current[id]
    const pending = immediate && previous?.phase === 'error' && previous.parameterId === parameter.id &&
      previous.text === text && previous.pending?.base === draft.previewId ? previous.pending : undefined
    const input: ParameterInput = { ...parsed, due, text, token: crypto.randomUUID(), parameterId: parameter.id, pending,
      phase: parsed.error ? 'invalid' : stays ? 'held' : 'waiting' }
    writeInput(id, input)
    if (input.phase !== 'waiting') return
    if (immediate) void flush(id)
    else timers.current.set(id, window.setTimeout(() => { timers.current.delete(id); void flush(id) }, 440))
  }

  return { drafts, inputs, choices, numbers, newId, open, change }
}

async function sendChecked(sessionId: string, request: ParameterRequest, token: string) {
  let result: SessionAttempt
  try {
    result = await submitParameter(sessionId, request)
  } catch (error) {
    if (error instanceof RequestError && (error.status ?? 0) < 500) throw error
    // A lost reply may already have started a job. Never repeat a POST here.
    const next = await readParameterSession(sessionId).catch(() => undefined)
    if (next?.current_attempt_id && next.input_revision === request.expectedRevision + 1) {
      const attempt = await readParameterAttempt(next.current_attempt_id).catch(() => undefined)
      const build = attempt && attempt.id === next.current_attempt_id && receipt(attempt, sessionId, request, token)
      if (build) return build
      if (attempt) throw new RequestError('receipt_mismatch', '当前任务与草稿回执不符。输入已保留，请核对版本后重试。')
    }
    throw error
  }
  const build = receipt(result, sessionId, request, token)
  if (!build) throw new Error('重建回执与参数请求不匹配')
  return build
}
