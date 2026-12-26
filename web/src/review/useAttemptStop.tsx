import { useMemo, useRef, useState } from 'react'
import { json, RequestError } from './api'
import type { SessionEvent, SessionReview } from './api'

type Cleanup = 'pending' | 'cleaned' | 'blocked'
type StopReceipt = {
  session_id: string; attempt_id: string; input_revision: number
  status: 'accepted'; cleanup: Cleanup; request_event_id: number; cleanup_event_id: number | null
}

const labels: Record<Cleanup, string> = {
  pending: '已接受停止，正在清理本轮任务。草稿已保留。',
  blocked: '本轮已停止，但清理受阻。待工作台完成清理后再发送。',
  cleaned: '本轮已停止，清理完成。',
}

export function stopStatus(events: SessionEvent[]): Cleanup | undefined {
  const requested = events.find(e => e.kind === 'attempt_stop_requested' && e.payload.reason === 'user_stop')
  if (!requested) return
  const last = events.filter(e => e.kind === 'attempt_stop_cleanup' && e.id > requested.id &&
    requested.session_id === e.session_id && requested.attempt_id === e.attempt_id).at(-1)?.payload.status
  return last === 'cleaned' || last === 'blocked' ? last : 'pending'
}

// Only an explicit click may post a stop. A replay must use the original
// triple, even while the event stream is settling or a different tab advances.
export function useAttemptStop(session: SessionReview | undefined, managed: boolean | undefined, refresh: () => void) {
  const sid = session?.id
  const aid = session?.status.current_attempt_id
  const revision = session?.status.input_revision
  const attempt = aid && session?.attempts[aid]
  const owned = !!(attempt && attempt.session_id === sid && attempt.id === aid &&
    attempt.input_revision === revision && session?.status.id === sid && !session.readOnlyStep)
  const events = owned ? session.events.filter(e => e.session_id === sid && e.attempt_id === aid) : []
  // Runtime is advisory and may still be loading (or time out) on reopen.
  // The session history already identifies the running dialogue or parameter job.
  const stoppable = managed ?? !!(attempt && (attempt.source_dialogue || attempt.parameter_edit))
  const active = owned && stoppable && session?.status.state === 'running' && attempt.state === 'running' &&
    !events.some(e => e.kind === 'attempt_finished')
  const recorded = stopStatus(events)
  const scope = useMemo(() => Symbol(), [sid, aid, revision])
  const latest = useRef(scope)
  latest.current = scope
  const [result, setResult] = useState<{ scope: symbol; sending?: boolean; cleanup?: Cleanup; error?: string }>()
  const current = scope === result?.scope ? result : undefined
  const cleanup = recorded === 'cleaned' || current?.cleanup === 'cleaned' ? 'cleaned'
    : recorded === 'blocked' || current?.cleanup === 'blocked' ? 'blocked' : recorded ?? current?.cleanup
  async function stop() {
    if (!sid || !aid || revision === undefined || latest.current !== scope || current?.sending ||
        (!active && !cleanup) || cleanup === 'cleaned') return
    setResult({ scope, sending: true, cleanup })
    try {
      const path = '/v1/sessions/' + encodeURIComponent(sid) + '/attempts/' + encodeURIComponent(aid) + '/stop'
      const receipt = await json<StopReceipt>(path, AbortSignal.timeout(10000), { input_revision: revision })
      if (receipt.session_id !== sid || receipt.attempt_id !== aid || receipt.input_revision !== revision ||
          receipt.status !== 'accepted' || !Object.hasOwn(labels, receipt.cleanup) ||
          !Number.isSafeInteger(receipt.request_event_id) || receipt.request_event_id <= 0 ||
          (receipt.cleanup === 'pending' ? receipt.cleanup_event_id !== null :
            !Number.isSafeInteger(receipt.cleanup_event_id) || receipt.cleanup_event_id! <= receipt.request_event_id)) {
        throw new Error()
      }
      if (latest.current === scope) setResult({ scope, cleanup: receipt.cleanup })
    } catch (error) {
      if (latest.current !== scope) return
      const code = error instanceof RequestError ? error.code : ''
      setResult({ scope, cleanup, error: code === 'stale_attempt' ? '这轮已结束或已切版，未停止其他任务。'
        : code === 'agents_disabled' || code === 'agent_not_managed' ? '此任务不支持受管停止。'
        : '暂时无法核对停止结果，请核对本轮状态。' })
    } finally {
      if (latest.current === scope) refresh()
    }
  }

  const pending = cleanup === 'pending' || cleanup === 'blocked'
  const control = (active || pending || current?.cleanup || current?.error) && recorded !== 'cleaned' &&
    <small key={aid} className="compose-status" role="status" data-attempt-stop={aid}>
      {cleanup ? labels[cleanup] : current?.sending ? '正在请求停止…' : active && '本轮正在执行。'}
      {current?.error}
      {(active || pending) && cleanup !== 'cleaned' && <button type="button" disabled={current?.sending} onClick={() => void stop()}>
        {cleanup ? '核对清理状态' : '停止本轮'}
      </button>}
    </small>
  return { control, accepted: !!cleanup, busy: current?.sending || pending }
}
