import { archiveSha256, errorMessage, json, request, RequestError } from '../review/api'
import type { ReadySlice, SliceReference } from '../slice/api'

interface ReleaseSelection {
  semver: string
  preview_id: string
  manifest_sha256: string
  slice_id: string
  confirmation_id: string
  receipt_sha256: string
  sliced_3mf_sha256: string
}

export interface LocalRelease {
  id: string
  sequence: number
  semver: string
  preview_id: string
  confirmation_id: string
  created_at: string
  binding: {
    session_id: string
    selection: ReleaseSelection
    cad_identity: { version: string; geometry_sha256: string }
    source_bundle_sha256: string
    source_commit_id: string | null
    model_3mf: { sha256: string; byte_length: number }
  }
  download_url: string
}

type Confirmation = NonNullable<ReadySlice['confirmation']>

export async function publishRelease(reference: SliceReference, slice: ReadySlice, confirmation: Confirmation,
  semver: string, sourceCommitId: string) {
  const { job } = slice.receipt
  if (reference.sliceId !== job.slice_id || reference.previewId !== job.approval.preview_id ||
      confirmation.slice_id !== job.slice_id || confirmation.receipt_sha256 !== slice.selection.receipt_sha256) {
    throw new Error('所选预览与确认的切片归档不一致')
  }
  const selection: ReleaseSelection = {
    semver,
    preview_id: reference.previewId,
    manifest_sha256: job.approval.manifest_sha256,
    slice_id: reference.sliceId,
    confirmation_id: confirmation.id,
    receipt_sha256: confirmation.receipt_sha256,
    sliced_3mf_sha256: slice.selection.sliced_3mf_sha256,
  }
  const release = await json<LocalRelease>(`/v1/sessions/${encodeURIComponent(reference.sessionId)}/releases`, undefined, selection)
  if (release.binding.session_id !== reference.sessionId || release.semver !== semver || release.binding.source_commit_id !== sourceCommitId ||
      !Object.entries(selection).every(([key, value]) => release.binding.selection[key as keyof ReleaseSelection] === value) ||
      release.binding.model_3mf.sha256 !== selection.sliced_3mf_sha256) {
    throw new Error('发布回执与所选归档不一致')
  }
  return release
}

export function readReleases(before: number | undefined, signal: AbortSignal) {
  return json<{ items: LocalRelease[]; next_before: number | null }>(
    before === undefined ? '/v1/releases' : `/v1/releases?before=${before}`, signal)
}

export async function downloadRelease(release: LocalRelease) {
  const expected = `/v1/releases/${encodeURIComponent(release.id)}/3mf`
  if (release.download_url !== expected) throw new Error('发布下载入口与记录不一致')
  const bytes = await (await request(expected)).arrayBuffer()
  const artifact = release.binding.model_3mf
  if (bytes.byteLength !== artifact.byte_length || await archiveSha256(bytes) !== artifact.sha256) {
    throw new Error('下载的 3MF 与发布记录不一致')
  }
  const url = URL.createObjectURL(new Blob([bytes], { type: 'model/3mf' }))
  const link = document.createElement('a')
  link.href = url
  link.download = `marker-${release.semver}.3mf`
  link.click()
  window.setTimeout(() => URL.revokeObjectURL(url), 1000)
}

const errors: Record<string, string> = {
  release_invalid_semver: '请输入有效的语义版本，例如 1.2.3 或 1.2.3-rc.1',
  release_version_conflict: '此语义版本已经发布到另一份归档',
  release_selection_mismatch: '所选 CAD、切片确认或 3MF 与归档不符',
  release_slice_unconfirmed: '请先确认此切片结果',
  release_archive_unavailable: '发布归档缺失或已损坏',
  release_source_unrecorded: '源 Commit ID 未记录。请重建候选并确认新切片后发布。',
}

export const releaseError = (error: unknown) =>
  error instanceof RequestError && errors[error.code] ? errors[error.code] : errorMessage(error)
