import { useCallback, useEffect, useRef, useState } from 'react'
import { errorMessage, loadProject } from './api'
import type { ReviewProject, SessionEvent } from './api'
import type { Selection } from './projectDirectory'
import { followSession } from './sessionStream'

// Undefined uses an older server's static catalog. Null means no session is open.
export function useReviewProject(target?: Selection | null) {
  const key = target === null ? null : target?.source.id ?? 'catalog'
  const last = useRef<{ key: string; data: ReviewProject }>(undefined)
  const [result, setResult] = useState<{ key: string; data?: ReviewProject; error?: string }>()
  const refreshNow = useRef<() => void>(undefined)
  const retry = useCallback(() => refreshNow.current?.(), [])

  useEffect(() => {
    if (key === null) return
    const scope = key
    const catalog = target ? { project: target.project?.name ?? '未归属会话', sessions: [target.source] } : undefined
    const abort = new AbortController()
    let timer: number | undefined
    let due = Infinity
    let busy = false
    let stop: (() => void) | undefined
    let live = false
    let catchUp = false
    let fetched = 0
    let queued: SessionEvent[] = []
    const previous = () => last.current?.key === scope ? last.current.data : undefined
    const cursor = () => previous()?.sessions[0]?.events.at(-1)?.id ?? 0

    function schedule(ms: number) {
      const at = performance.now() + ms
      if (abort.signal.aborted || busy || due <= at) return
      clearTimeout(timer)
      due = at
      timer = window.setTimeout(refresh, ms)
    }

    // Manual refreshes, disconnects, large-frame notices and overflow all
    // resume from the last committed snapshot, never the last frame received.
    function invalidate() {
      catchUp = true
      queued = []
      schedule(0)
    }

    async function refresh() {
      busy = true
      due = Infinity
      let failed = false
      const pushed = live && !catchUp && (queued.length || performance.now() - fetched < 12_000)
        ? queued : undefined
      queued = []
      catchUp = false
      try {
        const signal = AbortSignal.any([abort.signal, AbortSignal.timeout(30_000)])
        const next = await loadProject(signal, previous(), catalog, pushed)
        signal.throwIfAborted()
        if (!pushed) fetched = performance.now()
        const loaded = { key: scope, data: next }
        last.current = loaded
        setResult(old => old?.key === scope && old.data === next && !old.error ? old : loaded)
        // A GET may already have returned frames that arrived during its read.
        if (queued.length) queued = queued.filter(event => event.id > cursor())
        if (!stop && next.sessions.length === 1) {
          stop = followSession(next.sessions[0].id, cursor, frame => {
            if (catchUp) return
            if ('type' in frame || queued.length >= 128) return invalidate()
            if (frame.id <= (queued.at(-1)?.id ?? cursor())) return
            queued.push(frame)
            schedule(32)
          }, connected => {
            live = connected
            if (!live) invalidate()
          })
        }
      } catch (error) {
        if (abort.signal.aborted) return
        failed = true
        catchUp = true
        queued = []
        setResult(old => ({ key: scope, data: old?.key === scope ? old.data : undefined, error: errorMessage(error) }))
      }
      busy = false
      // Worker reservation, claim rejection TTL and final settlement need
      // prompt status reads even when they produce no new event.
      const sessions = previous()?.sessions
      const active = sessions?.some(({ status }) => status.state === 'running' ||
        status.worker_job?.phase === 'settling' || status.worker_job?.phase === 'queued')
      if (!failed && (catchUp || queued.length)) schedule(32)
      else if (failed || sessions?.length) schedule(active ? 500 : live && !failed ? 12_000 : 1800)
    }

    refreshNow.current = invalidate
    void refresh()
    return () => {
      refreshNow.current = undefined
      abort.abort()
      clearTimeout(timer)
      stop?.()
    }
  }, [key])

  return { data: result?.key === key ? result.data : undefined, error: result?.key === key ? result.error : undefined, retry }
}
