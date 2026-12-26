import { archiveSha256, assetUrl, RequestError, sameIdentity } from './api'
import type { Preview, SessionReview, TrialCandidate } from './api'
import type { PocketChain } from './conversation'
import { activeProvider, nativeAccess, revokeNative } from './providerAccess'
import type { NativeGrant, ProviderScope } from './providerAccess'
import { boundRoot, livePocket, matchesPocketCandidate, pocketGenerationLimit } from './selectedImport'
import type { SelectedRoot } from './selectedImport'

const uuid = (value: unknown) => typeof value === 'string' && /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/.test(value)
const digest = (value: unknown) => typeof value === 'string' && /^[a-f0-9]{64}$/.test(value)
const media = 'application/octet-stream'
const local = () => location.protocol === 'http:' && ['127.0.0.1', 'localhost'].includes(location.hostname)

export interface NativeTarget extends ProviderScope {
  root: SelectedRoot
  rootSha?: string
  chain?: PocketChain
}

// Membership is checked by App. History needs a verified root, not an edit host.
export function nativeTarget(session?: SessionReview, pin?: string): NativeTarget | undefined {
  if (!session?.projectId || session.status.selected_native_available !== true || !local() ||
      session.status.state !== 'idle' || session.status.worker_job ||
      (!livePocket(session) && session.status.pcb_trial_history_available !== true)) return
  const root = boundRoot(session, pin)
  if (!root) return
  const originals = session.previews.find(p => p.id === root.preview_id)?.snapshot?.artifacts
    .filter(a => a?.name === 'model.FCStd') ?? []
  if (originals.length > 1 || (originals.length && !digest(originals[0].sha256))) return
  return { sessionId: session.id, projectId: session.projectId, root, rootSha: originals[0]?.sha256 }
}

// A malformed optional descriptor closes only the native controls. The four
// independently verified review assets retain their existing contract.
export function pocketArchive(root: SelectedRoot, candidate: TrialCandidate, rootSha?: string) {
  const file = candidate.native_file
  if (!file || Object.keys(file).length !== 4 || file.name !== 'model.FCStd' ||
      file.media_type !== media || !Number.isSafeInteger(file.byte_length) || file.byte_length < 1 || file.byte_length > 32768 ||
      !digest(file.sha256) || file.sha256 === root.input_sha256 || file.sha256 === rootSha ||
      !uuid(candidate.request_id) || !/^preview-[a-f0-9]{64}$/.test(candidate.candidate_id) ||
      candidate.identity?.preview_id !== candidate.candidate_id || !candidate.parent?.identity) return
  return file
}

export function nativeFile(target: NativeTarget | undefined, candidate: TrialCandidate) {
  if (!target) return
  const { root, rootSha, chain } = target
  if (!chain) {
    const file = pocketArchive(root, candidate, rootSha)
    return file && matchesPocketCandidate(root, candidate) ? file : undefined
  }
  if (chain.length > pocketGenerationLimit || chain.at(-1)?.candidate !== candidate) return
  const seen = new Set<string>()
  for (const [index, { trial, candidate: item }] of chain.entries()) {
    const parent = chain[index - 1]?.candidate
    const receipt = trial.confirmation
    const file = pocketArchive(root, item, rootSha)
    if (!file || trial.candidate !== item || trial.request_id !== item.request_id ||
        trial.project_id !== target.projectId || trial.session_id !== target.sessionId ||
        trial.manifest_sha256 !== root.manifest_sha256 || trial.root_message_id !== chain[0].trial.root_message_id ||
        !matchesPocketCandidate(root, item, parent) || trial.origin?.request_id !== parent?.request_id ||
        (parent && (parent.after_mm !== item.before_mm || !sameIdentity(parent.identity, item.parent.identity) ||
          trial.origin?.candidate_id !== parent.candidate_id || trial.origin.manifest_sha256 !== parent.manifest_sha256)) ||
        (index < chain.length - 1 && (!receipt || trial.confirmation_required !== false))) return
    // Never reuse an ancestor's archive, private receipt or geometry. Siblings
    // are independent, even if both branches reach exactly the same shape.
    for (const value of [item.request_id, item.candidate_id, item.manifest_sha256, item.identity.geometry_sha256,
      file.sha256, receipt?.confirmation_id, receipt?.submission_id]) {
      if (!value) continue
      if (seen.has(value)) return
      seen.add(value)
    }
  }
  return candidate.native_file
}

// Retrieval-only unlocks cannot authorize a Responses message.
export function continuationChoice(scope: ProviderScope, pin?: string) {
  const local = nativeAccess()
  const model = activeProvider(scope)
  if (pin && model && local && !local.signal.aborted && local.sessionId === scope.sessionId &&
      local.projectId === scope.projectId && model.token === local.token) return pin + '/' + model.version
}

export interface NativeAction {
  target: NativeTarget
  grant: NativeGrant
  signal: AbortSignal
}

export function nativeAction(target: NativeTarget, grant: NativeGrant, signal: AbortSignal): NativeAction {
  return { target, grant, signal: AbortSignal.any([signal, grant.signal, AbortSignal.timeout(15_000)]) }
}

function invalid() {
  return new RequestError('invalid_reference', '无法核对此候选的原生文件或授权。')
}

