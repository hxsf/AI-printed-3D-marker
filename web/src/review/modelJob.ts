import { json } from './api'
import type { SessionAttempt } from './api'

export interface ModelJob {
  phase: 'queued' | 'reserved' | 'authorized' | 'running' | 'settling' |
    'completed' | 'failed' | 'superseded' | 'cancelled' | 'unknown'
  can_stop: boolean
}

interface StopReceipt {
  session_id: string
  attempt_id: string
  input_revision: number
  status: string
  event_id: number
}

// Pin the clicked attempt. A timeout or a later selection never retries a POST.
export async function cancelQueuedJob(attempt: SessionAttempt) {
  const { session_id, id, input_revision } = attempt
  const receipt = await json<StopReceipt>(
    `/v1/sessions/${encodeURIComponent(session_id)}/attempts/${encodeURIComponent(id)}/stop`,
    AbortSignal.timeout(8000), { input_revision })
  if (receipt.session_id !== session_id || receipt.attempt_id !== id ||
      receipt.input_revision !== input_revision || receipt.status !== 'cancelled' ||
      !Number.isSafeInteger(receipt.event_id) || receipt.event_id <= 0) {
    throw new Error('未收到匹配的取消回执')
  }
}
