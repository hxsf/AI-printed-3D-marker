import { archiveSha256, json, request } from '../review/api'
import type { CadIdentity, Preview } from '../review/api'
import { previewName } from '../review/names'
import type { Toolpath } from './gcode'
import { matchesQueueSlice, readQueueReview, verifyQueueReceipt } from './queueReview'
import { matchesPlatePart, previewSource, readPrintParts, samePrintSource } from './printParts'
import type { PlatePart, PrintParts } from './printParts'

interface Approval {
  id: string
  preview_id: string
  manifest_sha256: string
  model_stl_sha256: string
}

export interface SlicePlan {
  plates: { center_mm: [number, number]; orientation: 'upright' | 'flipped_x'; part_id?: string }[]
  enable_support: boolean
}

type BoundPlan = Omit<SlicePlan, 'plates'> & { plates: (SlicePlan['plates'][number] & PlatePart)[] }
interface SliceJob { slice_id: string; approval: Approval; plan: BoundPlan }
interface Artifact { sha256: string; byte_length: number }
interface ConfirmWith { receipt_sha256: string; sliced_3mf_sha256: string; plate_gcode_sha256: string[] }
interface Confirmation { id: string; slice_id: string; receipt_sha256: string }
interface Receipt {
  schema_version: number
  job: SliceJob
  slicer_observations: { slicer: { name: string; version: string }; plates: Plate[] }
  artifacts: Record<string, Artifact>
}

export interface ReadyRecord {
  state: 'ready'
  job: SliceJob
  result: Receipt
  receipt: { download_url: string; sha256: string }
  confirm_with: ConfirmWith
  confirmation: Confirmation | null
}
type SliceRecord = ReadyRecord | { state: 'running'; job: SliceJob } |
  { state: 'failed'; job: SliceJob; failure: { code: string; log_url: string | null } }

interface Presets {
  printer_settings_id: string
  print_settings_id: string
  filament_settings_id: string[]
  curr_bed_type: string
  enable_support: string
}

export interface Metric { value: number | null; status: 'reported' | 'unavailable'; source: string }
export interface Plate extends PlatePart {
  plate: number
  center_mm: [number, number]
  orientation: SlicePlan['plates'][number]['orientation']
  gcode_artifact: string
  estimated_seconds: Metric
  total_filament_g: Metric
  support_used: boolean | null
  support_filament_g: Metric
  warning: string
}

export interface SliceReference {
  sliceId: string
  previewId: string
  sessionId: string
  label: string
  queue?: Pick<QueueItem, 'id' | 'sequence' | 'binding'>
}

type ArchivedSliceReference = Omit<SliceReference, 'label' | 'queue'>

// Discover existing ready jobs for one known session. Each refresh starts at
// the first page: UUID order is stable pagination, not completion chronology.
export async function readSliceHistory(sessionId: string, signal: AbortSignal): Promise<ArchivedSliceReference[]> {
  const references: ArchivedSliceReference[] = []
  const seen = new Set<string>()
  let after: string | undefined
  do {
    const path = `/v1/sessions/${encodeURIComponent(sessionId)}/slices?limit=100${after ? `&after=${encodeURIComponent(after)}` : ''}`
    const page = await json<{ items: { slice_id: string; preview_id: string; session_id: string }[]; next_after: string | null }>(path, signal)
    assertArchive(Array.isArray(page.items), '无法读取会话切片目录')
    let last = after
    for (const item of page.items) {
      assertArchive(item.session_id === sessionId && uuid.test(item.slice_id) && uuid.test(item.preview_id) &&
        !seen.has(item.slice_id) && (!last || item.slice_id > last), '切片目录与会话身份不一致')
      seen.add(item.slice_id)
      references.push({ sliceId: item.slice_id, previewId: item.preview_id, sessionId: item.session_id })
      last = item.slice_id
    }
    assertArchive(page.next_after === null || (page.items.length > 0 &&
      typeof page.next_after === 'string' && page.next_after === last), '切片目录分页身份不一致')
    after = page.next_after ?? undefined
  } while (after)
  return references
}

