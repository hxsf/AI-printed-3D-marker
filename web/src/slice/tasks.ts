import { json } from '../review/api'
import type { SessionSource } from '../review/api'
import { readSliceHistory } from './api'

interface TaskRow {
  project_id: string | null
  session_id: string
  preview_id: string
  input_revision: number
  slice_id: string
  state: 'running' | 'failed' | 'ready'
  failure_code: string | null
}

export interface SliceTask {
  sliceId: string
  previewId: string
  sessionId: string
  state: TaskRow['state']
  revision?: number
  interrupted?: boolean
}

const uuid = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/
const mismatch = '切片任务与会话或版本不一致'

function path(session: SessionSource, suffix: string, query: URLSearchParams) {
  if (session.projectId) query.set('project_id', session.projectId)
  return `/v1/sessions/${encodeURIComponent(session.id)}/slice-jobs${suffix}` + (query.size ? '?' + query : '')
}

function decode(row: TaskRow, session: SessionSource): SliceTask {
  if (row?.session_id !== session.id || row.project_id !== (session.projectId ?? null) ||
    typeof row.slice_id !== 'string' || !uuid.test(row.slice_id) ||
    typeof row.preview_id !== 'string' || !uuid.test(row.preview_id) ||
    !Number.isSafeInteger(row.input_revision) || row.input_revision < 0 ||
    !['running', 'failed', 'ready'].includes(row.state)) throw new Error(mismatch)
  return { sliceId: row.slice_id, previewId: row.preview_id, sessionId: row.session_id,
    revision: row.input_revision, state: row.state, interrupted: row.failure_code === 'slice_interrupted' }
}

export async function readSliceTasks(session: SessionSource, signal: AbortSignal): Promise<SliceTask[]> {
  // Read non-ready jobs first. A job that finishes between the two scans
  // is then present in both, never absent from both. The archive wins.
  const others = new Map<string, SliceTask>()
  const query = new URLSearchParams({ limit: '100', include_ready: 'false' })
  let last = ''
  for (;;) {
    const page = await json<{ items: TaskRow[]; next_after: string | null }>(path(session, '', query), signal)
    if (!Array.isArray(page?.items)) throw new Error('无法读取切片任务')
    for (const row of page.items) {
      const task = decode(row, session)
      if (task.sliceId <= last || task.state === 'ready') throw new Error(mismatch)
      others.set(task.sliceId, task)
      last = task.sliceId
    }
    if (page.next_after === null) break
    if (!page.items.length || page.next_after !== last) throw new Error('切片任务分页身份不一致')
    query.set('after', last)
  }
  const ready = await readSliceHistory(session.id, signal)
  for (const ref of ready) {
    const prior = others.get(ref.sliceId)
    if (prior && prior.previewId !== ref.previewId) throw new Error(mismatch)
    others.delete(ref.sliceId)
  }
  return [...ready.map(ref => ({ ...ref, state: 'ready' as const })), ...others.values()]
}

export async function readSliceTask(session: SessionSource, known: SliceTask, signal: AbortSignal) {
  const url = path(session, '/' + encodeURIComponent(known.sliceId), new URLSearchParams())
  const next = decode(await json<TaskRow>(url, signal), session)
  if (next.sessionId !== known.sessionId || next.sliceId !== known.sliceId || next.previewId !== known.previewId ||
      next.revision !== known.revision) throw new Error(mismatch)
  return next
}
