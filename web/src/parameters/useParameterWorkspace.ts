import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { writeError, matchesAcceptance, RequestError } from '../review/api'
import type { Preview, SessionAttempt, SessionReview, SessionState } from '../review/api'
import { usePreference } from '../workbench/preferences'
import { parseParameter, readParameterAttempt, readParameterSession, submitParameter } from './api'
import type { Parameter } from './api'

interface TrackedBuild {
  id: string
  revision: number
  token: string
  base: string
  parameter: { parameter_id: string; value: number }
  acceptanceEventId?: number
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
  phase: 'waiting' | 'sending' | 'accepted' | 'invalid' | 'error' | 'held'
  error?: string
}

type SavedInput = Pick<ParameterInput, 'parameterId' | 'text'> & { invalid?: string; unchanged?: boolean }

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

function matches(attempt: SessionAttempt, sessionId: string, build: TrackedBuild) {
  // A conversation can win the same revision with the exact same edit while
  // a manual POST is lost. Its attempt belongs to the message, never a draft.
  return !attempt.source_dialogue && !attempt.sample_recess_edit &&
    attempt.session_id === sessionId && attempt.id === build.id && attempt.input_revision === build.revision &&
    attempt.base_preview_id === build.base && attempt.parameter_edit?.parameter_id === build.parameter.parameter_id &&
    attempt.parameter_edit?.value === build.parameter.value
}

function resumeBinding(session: SessionReview, draft: ParameterDraft, initial: TrackedBuild) {
  let build = initial
  for (const event of session.events) {
    if (event.kind !== 'attempt_resumed' || event.payload.previous_attempt_id !== build.id) continue
    const attempt = session.attempts[event.attempt_id]
    if (!attempt) continue
    const resumed = { ...build, id: attempt.id, revision: build.revision + 1, acceptanceEventId: event.id }
    if (matches(attempt, draft.sessionId, resumed)) build = resumed
  }
  return build
}