export type SliceArchive = Extract<SliceRecord, { state: 'failed' }> | ReadySlice
export interface ReadySlice {
  state: 'ready'
  receipt: Receipt
  presets: Presets
  selection: ConfirmWith
  confirmation: Confirmation | null
  review?: { item: QueueItem; preview: Preview }
}

export interface QueueItem {
  id: string
  sequence: number
  state: 'pending' | 'cancelled' | 'blocked'
  printable: boolean
  cancelled_at: string | null
  archive: { status: 'verified' | 'unavailable'; error: { code: string; message: string } | null }
  binding: {
    selection: { slice_id: string; confirmation_id: string; receipt_sha256: string }
    session_id: string
    model_uid: string
    cad_identity: CadIdentity
    effective_config_sha256: string
    approval: Approval
    artifacts: Record<string, Artifact>
  }
  artifact_base_url: string
}

const sha256 = /^[a-f0-9]{64}$/
const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/
const slicePath = (id: string) => `/v1/slices/${encodeURIComponent(id)}`
const artifactPath = (id: string, name: string) => `${slicePath(id)}/artifacts/${name}`
const queuePath = '/v1/print-queue'
const queuePageSize = 10

function assertArchive(valid: unknown, message = '切片记录与归档身份不一致'): asserts valid {
  if (!valid) throw new Error(message)
}

async function bytes(path: string, digest: string, signal: AbortSignal, length?: number) {
  assertArchive(sha256.test(digest), '缺少有效的归档摘要')
  const body = await (await request(path, signal)).arrayBuffer()
  const actual = await archiveSha256(body)
  signal.throwIfAborted()
  const file = path.startsWith(queuePath + '/') ? ` · ${path.split('/').at(-1)}` : ''
  assertArchive(digest === actual && (length === undefined || length === body.byteLength), '下载内容与归档摘要不符' + file)
  return body
}

function parseJson<T>(body: ArrayBuffer): T {
  return JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(body))
}

// A disabled slicer can still replay an accepted request. Look for the
// original tab-local intent without issuing an approval or minting a UUID.
// startSlice and the server still verify the returned approval and plan.
export function pendingSliceFor(preview: Preview, plan: SlicePlan) {
  const manifest = preview.snapshot?.manifest_sha256
  const model = preview.snapshot?.artifacts.find(item => item.name === 'model.stl')
  if (!manifest || !model) return false
  const prefix = 'slice-submit-v1:' + preview.session_id + ':'
  try {
    for (let i = 0; i < sessionStorage.length; i++) {
      const key = sessionStorage.key(i)
      if (!key?.startsWith(prefix)) continue
      const binding = key.slice(prefix.length)
      let entry: unknown
      try { entry = JSON.parse(binding) } catch { continue }
      if (!Array.isArray(entry) || typeof entry[0] !== 'string' || !uuid.test(entry[0])) continue
      const approval = { id: entry[0], preview_id: preview.id, manifest_sha256: manifest, model_stl_sha256: model.sha256 }
      if (binding === submissionBinding(approval, plan, slicePresets) && uuid.test(sessionStorage.getItem(key) ?? '')) return true
    }
  } catch { /* The tab's retry identity is unavailable. */ }
  return false
}

export function canSlice(preview: Preview) {
  return preview.binding_status === 'bound' && Boolean(preview.snapshot?.artifacts.some(item => item.name === 'manifest.json'))
}

const slicePresets = {
  machine: 'Bambu Lab H2C 0.4 nozzle',
  filament: 'Bambu PETG Basic @BBL H2C 0.4 nozzle',
  process: '0.20mm Standard @BBL H2C',
  bed: 'Textured PEI Plate',
}

function submissionBinding(approval: Approval, plan: SlicePlan, presets: typeof slicePresets) {
  return JSON.stringify([approval.id, approval.preview_id, approval.manifest_sha256, approval.model_stl_sha256,
    presets.machine, presets.filament, presets.process, presets.bed, plan.enable_support,
    plan.plates.map(plate => plate.part_id === undefined ? [plate.center_mm, plate.orientation]
      : [plate.center_mm, plate.orientation, plate.part_id])])
}

