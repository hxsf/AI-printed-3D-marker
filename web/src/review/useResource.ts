import { useCallback, useEffect, useState } from 'react'
import { errorMessage } from './api'

interface Result<T> { key: string; data?: T; error?: string }

export function useResource<T>(key: string | undefined, load: (signal: AbortSignal) => Promise<T>, revision: number | string = 0) {
  const [result, setResult] = useState<Result<T>>()
  const [retryToken, setRetryToken] = useState(0)
  const retry = useCallback(() => { setResult(undefined); setRetryToken(token => token + 1) }, [])

  useEffect(() => {
    if (!key) return
    const abort = new AbortController()
    Promise.resolve().then(() => load(abort.signal)).then(data => {
      if (!abort.signal.aborted) setResult({ key, data })
    }).catch(error => {
      if (!abort.signal.aborted) setResult({ key, error: errorMessage(error) })
    })
    return () => abort.abort()
    // The key identifies the source and the caller supplies a revision for mutable data.
  }, [key, revision, retryToken])

  return { ...(result?.key === key ? result : undefined), retry }
}
