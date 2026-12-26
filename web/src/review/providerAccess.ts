// Tab memory only. The no-argument accessor is for the ordinary provider
// (including parameter proposals). It cannot borrow a selected-only grant.
export interface ProviderScope { sessionId: string; projectId: string }
let active: { token: string; version: string; managed?: boolean; scope?: ProviderScope } | undefined

// A workbench unlock is sufficient for a local file build, even if no
// provider has been configured. Do not expose it to model dispatch.
let fileToken: string | undefined
export function managedFileToken() { return fileToken }
export function managedFilesEnabled() { return Boolean(fileToken) }

export function unlock(token: string, version?: string, scope?: ProviderScope, managed = false) {
  fileToken = managed && !scope ? token : undefined
  active = token && version ? { token, version, ...(managed && !scope && { managed: true }), ...(scope && { scope: { ...scope } }) } : undefined
  listeners.forEach(notify => notify())
}

export function activeProvider(scope?: ProviderScope) {
  if (!scope) return active?.scope ? undefined : active
  return active?.scope?.sessionId === scope.sessionId && active.scope.projectId === scope.projectId ? active : undefined
}

// A response to an older request must never revoke a newer settings read.
export function revokeProvider(grant: typeof active) {
  if (active === grant) {
    active = undefined
    fileToken = undefined
    listeners.forEach(notify => notify())
  }
}

// Local retrieval has no provider version. Never expose this token through
// activeProvider(), including after an authorized history-only read.
export interface NativeGrant extends ProviderScope { token: string; signal: AbortSignal }
let retrieval: NativeGrant | undefined
let lifetime: AbortController | undefined
const listeners = new Set<() => void>()

export function subscribeNative(notify: () => void) {
  listeners.add(notify)
  return () => { listeners.delete(notify) }
}

export function nativeAccess() { return retrieval }

export function unlockNative(scope: ProviderScope, token: string) {
  lifetime?.abort()
  lifetime = new AbortController()
  retrieval = { sessionId: scope.sessionId, projectId: scope.projectId, token, signal: lifetime.signal }
  listeners.forEach(notify => notify())
}

export function revokeNative(grant: NativeGrant | undefined) {
  if (!grant || grant !== retrieval) return
  lifetime?.abort()
  lifetime = undefined
  retrieval = undefined
  listeners.forEach(notify => notify())
}