export async function startSlice(preview: Preview, plan: SlicePlan, catalog?: PrintParts): Promise<SliceReference> {
  const manifest = preview.snapshot?.artifacts.find(item => item.name === 'manifest.json')
  const model = preview.snapshot?.artifacts.find(item => item.name === 'model.stl')
  assertArchive(canSlice(preview) && manifest && model, '模型缺少可审批的归档快照')
  assertArchive(plan.plates.length && (catalog
    ? samePrintSource(catalog, previewSource(preview)) &&
      plan.plates.every(p => catalog.parts.some(part => part.part_id === p.part_id))
    : plan.plates.every(p => p.part_id === undefined)), '请为每盘选择本版的工件，或明确选择整份模型')
  const approval = await json<Approval>(`/v1/previews/${encodeURIComponent(preview.id)}/approve`, undefined,
    { manifest_sha256: manifest.sha256 })
  const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/
  assertArchive(uuid.test(approval.id) && approval.preview_id === preview.id && approval.manifest_sha256 === manifest.sha256 &&
    approval.model_stl_sha256 === model.sha256, '审批回执与所选模型不符')
  // Persist before sending. A dropped/malformed 202 or reload leaves just this
  // tab's matching intent pending until an explicit, verified retry succeeds.
  const binding = submissionBinding(approval, plan, slicePresets)
  const key = `slice-submit-v1:${preview.session_id}:${binding}`
  let submission_id: string
  try {
    const pending = sessionStorage.getItem(key)
    submission_id = pending ?? crypto.randomUUID()
    if (pending === null) sessionStorage.setItem(key, submission_id)
  } catch {
    throw new Error('浏览器无法保存请求编号，尚未提交切片')
  }
  // Only the API may derive per-part STL digests from the approved model.
  const plates = plan.plates.map(({ center_mm, orientation, part_id }) => ({ center_mm, orientation, part_id }))
  const response = await request(
    `/v1/model-approvals/${encodeURIComponent(approval.id)}/slices`, undefined,
    { plates, enable_support: plan.enable_support, submission_id, presets: slicePresets })
  assertArchive(response.status === 202, '未收到切片受理回执')
  const accepted: { submission_id: string; presets: typeof slicePresets; state: string; job: SliceJob } = await response.json()
  const { job } = accepted
  assertArchive(accepted.submission_id === submission_id && accepted.state === 'running' && uuid.test(job.slice_id) &&
    submissionBinding(job.approval, job.plan, accepted.presets) === binding &&
    job.plan.plates.every(p => matchesPlatePart(p, catalog)), '切片回执与提交的审批、工件或配置不符')
  if (sessionStorage.getItem(key) === submission_id) sessionStorage.removeItem(key)
  return { sliceId: job.slice_id, previewId: preview.id, sessionId: preview.session_id, label: previewName(preview) }
}

function nextPoll(signal: AbortSignal) {
  return new Promise<void>((resolve, reject) => {
    signal.throwIfAborted()
    const timer = window.setTimeout(() => {
      signal.removeEventListener('abort', stop)
      resolve()
    }, 750)
    function stop() {
      clearTimeout(timer)
      reject(signal.reason)
    }
    signal.addEventListener('abort', stop, { once: true })
  })
}

