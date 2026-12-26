// The workbench unlock permits local file builds without a configured
// provider. Only a versioned grant may authorize a model request.
let fileToken: string | undefined
let active: { token: string; version: string; managed: boolean } | undefined
const listeners = new Set<() => void>()

export function subscribeAccess(notify: () => void) {
  listeners.add(notify)
  return () => { listeners.delete(notify) }
}

export function managedFileToken() { return fileToken }
export function managedFilesEnabled() { return Boolean(fileToken) }
export function activeProvider() { return active }

export function unlock(token: string, version?: string, managed = false) {
  fileToken = managed ? token : undefined
  active = token && version ? { token, version, managed } : undefined
  listeners.forEach(notify => notify())
}

// A response to an older request must never revoke a newer settings read.
export function revokeProvider(grant: typeof active) {
  if (active === grant) {
    active = undefined
    fileToken = undefined
    listeners.forEach(notify => notify())
  }
}
