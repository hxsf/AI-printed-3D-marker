import { assetUrl, json, loadVerifiedArtifact, previewSourcePath, sameIdentity } from '../review/api'
import type { CadIdentity, Preview } from '../review/api'
import type { QueueItem, ReadyRecord, ReadySlice, SliceReference } from './api'

type FrozenItem = NonNullable<SliceReference['queue']>
const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/
const sha256 = /^[a-f0-9]{64}$/
const itemPath = (id: string) => `/v1/print-queue/${encodeURIComponent(id)}`

// API records and the original receipt can serialize object keys in different
// orders. Arrays (notably plate order) and every frozen value must still match.
function matches(a: unknown, b: unknown): boolean {
  if (a === b) return true
  if (!a || !b || typeof a !== 'object' || typeof b !== 'object' || Array.isArray(a) !== Array.isArray(b)) return false
  return Object.keys(a).length === Object.keys(b).length &&
    Object.entries(a).every(([key, value]) => Object.hasOwn(b, key) && matches(value, Reflect.get(b, key)))
}

function queueRecordProblem(item: QueueItem) {
  if (!item) return '缺少队列记录，无法复核'
  const verified = item.archive?.status === 'verified' && item.archive.error === null
  const unavailable = item.archive?.status === 'unavailable' && item.archive.error?.code === 'queue_archive_unavailable'
  const binding = item.binding
  if (!(verified || unavailable) || !uuid.test(item.id) || !Number.isSafeInteger(item.sequence) || item.sequence < 1 ||
      item.artifact_base_url !== itemPath(item.id) + '/artifacts/' ||
      !(verified && item.state === 'pending' && item.printable === true && item.cancelled_at === null ||
        unavailable && item.state === 'blocked' && item.printable === false && item.cancelled_at === null ||
        item.state === 'cancelled' && item.printable === false && typeof item.cancelled_at === 'string' && item.cancelled_at) ||
      !uuid.test(binding?.session_id) || !uuid.test(binding?.model_uid) || !binding.cad_identity?.version ||
      !uuid.test(binding.approval?.id) || !uuid.test(binding.approval?.preview_id) ||
      !sha256.test(binding.approval?.model_stl_sha256) || !sha256.test(binding.approval?.manifest_sha256) ||
      !uuid.test(binding.selection?.slice_id) || !uuid.test(binding.selection?.confirmation_id)) {
    return '队列身份或状态不一致，无法复核'
  }
  const files = binding.artifacts
  if (!files?.['plate_1.gcode'] || !files['sliced.3mf'] ||
      !sha256.test(binding.selection.receipt_sha256) || files['receipt.json']?.sha256 !== binding.selection.receipt_sha256 ||
      !sha256.test(binding.effective_config_sha256) || files['effective-config.json']?.sha256 !== binding.effective_config_sha256 ||
      Object.entries(files).some(([name, file]) => !/^[\w.-]+$/.test(name) || name === '.' || name === '..' ||
        !sha256.test(file?.sha256) || !Number.isSafeInteger(file.byte_length) || file.byte_length < 0)) {
    return '队列回执、配置或文件清单缺失或不一致'
  }
}

export function queueProblem(item: QueueItem) {
  return queueRecordProblem(item) ?? (item.archive.status === 'unavailable'
    ? `归档不可用 · ${item.archive.error?.message || '无法核对队列记录'}` : undefined)
}

export function matchesQueueSlice(item: QueueItem, ref: SliceReference, slice: ReadySlice,
  confirmation: NonNullable<ReadySlice['confirmation']>) {
  const { selection } = item.binding
  if (selection.slice_id !== ref.sliceId && selection.confirmation_id !== confirmation.id &&
      selection.receipt_sha256 !== slice.selection.receipt_sha256) return false
  if (queueRecordProblem(item) || item.binding.session_id !== ref.sessionId ||
      item.binding.approval.preview_id !== ref.previewId || !matchesReceipt(item, confirmation, slice.receipt)) {
    throw new Error('队列记录与切片确认或归档不一致')
  }
  return true
}

export function queueReference({ id, sequence, binding }: QueueItem): SliceReference {
  return { sliceId: binding.selection.slice_id, previewId: binding.approval.preview_id,
    sessionId: binding.session_id, label: `队列 #${sequence} · ${binding.cad_identity.version}`,
    queue: { id, sequence, binding } }
}

interface ModelManifest {
  schema: string
  identity: CadIdentity
  artifacts: Record<string, { bytes: number; sha256: string }>
  parameters: Preview['parameters']
}

interface ApprovedPreview extends Preview {
  model_uid: string
  artifact: { sha256: string; byte_length: number; download_url: string }
}