export async function readSlice(ref: SliceReference, signal: AbortSignal): Promise<SliceArchive> {
  const review = ref.queue ? await readQueueReview(ref, ref.queue, signal) : undefined
  let record: SliceRecord
  do {
    record = await json<SliceRecord>(slicePath(ref.sliceId), signal)
    assertArchive(!review || record?.state === 'ready', '队列中的切片已不可用')
    assertArchive(record?.job?.slice_id === ref.sliceId && record.job.approval?.preview_id === ref.previewId)
    if (record.state === 'running') await nextPoll(signal)
  } while (record.state === 'running')
  if (record.state === 'failed') return record
  const { receipt: meta, confirm_with: selection, job, confirmation } = record
  assertArchive(meta?.download_url === artifactPath(ref.sliceId, 'receipt.json') &&
    meta.sha256 === selection?.receipt_sha256 && Array.isArray(selection.plate_gcode_sha256))
  // Queue downloads re-check the complete frozen archive on every GET, even
  // when the ordinary slice URL is already in the browser's immutable cache.
  const file = (name: string) => review ? review.item.artifact_base_url + name : artifactPath(ref.sliceId, name)
  const receipt = parseJson<Receipt>(await bytes(file('receipt.json'), meta.sha256, signal,
    review?.item.binding.artifacts['receipt.json'].byte_length))
  if (review) verifyQueueReceipt(review.item, record, receipt)
  const plates = receipt.slicer_observations.plates
  const { job: archivedJob, artifacts } = receipt
  assertArchive(receipt.schema_version === 1 && archivedJob.slice_id === ref.sliceId &&
    archivedJob.approval.preview_id === ref.previewId && archivedJob.approval.id === job.approval.id &&
    archivedJob.approval.manifest_sha256 === job.approval.manifest_sha256 &&
    archivedJob.approval.model_stl_sha256 === job.approval.model_stl_sha256 &&
    plates.length === archivedJob.plan.plates.length && plates.length > 0 &&
    plates.length === selection.plate_gcode_sha256.length &&
    artifacts['sliced.3mf']?.sha256 === selection.sliced_3mf_sha256 &&
    plates.every((plate, i) => plate.plate === i + 1 && plate.gcode_artifact === `plate_${i + 1}.gcode` &&
      artifacts[plate.gcode_artifact]?.sha256 === selection.plate_gcode_sha256[i]))
  const parts = archivedJob.plan.plates.some(p => p.part_id !== undefined)
    ? await readPrintParts(archivedJob.approval, signal, review?.preview) : undefined
  assertArchive(job.plan.plates.length === plates.length && plates.every((plate, i) => {
    const planned = archivedJob.plan.plates[i], live = job.plan.plates[i]
    return [live, planned, plate].every(p => matchesPlatePart(p, parts) && p.part_id === planned.part_id &&
      p.orientation === planned.orientation && p.center_mm[0] === planned.center_mm[0] && p.center_mm[1] === planned.center_mm[1])
  }), '分盘回执与已审批的工件或摆放不一致')
  if (confirmation) validateConfirmation(confirmation, ref.sliceId, selection.receipt_sha256)
  const config = artifacts['effective-config.json']
  assertArchive(config, '切片归档缺少实际生效配置')
  const presets = parseJson<Presets>(await bytes(file('effective-config.json'), config.sha256, signal, config.byte_length))
  assertArchive(presets.printer_settings_id && presets.print_settings_id && presets.filament_settings_id?.length &&
    presets.curr_bed_type && presets.enable_support === String(Number(archivedJob.plan.enable_support)), '实际生效配置无法读取')
  return { state: 'ready', receipt, presets, selection, confirmation, review }
}

export function pathKey(slice: ReadySlice, plate: Plate) {
  return [slice.receipt.job.slice_id, plate.plate, slice.selection.receipt_sha256,
    slice.receipt.artifacts[plate.gcode_artifact].sha256].join('/')
}

export async function readToolpath(slice: ReadySlice, plate: Plate, signal: AbortSignal): Promise<Toolpath> {
  const archive = slice.receipt.artifacts[plate.gcode_artifact]
  const path = slice.review ? slice.review.item.artifact_base_url + plate.gcode_artifact
    : artifactPath(slice.receipt.job.slice_id, plate.gcode_artifact)
  const body = await bytes(path, archive.sha256, signal, archive.byte_length)
  signal.throwIfAborted()
  const worker = new Worker(new URL('./gcode.worker.ts', import.meta.url), { type: 'module' })
  try {
    return await new Promise<Toolpath>((resolve, reject) => {
      const stop = () => reject(signal.reason)
      signal.addEventListener('abort', stop, { once: true })
      worker.onmessage = ({ data }: MessageEvent<{ path?: Toolpath; error?: string }>) => {
        signal.removeEventListener('abort', stop)
        if (data.path) resolve(data.path)
        else reject(new Error(data.error ?? '无法解析 G-code'))
      }
      worker.onerror = () => {
        signal.removeEventListener('abort', stop)
        reject(new Error('无法启动 G-code 解析'))
      }
      worker.postMessage(body, [body])
    })
  } finally {
    worker.terminate()
  }
}

