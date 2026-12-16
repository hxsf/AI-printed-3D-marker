// Tab memory only. Never put authorization into the draft or the message.
let active: { token: string; version: string } | undefined
export function unlock(token: string, version?: string) {
  active = version ? { token, version } : undefined
}
export function activeProvider() { return active }
