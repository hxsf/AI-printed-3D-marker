import { matchesAcceptance, type SessionAttempt } from '../review/api'

export const draftKey = 'marker-workbench/parameter-drafts-v1'
export const inputKey = 'marker-workbench/parameter-rejected-v1'

export function readRecords<T>(key: string): Record<string, T> {
  try {
    return JSON.parse(localStorage.getItem(key) ?? '{}') ?? {}
  } catch {
    return {}
  }
}

// Merge a single draft against the latest stored map, never a tab's render
// snapshot. Web Locks also serialize concurrent read/modify/write operations.
export function saveRecord<T>(key: string, id: string, previous?: T, record?: T) {
  if (!previous && !record) return
  function save() {
    const current = readRecords<T>(key)
    // A poll in a second tab may still be settling an older build. Only
    // replace the version this tab read, including for input deletions.
    if (JSON.stringify(current[id]) !== JSON.stringify(previous)) return
    if (record) current[id] = record
    else delete current[id]
    try {
      localStorage.setItem(key, JSON.stringify(current))
      if (key === draftKey) window.dispatchEvent(new Event(draftKey))
    } catch {
      // Storage is optional. The in-memory editor stays usable.
    }
  }
  // Keep the build write ahead of the corresponding pending-input deletion.
  if (navigator.locks) void navigator.locks.request(draftKey, save).catch(save)
  else save()
}

// A shared draft list is not proof this tab submitted the active job.
const owners = new Map<string, string>()
const ownerKey = (session: string) => `marker-workbench/parameter-owner-v1/${session}`

export function submissionClaims(session: string) {
  let claims = owners.get(session)
  try {
    // A same-origin popup can inherit the opener's sessionStorage. Without
    // an exclusive lock only the page that sent the request can control it.
    if (navigator.locks) claims ??= sessionStorage.getItem(ownerKey(session)) ?? undefined
  } catch {
    // Only the in-memory binding is available.
  }
  return claims?.split(' ') ?? []
}

// A page owns its lock until it leaves or the request settles. Never queue
// a takeover behind another tab: a denied click must not take effect later.
export function lockSubmission(id: string, lifetime: AbortSignal) {
  return new Promise<boolean>(resolve => {
    void navigator.locks.request(`${draftKey}/${id}`, { ifAvailable: true }, lock => {
      if (!lock || lifetime.aborted) return resolve(false)
      resolve(true)
      return new Promise<void>(release => lifetime.addEventListener('abort', () => release(), { once: true }))
    }).catch(() => resolve(false))
  })
}

const active = new Map<string, { lifetime: AbortController; ready: Promise<boolean> }>()

export function protectSubmission(id: string) {
  if (!navigator.locks) return Promise.resolve(true)
  const current = active.get(id)
  if (current) return current.ready
  const lifetime = new AbortController()
  const ready = lockSubmission(id, lifetime.signal)
  active.set(id, { lifetime, ready })
  return ready
}

export function releaseSubmission(id: string) {
  active.get(id)?.lifetime.abort()
  active.delete(id)
}

export function rememberSubmission(session: string, submission: string, previous?: string) {
  // A correction can lose its reply or be rejected. Keep the original
  // binding until the replacement is confirmed.
  const claims = previous ? `${submission} ${previous}` : submission
  for (const id of submissionClaims(session)) {
    if (id !== submission && id !== previous) releaseSubmission(id)
  }
  void protectSubmission(submission)
  owners.set(session, claims)
  try {
    if (navigator.locks) sessionStorage.setItem(ownerKey(session), claims)
  } catch {
    // The in-memory binding still works until the tab closes.
  }
}

export function ownsSubmission(attempt: SessionAttempt) {
  const event = attempt.acceptance_event
  if (!attempt.submission_id) return !event?.payload.submission_id
  if (!matchesAcceptance(event, attempt) || event.payload.submission_id !== attempt.submission_id) return false
  return submissionClaims(attempt.session_id).includes(attempt.submission_id)
}