function validateConfirmation(confirmation: Confirmation, id: string, receipt: string) {
  assertArchive(confirmation.id && confirmation.slice_id === id && confirmation.receipt_sha256 === receipt, '切片确认回执与归档不符')
}

// An open Viewer can predate confirmation in another pane or browser.
export async function readConfirmation(slice: ReadySlice, signal: AbortSignal) {
  const { slice_id, approval } = slice.receipt.job
  const record = await json<ReadyRecord>(slicePath(slice_id), signal)
  assertArchive(record?.state === 'ready' && record.job?.slice_id === slice_id &&
    record.job.approval?.id === approval.id && record.job.approval.preview_id === approval.preview_id &&
    record.receipt?.sha256 === slice.selection.receipt_sha256)
  if (record.confirmation !== null) validateConfirmation(record.confirmation, slice_id, slice.selection.receipt_sha256)
  return record.confirmation
}

export async function confirmSlice(slice: ReadySlice) {
  const id = slice.receipt.job.slice_id
  const confirmation = await json<Confirmation>(`${slicePath(id)}/confirm`, undefined, slice.selection)
  validateConfirmation(confirmation, id, slice.selection.receipt_sha256)
  return confirmation
}

export async function enqueueSlice(confirmation: Confirmation) {
  const selection = {
    slice_id: confirmation.slice_id,
    confirmation_id: confirmation.id,
    receipt_sha256: confirmation.receipt_sha256,
  }
  const item = await json<QueueItem>(queuePath, undefined, selection)
  const binding = item.binding.selection
  assertArchive(binding.slice_id === selection.slice_id && binding.confirmation_id === selection.confirmation_id &&
    binding.receipt_sha256 === selection.receipt_sha256, '队列回执与已确认归档不符')
  return item
}

export async function readQueue(after: number, signal: AbortSignal) {
  const page = await json<{ items: QueueItem[]; next_after: number | null }>(`${queuePath}?after=${after}&limit=${queuePageSize}`, signal)
  assertArchive(Array.isArray(page?.items) && page.items.length <= queuePageSize &&
    (after === 0 || page.items.length > 0) && page.items.every((item, i) => uuid.test(item?.id) &&
      uuid.test(item.binding?.selection?.slice_id) && uuid.test(item.binding.selection.confirmation_id) &&
      sha256.test(item.binding.selection.receipt_sha256) &&
      Number.isSafeInteger(item.sequence) && item.sequence > (page.items[i - 1]?.sequence ?? after)) &&
    new Set(page.items.map(item => item.id)).size === page.items.length &&
    (page.next_after === null || (page.items.length === queuePageSize && page.next_after === page.items.at(-1)?.sequence)),
    '队列记录缺失或重复，请刷新后重试')
  return { ...page, after }
}

// Only an exhausted, verified scan proves that a confirmed slice has never
// been queued. Share the currently displayed page with the queue panel.
export async function readQueuedSlice(ref: SliceReference, slice: ReadySlice, confirmation: Confirmation,
  signal: AbortSignal, visible?: Awaited<ReturnType<typeof readQueue>>) {
  const cursors = [0]
  const seen = new Set<string>()
  for (;;) {
    const after = cursors.at(-1)!
    const page = visible?.after === after ? visible : await readQueue(after, signal)
    const matches = page.items.filter(item => {
      assertArchive(!seen.has(item.id), '队列记录重复，请刷新后重试')
      seen.add(item.id)
      return matchesQueueSlice(item, ref, slice, confirmation)
    })
    assertArchive(matches.length <= 1, '切片对应多条队列记录，请刷新后重试')
    if (matches.length) return { item: matches[0], cursors }
    if (page.next_after === null) {
      // An explicit first enqueue appends to the tail, possibly on a new page.
      if (page.items.length === queuePageSize) cursors.push(page.items.at(-1)!.sequence)
      return { item: null, cursors }
    }
    cursors.push(page.next_after)
  }
}

export const cancelQueued = (id: string) => json<QueueItem>(`${queuePath}/${encodeURIComponent(id)}/cancel`, undefined, {})