async function readApprovedModel({ session_id, model_uid, cad_identity, approval }: QueueItem['binding'], signal: AbortSignal) {
  const path = '/v1/previews/' + encodeURIComponent(approval.preview_id)
  const preview = await json<ApprovedPreview>(path, signal)
  const snapshot = preview?.snapshot
  if (preview?.id !== approval.preview_id || preview.session_id !== session_id || preview.model_uid !== model_uid ||
      preview.binding_status !== 'bound' || !preview.cad_identity || !sameIdentity(preview.cad_identity, cad_identity) ||
      !snapshot || !Array.isArray(snapshot.artifacts) || snapshot.manifest_sha256 !== approval.manifest_sha256 ||
      preview.artifact?.sha256 !== approval.model_stl_sha256 || preview.artifact.download_url !== path + '/model.stl' ||
      snapshot.artifacts.find(file => file.name === 'model.stl')?.byte_length !== preview.artifact.byte_length ||
      new Set(snapshot.artifacts.map(file => file.name)).size !== snapshot.artifacts.length ||
      snapshot.artifacts.find(file => file.name === 'manifest.json')?.sha256 !== approval.manifest_sha256) {
    throw new Error('来源模型与队列审批不一致')
  }
  const raw = await loadVerifiedArtifact(preview, 'manifest.json', signal)
  const manifest: ModelManifest = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(raw))
  if (manifest.schema !== 'cad-sample-snapshot/v1' || !matches(manifest.identity, cad_identity) ||
      !matches(manifest.parameters, preview.parameters) ||
      manifest.artifacts['model.stl']?.sha256 !== approval.model_stl_sha256) {
    throw new Error('来源模型清单与所审版本不一致')
  }
  for (const name of ['model.stl', 'model.glb', 'geometry-index.json']) {
    const file = snapshot.artifacts.find(file => file.name === name)
    const original = manifest.artifacts[name]
    if (!file || !original || file.sha256 !== original.sha256 || file.byte_length !== original.bytes ||
        (name === 'model.stl' ? file.download_url !== path + '/model.stl' : !assetUrl(preview, name))) {
      throw new Error(`来源模型缺少 ${name} 或与审批清单不符`)
    }
  }
  const version = await json<{ preview_id: string; source: { source_commit_id: string; model_uid: string } | null }>(
    previewSourcePath(preview.id), signal)
  if (version?.preview_id !== preview.id || version.source?.source_commit_id !== preview.source_commit_id ||
      (version.source !== null && version.source?.model_uid !== model_uid)) throw new Error('来源模型与归档源提交不符')
  return preview
}

export async function readQueueReview(ref: SliceReference, pin: FrozenItem, signal: AbortSignal) {
  if (!uuid.test(pin.id)) throw new Error('缺少有效的队列编号')
  const item = await json<QueueItem>(itemPath(pin.id), signal)
  const problem = queueProblem(item)
  if (problem) throw new Error(problem)
  if (item.id !== pin.id || item.sequence !== pin.sequence || !matches(item.binding, pin.binding) ||
      item.binding.session_id !== ref.sessionId || item.binding.approval.preview_id !== ref.previewId ||
      item.binding.selection.slice_id !== ref.sliceId) throw new Error('队列项与所选的冻结记录不一致')
  return { item, preview: await readApprovedModel(item.binding, signal) }
}

function matchesReceipt(item: QueueItem, confirmation: ReadyRecord['confirmation'], receipt: ReadyRecord['result']) {
  const { approval, selection, artifacts } = item.binding
  return confirmation?.id === selection.confirmation_id && confirmation.slice_id === selection.slice_id &&
    confirmation.receipt_sha256 === selection.receipt_sha256 && matches(receipt.job.approval, approval) &&
    matches(artifacts, { ...receipt.artifacts, 'receipt.json': artifacts['receipt.json'] })
}

export function verifyQueueReceipt(item: QueueItem, record: ReadyRecord, receipt: ReadyRecord['result']) {
  if (record.receipt.sha256 !== item.binding.selection.receipt_sha256 || !matches(record.job, receipt.job) ||
      !matches(record.result, receipt) || !matchesReceipt(item, record.confirmation, receipt)) {
    throw new Error('审批、切片确认或回执与队列归档不一致')
  }
  const plates = receipt.slicer_observations.plates
  if (plates.length !== Object.keys(item.binding.artifacts).filter(name => name.endsWith('.gcode')).length ||
      plates.some((plate, index) => {
        const planned = receipt.job.plan.plates[index]
        return !planned || !matches(plate.center_mm, planned.center_mm) || plate.orientation !== planned.orientation ||
          plate.part_id !== planned.part_id || plate.part_stl_sha256 !== planned.part_stl_sha256
      })) throw new Error('打印盘与已确认的切片计划不一致')
}
