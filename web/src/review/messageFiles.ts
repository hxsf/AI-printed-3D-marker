import { archiveSha256, loadVerifiedBytes, RequestError } from './api'

export interface FileReceipt {
  session_id: string
  file_id: string
  version: string
  media_type: 'model/step' | 'text/x-python' | typeof fcstdType
  byte_length: number
  sha256: string
  display_name?: string
}

export const fcstdType = 'application/x-extension-fcstd'
export const fcstdFile = (file?: File) => !!file && /\.fcstd$/i.test(file.name)
export type FileAction = 'build_freecad' | 'import_fcstd'
const pythonName = (name = '') => /\.py$/i.test(name) && /[^. ]/.test(name.slice(0, -3))
export const freecadFile = (file?: File) => pythonName(file?.name)
const sourceLimit = 64 * 1024
const limit = 1024 * 1024
const uuid = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/
const path = (session: string, id: string) =>
  `/v1/sessions/${encodeURIComponent(session)}/message-files/${encodeURIComponent(id)}`

export function fileProblem(file?: File) {
  if (!file) return '文件未保留，请重新选择或移除。'
  if (!file.size) return '文件为空，请重新选择。'
  if (freecadFile(file)) return file.size > sourceLimit ? 'FreeCAD 源文件不能超过 64 KiB。' : undefined
  if (!fcstdFile(file) && !/\.(step|stp)$/i.test(file.name)) return '请选择 STEP、FCStd 或 FreeCAD 的 .py 源文件。'
  if (file.size > limit) return `文件超过 ${limit / 1024 / 1024} MiB，请重新选择。`
}

export function validFile(file: FileReceipt, session: string) {
  return file.session_id === session && uuid.test(file.file_id) && uuid.test(file.version) &&
    (file.media_type === fcstdType ? !!file.display_name && /\.fcstd$/i.test(file.display_name)
      : file.media_type === 'model/step' ? !/\.(?:py|fcstd)$/i.test(file.display_name ?? '')
      : file.media_type === 'text/x-python' && pythonName(file.display_name) && file.byte_length <= sourceLimit) &&
    Number.isInteger(file.byte_length) && file.byte_length > 0 &&
    file.byte_length <= limit && /^[a-f0-9]{64}$/.test(file.sha256)
}

export function sameFiles(session: string, expected: FileReceipt[] = [], actual: FileReceipt[] = []) {
  return expected.length === actual.length && expected.every((f, i) => {
    const saved = actual[i]
    return validFile(saved, session) && f.session_id === session && f.file_id === saved.file_id &&
      f.version === saved.version && f.sha256 === saved.sha256 &&
      f.byte_length === saved.byte_length && f.media_type === saved.media_type && f.display_name === saved.display_name
  })
}

export async function uploadFile(session: string, id: string, file: File, access?: string) {
  const bytes = await file.arrayBuffer()
  const sha = await archiveSha256(bytes)
  const type = freecadFile(file) ? 'text/x-python' : fcstdFile(file) ? fcstdType : 'model/step'
  const headers = new Headers({ 'Content-Type': type, 'X-Content-SHA256': sha })
  if (type !== 'model/step') {
    if (!access) throw new Error('请先在模型设置中解锁工作台。')
    headers.set('x-workbench-access', access)
  }
  const name = new TextEncoder().encode(file.name)
  if (name.length <= 255 && !/[\\/]/.test(file.name)) {
    headers.set('X-File-Name-Base64', btoa(String.fromCharCode(...name)))
  }
  const response = await fetch(path(session, id), {
    method: 'PUT', headers,
    body: bytes, signal: AbortSignal.timeout(30000), redirect: 'error',
  })
  if (!response.ok) {
    const error = (await response.json().catch(() => null))?.error
    const detail = response.status === 410 ? '文件已失效，请重新选择。'
      : error?.code === 'draft_files_full' ? '待发文件已满，请移除不用的文件或稍后再试。'
      : error?.message ?? '上传失败'
    throw new RequestError(error?.code ?? 'upload_error', `${detail}（HTTP ${response.status}）`, response.status)
  }
  const saved: FileReceipt = await response.json()
  if (!validFile(saved, session) || saved.media_type !== type || saved.file_id !== id || saved.sha256 !== sha ||
      (type === 'text/x-python' && saved.display_name !== file.name) ||
      saved.byte_length !== file.size || bytes.byteLength !== file.size) throw new Error('文件回执与本次选择不符。')
  return saved
}

// A discarded upload is never selected implicitly. The API expires unbound bytes if offline.
export function discardUpload(session: string, id: string) {
  void fetch(path(session, id), { method: 'DELETE', signal: AbortSignal.timeout(10000) }).catch(() => {})
}

// A STEP import creates a separate read-only session. Reuse the selection's
// UUID on a lost response, without posting a message in the current chat.
export const stepImportLimit = 512 * 1024
export async function importStep(project: string, submission: string, file: File) {
  if (!uuid.test(project) || !uuid.test(submission) || !/\.(step|stp)$/i.test(file.name) ||
      !file.size || file.size > stepImportLimit) throw new Error('请在项目中选择不超过 512 KiB 的 STEP 文件。')
  const bytes = await file.arrayBuffer()
  const sha = await archiveSha256(bytes)
  const response = await fetch(`/v1/projects/${project}/step-sessions/${submission}`, {
    method: 'PUT', headers: { 'Content-Type': 'model/step' }, body: bytes,
    signal: AbortSignal.timeout(30000), redirect: 'error',
  })
  const result = await response.json().catch(() => null)
  if (!response.ok) {
    const error = result?.error
    const detail = error?.code === 'invalid_step' ? '请选择未压缩的 ASCII STEP 文件。'
      : error?.message ?? 'STEP 导入未受理，请重试。'
    throw new RequestError(error?.code ?? 'step_import', detail, response.status, error?.active_session_id)
  }
  if (result?.project_id !== project || result.submission_id !== submission ||
      !uuid.test(result.session_id) || !uuid.test(result.attempt_id) || result.input_revision !== 1 ||
      result.read_only !== true || result.sha256 !== sha || result.byte_length !== file.size ||
      !['queued', 'claimed', 'ready', 'failed', 'cancelled'].includes(result.state)) {
    throw new Error('无法核对 STEP 导入回执，请用同一文件重试。')
  }
  return { session: result.session_id as string, state: result.state as string }
}

export const downloadName = (file: FileReceipt) => file.display_name ?? `STEP-${file.sha256.slice(0, 10)}.step`

export async function downloadFile(session: string, message: number, file: FileReceipt) {
  if (!validFile(file, session) || !Number.isSafeInteger(message)) throw new Error('文件回执不匹配。')
  const url = `/v1/sessions/${encodeURIComponent(session)}/messages/${message}/files/${file.file_id}`
  const bytes = await loadVerifiedBytes(url, file, AbortSignal.timeout(30000))
  saveArchiveFile(bytes, downloadName(file))
}

export function saveArchiveFile(bytes: ArrayBuffer, name: string) {
  const link = document.createElement('a')
  link.href = URL.createObjectURL(new Blob([bytes], { type: 'application/octet-stream' }))
  try {
    link.download = name
    link.click()
  } finally {
    window.setTimeout(() => URL.revokeObjectURL(link.href), 1000)
  }
}
