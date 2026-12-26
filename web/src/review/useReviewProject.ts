import { useCallback, useEffect, useRef, useState } from 'react'
import { errorMessage, loadProject } from './api'
import type { ReviewProject, SessionEvent } from './api'
import type { Selection } from './projectDirectory'
import { createLiveFeed, followSession } from './sessionStream'

// Undefined uses an older server's static catalog. Null means no session is open.
export function useReviewProject(target?: Selection | null) {
  const key = target === null ? null : target?.source.id ?? 'catalog'
  const last = useRef<{ key: string; data: ReviewProject }>(undefined)
  const [result, setResult] = useState<{ key: string; data?: ReviewProject; error?: string }>()
  const refreshNow = useRef<() => void>(undefined)
  const [modelLive] = useState(createLiveFeed)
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
    const cursor = () => previous()?.sessions[0]?.eventCursor ?? 0
    const hasEarlier = () => previous()?.sessions.some(session => session.beforeRevision !== undefined)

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
      // Drain one older page between updates. Live frames and explicit
      // refreshes always take priority, including on a reconnect.
      const older = !catchUp && !queued.length && hasEarlier() && performance.now() - fetched < (live ? 12_000 : 1800)
      const pushed = live && !catchUp && queued.length ? queued : undefined
      queued = []
      catchUp = false
      try {
        const signal = AbortSignal.any([abort.signal, AbortSignal.timeout(30_000)])
        const next = await loadProject(signal, previous(), catalog, pushed, older)
        signal.throwIfAborted()
        if (!older && !pushed) fetched = performance.now()
        const loaded = { key: scope, data: next }
        last.current = loaded
        const snapshot = modelLive.read()
        const session = next.sessions[0]
        if (snapshot && session && snapshot.input_revision <= session.status.input_revision &&
            (session.status.state !== 'running' || session.status.current_attempt_id !== snapshot.attempt_id ||
            session.status.input_revision !== snapshot.input_revision ||
            session.attempts[snapshot.attempt_id]?.state !== 'running')) modelLive.set()
        setResult(old => old?.key === scope && old.data === next && !old.error ? old : loaded)
        // A GET may already have returned frames that arrived during its read.
        if (queued.length) queued = queued.filter(event => event.id > cursor())
        if (!stop && next.sessions.length === 1) {
          stop = followSession(next.sessions[0].id, cursor, frame => {
            if ('type' in frame && frame.type === 'model_live') {
              const current = previous()?.sessions[0]?.status
              if (!current || frame.input_revision < current.input_revision) return
              if (frame.phase === 'clear') {
                const prior = modelLive.read()
                if (prior?.attempt_id === frame.attempt_id && prior.input_revision === frame.input_revision)
                  modelLive.set()
              } else if (frame.input_revision > current.input_revision ||
                  (current.current_attempt_id === frame.attempt_id && current.state === 'running')) {
                // A snapshot may beat the POST receipt and attempt read. The
                // chat shows it only once its authoritative attempt matches.
                modelLive.set(frame)
              }
              return
            }
            if (catchUp) return
            if ('type' in frame || queued.length >= 128) return invalidate()
            if (frame.id <= (queued.at(-1)?.id ?? cursor())) return
            queued.push(frame)
            schedule(32)
          }, connected => {
            live = connected
            if (!live) { modelLive.set(); invalidate() }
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
      const sessions = previous()?.sessions
      const active = sessions?.some(({ status }) => status.state === 'running')
      if (!failed && (catchUp || queued.length)) schedule(32)
      else if (!failed && hasEarlier()) schedule(60)
      else if (failed || sessions?.length) schedule(active ? 500 : live && !failed ? 12_000 : 1800)
    }

    refreshNow.current = invalidate
    void refresh()
    return () => {
      refreshNow.current = undefined
      abort.abort()
      clearTimeout(timer)
      stop?.()
      modelLive.set()
    }
  }, [key])

  return { data: result?.key === key ? result.data : undefined, error: result?.key === key ? result.error : undefined, retry, modelLive }
}
