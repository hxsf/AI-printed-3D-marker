import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { readRecords } from '../parameters/draftStorage'
import type { Draft } from './conversation'

type Drafts = Record<string, Draft>
export type SavedChat = { key: string; label: string; restore: () => void }
const legacy = 'marker-workbench/drafts-v1'
const prefix = legacy + '/'
const tabKey = 'marker-workbench/chat-tab'
const nonempty = (d?: Draft) => !!(d?.message || d?.attachments?.length || d?.file ||
  d?.pending || d?.correction || d?.replyingTo || d?.separateRequest)

function write(key: string, drafts: Drafts) {
  const kept = Object.fromEntries(Object.entries(drafts).filter(([, draft]) => nonempty(draft)))
  try {
    if (Object.keys(kept).length) localStorage.setItem(key, JSON.stringify(kept))
    else localStorage.removeItem(key)
    return true
  } catch { return false }
}

// Each tab owns a separate journal. A duplicate tab can inherit sessionStorage,
// so never display or change the prior journal without its exclusive Web Lock.
export function useChatDrafts(session?: string) {
  const [drafts, render] = useState<Drafts>({})
  const current = useRef<Drafts>({})
  const ownerKey = useRef<string>(undefined)
  const [owner, setOwner] = useState<string>()
  const [saved, setSaved] = useState<{ session: string; items: SavedChat[] }>()
  const vacant = !!session && !nonempty(drafts[session])

  useLayoutEffect(() => {
    const life = new AbortController()
    const fresh = prefix + crypto.randomUUID()
    let prior: string | null = null
    try { prior = sessionStorage.getItem(tabKey) } catch { /* Storage is optional. */ }
    if (!navigator.locks) {
      // No reliable proof of ownership across windows. Use tab-local storage only.
      try {
        const nav = performance.getEntriesByType('navigation')[0] as PerformanceNavigationTiming
        if (nav?.type === 'reload') current.current = JSON.parse(sessionStorage.getItem(legacy) ?? '{}')
        else sessionStorage.removeItem(legacy)
        render(current.current)
      } catch { /* Keep the in-memory editor. */ }
      return
    }
    function claim(key: string) {
      void navigator.locks.request(key, { ifAvailable: true }, lock => {
        if (life.signal.aborted) return
        if (!lock || (key !== fresh && Object.keys(current.current).length)) {
          if (key !== fresh) claim(fresh)
          return
        }
        if (key !== fresh) current.current = readRecords<Draft>(key)
        else write(key, current.current)
        try { sessionStorage.setItem(tabKey, key) } catch { /* Explicit recovery remains available. */ }
        ownerKey.current = key
        setOwner(key)
        render(current.current)
        return new Promise<void>(release => life.signal.addEventListener('abort', () => release(), { once: true }))
      }).catch(() => { /* In memory only when locks are unavailable. */ })
    }
    claim(prior?.startsWith(prefix) ? prior : fresh)
    return () => life.abort()
  }, [])

  // Persist pending IDs before the caller starts its POST, not in a later render.
  function update(change: (previous: Drafts) => Drafts) {
    const next = current.current = change(current.current)
    if (ownerKey.current) write(ownerKey.current, next)
    else if (!navigator.locks) {
      try { sessionStorage.setItem(legacy, JSON.stringify(next)) } catch { /* In memory only. */ }
    }
    render(next)
  }

  useEffect(() => {
    if (!owner || !session || !vacant) return
    let closed = false
    const id = session
    const target = owner
    async function discover() {
      const locks = await navigator.locks.query()
      const active = new Set(locks.held?.map(lock => lock.name))
      const items: SavedChat[] = []
      for (const key of Object.keys(localStorage)) {
        if (key === owner || active.has(key) || (key !== legacy && !key.startsWith(prefix))) continue
        const draft = readRecords<Draft>(key)[id]
        if (!nonempty(draft) || typeof draft.message !== 'string' || !Array.isArray(draft.attachments)) continue
        const label = [draft.pending && '待核对回执', draft.message.slice(0, 20),
          draft.attachments.length && `${draft.attachments.length} 个标注`, draft.file && '附件'].filter(Boolean).join(' · ')
        items.push({ key, label, restore: () => {
          // Claim only the requested session of a closed tab. Never replace
          // a draft typed while the lock was being acquired, or send on restore.
          void navigator.locks.request(key, { ifAvailable: true }, lock => {
            if (closed || !lock || nonempty(current.current[id])) return
            const other = readRecords<Draft>(key)
            if (JSON.stringify(other[id]) !== JSON.stringify(draft)) return
            const next = { ...current.current, [id]: draft }
            if (write(target, next)) {
              delete other[id]
              write(key, other)
            }
            current.current = next
            render(next)
          }).then(refresh, refresh)
        } })
      }
      if (!closed) setSaved({ session: id, items })
    }
    function refresh() { if (!closed) void discover().catch(() => {}) }
    refresh()
    window.addEventListener('focus', refresh)
    return () => { closed = true; window.removeEventListener('focus', refresh) }
  }, [owner, session, vacant])

  return { drafts, update, recoveries: vacant && saved?.session === session ? saved?.items : undefined }
}