export function useParameterWorkspace(sessions: SessionReview[], refresh: () => void, focused: string | null) {
  const [drafts, setDrafts] = usePreference<Record<string, ParameterDraft>>('parameter-drafts-v1', {})
  const { groups, numbers } = useMemo(() => indexDrafts(drafts), [drafts])
  // Only rejected/unsent text is restorable. Never persist a timer or restart
  // a submission on reload. A build with a receipt is tracked in drafts.
  const [unapplied, saveUnapplied] = usePreference<Record<string, SavedInput>>('parameter-rejected-v1', {})
  const [inputs, setInputs] = useState<Record<string, ParameterInput>>(() => Object.fromEntries(
    Object.entries(unapplied).map(([id, { text, parameterId, invalid, unchanged }]) => [id, {
      text, parameterId, phase: unchanged ? 'held' : invalid ? 'invalid' : 'error', due: 0, token: crypto.randomUUID(),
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
    draftsRef.current = { ...draftsRef.current, [draft.id]: draft }
    setDrafts(draftsRef.current)
  }

  function writeInput(id: string, input?: ParameterInput) {
    const next = { ...inputsRef.current }
    if (input) next[id] = input
    else delete next[id]
    inputsRef.current = next
    setInputs(next)
    saveUnapplied(saved => {
      if (input && input.phase !== 'accepted') {
        return { ...saved, [id]: { text: input.text, parameterId: input.parameterId,
          unchanged: input.phase === 'held' || undefined,
          invalid: input.phase === 'invalid' ? input.error : undefined } }
      }
      if (!saved[id]) return saved
      const copy = { ...saved }
      delete copy[id]
      return copy
    })
  }

  useEffect(() => {
    for (const draft of Object.values(draftsRef.current)) {
      const initial = draft.build
      const session = sessions.find(item => item.id === draft.sessionId)
      if (!initial || !session || writes.current.get(draft.sessionId) === draft.id) continue
      const build = resumeBinding(session, draft, initial)
      const attempt = session.attempts[build.id]
      if (!attempt || !matches(attempt, draft.sessionId, build)) continue

      const input = inputsRef.current[draft.id]
      const selected = input ? input.token === build.token : !draft.held
      if (attempt.state === 'running') {
        if (build !== initial) writeDraft({ ...draft, build })
        continue
      }
      // A poll can straddle the transaction that resumes a worker. Wait for
      // the corresponding event before deciding that the job was displaced.
      if (attempt.state === 'superseded' &&
          (session.status.input_revision <= build.revision ||
            !session.events.some(event => event.attempt_id === session.status.current_attempt_id))) continue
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
  }, [sessions, drafts])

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
    return draftsRef.current[first] ? `parameters-new-${crypto.randomUUID()}` : first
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

  function mark(id: string, input: ParameterInput, phase: ParameterInput['phase'], error?: string) {
    if (inputsRef.current[id]?.token === input.token) writeInput(id, { ...input, phase, error })
  }

  async function flush(id: string) {
    const input = inputsRef.current[id]
    const original = draftsRef.current[id]
    if (!input || input.phase !== 'waiting' || input.value === undefined || input.due > Date.now() ||
        !original || writes.current.has(original.sessionId)) return
    const owner = project.current.find(item => item.id === original.sessionId)
    if (!owner) return
    writes.current.set(original.sessionId, id)
    try {
      const state = await readParameterSession(original.sessionId)
      // Focus can change during the read, even if the user then comes back.
      if (inputsRef.current[id] !== input) return
      mark(id, input, 'sending')
      const draft = draftsRef.current[id]
      const session = project.current.find(session => session.id === draft.sessionId)
      if (!session) throw new Error('已切换会话，输入未提交。请核对版本后重试。')
      const tracked = draft.build && session ? resumeBinding(session, draft, draft.build) : draft.build
      const running = state.state === 'running'
      if (running && (!tracked || tracked.id !== state.current_attempt_id || tracked.revision !== state.input_revision)) {
        throw new Error('此会话正在处理另一项工作，结束后可重试')
      }
      const parameter = { parameter_id: input.parameterId, value: input.value }
      if (running && tracked?.parameter.parameter_id === parameter.parameter_id && tracked.parameter.value === parameter.value) {
        writeDraft({ ...draft, build: { ...tracked, token: input.token }, held: undefined })
        mark(id, input, 'accepted')
        return
      }
      let base = running ? tracked!.base : draft.previewId
      let expected = state.input_revision + 1
      let result: SessionAttempt
      try {
        result = await sendChecked(draft.sessionId, state, base, parameter)
      } catch (error) {
        if (!running || !(error instanceof RequestError) ||
            !['stale_attempt', 'agent_not_managed', 'revision_conflict'].includes(error.code)) throw error
        // Completion can win the same transaction race as a correction.
        const settled = await readParameterSession(draft.sessionId)
        if (inputsRef.current[id]?.token !== input.token) return
        if (settled.state !== 'idle' || settled.input_revision !== state.input_revision ||
            settled.current_attempt_id !== state.current_attempt_id) throw error
        if (!project.current.some(item => item.id === draft.sessionId)) throw error
        base = draftsRef.current[id].previewId
        expected = settled.input_revision + 1
        result = await sendChecked(draft.sessionId, settled, base, parameter)
      }
      const acceptance = result.acceptance_event
      const build = { id: result.id, revision: expected, token: input.token, base, parameter,
        acceptanceEventId: acceptance?.id }
      if (!matches(result, draft.sessionId, build) || (acceptance && !matchesAcceptance(acceptance, result))) {
        throw new Error('重建回执与参数请求不匹配')
      }
      writeDraft({ ...draftsRef.current[id], build, held: inputsRef.current[id]?.token !== input.token })
      mark(id, input, 'accepted')
    } catch (error) {
      mark(id, input, 'error', await writeError(error, owner.projectId))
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
    const input: ParameterInput = { ...parsed, due, text, token: crypto.randomUUID(), parameterId: parameter.id,
      phase: parsed.error ? 'invalid' : stays ? 'held' : 'waiting' }
    writeInput(id, input)
    if (input.phase !== 'waiting') return
    if (immediate) void flush(id)
    else timers.current.set(id, window.setTimeout(() => { timers.current.delete(id); void flush(id) }, 440))
  }

  return { drafts, inputs, choices, numbers, newId, open, change }
}

async function sendChecked(sessionId: string, state: SessionState, base: string, parameter: TrackedBuild['parameter']) {
  try {
    return await submitParameter(sessionId, state, base, parameter)
  } catch (error) {
    if (error instanceof RequestError && (error.status ?? 0) < 500) throw error
    // A lost reply may already have started a job. Bind the exact next revision
    // if it matches, otherwise leave the input available for an explicit retry.
    const next = await readParameterSession(sessionId).catch(() => undefined)
    if (next?.current_attempt_id && next.input_revision === state.input_revision + 1) {
      const attempt = await readParameterAttempt(next.current_attempt_id).catch(() => undefined)
      if (attempt && matches(attempt, sessionId, {
        id: next.current_attempt_id, revision: next.input_revision, token: '', base, parameter,
      })) return attempt
      if (attempt) throw new Error('当前任务与草稿回执不符。输入已保留，请核对版本后重试。')
    }
    throw error
  }
}
