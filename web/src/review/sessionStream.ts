import type { SessionEvent } from './api'

type Transport = 'stream' | 'ws' | 'sse'
export interface ModelLive {
  type: 'model_live'
  session_id: string
  attempt_id: string
  input_revision: number
  phase: 'thinking' | 'text' | 'preparing' | 'running' | 'clear'
  text?: string
  tool?: string
}
type Frame = SessionEvent | { type: 'refresh'; session_id: string; id: number } | ModelLive

// One replaceable snapshot per open project. Only the active chat line
// subscribes, so writing a token does not re-render the 3D workbench.
export function createLiveFeed() {
  let latest: ModelLive | undefined
  const listeners = new Set<() => void>()
  return {
    read: () => latest,
    subscribe(listener: () => void) {
      listeners.add(listener)
      return () => { listeners.delete(listener) }
    },
    set(value?: ModelLive) {
      if (value === latest) return
      latest = value
      listeners.forEach(notify => notify())
    },
  }
}
export type LiveFeed = ReturnType<typeof createLiveFeed>

// The browser-facing protocol may differ from the API behind a proxy.
function multiplexed(events: string) {
  const entries = performance.getEntriesByType('resource') as PerformanceResourceTiming[]
  const latest = entries.filter(e => e.name.startsWith(events + '?after=')).at(-1)
  const page = performance.getEntriesByType('navigation')[0] as PerformanceNavigationTiming | undefined
  const protocol = latest?.nextHopProtocol || page?.nextHopProtocol
  return protocol === 'h2' || protocol === 'h3'
}

// Dedicated downstream request. POSTs do not share this reader or its lifetime.
// Both a JSON record and a UTF-8 character can straddle response chunks.
async function readLines(url: URL, signal: AbortSignal, line: (data: string) => void) {
  const response = await fetch(url, { signal, cache: 'no-store', redirect: 'error',
    headers: { Accept: 'application/x-ndjson' } })
  if (!response.ok || !response.body ||
      response.headers.get('content-type')?.split(';')[0].trim() !== 'application/x-ndjson') return
  const reader = response.body.getReader()
  const decoder = new TextDecoder('utf-8', { fatal: true })
  let tail = ''
  while (!signal.aborted) {
    const { done, value } = await reader.read()
    if (done || signal.aborted) return // incomplete trailing records replay from the committed cursor
    const lines = (tail + decoder.decode(value, { stream: true })).split('\n')
    tail = lines.pop()!
    if (tail.length > 64 * 1024) return
    for (const data of lines) line(data.trim())
  }
}

export function followSession(id: string, cursor: () => number,
  receive: (frame: Frame) => void, connected: (live: boolean) => void) {
  const events = new URL('/v1/sessions/' + encodeURIComponent(id) + '/events', location.href).href
  let dispose: () => void
  let retry: number | undefined
  let delay = 3000

  function start() {
    connect(multiplexed(events) ? 'stream' : 'ws')
  }

  function connect(mode: Transport) {
    let opened: number | undefined
    let closed = false
    let stop: (() => void) | undefined
    let timer = window.setTimeout(fail, 5000)
    dispose = () => {
      closed = true
      clearTimeout(timer)
      // Explicitly close EventSource: its automatic retry via Last-Event-ID
      // could skip unapplied events or race the next transport.
      stop?.()
    }
    function fail() {
      if (closed) return
      dispose()
      if (opened !== undefined) {
        connected(false)
        if (performance.now() - opened >= 30_000) delay = 3000
      }
      if (mode === 'stream') connect('ws')
      else if (mode === 'ws') connect('sse')
      else {
        retry = window.setTimeout(start, delay)
        delay = Math.min(delay * 2, 60_000)
      }
    }
    function ready() {
      if (closed) return
      clearTimeout(timer)
      if (opened === undefined) {
        opened = performance.now()
        connected(true)
      }
      if (mode === 'stream') timer = window.setTimeout(fail, 45_000) // three missed heartbeats
    }
    function parse(data: string, lastEventId?: string) {
      if (closed) return
      let frame: Frame
      try { frame = JSON.parse(data) } catch { return fail() }
      if (!frame || typeof frame !== 'object') return fail()
      // SSE may report the previous durable Last-Event-ID for an unnumbered
      // message. Never interpret a model snapshot as a cursor or a wake-up.
      if ('type' in frame && frame.type === 'model_live') {
        if (frame.session_id !== id || typeof frame.attempt_id !== 'string' || !frame.attempt_id ||
            !Number.isSafeInteger(frame.input_revision) || frame.input_revision < 1 ||
            !['thinking', 'text', 'preparing', 'running', 'clear'].includes(frame.phase)) return
        receive({ type: 'model_live', session_id: id, attempt_id: frame.attempt_id,
          input_revision: frame.input_revision, phase: frame.phase,
          text: (frame.phase === 'text' || frame.phase === 'preparing') && typeof frame.text === 'string' ? frame.text : undefined,
          tool: typeof frame.tool === 'string' && /^[a-z_][a-z0-9_]{0,63}$/.test(frame.tool) ? frame.tool : undefined })
        return
      }
      if (frame.session_id !== id || !Number.isSafeInteger(frame.id) || frame.id <= 0 ||
          (lastEventId && lastEventId !== String(frame.id)) ||
          ('type' in frame ? frame.type !== 'refresh' : !frame.attempt_id || !frame.kind || !frame.payload)) return fail()
      if (frame.id > cursor()) receive(frame)
    }

    const url = new URL(events + '/' + mode + '?after=' + cursor())
    if (mode === 'stream') {
      const abort = new AbortController()
      stop = () => abort.abort()
      void readLines(url, abort.signal, data => {
        ready()
        if (data) parse(data)
      }).then(fail, fail)
      return
    }
    if (mode === 'ws') url.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:'
    try {
      const channel = mode === 'ws' ? new WebSocket(url) : new EventSource(url)
      stop = () => channel.close()
      channel.onerror = fail
      if ('onclose' in channel) channel.onclose = fail
      channel.onopen = ready
      channel.onmessage = (event: MessageEvent) => parse(event.data, event.lastEventId)
    } catch {
      fail()
    }
  }

  start()
  return () => {
    clearTimeout(retry)
    dispose()
  }
}
