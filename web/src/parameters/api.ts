import { json } from '../review/api'
import type { SessionAttempt, SessionState } from '../review/api'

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

export function submitParameter(sessionId: string, state: SessionState, base: string,
  parameter: { parameter_id: string; value: number }) {
  return state.state === 'running' && state.current_attempt_id
    ? json<SessionAttempt>(`${attemptPath(state.current_attempt_id)}/correct-parameters`, undefined,
      { input_revision: state.input_revision, parameter })
    : json<SessionAttempt>(`${sessionPath(sessionId)}/parameter-edits`, undefined,
      { expected_input_revision: state.input_revision, base_preview_id: base, parameter })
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
