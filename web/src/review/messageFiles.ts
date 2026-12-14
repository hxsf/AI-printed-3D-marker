import { archiveSha256, loadVerifiedBytes, RequestError } from './api'

export interface FileReceipt {
  session_id: string
  file_id: string
  version: string
  media_type: 'model/step'
  byte_length: number
  sha256: string
  display_name?: string
}

const limit = 1024 * 1024
const uuid = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/
const path = (session: string, id: string) =>
  `/v1/sessions/${encodeURIComponent(session)}/message-files/${encodeURIComponent(id)}`

export function fileProblem(file?: File) {
  if (!file) return '文件未保留，请重新选择或移除。'
  if (!/\.(step|stp)$/i.test(file.name)) return '请选择 STEP 文件（.step 或 .stp）。'
  if (!file.size) return '文件为空，请重新选择。'
  if (file.size > limit) return `文件超过 ${limit / 1024 / 1024} MiB，请重新选择。`
}

export function validFile(file: FileReceipt, session: string) {
  return file.session_id === session && uuid.test(file.file_id) && uuid.test(file.version) &&
    file.media_type === 'model/step' && Number.isInteger(file.byte_length) && file.byte_length > 0 &&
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

export async function uploadFile(session: string, id: string, file: File) {
  const bytes = await file.arrayBuffer()
  const sha = await archiveSha256(bytes)
  const headers = new Headers({ 'Content-Type': 'model/step', 'X-Content-SHA256': sha })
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
  if (!validFile(saved, session) || saved.file_id !== id || saved.sha256 !== sha ||
      saved.byte_length !== file.size || bytes.byteLength !== file.size) throw new Error('文件回执与本次选择不符。')
  return saved
}

// A discarded upload is never selected implicitly. The API expires unbound bytes if offline.
export function discardUpload(session: string, id: string) {
  void fetch(path(session, id), { method: 'DELETE', signal: AbortSignal.timeout(10000) }).catch(() => {})
}

export const downloadName = (file: FileReceipt) => file.display_name ?? `STEP-${file.sha256.slice(0, 10)}.step`

export async function downloadFile(session: string, message: number, file: FileReceipt) {
  if (!validFile(file, session) || !Number.isSafeInteger(message)) throw new Error('文件回执不匹配。')
  const url = `/v1/sessions/${encodeURIComponent(session)}/messages/${message}/files/${file.file_id}`
  const bytes = await loadVerifiedBytes(url, file, AbortSignal.timeout(30000))
  const link = document.createElement('a')
  link.href = URL.createObjectURL(new Blob([bytes], { type: 'application/octet-stream' }))
  link.download = downloadName(file)
  link.click()
  window.setTimeout(() => URL.revokeObjectURL(link.href), 1000)
}
