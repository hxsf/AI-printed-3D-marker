import { useEffect, useRef, useState } from 'react'
import { errorMessage, loadProject } from './api'
import type { ReviewProject } from './api'
import type { Selection } from './projectDirectory'

// Undefined uses an older server's static catalog. Null means no session is open.
export function useReviewProject(target?: Selection | null) {
  const key = target === null ? null : target?.source.id ?? 'catalog'
  const last = useRef<{ key: string; data: ReviewProject }>(undefined)
  const [result, setResult] = useState<{ key: string; data?: ReviewProject; error?: string }>()
  const [revision, setRevision] = useState(0)

  useEffect(() => {
    if (key === null) return
    const scope = key
    const catalog = target ? { project: target.project?.name ?? '未归属会话', sessions: [target.source] } : undefined
    const abort = new AbortController()
    let timer: number | undefined
    async function refresh() {
      let failed = false
      try {
        const previous = last.current?.key === scope ? last.current.data : undefined
        const next = await loadProject(abort.signal, previous, catalog)
        if (abort.signal.aborted) return
        const loaded = { key: scope, data: next }
        last.current = loaded
        setResult(old => old?.key === scope && old.data === next && !old.error ? old : loaded)
      } catch (error) {
        if (abort.signal.aborted) return
        failed = true
        setResult(old => ({ key: scope, data: old?.key === scope ? old.data : undefined, error: errorMessage(error) }))
      }
      const live = last.current?.key === scope ? last.current.data.sessions : undefined
      if (failed || live?.length) {
        timer = window.setTimeout(refresh, live?.some(session => session.status.state === 'running') ? 500 : 1800)
      }
    }
    void refresh()
    return () => { abort.abort(); clearTimeout(timer) }
  }, [key, revision])

  return { data: result?.key === key ? result.data : undefined, error: result?.key === key ? result.error : undefined,
    retry: () => setRevision(value => value + 1) }
}
