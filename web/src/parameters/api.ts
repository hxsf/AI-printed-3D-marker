import { managedFileToken } from '../review/providerAccess'
import { json, RequestError } from '../review/api'
import type { SessionAttempt, SessionState } from '../review/api'
import type { FrozenStart } from '../review/projectDirectory'

export interface Parameter {
  id: string
  type: 'number'
  unit: string
  minimum: number
  maximum: number
  step: number
  value: number
}

export interface Declaration {
  preview_id: string
  profile: string | null
  manual_rebuild_available: boolean
  parameters: Parameter[]
}

export async function readDeclaration(previewId: string, signal: AbortSignal) {
  const result = await json<Declaration>(`/v1/previews/${encodeURIComponent(previewId)}/editable-parameters`, signal)
  if (result.preview_id !== previewId || !Array.isArray(result.parameters) ||
      result.parameters.some(parameter => parameter.type !== 'number' || !parameter.id || !parameter.unit ||
        !Number.isFinite(parameter.value) || !Number.isFinite(parameter.minimum) ||
        !Number.isFinite(parameter.maximum) || !Number.isFinite(parameter.step) || parameter.step <= 0 ||
        parameter.value < parameter.minimum || parameter.value > parameter.maximum)) {
    throw new Error('参数声明与所选归档不匹配')
  }
  return result
}

const sessionPath = (id: string) => `/v1/sessions/${encodeURIComponent(id)}`
const attemptPath = (id: string) => `/v1/attempts/${encodeURIComponent(id)}`
export const readParameterSession = (id: string) => json<SessionState>(sessionPath(id))
export const readParameterAttempt = (id: string) => json<SessionAttempt>(attemptPath(id))

export interface ParameterRequest {
  // Browser evidence only. The HTTP body still contains just the typed edit.
  source?: FrozenStart & { draftId: string; origin: string }
  submissionId: string
  expectedRevision: number
  previous?: string
  base: string
  parameter: { parameter_id: string; value: number }
}

export function submitParameter(sessionId: string, request: ParameterRequest) {
  const { submissionId: submission_id, expectedRevision, previous, base, parameter } = request
  const token = managedFileToken()
  if (!token) throw new RequestError('workbench_locked', '请在「模型设置」中解锁工作台，再重建参数。', 403)
  const auth = { 'x-workbench-access': token }
  return previous
    ? json<SessionAttempt>(`${attemptPath(previous)}/correct-parameters`, undefined,
      { submission_id, input_revision: expectedRevision, parameter }, auth)
    : json<SessionAttempt>(`${sessionPath(sessionId)}/parameter-edits`, undefined,
      { submission_id, expected_input_revision: expectedRevision, base_preview_id: base, parameter }, auth)
}

export function parseParameter(text: string, parameter: Parameter) {
  const value = Number(text.trim())
  if (!/^[+-]?(?:\d+(?:\.\d*)?|\.\d+)$/.test(text.trim()) || !Number.isFinite(value)) {
    return { error: '请输入数字' } as const
  }
  if (value < parameter.minimum || value > parameter.maximum) {
    return { error: `请输入 ${parameter.minimum}–${parameter.maximum} ${parameter.unit} 范围内的值` } as const
  }
  const steps = (value - parameter.minimum) / parameter.step
  if (Math.abs(steps - Math.round(steps)) > 1e-8) {
    return { error: `请按 ${parameter.step} ${parameter.unit} 的步进输入` } as const
  }
  return { value } as const
}
