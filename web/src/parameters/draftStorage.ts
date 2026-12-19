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

export function rememberSubmission(session: string, submission: string, previous?: string) {
  // A correction can lose its reply or be rejected. Keep the original
  // binding until the replacement is confirmed.
  const claims = previous ? `${submission} ${previous}` : submission
  owners.set(session, claims)
  try {
    sessionStorage.setItem(ownerKey(session), claims)
  } catch {
    // The in-memory binding still works until the tab closes.
  }
}

export function ownsSubmission(attempt: SessionAttempt) {
  const event = attempt.acceptance_event
  if (!attempt.submission_id) return !event?.payload.submission_id // Legacy or non-manual attempt.
  if (!matchesAcceptance(event, attempt) || event.payload.submission_id !== attempt.submission_id) return false
  const session = attempt.session_id
  let claims = owners.get(session)
  try {
    claims ??= sessionStorage.getItem(ownerKey(session)) ?? undefined
  } catch {
    // Only the in-memory binding is available.
  }
  return claims?.split(' ').includes(attempt.submission_id) ?? false
}