async function post(action: NativeAction, candidate: TrialCandidate,
  request: { submission: string } | { confirmation: string }) {
  const { target, grant, signal } = action
  const { sessionId, projectId } = target
  const file = nativeFile(target, candidate)
  signal.throwIfAborted()
  if (!file || !local() || !uuid(sessionId) || !uuid(projectId) || grant !== nativeAccess() ||
      !grant.token || grant.sessionId !== sessionId || grant.projectId !== projectId) throw invalid()
  const common = { project_id: projectId, candidate_id: candidate.candidate_id, manifest_sha256: candidate.manifest_sha256 }
  const confirm = 'submission' in request
  if (!uuid(confirm ? request.submission : request.confirmation)) throw invalid()
  const selected = target.chain?.at(-1)?.trial.confirmation
  if (target.chain && (confirm ? !!selected : selected?.confirmation_id !== request.confirmation)) throw invalid()
  const body = confirm ? { ...common, submission_id: request.submission }
    : { ...common, confirmation_id: request.confirmation, native_sha256: file.sha256 }
  const base = '/v1/sessions/' + sessionId + '/pcb-trials/' + candidate.request_id
  const response = await fetch(base + (confirm ? '/confirm' : '/native-download'), {
    method: 'POST', mode: 'same-origin', redirect: 'error', cache: 'no-store', signal,
    headers: { 'Content-Type': 'application/json', 'X-Workbench-Access': grant.token },
    body: JSON.stringify(body),
  })
  signal.throwIfAborted()
  if (response.status === 403) revokeNative(grant)
  if (response.redirected || (response.status !== 200 && !(confirm && response.status === 201))) {
    throw new RequestError('native_unavailable', '本机服务未能核对此候选。', response.status)
  }
  return response
}

export async function postNativeConfirmation(action: NativeAction, candidate: TrialCandidate, submission: string) {
  const response = await post(action, candidate, { submission })
  if (response.headers.get('Content-Type')?.split(';')[0].trim().toLowerCase() !== 'application/json') throw invalid()
  const receipt = await response.json()
  action.signal.throwIfAborted()
  return receipt
}

// Bound even a chunked response by the attested size, before creating a Blob.
async function readBytes(response: Response, size: number, signal: AbortSignal) {
  const reader = response.body?.getReader()
  if (!reader) throw invalid()
  const bytes = new Uint8Array(size)
  let offset = 0
  try {
    while (true) {
      const { value, done } = await reader.read()
      signal.throwIfAborted()
      if (done) break
      if (offset + value.length > size) throw invalid()
      bytes.set(value, offset)
      offset += value.length
    }
  } finally {
    void reader.cancel().catch(() => {})
  }
  if (offset !== size) throw invalid()
  return bytes.buffer
}

// Only conversation's verified receipt can supply this server-issued ID.
export async function saveNativeFile(action: NativeAction, candidate: TrialCandidate, confirmation: string) {
  const file = nativeFile(action.target, candidate)
  if (!file) throw invalid()
  const { sha256, byte_length: size } = file
  const name = 'candidate-' + candidate.request_id + '.FCStd'
  const response = await post(action, candidate, { confirmation })
  const h = response.headers
  if (h.get('Content-Type') !== media || h.get('Content-Disposition') !== 'attachment; filename="' + name + '"' ||
      h.get('ETag') !== '"' + sha256 + '"' || h.get('Cache-Control') !== 'no-store' ||
      h.get('X-Content-Type-Options') !== 'nosniff' ||
      (h.has('Content-Length') && h.get('Content-Length') !== String(size))) throw invalid()
  const bytes = await readBytes(response, size, action.signal)
  if (await archiveSha256(bytes) !== sha256) throw invalid()
  action.signal.throwIfAborted()
  saveBytes(bytes, name)
}

// A created root is already a snapshot artifact. Never use the candidate
// confirmation endpoint or its authorization headers for this read.
export function createdRootFile(preview: Preview, root: SelectedRoot) {
  if (preview.id !== root.preview_id || preview.snapshot?.manifest_sha256 !== root.manifest_sha256) return
  const files = preview.snapshot?.artifacts.filter(a => a.name === 'model.FCStd')
  if (files?.length !== 1 || !assetUrl(preview, 'model.FCStd')) return
  const [file] = files
  if (digest(file.sha256) && file.sha256 !== root.input_sha256 && Number.isSafeInteger(file.byte_length) &&
      file.byte_length > 0 && file.byte_length <= 32768) return file
}

export async function saveCreatedRoot(preview: Preview, root: SelectedRoot, signal: AbortSignal) {
  const file = createdRootFile(preview, root)
  if (!file) throw invalid()
  const response = await fetch(file.download_url, { mode: 'same-origin', redirect: 'error', cache: 'no-store', signal })
  const length = response.headers.get('Content-Length')
  if (response.redirected || response.status !== 200 || (length !== null && length !== String(file.byte_length))) throw invalid()
  const bytes = await readBytes(response, file.byte_length, signal)
  if (await archiveSha256(bytes) !== file.sha256) throw invalid()
  signal.throwIfAborted()
  saveBytes(bytes, 'root-' + preview.id + '.FCStd')
}

function saveBytes(bytes: ArrayBuffer, name: string) {
  const url = URL.createObjectURL(new Blob([bytes], { type: media }))
  try {
    const link = document.createElement('a')
    link.href = url
    link.download = name
    link.click()
  } finally {
    window.setTimeout(() => URL.revokeObjectURL(url), 1000)
  }
}
