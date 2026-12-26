import { useCallback, useEffect, useMemo, useState, useSyncExternalStore } from 'react'
import { json, RequestError } from './api'
import { activeProvider, revokeProvider, subscribeAccess } from './providerAccess'

type ResumeStatus = 'ready' | 'authorization_required' | 'stale'
type ResumeReceipt = { session_id: string; attempt_id: string; status: ResumeStatus }
type State = ResumeStatus | 'checking' | 'authorizing' | 'error'

// Only check a question whose message and version the browser already resolved.
// Authorizing it is a separate click, never a side effect of opening a session.
export function useQuestionResume(sessionId?: string, attemptId?: string, recoveryRevision?: number) {
  const grant = useSyncExternalStore(subscribeAccess, activeProvider)
  // Scope acknowledgements to this exact visit and unlock. Keep credentials
  // out of the result, even if the previous question remains in memory.
  const scope = useMemo(() => Symbol(), [sessionId, attemptId, recoveryRevision, grant])
  const [result, setResult] = useState<{ scope: symbol; state: State }>()
  const request = useCallback(async (action: 'status' | 'authorize', signal?: AbortSignal) => {
    if (!sessionId || !attemptId || !grant || grant !== activeProvider()) return
    const pending = { scope, state: action === 'status' ? 'checking' as const : 'authorizing' as const }
    setResult(pending)
    let state: State = 'error'
    try {
      const url = '/v1/sessions/' + encodeURIComponent(sessionId) + '/questions/' + encodeURIComponent(attemptId) + '/resume'
      const timeout = AbortSignal.timeout(10000)
      const receipt = await json<ResumeReceipt>(url, signal ? AbortSignal.any([signal, timeout]) : timeout,
        { action, expected_input_revision: recoveryRevision },
        { 'x-workbench-access': grant.token, 'x-provider-version': grant.version })
      if (receipt.session_id === sessionId && receipt.attempt_id === attemptId &&
          ['ready', 'authorization_required', 'stale'].includes(receipt.status)) state = receipt.status
    } catch (error) {
      if (signal?.aborted) return
      if (error instanceof RequestError && ['provider_locked', 'provider_changed', 'provider_off'].includes(error.code))
        revokeProvider(grant)
    }
    if (!signal?.aborted && grant === activeProvider()) {
      setResult(current => current === pending ? { ...pending, state } : current)
    }
  }, [scope, sessionId, attemptId, recoveryRevision, grant])

  useEffect(() => {
    const controller = new AbortController()
    void request('status', controller.signal)
    return () => controller.abort()
  }, [request])

  const state = result?.scope === scope ? result.state : 'checking'
  return {
    state, ready: () => state === 'ready' && grant === activeProvider(),
    authorize: () => { if (state === 'authorization_required') void request('authorize') },
    refresh: () => void request('status'),
    invalidate: () => setResult(current => current?.scope === scope ? { scope, state: 'stale' } : current),
  }
}
