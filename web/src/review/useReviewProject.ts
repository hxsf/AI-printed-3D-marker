import { useEffect, useRef, useState } from 'react'
import { errorMessage, loadProject } from './api'
import type { ReviewProject } from './api'

export function useReviewProject() {
  const last = useRef<ReviewProject>(undefined)
  const [data, setData] = useState<ReviewProject>()
  const [error, setError] = useState<string>()
  const [revision, setRevision] = useState(0)

  useEffect(() => {
    const abort = new AbortController()
    let timer: number | undefined
    async function refresh() {
      let failed = false
      try {
        const next = await loadProject(abort.signal, last.current)
        if (abort.signal.aborted) return
        last.current = next
        setData(next)
        setError(undefined)
      } catch (error) {
        if (abort.signal.aborted) return
        failed = true
        setError(errorMessage(error))
      }
      const live = last.current?.sessions
      if (failed || live?.length) {
        timer = window.setTimeout(refresh, live?.some(session => session.status.state === 'running') ? 500 : 1800)
      }
    }
    void refresh()
    return () => { abort.abort(); clearTimeout(timer) }
  }, [revision])

  return { data, error, retry: () => setRevision(value => value + 1) }
}
