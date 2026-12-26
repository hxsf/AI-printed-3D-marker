import { useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react'
import type { ReactNode, RefObject } from 'react'
import { Check, Download, FileText, GitCommitHorizontal, GitCompare, MessageSquare, Paperclip, Send, X } from 'lucide-react'
import { ModelViewport } from './ModelViewport'
import type { Annotation, Preview, SessionAttempt, SessionReview, TrialCandidate } from './api'
import { archiveContextAvailable, assetUrl, matchesAcceptance, previewSourcePath, RequestError } from './api'
import { elementName, previewName } from './names'
import { IconButton } from '../workbench/controls'
import { readDeclaration } from '../parameters/api'
import type { Declaration } from '../parameters/api'
import { activeProvider, managedFilesEnabled, nativeAccess, subscribeNative } from './providerAccess'
import { continuationChoice, createdRootFile, nativeAction, nativeFile, saveCreatedRoot, type NativeTarget } from './nativeDownload'
import { useResource } from './useResource'
import { downloadFile, downloadName, fcstdFile, fcstdType, freecadFile } from './messageFiles'
import type { FileAction, FileReceipt } from './messageFiles'
import { addedPicks, answerProblem, attachmentLabel, candidateOrigin, canSend, confirmationId, confirmTrial, downloadNative, draftAttachment,
  checkedReferences, localInitialReceipt, workerPocket, pocketQuestion, reviewedNative, sameOrigin, trialPath } from './conversation'
import type { Attachment, Draft, Message, SourceAsk, SourceContext, TrialConfirmation, TrialState, TrialStates } from './conversation'
import { ParameterProposal, proposalForMessage } from './ParameterProposal'
import { LiveReply, PreviewCard, SessionRun } from './ConversationCards'
import type { LiveFeed } from './sessionStream'
import { StepDownload } from './StepDownload'
import { boundRoot, canCreate, livePocket, pocketGenerationLimit } from './selectedImport'
import type { SelectedRoot } from './selectedImport'
import { creationQuestion, reviewedCreation, type CreationHistory } from './pocketCreate'
import type { Density } from './ConversationCards'
import { isSampleWall, SampleRecessEdit } from './SampleRecessEdit'
import { baseFor, diffReport } from './geometricDiff'
import type { Materials, OpenMaterialSection } from './previewMaterials'

function AttachmentChip({ item, reveal, edit, origin }: {
  item: Attachment
  origin: string
  reveal: (item: Attachment) => void
  edit?: { checked: boolean; check: (checked: boolean) => void; remove: () => void }
}) {
  const title = attachmentLabel(item.source)
  return <div className="attachment-chip">
    {edit && <input type="checkbox" checked={edit.checked} aria-label={`附带标注 ${title}`}
      onChange={event => edit.check(event.target.checked)}/>}
    <button type="button" aria-label={title} title={`${title} · ${origin}`} onClick={() => reveal(item)}>
      <span>{title}</span><small className="attachment-origin">{origin.split(' · ')[0]}</small>
    </button>
    {edit && <IconButton label={`移除草稿附件 ${title}`} onClick={edit.remove}><X size={13}/></IconButton>}
  </div>
}

const densityOptions: [Density, string][] = [['brief', '简洁'], ['summary', '要点'], ['detail', '详尽']]

export function ConversationDensity({ density, setDensity }: {
  density: Density; setDensity: (density: Density) => void
}) {
  return <div className="segments density" role="group" aria-label="对话操作详情"
    onDragStart={event => event.preventDefault()}>
    {densityOptions.map(([value, label]) => <button type="button" key={value}
      aria-pressed={density === value} onClick={() => setDensity(value)}>{label}</button>)}
  </div>
}

function SentFile({ message, file }: { message: Message; file: FileReceipt }) {
  const [error, setError] = useState('')
  const name = downloadName(file)
  return <div className="sent-file">
    <button type="button" className="attachment-chip" title={name} aria-label={`下载附件 ${name}`}
      onClick={async () => {
        setError('')
        try { await downloadFile(message.session_id, message.id, file) }
        catch (e) { setError(e instanceof Error ? e.message : '下载失败，请重试。') }
      }}><FileText size={14}/><span>{name}</span><Download size={14}/></button>
    {error && <small role="alert" className="compose-status error-text">{error}</small>}
  </div>
}

function messageCaption(message: Message) {
  const text = message.text.trim()
  const lead = text.match(/^[^\r\n。！？!?]+[。！？!?]?/)?.[0]
  return lead || text || (message.attachments[0] ? attachmentLabel(message.attachments[0].source) : message.files?.[0] ? downloadName(message.files[0]) : '已发送消息')
}

// A selected washer also gives plain chat a disabled receipt. Limit this hint
// to explicit thickness edits. Never parse a value or infer a dispatch here.
function savedThicknessTarget(message: Message, session?: SessionReview) {
  const context = message.source_context
  if (message.source_dispatch?.status !== 'disabled' || !session || message.session_id !== session.id ||
      !context?.base_preview_id || !context.source_commit_id || context.clarification_of ||
      message.attachments.length || message.files?.length) return
  const text = message.text.trim().replace(/^(?:请\s*)?(?:把|将)?\s*/, '')
  // Include the documented assignment and offset forms. A mention inside
  // a question or a negated sentence is not a request to open a draft.
  const change = /(?:^|[，,]\s*)(?:我?想)?(?:厚度\s*(?:(?:改|调整?|设置?|变)(?:为|成|到|至|一下)|增加|减少)|(?:修改|调整|设置)(?:一下)?厚度|加厚|减薄)/
  const direct = /^(?:厚度?|thickness(?:_mm)?)\s*(?:[:：]|[+-]?=)?\s*\d/i
  const named = /^(?:set|change|adjust|increase|decrease)\s+(?:the\s+)?thickness(?:_mm)?\b/i
  if (/[?？]$/.test(text) || !(change.test(text) || direct.test(text) || named.test(text))) return
  return session.previews.find(preview => preview.id === context.base_preview_id &&
    preview.source_commit_id === context.source_commit_id && preview.session_id === session.id &&
    preview.binding_status === 'bound' && preview.cad_identity?.part_id === 'square-washer')
}

type OpenDraft = (declaration: Declaration) => void
type OpenDiff = (preview: Preview, pinnedBase?: Preview) => void

// Several restored messages may name the same immutable archive. Share just
// the in-flight read, never a previous answer about rebuild availability.
const pendingDeclarations = new WeakMap<Preview, Promise<Declaration>>()
function messageDeclaration(preview: Preview) {
  const pending = pendingDeclarations.get(preview)
  if (pending) return pending
  const request = readDeclaration(preview.id, AbortSignal.timeout(10_000))
    .finally(() => pendingDeclarations.delete(preview))
  pendingDeclarations.set(preview, request)
  return request
}

const washerFields = [
  ['side_mm', '边长'], ['thickness_mm', '厚度'], ['hole_diameter_mm', '孔径'],
] as const
const washerDimensions = new Map<string, string>(washerFields)
const pocketDimensions = new Map<string, string>([
  ['stock_length_mm', '板长'], ['stock_width_mm', '板宽'], ['stock_thickness_mm', '板厚'],
  ['pocket_length_mm', '槽长'], ['pocket_width_mm', '槽宽'], ['pocket_depth_mm', '槽深'],
])

function PocketArchive({ session, message, preview }: {
  session?: SessionReview; message: Message; preview: Preview
}) {
  const dispatch = message.source_dispatch
  const target = message.source_context
  if (!session || message.session_id !== session.id || message.pcb_trial || message.files?.length ||
      dispatch?.status !== 'accepted' || dispatch.attempt_id !== preview.attempt_id ||
      !target || (dispatch.base_preview_id ?? null) !== target.base_preview_id ||
      (dispatch.source_commit_id ?? null) !== target.source_commit_id ||
      preview.base_preview_id !== target.base_preview_id ||
      preview.input_revision !== target.expected_input_revision + 1 || !workerPocket(preview) ||
      preview.session_id !== session.id || !preview.source_commit_id || !preview.model_uid ||
      preview.model_uid !== session.status.model_uid) return null
  const build = session.attempts[dispatch.attempt_id]
  if (!build || build.session_id !== session.id || build.base_preview_id !== preview.base_preview_id || build.id !== preview.attempt_id ||
      build.input_revision !== preview.input_revision || build.state !== 'completed' ||
      build.worker_job?.phase !== 'completed') return null
  if (dispatch.decision === 'local_initial' && localInitialReceipt(session, message)?.attempt.id !== build.id) return null
  const parent = session.previews.find(row => row.id === target.base_preview_id)
  if (target.base_preview_id === null ? target.source_commit_id !== null :
      (!parent || !workerPocket(parent) || parent.session_id !== session.id ||
        dispatch.decision !== 'provider_parameter' || !target.source_commit_id ||
        parent.source_commit_id !== target.source_commit_id || parent.input_revision >= preview.input_revision ||
        parent.cad_identity?.model_uid !== preview.cad_identity?.model_uid)) return null
  const file = assetUrl(preview, 'model.FCStd')
  const depth = preview.parameters?.pocket_depth_mm
  const before = parent?.parameters?.pocket_depth_mm
  return <div className="conversation-reply" data-source-preview={preview.id}>
    修订 {parent && <>{parent.input_revision} → </>}{preview.input_revision} · 居中矩形盲槽板
    {preview.parameters?.units === 'mm' && Number.isFinite(depth) && <> · 槽深 {Number.isFinite(before) && <>{before} → </>}{depth} mm</>}
    {activeProvider() && <><br/>打开要修改的预览后，可发送「再加深 1 mm」。</>}
    {file && <><br/><a href={file} download={`盲槽板-r${preview.input_revision}-${preview.id}.FCStd`}>下载可编辑 FreeCAD 工程</a></>}
  </div>
}

// A parameter confirmation is a separate build. proposalForMessage has
// already checked its question, proposal hash, originating message and edit.
// A direct edit and a first build use the attempt in the original receipt.
function messageWasher(session: SessionReview | undefined, message: Message, preview: Preview,
  confirmed?: SessionAttempt) {
  const dispatch = message.source_dispatch
  const target = message.source_context
  if (!session || !target || dispatch?.status !== 'accepted' || message.session_id !== session.id ||
      message.pcb_trial || message.files?.length || preview.session_id !== session.id ||
      preview.binding_status !== 'bound' || preview.cad_identity?.part_id !== 'square-washer' ||
      // CAD snapshot IDs and API archive IDs are separate namespaces.
      !preview.model_uid || preview.cad_identity.model_uid !== preview.model_uid ||
      preview.model_uid !== session.status.model_uid || !preview.source_commit_id ||
      (dispatch.base_preview_id ?? null) !== target.base_preview_id ||
      (dispatch.source_commit_id ?? null) !== target.source_commit_id ||
      preview.base_preview_id !== target.base_preview_id) return false
  const build = confirmed ?? session.attempts[dispatch.attempt_id]
  if (!build || build.session_id !== session.id || build.id !== preview.attempt_id ||
      build.state !== 'completed' || build.worker_job?.phase !== 'completed' ||
      build.base_preview_id !== preview.base_preview_id || build.input_revision !== preview.input_revision ||
      build.input_revision !== target.expected_input_revision + (confirmed ? 2 : 1)) return false
  if (dispatch.decision === 'local_initial') {
    const local = localInitialReceipt(session, message)
    return local?.attempt.id === build.id && !local.missing?.length
  }
  if (target.base_preview_id === null) return target.source_commit_id === null && !confirmed
  const parent = session.previews.find(item => item.id === target.base_preview_id)
  return parent?.session_id === session.id && parent.binding_status === 'bound' &&
    parent.cad_identity?.part_id === 'square-washer' &&
    parent.cad_identity.model_uid === preview.cad_identity.model_uid &&
    parent.source_commit_id === target.source_commit_id && !!target.source_commit_id &&
    (build.parameter_edit?.result_preview_id === preview.id ||
      (!confirmed && !build.parameter_edit && dispatch.decision === 'provider_parameter' && addedHoles(parent, preview) > 0))
}

function addedHoles(parent: Preview, preview: Preview) {
  const before = parent.parameters, after = preview.parameters
  if (before?.units !== 'mm' || after?.units !== 'mm' ||
      washerFields.some(([key]) => !Number.isFinite(before[key]) || before[key] !== after[key])) return 0
  const old = before.through_holes_mm ?? [], holes = after.through_holes_mm
  if (!Array.isArray(old) || !Array.isArray(holes) || holes.length <= old.length || holes.length > 12 ||
      holes.some(h => !h || ![h.x_mm, h.y_mm, h.diameter_mm].every(Number.isFinite) || h.diameter_mm <= 0) ||
      old.some((h, i) => !h || h.x_mm !== holes[i].x_mm || h.y_mm !== holes[i].y_mm ||
        h.diameter_mm !== holes[i].diameter_mm)) return 0
  return holes.length - old.length
}

// messageWasher has already matched this completed build, message and frozen
// source commit. Compare only its archived parent and result, never the open tab.
function washerChange(session: SessionReview | undefined, preview: Preview) {
  if (!session || !preview.base_preview_id || !preview.snapshot) return
  const parent = baseFor(preview, session.previews)
  const edit = session.attempts[preview.attempt_id]?.parameter_edit
  if (!parent?.snapshot || parent.model_uid !== preview.model_uid ||
      !Number.isSafeInteger(parent.input_revision) || !Number.isSafeInteger(preview.input_revision) ||
      parent.input_revision >= preview.input_revision || (edit && edit.result_preview_id !== preview.id)) return
  const before = parent.parameters
  const after = preview.parameters
  if (before?.units !== 'mm' || after?.units !== 'mm') return
  const added = !edit && addedHoles(parent, preview)
  let summary = added ? `修订 ${parent.input_revision} → ${preview.input_revision} · 新增 ${added} 个通孔` : undefined
  for (const [id, label] of washerFields) {
    const from = before[id], to = after[id]
    if (!Number.isFinite(from) || !Number.isFinite(to)) return
    if (from === to) continue
    if (!edit || id !== edit.parameter_id || to !== edit.value) return
    summary = `修订 ${parent.input_revision} → ${preview.input_revision} · ${label} ${from} → ${to} mm`
  }
  if (!summary) return
  const report = preview.snapshot.artifacts.filter(a => a.name === diffReport)
  const reviewable = archiveContextAvailable() && assetUrl(preview, diffReport) &&
    report.length === 1 && report[0].byte_length > 0 && /^[0-9a-f]{64}$/.test(report[0].sha256) &&
    [parent, preview].every(p => p.snapshot?.manifest_sha256 && p.cad_identity?.geometry_sha256)
  return { summary, parent, reviewable }
}

function nativeSource(preview: Preview) {
  return preview.binding_status === 'bound' && preview.cad_identity?.version === 'managed-freecad-v1' &&
    preview.source_commit_id && assetUrl(preview, 'source/model.py') && assetUrl(preview, 'model.FCStd')
}

// Only show measured changes shared by these two reopened feature trees.
// New features and placement changes remain visible in the geometric diff.
function nativeChange(parent: Preview, preview: Preview) {
  if (!nativeSource(parent) || parent.model_uid !== preview.model_uid ||
      parent.parameters?.units !== 'mm' || preview.parameters?.units !== 'mm') return
  const before = new Map<string, unknown>(Object.entries(parent.parameters))
  const changes: string[] = []
  for (const [name, value] of Object.entries(preview.parameters)) {
    const old = before.get(name)
    if (!/^[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z]+$/.test(name) ||
        typeof old !== 'number' || typeof value !== 'number' ||
        !Number.isFinite(old) || !Number.isFinite(value) || old === value) continue
    changes.push(`${name} ${old} → ${value} mm`)
  }
  if (changes.length) return changes.slice(0, 3).join(' · ') +
    (changes.length > 3 ? ` 等 ${changes.length} 项` : '')
}

function FrozenFcstd({ message, preview }: { message: Message; preview: Preview }) {
  const file = message.files?.[0]
  const saved = preview.snapshot?.artifacts.find(asset => asset.name === 'origin.FCStd')
  const dispatch = message.source_dispatch
  if (dispatch?.status !== 'accepted' || dispatch.decision !== 'fcstd_import' ||
      dispatch.attempt_id !== preview.attempt_id || preview.session_id !== message.session_id ||
      preview.cad_identity?.version !== 'fcstd-frozen-v1' || preview.binding_status !== 'bound' ||
      preview.source_commit_id || preview.base_preview_id !== null || preview.input_revision !== 1 ||
      file?.media_type !== fcstdType || !saved || saved.sha256 !== file.sha256 ||
      saved.byte_length !== file.byte_length) return null
  const parts = preview.geometry_refs.filter(ref => ref.kind === 'part').map(ref => {
    const name = ref.entity_id
    const label = preview.parameters?.part_labels?.[name]
    return label && label !== name ? label + '（' + name + '）' : name
  })
  return <div className="conversation-reply" data-fcstd-preview={preview.id}>
    <strong>FreeCAD 只读基线 · 修订 {preview.input_revision}</strong><br/>
    {parts.join('、')}<br/>点击上方附件可下载原件。{preview.parameters?.boxes
      ? '已识别独立长方体。打开预览，勾选一条面或边标注，发送要修改的长、宽或高。副本保留工件名称、尺寸和位置，不复制视图或文档元数据。'
      : '仅显示文件中已保存的实体，本版不支持修改。'}
  </div>
}

function BoxCopy({ session, message, preview }: { session?: SessionReview; message: Message; preview: Preview }) {
  const dispatch = message.source_dispatch
  const source = message.source_context
  const parent = session?.previews.find(p => p.id === preview.base_preview_id)
  const file = assetUrl(preview, 'model.FCStd')
  if (!session || !parent || !file || dispatch?.status !== 'accepted' || dispatch.decision !== 'fcstd_parameter' ||
      dispatch.attempt_id !== preview.attempt_id || session.attempts[preview.attempt_id]?.state !== 'completed' ||
      source?.base_preview_id !== parent.id || dispatch.base_preview_id !== parent.id ||
      source.source_commit_id !== null || preview.input_revision !== source.expected_input_revision + 1 ||
      session.id !== message.session_id || [preview, parent].some(p => p.session_id !== session.id ||
        p.cad_identity?.version !== 'fcstd-frozen-v1' || p.binding_status !== 'bound' || p.source_commit_id)) return null
  const changes = Object.entries(preview.parameters?.boxes ?? {}).flatMap(([id, box]) => {
    const before = parent.parameters?.boxes?.[id]
    const labels = { Length: '长', Width: '宽', Height: '高' }
    return (Object.keys(labels) as (keyof typeof labels)[]).flatMap(k => before && before[k] !== box[k]
      ? [id + ' · ' + labels[k] + ' ' + before[k] + ' → ' + box[k] + ' mm'] : [])
  })
  return <div className="conversation-reply" data-box-copy={preview.id}>
    修订 {parent.input_revision} → {preview.input_revision} · {changes.join('、')}<br/>
    <a href={file} download={'FreeCAD-r' + preview.input_revision + '-' + preview.id + '.FCStd'}>下载 FreeCAD 副本</a>
  </div>
}

function ManagedSourceArchive({ session, message, preview, openDiff, correct }: {
  session?: SessionReview; message: Message; preview: Preview; openDiff?: OpenDiff
  correct?: (message: Message, candidate: Preview, parent: Preview) => void
}) {
  const dispatch = message.source_dispatch, source = message.source_context
  if (!session || dispatch?.status !== 'accepted' || (dispatch.decision !== 'provider_source' && dispatch.decision !== 'freecad_file') ||
      !source || !preview.source_commit_id ||
      message.session_id !== session.id || preview.session_id !== session.id ||
      dispatch.attempt_id !== preview.attempt_id || preview.base_preview_id !== source.base_preview_id ||
      dispatch.base_preview_id !== source.base_preview_id || dispatch.source_commit_id !== source.source_commit_id ||
      preview.input_revision !== source.expected_input_revision + 1 || preview.binding_status !== 'bound') return null
  const run = session.attempts[preview.attempt_id]
  if (run?.state !== 'completed' || run.base_preview_id !== source.base_preview_id ||
      run.input_revision !== preview.input_revision) return null
  const native = nativeSource(preview)
  const model = assetUrl(preview, 'source/model.py')
  if (dispatch.decision === 'freecad_file') {
    const original = message.files?.[0]
    const saved = preview.snapshot?.artifacts.find(item => item.name === 'source/model.py')
    if (!native || source.base_preview_id !== null || original?.media_type !== 'text/x-python' ||
        saved?.sha256 !== original.sha256 || saved.byte_length !== original.byte_length) return null
  }
  const parent = source.base_preview_id === null ? null : baseFor(preview, session.previews)
  if (source.base_preview_id === null) {
    if (source.source_commit_id !== null || !model || preview.cad_identity?.model_uid !== session.status.model_uid ||
        preview.cad_identity?.part_id !== 'model') return null
  } else if (!source.source_commit_id || !parent || parent.session_id !== session.id ||
      parent.source_commit_id !== source.source_commit_id || !assetUrl(preview, diffReport)) return null
  const change = native && parent && nativeChange(parent, preview)
  const editable = native && parent && nativeSource(parent) && dispatch.decision === 'provider_source'
  const proof = editable ? session.events.find(e => e.session_id === session.id && e.kind === 'preview' &&
    e.preview_id === preview.id && e.attempt_id === preview.attempt_id)?.payload.source_edit : undefined
  const edit = proof && proof.base_preview_id === parent?.id ? proof : undefined
  const volumes = (['added_mm3', 'removed_mm3'] as const).flatMap(key => {
    const volume = edit?.[key]
    return typeof volume === 'number' && Number.isFinite(volume) && volume > 0
      ? [(key === 'added_mm3' ? '增料 ' : '去料 ') + Number(volume.toPrecision(6)) + ' mm³'] : []
  })
  return <>
    <div className="conversation-reply" data-source-preview={preview.id}>
      {edit?.model_intent && <>模型意图 · {edit.model_intent}<br/></>}
      {editable && parent && <>系统确认 · 修订 {parent.input_revision} → {preview.input_revision}
        {edit?.target_part && <> · {edit.target_part}</>}{edit?.target_pick && <> · 标注 {edit.target_pick}</>}<br/></>}
      {(change || volumes.length > 0) && <><strong>实际变化 · {[change, ...volumes].filter(Boolean).join(' · ')}</strong><br/></>}
      {editable && parent && correct && <button type="button" className="sample-section-button"
        onClick={() => correct(message, preview, parent)}>纠正这次修改</button>}
      {parent && openDiff && <button className="sample-section-button" type="button" onClick={() => openDiff(preview, parent)}>
        <GitCompare size={14}/>审查修订 {parent.input_revision} → {preview.input_revision}
      </button>}
      {native && <><a href={native} download={`CAD-r${preview.input_revision}-${preview.id}.FCStd`}>
        下载可编辑 FreeCAD 工程</a> · </>}
      <a href={previewSourcePath(preview.id)} target="_blank" rel="noreferrer">查看源码清单</a>
      {model && <> · <a href={model} download="model.py">下载 model.py</a></>}
    </div>
    <StepDownload session={session} preview={preview} managedParent={parent}/>
  </>
}

function WasherArchive({ session, preview, open, openDiff }: {
  session?: SessionReview; preview: Preview; open?: OpenDraft; openDiff?: OpenDiff
}) {
  const { data } = useResource(open && preview.id, () => messageDeclaration(preview))
  const manual = open && data?.manual_rebuild_available === true && data.profile === 'cad-source-parameters/v1' &&
    data.parameters.some(p => p.unit === 'mm' && washerDimensions.has(p.id))
  const values = preview.parameters
  const change = washerChange(session, preview)
  return <>
    <div className="conversation-reply" data-source-preview={preview.id}>
      {values?.units === 'mm' && Number.isFinite(values.side_mm) && Number.isFinite(values.thickness_mm) &&
        <>修订 {preview.input_revision} · 方垫片 · 边长 {values.side_mm} mm · 厚 {values.thickness_mm} mm<br/></>}
      {change && (change.reviewable && openDiff
        ? <button className="sample-section-button" type="button" aria-label={`审查变更 · ${change.summary}`}
            title="查看这两个修订的归档差异，保留当前编辑目标"
            onClick={() => openDiff(preview, change.parent)}>
            <GitCompare size={14}/><strong>{change.summary}</strong>
          </button>
        : <><strong>{change.summary}</strong><br/></>)}
      <a href={previewSourcePath(preview.id)} target="_blank" rel="noreferrer">查看源码清单</a>
      {['source/model.py', 'source/dimensions.py', 'source/editable_parameters.py', 'model.FCStd'].map(name => {
        const url = assetUrl(preview, name)
        const filename = name.split('/').at(-1)
        return url && <span key={name}> · <a href={url} download={filename}>下载 {filename}</a></span>
      })}
    </div>
    <StepDownload session={session} preview={preview}/>
    {manual && <button type="button" className="sample-section-button" onClick={() => open(data)}>
      打开修订 {preview.input_revision} 的参数草稿
    </button>}
  </>
}

function SavedThicknessReply({ preview, offline, open }: {
  preview: Preview; offline: boolean; open?: OpenDraft
}) {
  const { data } = useResource(open && preview.id, () => messageDeclaration(preview))
  const manual = open && data?.manual_rebuild_available === true && data.profile === 'cad-source-parameters/v1' &&
    data.parameters.some(parameter => parameter.id === 'thickness_mm' && parameter.unit === 'mm')
  return <>
    <div className="conversation-reply" role="status">
      消息已保存，未启动建模。{offline ? '发送时本标签页未启用在线模型。' : '发送时无法通过对话修改参数。'}
      解锁「模型设置」不会自动重发。
      <br/>{previewName(preview)}。{manual && '可手动修改厚度（thickness_mm）。'}
    </div>
    {manual && <button type="button" className="sample-section-button" onClick={() => open(data)}>
      打开修订 {preview.input_revision} 的参数草稿
    </button>}
  </>
}

type RememberConfirmation = (candidate: TrialCandidate, receipt: TrialConfirmation) => void
type Transfer = { request: string; controller: AbortController }

function TrialReview({ candidate, sid, project, blocked, live, saved, chosen, choose, retrieval, rememberConfirmation, created,
  transfer, pin, canContinue, inspect }: {
  candidate: TrialCandidate; sid: string; project: string; blocked: boolean; live: boolean
  saved?: TrialConfirmation; chosen: boolean; choose: (choice?: string) => void
  pin?: string; canContinue: boolean; created: boolean
  inspect?: () => void
  retrieval?: NativeTarget; rememberConfirmation: RememberConfirmation; transfer: RefObject<Transfer | undefined>
}) {
  const dialog = useRef<HTMLDialogElement>(null)
  const [open, setOpen] = useState(false)
  const submission = useRef<string>(undefined)
  const [confirmation, setConfirmation] = useState<'idle' | 'sending' | 'rejected' | 'unknown'>('idle')
  const [download, setDownload] = useState<'idle' | 'reading' | 'failed'>('idle')
  const pending = useRef<AbortController>(undefined)
  const grant = useSyncExternalStore(subscribeNative, nativeAccess)
  const rebuilt = candidate.identity.version === 'rect-pocket-v2'
  const file = rebuilt && nativeFile(retrieval, candidate)
  const authorized = file && grant && grant.sessionId === sid && grant.projectId === project &&
    !grant.signal.aborted && retrieval
  const confirmed = !!saved
  const choice = authorized && saved ? continuationChoice(authorized, pin) : undefined
  const confirming = confirmation === 'sending'
  useLayoutEffect(() => () => {
    pending.current?.abort()
    if (transfer.current?.controller === pending.current) transfer.current = undefined
  }, [transfer])

  function begin() {
    const controller = new AbortController()
    pending.current = controller
    if (rebuilt) {
      transfer.current?.controller.abort()
      transfer.current = { request: candidate.request_id, controller }
    }
    return controller
  }

  function finish(controller: AbortController) {
    if (transfer.current?.controller === controller) transfer.current = undefined
    pending.current = undefined
  }

  async function confirm() {
    if (blocked || confirming || confirmed || pending.current || (rebuilt && !authorized)) return
    const controller = begin()
    setConfirmation('sending')
    try {
      submission.current ??= confirmationId(sid, project, candidate)
      const action = authorized && grant ? nativeAction(authorized, grant, controller.signal) : undefined
      const receipt = await confirmTrial(sid, project, candidate, submission.current, action)
      action?.signal.throwIfAborted()
      if (!controller.signal.aborted) rememberConfirmation(candidate, receipt)
      setConfirmation('idle')
    } catch (e) {
      setConfirmation(e instanceof RequestError && e.status && e.status < 500 ? 'rejected' : 'unknown')
    } finally {
      finish(controller)
    }
  }

  async function downloadFileCopy() {
    if (!saved || !authorized || !grant || pending.current || blocked) return
    const controller = begin()
    setDownload('reading')
    try {
      await downloadNative(nativeAction(authorized, grant, controller.signal), candidate, saved)
      setDownload('idle')
    } catch {
      setDownload(controller.signal.aborted ? 'idle' : 'failed')
    } finally {
      finish(controller)
    }
  }
  const model = candidate.identity.model_uid
  const label = rebuilt || model === 'public-freecad-partdesign'
    ? '槽深 ' + candidate.before_mm + ' → ' + candidate.after_mm + ' mm，槽底 Z ' + candidate.floor_z_mm +
      ' mm，去料 ' + candidate.removed_mm3?.toFixed(3) + ' mm³'
    : model === 'public-review-fixture-r1'
    ? '左柱高度 ' + candidate.before_mm + ' → ' + candidate.after_mm + ' mm，顶面 Z ' + candidate.left_top_mm + ' mm'
    : '控制板 X ' + candidate.before_mm + ' → ' + candidate.after_mm + ' mm，最小间隙 ' + candidate.gap_mm + ' mm'
  return <div data-trial-request={candidate.request_id}>
    {rebuilt && (created ? '新建根件的只读候选 · ' : '重建副本的只读候选 · ')}{label}
    <button type="button" className="sample-section-button" onClick={() => {
      inspect?.()
      dialog.current?.showModal()
      setOpen(true)
    }}>查看此候选</button>
    {(model === 'public-freecad-pcb' || (rebuilt && pin && saved)) &&
      <button type="button" className="sample-section-button" aria-pressed={chosen}
        disabled={blocked || !live || (rebuilt && (!canContinue || !choice))}
        onClick={() => choose(choice)}>从此候选续改</button>}
    {pin && authorized && !choice && <small>续改还需在「模型设置」中配置本会话的选区模型。</small>}
    <button type="button" className="sample-section-button" disabled={blocked || confirming || confirmed || (rebuilt && !authorized)}
      onClick={() => void confirm()}>{confirmed ? '已选定（私有）' : confirming ? '正在确认…' : '确认此候选'}</button>
    <small>仅保存为私有选择，不会替换原版、发起正式审批或加入打印队列。{file && '选定后可下载此候选的 FCStd 重建副本。'}
      {retrieval?.chain?.length === pocketGenerationLimit && '此分支已达 ' + pocketGenerationLimit + ' 代上限。'}</small>
    {(confirmation === 'rejected' || confirmation === 'unknown') &&
      <small role="alert" className="compose-status error-text">{confirmation === 'rejected'
        ? '未能选定，请核对会话、原版和候选。' : '未核实选定结果。重试将沿用原确认编号。'}</small>}
    {candidate.artifacts.filter(item => item.name.startsWith('model.')).map(item =>
      <a key={item.name} href={item.download_url} className="sample-section-button"
        download={candidate.request_id + '-' + item.name}>下载 {item.name.slice(6).toUpperCase()}</a>)}
    {file && saved && <button type="button" className="sample-section-button"
      disabled={!authorized || blocked || download === 'reading'} onClick={() => void downloadFileCopy()}>
      {download === 'reading' ? '正在核对 FCStd…' : '下载 FCStd'}
    </button>}
    {rebuilt && !file && <small>{candidate.native_file
      ? '当前无法核对本机取件权限或原生文件。' : '此候选没有已登记的 FCStd 副本。'}</small>}
    {file && !authorized && <small>请在「模型设置」中解锁工作台访问口令。私有选定和下载无需模型 Key。</small>}
    {download === 'failed' && <small role="alert" className="compose-status error-text">
      未能核对本机授权或候选文件，未下载。请检查原会话和私有选定回执。
    </small>}
    <dialog ref={dialog} aria-label="只读试算候选" className="directory-dialog" onClose={() => setOpen(false)}
      style={{ width: 'min(860px, 94vw)' }}>
      <form method="dialog">
        <header><strong>{label}</strong><button type="submit">关闭候选</button></header>
        <div style={{ display: 'flex', height: 'min(560px, 68vh)' }}>
          {open && <ModelViewport key={candidate.request_id} preview={candidate} selection={null}
            theme="inherit" tool={{ mode: 'move', motion: 'orbit' }}/>}
        </div>
      </form>
    </dialog>
  </div>
}

function trialCaption(trial: TrialState, adjacent: boolean, pocket = false) {
  switch (trial.status) {
    case 'awaiting_input': {
      if (adjacent && typeof trial.question === 'string' && trial.question.length) return trial.question
      const names = new Map([['operand_mm', pocket ? '槽的加深量' : '左柱加高量'], ['direction', '装配 X 轴的移动方向'], ['magnitude_mm', '总位移'],
        ['harness_insertion_envelope_mm', '线束插拔包络'], ['sweep_size_mm', '线束插拔包络'],
        ['minimum_gap_mm', '最小间隙'], ['delta_x_mm', '沿装配 X 轴的位移']])
      const missing = trial.missing?.map(item => names.get(item) ?? item).join('、')
      if (!adjacent) return missing ? `当时缺少${missing}。` : '此轮试算需要补充信息。'
      const units = trial.missing?.every(item => item.endsWith('_mm')) ? '（毫米）' : ''
      return missing ? `请补充${missing}${units}。` : '试算需要补充信息。'
    }
    case 'queued': return '本地试算已排队。'
    case 'running': return '正在本地试算。'
    case 'preview_only': return '已生成只读候选，原版未变。'
    case 'rejected':
      if (pocket && trial.origin && !adjacent && trial.decision?.kind === 'ask') return '当时缺少槽的加深量。'
      if (trial.reason === 'outside_driver_range') return '超出可调范围，原版未变。'
      if (!pocket && trial.reason === 'insufficient_clearance') return '插拔空间不足，请更正总位移。原版未变。'
      if (trial.reason === 'stale_selection') return '原版或选区已失效，请重新选择。'
      return '试算未通过，原版未变。'
  }
}

// Browsing another candidate cannot silently redirect an answer, even when
// the question's acknowledgement is still in flight.
function pausePocket(value: Draft, viewed?: TrialCandidate): Draft {
  const pending = value.pending
  if (pending?.trial?.pocketChoice && !pending.trial.replyTo && !sameOrigin(pending.trial.origin, viewed)) {
    return { ...value, pending: { ...pending, viewedOther: true } }
  }
  const saved = value.selectedQuestion
  if (!saved?.pocket || saved.pocket.paused || sameOrigin(saved.pocket.origin, viewed)) return value
  return { ...value, selectedQuestion: { ...saved, pocket: { ...saved.pocket, paused: true } } }
}

function CreatedRoot({ preview, root }: { preview: Preview; root: SelectedRoot }) {
  const file = createdRootFile(preview, root)
  const [download, setDownload] = useState<'reading' | 'error'>()
  const transfer = useRef<AbortController>(undefined)
  useLayoutEffect(() => {
    setDownload(undefined)
    return () => transfer.current?.abort()
  }, [preview.session_id, preview.id, root.manifest_sha256, file?.sha256, file?.byte_length])
  async function save() {
    if (transfer.current) return
    const controller = new AbortController()
    transfer.current = controller
    setDownload('reading')
    try {
      await saveCreatedRoot(preview, root, AbortSignal.any([controller.signal, AbortSignal.timeout(30000)]))
      setDownload(undefined)
    } catch {
      if (!controller.signal.aborted) setDownload('error')
    } finally {
      transfer.current = undefined
    }
  }
  return <>已创建可编辑的 FreeCAD 根件，槽深 {root.depth_mm} mm。
    {file && <button type="button" className="sample-section-button" disabled={download === 'reading'} onClick={save}>
      <Download size={13}/>{download === 'reading' ? '正在核对根件…' : '下载根件 FCStd'}
    </button>}
    {(!file || download === 'error') && <small>无法核对根件 FCStd，未下载。请检查根版快照。</small>}
  </>
}

export function Conversation({
  modelLive,
  trials, allowImport, importScope, creation, retrieval, rememberConfirmation, pins, continuationView, localInitial, sourceAsk,
  session, sessions, switchSession, previewId, density, open, reveal, draft, changeDraft, file, fileError, selectFile, messages, send, status, historyError, retryHistory, namePreview, openSection, openDiff, prepareSlice, refreshProject, readError, sliceControls, materials, openMaterial, draftFor, proposalContext,
}: {
  session?: SessionReview; sessions: SessionReview[]; switchSession: (id: string) => void
  materials: Materials; openMaterial: OpenMaterialSection
  previewId?: string; density: Density
  open: (preview: Preview) => void; reveal: (item: Attachment) => void
  draft: Draft; changeDraft: (update: (draft: Draft) => Draft) => void
  file?: File; fileError?: string; selectFile: (file?: File, checked?: boolean) => void
  messages: Message[]; send: (fileAction?: FileAction) => Promise<Message | undefined>
  status?: { sending?: boolean; error?: string; imported?: SelectedRoot; created?: Message }
  allowImport: boolean; importScope: boolean; creation?: CreationHistory
  localInitial?: SourceContext
  sourceAsk?: SourceAsk
  modelLive: LiveFeed
  retrieval?: NativeTarget; rememberConfirmation: RememberConfirmation
  pins?: Record<string, string>; continuationView: boolean
  trials: TrialStates
  proposalContext: () => SourceContext | undefined
  draftFor: (preview: Preview) => OpenDraft | undefined
  historyError?: string; retryHistory: () => void
  namePreview: (id: string) => string
  openSection: (preview: Preview) => void; openDiff: OpenDiff; prepareSlice?: (preview: Preview) => void; refreshProject: () => void; readError?: string; sliceControls?: ReactNode
}) {
  const scroll = useRef<HTMLDivElement>(null)
  const composer = useRef<HTMLTextAreaElement>(null)
  const picker = useRef<HTMLInputElement>(null)
  const transfer = useRef<Transfer>(undefined)
  const managedFiles = useSyncExternalStore(subscribeNative, managedFilesEnabled)
  const frozenFile = draft.file?.checked && !draft.file.native && fcstdFile(file)
  const sourceFile = draft.file?.checked && freecadFile(file)
  const emptyTarget = session?.status.state === 'idle' && session.status.input_revision === 0 && !session.previews.length
  const native = draft.file?.native
  const fileName = file?.name ?? (native ? 'FCStd 文件' : 'STEP 文件')
  const importing = native && Boolean(status?.sending || status?.imported)
  const imported = boundRoot(session, draft.importRoot)
  const creating = importScope && canCreate(session)
  const created = reviewedCreation(session, creation, draft)
  const [jumped, setJumped] = useState<{ session?: string; id: number }>()
  const [hint, setHint] = useState<{ session?: string; text: string }>()
  const [offlineSends, setOfflineSends] = useState(() => new Set<Message>())
  const checked = draft.attachments.filter(item => item.checked)
  const binding = sourceAsk?.binding
  const parent = binding?.base
  const added = binding && !draft.pending ? addedPicks(binding, checked) : []
  const onOriginal = binding && proposalContext()?.clarification_of === sourceAsk?.id
  const ordinary = useSyncExternalStore(subscribeNative, activeProvider)
  const replyLocked = sourceAsk && !ordinary?.managed
  const answerError = binding && answerProblem(binding, draft)
  const waiting = sourceAsk && (!onOriginal || replyLocked || Boolean(answerError))
  const boxPick = checked.length === 1 && 'annotation' in checked[0] && activeProvider()?.managed
    ? checked[0].annotation.reference : undefined
  const editContext = !draft.pending && !status?.sending && !historyError && !readError && !draft.file?.checked &&
    (!checked.length || activeProvider()?.managed) && activeProvider() && proposalContext()
  const nativeBase = editContext && session?.previews.find(p => p.id === editContext.base_preview_id &&
    p.source_commit_id === editContext.source_commit_id && p.session_id === session.id && nativeSource(p))
  const boxBase = editContext && session?.previews.find(p => p.id === editContext.base_preview_id &&
    p.cad_identity?.version === 'fcstd-frozen-v1' && p.parameters?.boxes && p.session_id === session.id)
  const boxName = boxBase && boxPick?.preview_id === boxBase.id ? boxPick.entity_id.split('/')[0] : undefined
  const selectedBox = boxBase && boxName && boxBase.parameters?.boxes?.[boxName]
  const refs = nativeBase ? checkedReferences(nativeBase, checked) : undefined
  const owners = new Set(refs?.map(ref => ref.entity_id.split('/')[0]))
  const multipart = nativeBase && nativeBase.geometry_refs.filter(ref => ref.kind === 'part').length > 1
  const newest = messages.at(-1)?.id
  const lastTrial = messages.filter(row => row.pcb_trial).at(-1)?.id
  const live = session?.status.pcb_trial_available === true &&
    (!(session.status.selected_root || draft.importRoot) || Boolean(importScope && imported && livePocket(session)))
  const readable = live || session?.status.pcb_trial_history_available === true
  const blocked = Boolean(draft.pending || status?.sending || historyError || readError)
  const origin = draft.pending?.payload.pcb_trial?.origin ?? draft.trialOrigin
  const sourceCandidate = origin && trials[origin.request_id]?.candidate
  const resumeOnly = session?.status.selected_pocket_continuation === 'resume-v1'
  const question = imported && pocketQuestion(draft, messages, trials, imported)
  const answering = !!question && draft.trialReply === question.requestId && sameOrigin(origin, question.parent)
  const conflict = Boolean(draft.file?.checked || draft.attachments.some(item => item.checked) || (draft.trialReply && !answering))
  const choice = draft.pending?.trial?.pocketChoice ?? draft.pocketChoice
  const grant = useSyncExternalStore(subscribeNative, nativeAccess)
  const currentChoice = origin && retrieval && grant && continuationChoice(retrieval, pins?.[origin.request_id])
  const verifiedChoice = !choice || choice === currentChoice
  const questionChoice = question && retrieval && grant && continuationChoice(retrieval, pins?.[question.parent.request_id])
  const canAnswer = !!question?.binding && questionChoice === question.binding.choice && continuationView && !conflict && live && !blocked
  const reply = draft.trialReply ? trials[draft.trialReply] : undefined
  const isPocket = (context?: SourceContext) => (imported && context?.base_preview_id === imported.preview_id) || session?.previews.find(row =>
    row.id === context?.base_preview_id)?.cad_identity?.model_uid === 'public-freecad-partdesign'
  const anchorId = (id: number) => `user-message-${session?.id}-${id}`
  const selected = jumped?.session === session?.id ? jumped?.id : newest

  const correction = draft.correction
  const redoParent = correction && session?.previews.find(p => p.id === correction.parent &&
    p.source_commit_id === correction.commit && nativeSource(p))
  const redoCandidate = correction && session?.previews.find(p => p.id === correction.candidate &&
    p.base_preview_id === correction.parent && nativeSource(p))

  function correct(message: Message, candidate: Preview, parent: Preview) {
    const provider = activeProvider()
    if (!provider?.managed || !parent.source_commit_id || blocked) return
    const restored = crypto.randomUUID()
    const pin = { candidate: candidate.id, parent: parent.id, commit: parent.source_commit_id,
      providerVersion: provider.version, restored }
    // Keep explicit new selections. Otherwise recall the original numbered picks in order.
    const marks = message.attachments.flatMap(({ source, preview_id }) =>
      source.kind === 'annotation' && preview_id === parent.id && source.annotation.reference.preview_id === parent.id
        ? [{ annotation: source.annotation, view: source.view, checked: true, version: restored }] : [])
    open(parent)
    changeDraft(value => {
      if (value.attachments.some(item => item.checked)) return { ...value, correction: pin }
      const recalled = marks.filter(mark => !value.attachments.some(item =>
        'annotation' in item && item.annotation.id === mark.annotation.id))
      return { ...value, correction: pin, attachments: [...recalled, ...value.attachments] }
    })
    composer.current?.focus({ preventScroll: true })
  }

  function resumeQuestion() {
    if (!canAnswer || !question) return
    changeDraft(value => {
      const saved = value.selectedQuestion
      if (!saved?.pocket || saved.requestId !== question.requestId || saved.pocket.choice !== questionChoice) return value
      return { ...value, trialReply: undefined, trialOrigin: undefined, pocketChoice: undefined,
        selectedQuestion: { ...saved, pocket: { ...saved.pocket, paused: false } } }
    })
    composer.current?.focus({ preventScroll: true })
  }

  const restartCreation = creating && session?.projectId && <button type="button"
    className="sample-section-button" disabled={blocked} onClick={() => {
      if (!session.projectId) return
      const scope = { sessionId: session.id, projectId: session.projectId }
      changeDraft(value => ({ ...value, create: { ...scope, question: value.create?.question,
        restart: !value.create?.restart } }))
      composer.current?.focus({ preventScroll: true })
    }}>{draft.create?.restart ? '取消重新描述' : '重新描述'}</button>

  async function submitMessage() {
    // Only a first send in this tab gives us local context. History and
    // uncertain retries must not inherit the current tab's authorization.
    const offline = !draft.pending && !activeProvider()
    const receipt = await send()
    if (offline && receipt && savedThicknessTarget(receipt, session)) {
      setOfflineSends(previous => new Set(previous).add(receipt))
    }
  }

  function changeRow(message: Message) {
    const current = transfer.current
    if (current && current.request !== message.pcb_trial?.request_id) current.controller.abort()
  }

  function jump(message: Message) {
    const id = message.id
    const target = document.getElementById(anchorId(id))
    if (!target || !scroll.current) return
    changeRow(message)
    setJumped({ session: session?.id, id })
    setHint(undefined)
    target.focus({ preventScroll: true })
    scroll.current.scrollTop += target.getBoundingClientRect().top - scroll.current.getBoundingClientRect().top - 8
  }

  function answerWith(attachment: Attachment) {
    if (attachment.source.kind !== 'annotation') return
    const { annotation, view } = attachment.source
    const selected = { annotation, view, checked: true, version: crypto.randomUUID() }
    changeDraft(value => {
      const index = value.attachments.findIndex(item => 'annotation' in item && item.annotation.id === annotation.id)
      const attachments = [...value.attachments]
      if (index < 0) attachments.push(selected)
      else attachments[index] = selected
      return { ...value, attachments }
    })
    composer.current?.focus({ preventScroll: true })
  }
  useEffect(() => {
    if (newest && scroll.current) scroll.current.scrollTop = scroll.current.scrollHeight
  }, [newest, session?.id])
  const attempts = Object.values(session?.attempts ?? {})
  // Offline first builds can have a plain message receipt. Use the API's
  // original acceptance binding, never message text, order or the latest job.
  const accepted = new Map<number, string>()
  for (const event of session?.events ?? []) {
    const attempt = session?.attempts[event.attempt_id]
    if (attempt?.worker_job && event.payload.message_id && matchesAcceptance(event, attempt)) {
      accepted.set(event.payload.message_id, attempt.id)
    }
  }
  function acceptedAttempt(message: Message) {
    if (created?.message === message) return created.preview?.attempt_id
    if (!message.source_dispatch) return accepted.get(message.id)
    return message.source_dispatch.status === 'accepted' ? message.source_dispatch.attempt_id : undefined
  }
  const messageAttemptIds = new Set(messages.map(acceptedAttempt))
  const current = session?.status.state === 'running' && session.status.current_attempt_id
    ? session.attempts[session.status.current_attempt_id] : undefined
  const running = session && current?.state === 'running' && current.session_id === session.id &&
    current.input_revision === session.status.input_revision && !session.events.some(event =>
      event.attempt_id === current.id && event.kind === 'attempt_finished')
    ? current : undefined
  // An active attempt can be visible before its POST receipt. Never guess
  // that the latest message owns it. Until matched, show one line at the end.
  const liveMessage = running && messages.find(message => acceptedAttempt(message) === running.id ||
    (!message.source_dispatch && message.id === running.source_dialogue?.message_id))
  const progress = running && <LiveReply key={running.id} feed={modelLive} attempt={running}/>
  const parameterRuns = attempts.filter(attempt => attempt.worker_job && attempt.parameter_edit &&
    (attempt.id === session?.status.current_attempt_id || attempt.worker_job.phase === 'cancelled') &&
    !messageAttemptIds.has(attempt.id) && !attempt.source_dialogue?.message_id)
  const turns = attempts.filter(attempt => !messageAttemptIds.has(attempt.id) &&
    !(running?.id === attempt.id && draft.pending?.providerVersion && !draft.pending.selectedAgentMode) &&
    !((draft.pending?.create || draft.create || draft.createdBy || creation) && attempt.id === session?.status.current_attempt_id) &&
    !attempt.sample_recess_edit && !attempt.parameter_edit && !attempt.source_dialogue?.message_id)
  const otherCandidates = session?.previews.filter(preview => {
    const attempt = session.attempts[preview.attempt_id]
    return materials.has(preview.id) && ((attempt?.parameter_edit && !attempt.source_dialogue?.message_id) ||
      (attempt?.sample_recess_edit && !session.status.sample_recess_edit_available))
  })
  return <div className="conversation">
    {sessions.length > 1 && <label className="session-select">当前会话
      <select value={session?.id ?? ''} onChange={event => switchSession(event.target.value)}>
        {sessions.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
      </select>
    </label>}
    <div className="conversation-flow">
      <div className="conversation-scroll" ref={scroll}>
        {session?.fixtureReplay && <div className="fixture-label"><MessageSquare size={13}/>公开样件回放</div>}
        {!running && !turns.length && !messages.length && !parameterRuns.length && !historyError && <div className="panel-empty">暂无对话记录</div>}
        {turns.map(attempt => {
          const { id } = attempt
          const events = session?.events.filter(event => event.attempt_id === id) ?? []
          const previews = session?.previews.filter(preview => preview.attempt_id === id) ?? []
          return <article className="turn" key={id}>
            {!attempt.worker_job && <div className="conversation-user">{attempt.goal}</div>}
            <SessionRun session={session} attempt={attempt} events={events} density={density}
              refresh={refreshProject} readError={readError}/>
            {events.map(event => {
              const preview = event.kind === 'preview' && previews.find(preview => preview.id === event.preview_id)
              return preview && <PreviewCard key={preview.id} preview={preview}
                active={preview.id === previewId} onOpen={() => open(preview)}
                materials={materials.get(preview.id)} openMaterial={openMaterial}/>
            })}
            {previews.filter(preview => !events.some(event => event.kind === 'preview' && event.preview_id === preview.id))
              .map(preview => <PreviewCard key={preview.id} preview={preview}
                active={preview.id === previewId} onOpen={() => open(preview)}
                materials={materials.get(preview.id)} openMaterial={openMaterial}/>)}
          </article>
        })}
        {messages.map(message => {
          const acceptedId = acceptedAttempt(message)
          const sourceIds = new Set(attempts.filter(attempt => attempt.source_dialogue?.message_id === message.id ||
            attempt.id === acceptedId).map(attempt => attempt.id))
          if (acceptedId) sourceIds.add(acceptedId)
          const sourceEvents = session?.events.filter(event => sourceIds.has(event.attempt_id)) ?? []
          const dispatch = message.source_dispatch
          const fields = localInitialReceipt(session, message)?.missing
          const labels = message.local_initial === 'rect-pocket-create-v1' ? pocketDimensions : washerDimensions
          const ask = Array.isArray(fields) && fields.length && fields.every(field => labels.has(field))
            ? fields.map(field => labels.get(field)).join('、') : undefined
          const sourcePreviews = dispatch?.status === 'pocket_create'
            ? created?.message === message && created.preview ? [created.preview] : []
            : session?.previews.filter(preview => sourceIds.has(preview.attempt_id)) ?? []
          const corrected = message.source_context?.correction_of && session?.previews.find(p =>
            p.id === message.source_context?.correction_of && p.base_preview_id === message.source_context.base_preview_id)
          const sourceAttempt = acceptedId ? session?.attempts[acceptedId] : undefined
          const bound = proposalForMessage(session, message, sourceAttempt, sourceEvents)
          const savedTarget = !sourceIds.size && savedThicknessTarget(message, session)
          const trial = message.pcb_trial && trials[message.pcb_trial.request_id]
          const replying = Boolean(trial && trial.request_id === draft.trialReply)
          const candidate = trial?.candidate
          const pocket = Boolean(trial && isPocket(message.source_context))
          const parent = trial?.origin && trials[trial.origin.request_id]?.candidate
          const target = retrieval && trial && candidate && pocket ? reviewedNative(retrieval, trials, trial) : undefined
          return <article className="turn sent-message" key={message.id} id={anchorId(message.id)} tabIndex={-1}
            aria-label="已发送消息" onClickCapture={() => changeRow(message)}>
          {message.text.trim() && <div className="conversation-user">{message.text}</div>}
          {corrected && <small>纠正修订 {corrected.input_revision}</small>}
          {dispatch?.status === 'pocket_create' && <div className="conversation-reply" role="status">
            {creation?.valid && dispatch.action === 'ask' ? <>
              {creationQuestion(dispatch.missing)}
              {message.id === newest && restartCreation}
            </> : created?.message === message && created.preview && imported
              ? <CreatedRoot key={created.preview.id} preview={created.preview} root={imported}/>
              : '尚未核对建根回执与根版快照，请先查看原会话。'}
          </div>}
          {message.attachments.length > 0 && <div className="attachment-list sent-attachments" aria-label="已发送附件">
            {message.attachments.map(item => <AttachmentChip key={item.id} item={item} reveal={reveal} origin={namePreview(item.preview_id)}/>)}
          </div>}
          {message.files?.map(item => <SentFile key={item.version} message={message} file={item}/>)}
          {message.pcb_trial && session && !readable &&
            <div className="conversation-reply" role="status">此消息已保存，当前无法连接本地试算宿主。</div>}
          {message.pcb_trial && readable && !trial &&
            <div className="conversation-reply" role="status">
              {trial === null ? '消息已保存，暂时无法核对试算状态。' : '正在核对试算状态…'}
            </div>}
          {trial && <div className="conversation-reply" role="status">
            {trialCaption(trial, message.id === newest, pocket)}
            {parent && <small>续改来源 · 候选{pocket ? '槽深' : ' X'} {parent.after_mm} mm · {parent.request_id.slice(0, 8)}</small>}
            {trial.status === 'preview_only' && <a href={trialPath(message.session_id, trial.request_id)}
              target="_blank" rel="noreferrer">查看此试算回执</a>}
            {!live && (candidate || message.id === lastTrial) &&
              <small>{pocket ? (retrieval ? '当前为历史模式，无法启动本地试算。' : '当前仅可查看历史，无法启动本地试算。')
                : '当前仅可查看历史和确认候选，无法启动本地试算。'}</small>}
            {candidate && session?.projectId && <TrialReview
              key={[session.id, session.projectId, trial.request_id, candidate.candidate_id, candidate.manifest_sha256,
                candidate.native_file?.sha256, trial.confirmation?.confirmation_id,
                target?.chain?.slice(0, -1).flatMap(link => [link.trial.request_id, link.trial.confirmation?.confirmation_id,
                  link.candidate.native_file?.sha256]).join('/')].join('/')}
              candidate={candidate} sid={session.id} project={session.projectId} live={live} created={!!created}
              blocked={blocked || (pocket && !live && !retrieval)}
              saved={trial.confirmation} retrieval={target}
              pin={pins?.[trial.request_id]} canContinue={continuationView && !conflict}
              rememberConfirmation={rememberConfirmation} transfer={transfer}
              inspect={pocket && (draft.selectedQuestion?.pocket || draft.pending?.trial?.pocketChoice)
                ? () => changeDraft(value => pausePocket(value, candidate)) : undefined}
              chosen={verifiedChoice && (!draft.trialReply || answering) && sameOrigin(origin, candidate)}
              choose={next => {
                if (canAnswer && question?.parent.request_id === candidate.request_id) return resumeQuestion()
                changeDraft(value => {
                  const cancel = !value.trialReply && sameOrigin(value.trialOrigin, candidate) && value.pocketChoice === next
                  return { ...(next ? pausePocket(value) : value), trialReply: undefined, pocketChoice: cancel ? undefined : next,
                    trialOrigin: cancel ? undefined : candidateOrigin(candidate) }
                })
                composer.current?.focus({ preventScroll: true })
              }}/>}
            {((trial.status === 'awaiting_input' && message.id === newest) ||
              (!pocket && (trial.status === 'preview_only' || trial.status === 'rejected') &&
                trial.reason !== 'stale_selection' && message.id === lastTrial)) &&
              <button type="button" className="sample-section-button" aria-pressed={replying}
                disabled={pocket && trial.origin ? !canAnswer : blocked || !live || (pocket && (resumeOnly || !!choice))} onClick={() => {
                  if (pocket && trial.origin) return resumeQuestion()
                  changeDraft(value => ({ ...value, trialReply: replying ? undefined : trial.request_id,
                    trialOrigin: !replying && trial.status === 'awaiting_input' ? trial.origin : undefined }))
                  composer.current?.focus({ preventScroll: true })
                }}>{trial.status === 'awaiting_input' ? '补答此试算' : '更正原版总量'}</button>}
          </div>}
          {savedTarget && <SavedThicknessReply preview={savedTarget} offline={offlineSends.has(message)}
            open={draftFor(savedTarget)}/>}
          {bound && <ParameterProposal key={bound.proposal.proposal_id} bound={bound}
            previewId={previewId} context={proposalContext} projectId={session?.projectId} refresh={refreshProject}
            blocked={Boolean(status?.sending || draft.pending || historyError || readError)}/>}
          {ask && <div className="conversation-reply" role="status">请补充{ask}（毫米）。</div>}
          <SessionRun session={session} attempt={bound?.build ?? sourceAttempt}
            events={bound || ask ? sourceEvents.filter(e => e.attempt_id !== acceptedId ||
              (e.payload.stage !== 'scripted_reply' && !(ask && e.kind === 'progress' && !e.payload.stage))) : sourceEvents}
            density={density} refresh={refreshProject} readError={readError}/>
          {message === liveMessage && progress}
          {sourcePreviews.map(preview => <PreviewCard key={preview.id} preview={preview}
            caption={nativeSource(preview) && activeProvider() ? `打开修订 ${preview.input_revision} 并选为修改起点` : undefined}
            active={preview.id === previewId} onOpen={() => open(preview)}
            materials={materials.get(preview.id)} openMaterial={openMaterial}/>)}
          {dispatch?.status === 'accepted' && dispatch.decision === 'fcstd_import' &&
            (sourceAttempt?.state === 'failed'
              ? <div className="conversation-reply">未建立只读基线。请确认文件已重算并保存了独立可见实体，不含链接或嵌套装配，再在新会话导入。原附件仍可下载。</div>
              : sourcePreviews.map(p => <FrozenFcstd key={p.id} message={message} preview={p}/>))}
          {dispatch?.status === 'accepted' && dispatch.decision === 'fcstd_parameter' &&
            sourcePreviews.map(p => <BoxCopy key={p.id} session={session} message={message} preview={p}/>)}
          {dispatch?.status === 'accepted' && (dispatch.decision === 'provider_source' || dispatch.decision === 'freecad_file') &&
            sourcePreviews.map(preview => <ManagedSourceArchive key={preview.id} session={session}
              message={message} preview={preview} openDiff={readError || historyError ? undefined : openDiff}
              correct={blocked || correction || draft.file || origin || draft.create || !activeProvider()?.managed
                ? undefined : correct}/>)}
          {sourcePreviews.filter(workerPocket).map(preview =>
            <PocketArchive key={preview.id} session={session} message={message} preview={preview}/>)}
          {sourcePreviews.map(preview => messageWasher(session, message, preview, bound?.build) &&
            <WasherArchive key={preview.id} session={session} preview={preview} open={draftFor(preview)}
              openDiff={readError || historyError ? undefined : openDiff}/>)}
          {!sourceIds.size && session?.status.sample_recess_edit_available && message.attachments
            .filter(item => isSampleWall(item, session.previews))
            .map(item => <SampleRecessEdit key={item.id} session={session} message={message} attachment={item}
              density={density} previewId={previewId} open={open} openSection={openSection} openDiff={openDiff} prepareSlice={prepareSlice} refresh={refreshProject}
              readError={readError} materials={materials} openMaterial={openMaterial} answer={() => answerWith(item)}/>)}
        </article>})}
        {!liveMessage && progress}
        {parameterRuns.map(attempt => <article className="turn" key={attempt.id}>
          <SessionRun manual session={session} attempt={attempt} density={density} refresh={refreshProject} readError={readError}
            events={session?.events.filter(event => event.attempt_id === attempt.id) ?? []}/>
        </article>)}
        {otherCandidates?.map(preview => <article className="turn" key={preview.id}>
          <PreviewCard preview={preview} active={preview.id === previewId} onOpen={() => open(preview)}
            materials={materials.get(preview.id)} openMaterial={openMaterial}/>
        </article>)}
        {sliceControls}
        {readError && session && <div className="panel-empty" role="alert">无法更新执行状态 <button type="button" onClick={refreshProject}>重试</button></div>}
        {historyError && <div className="panel-empty" role="alert">无法读取消息记录 <button type="button" onClick={retryHistory}>重试</button></div>}
      </div>
      {messages.length > 0 && <nav className="message-scale" aria-label="用户消息刻度">
        <div className="message-ticks">
          {messages.map(message => {
            const caption = messageCaption(message)
            const show = () => setHint({ session: session?.id, text: caption })
            return <button type="button" key={message.id} className="message-tick"
              aria-label={`跳到消息：${caption}`} aria-controls={anchorId(message.id)}
              aria-current={selected === message.id || undefined}
              onClick={() => jump(message)} onMouseEnter={show} onFocus={show}
              onMouseLeave={() => setHint(undefined)} onBlur={() => setHint(undefined)}/>
          })}
        </div>
      </nav>}
      {hint && hint.session === session?.id && <div className="message-tick-hint" role="tooltip">{hint.text}</div>}
    </div>
    <div className="conversation-draft">
      {draft.attachments.length > 0 && <div className="attachment-list" aria-label="标注附件">
        {draft.attachments.map(item => {
          const attachment = draftAttachment(item)
          return <AttachmentChip key={attachment.id} item={attachment} reveal={reveal} origin={namePreview(attachment.preview_id)} edit={{
            checked: item.checked,
            check: checked => {
              const version = crypto.randomUUID()
              changeDraft(draft => ({ ...draft, attachments: draft.attachments.map(entry =>
                draftAttachment(entry).id === attachment.id ? { ...entry, checked, version } : entry) }))
            },
            remove: () => changeDraft(draft => ({ ...draft, attachments: draft.attachments.filter(entry =>
              draftAttachment(entry).id !== attachment.id) })),
          }}/>
        })}
      </div>}
      {/* Keep the textarea's native undo history and the file picker scoped to this session. */}
      <form key={session?.id} className="compose" onSubmit={event => { event.preventDefault(); void submitMessage() }}>
        {draft.file && <div className="attachment-chip compose-file">
          <input type="checkbox" checked={draft.file.checked} aria-label={`附带文件 ${fileName}`}
            disabled={!file || native} onChange={event => selectFile(file, event.target.checked)}/>
          <span title={fileName}>{fileName}</span>
          <IconButton type="button" label={`移除文件 ${fileName}`} disabled={importing} onClick={() => selectFile()}><X size={13}/></IconButton>
        </div>}
        <textarea ref={composer} rows={2} value={draft.message} aria-label="对话草稿" disabled={!session}
          placeholder={sourceAsk ? parent && binding?.decision === 'provider_source'
            ? '直接补答或勾选新标注，原标注会保留…' : '直接回答上方追问…'
            : correction ? '补充哪里需要改，可以重新勾选标注…' : localInitial && !activeProvider() && !draft.file?.checked
            ? localInitial.clarification_of ? '补充上方所问尺寸（毫米）…' : '做方垫片，或做一块板，顶面居中开一个矩形盲槽…'
            : '描述你想改什么…'}
          onChange={event => {
            const message = event.target.value
            const textVersion = crypto.randomUUID()
            const scope = session?.status.selected_create_available && session?.projectId
              ? { sessionId: session.id, projectId: session.projectId } : undefined
            const question = activeProvider() ? undefined : localInitial?.clarification_of
            changeDraft(draft => ({ ...draft, message, textVersion, create: draft.create ?? scope,
              replyingTo: message.trim() && !draft.pending ? sourceAsk?.id : undefined,
              localQuestion: message.trim() && !draft.pending ? draft.localQuestion ?? question : undefined }))
          }}/>
        <input hidden ref={picker} type="file" accept={managedFiles ? '.step,.stp,.py,.FCStd' : allowImport ? '.step,.stp,.FCStd' : '.step,.stp'}
          aria-label={managedFiles ? '选择 STEP、FCStd 或 FreeCAD model.py' : allowImport ? '选择 STEP 或 FCStd 文件' : '选择 STEP 文件'}
          onChange={event => {
            const picked = event.currentTarget.files?.[0]
            event.currentTarget.value = ''
            if (picked) selectFile(picked)
          }}/>
        <IconButton type="button" label="添加文件"
          disabled={!session || importing || !!correction || !!sourceAsk || !!session.status.selected_create_available || !!draft.create}
          onClick={() => picker.current?.click()}>
          <Paperclip size={17}/></IconButton>
        <IconButton type="submit" label={(draft.pending || draft.file?.ticket) && !status?.sending ? '重试上次发送' : '发送消息'}
          disabled={!session || waiting || status?.sending || !!status?.imported || !!(draft.pending?.create && created) || !canSend(draft, fileError)}>
          <Send size={18}/></IconButton>
      </form>
      {(frozenFile || sourceFile) && !draft.pending && !fileError && <small className="compose-status">
        {!managedFiles ? '请在模型设置解锁受管工作台，无需模型 Key。' :
          !emptyTarget ? '要导入或构建首版，请新建空白会话。' : <>
            <button type="button" className="sample-section-button"
              disabled={Boolean(status?.sending || historyError || readError || checked.length || draft.message.trim())}
              onClick={() => void send(frozenFile ? 'import_fcstd' : 'build_freecad')}>
              {frozenFile ? '只读导入 FCStd' : '构建 FreeCAD 首版'}</button>
            {checked.length || draft.message.trim() ? '请先移除文字和标注。'
              : frozenFile ? '仅读取已保存的实体，不运行宏。普通发送仅保存附件。'
              : '隔离执行原文件，不发给模型。普通发送仅保存附件。'}
          </>}
      </small>}
      {sourceAsk && <small className="compose-status" role="status">
        {binding ? <>
          {parent ? '补答修订 ' + parent.input_revision : '补答新建模型'}
          {' · '}{binding.question}
          <button type="button" onClick={() => jump(binding.original)}>查看原消息</button>
          {binding.original.attachments.length > 0 && <> · 沿用原标注 {binding.original.attachments.map(({ source }, i) =>
            (i + 1) + ' ' + (source.kind === 'annotation' ? elementName(source.annotation.reference) : attachmentLabel(source))).join('、')}</>}
          {!answerError && added.length > 0 && <> · 新增标注 {added.map(({ source }, i) =>
            (binding.original.attachments.length + i + 1) + ' ' +
              (source.kind === 'annotation' ? elementName(source.annotation.reference) : attachmentLabel(source))).join('、')}</>}
          {!onOriginal && (parent ? <> · 当前视图与原版不符，已暂停发送。
            <button type="button" onClick={() => open(parent)}>回到原版</button></>
            : ' · 请先核对原会话，已暂停发送。')}
          {onOriginal && (checked.length > 0 || draft.file?.checked) && answerError}
        </> : <>尚未核对原追问或版本已变化，已保留草稿。<button type="button" onClick={retryHistory}>刷新历史</button></>}
        {replyLocked && ' 请先在「模型设置」中解锁原配置。'}
        {!draft.pending && <button type="button" disabled={status?.sending} onClick={() => {
          changeDraft(value => ({ ...value, replyingTo: undefined, separateRequest: true }))
          composer.current?.focus({ preventScroll: true })
        }}>另发新要求</button>}
      </small>}
      {draft.separateRequest && !draft.pending && !correction && <small className="compose-status">
        已退出补答，不沿用原追问和标注。
        <button type="button" onClick={() => changeDraft(value => ({ ...value, separateRequest: undefined }))}>恢复补答</button>
      </small>}
      {!sourceAsk && boxBase && <small className="compose-status" data-box-base={boxBase.id}>
        FreeCAD 修订 {boxBase.input_revision} · {selectedBox
          ? <>{boxName} · 长 × 宽 × 高 {selectedBox.Length} × {selectedBox.Width} × {selectedBox.Height} mm · 单改一项，另存副本</>
          : '请勾选本版一个长方体的面或边标注，才能修改副本'}
      </small>}
      {correction && <small className="compose-status" role="status">
        {redoCandidate && redoParent ? <>纠正修订 {redoCandidate.input_revision} · 从父版 {redoParent.input_revision} 重改，保留原候选。
          随附原请求、标注引用和改动摘要。
          {!draft.pending && (!nativeBase || nativeBase.id !== redoParent.id) &&
            <button type="button" onClick={() => open(redoParent)}>回到父版</button>}</> : '无法核对纠偏版本。'}
        {!draft.pending && <button type="button" onClick={() => changeDraft(value => ({ ...value,
          correction: undefined, attachments: value.attachments.filter(mark => mark.version !== correction.restored)
        }))}>取消纠偏</button>}
      </small>}
      {!sourceAsk && nativeBase && (!correction || nativeBase.id === correction.parent) && <small className="compose-status" data-native-base={nativeBase.id}>
        FreeCAD 修订 {nativeBase.input_revision} · {!refs
          ? '请重新勾选本版的面、边或零件'
          : !refs.length
            ? multipart ? '要修改哪个零件？请在该件上勾选标注' : '修改后另存子版'
            : <>{refs.map((ref, n) => (n + 1) + ' · ' +
              (multipart && ref.kind !== 'part' ? ref.entity_id.split('/')[0] + ' ' : '') + elementName(ref)).join('，')}
              {owners.size > 1 ? ' · 请说明要改哪一件，其余作为参考' : ' · 修改后另存子版'}
              {owners.size >= 2 && '，也可指定两件检查干涉'}</>}
      </small>}
      {fileError && <small className="compose-status error-text" role="alert">{fileError}</small>}
      {creating && !status?.sending && !draft.pending && <small className="compose-status">
        {(creation?.question || draft.create?.question) && !draft.create?.restart
          ? creation?.question && draft.create?.question?.pin === creation.question.pin ? '请补充上方追问的尺寸，或选择「重新描述」。'
            : '无法核对原追问。请先选择「重新描述」并发送完整要求。'
          : '请用毫米描述板长、板宽、板厚和顶面居中矩形盲槽的长、宽、深。无需上传文件。'}
        {!creation && draft.create?.question && restartCreation}
      </small>}
      {status?.created && !created && <small className="compose-status" role="status">
        收到新建回执，尚未核对根件和源版本。草稿已保留。
      </small>}
      {allowImport && !draft.file?.ticket && !status?.sending && <small className="compose-status">
        单独发送 FCStd（≤32 KiB）可导入矩形盲槽。按受支持的尺寸重建可编辑副本，不保留原文件其他内容。STEP 仅供查看。
      </small>}
      {allowImport && draft.file?.ticket && !status?.sending && !status?.error && <small className="compose-status">
        仅可重试原文件和原提交。按受支持的尺寸重建可编辑副本，不保留原文件其他内容。
      </small>}
      {status?.imported && !fileError && <small className="compose-status" role="status">已收到导入回执，正在核对根预览…</small>}
      {!native && (!(draft.create || draft.createdBy || creation) || created) &&
        (draft.importRoot || session?.status.selected_root || session?.previews.some(p => p.cad_identity?.version === 'rect-pocket-v1' && !workerPocket(p))) &&
        <small className="compose-status">{imported
          ? (created ? '对话创建的根件 · 槽深 ' : '可信重建副本 · 原文件未改。槽深 ') + imported.depth_mm + ' mm，最大 ' + imported.max_depth_mm +
            (!live ? ' mm。当前仅可查看历史。' : resumeOnly ? ' mm。恢复模式仅支持从已私有选定的候选续改。'
              : choice || question ? ' mm。' : ' mm。请在根版标注槽底后发送修改。')
          : '未能核对重建副本的根版和源版本。当前仅可查看，无法发起修改。'}</small>}
      {status?.sending && <small className="compose-status" role="status">{native ? '正在按尺寸重建副本…' : '正在发送…'}</small>}
      {status?.error && <small className="compose-status error-text" role="alert">
        {native ? '' : draft.pending?.create || draft.pending?.payload.local_initial || draft.pending?.payload.pcb_trial?.origin || draft.pending?.trial?.partDesign
          ? '上次发送尚未核实。' : '发送失败。'}{status.error}
      </small>}
      {origin && <small className="compose-status" data-trial-origin={origin.request_id}>
        {verifiedChoice && sourceCandidate && sameOrigin(origin, sourceCandidate)
          ? (answering ? '正在补答 · 槽深 ' : choice ? '续改来源 · 候选槽深 ' : '续改来源 · 候选 X ') +
            sourceCandidate.after_mm + ' mm' : '尚未核对指定候选'}
        {' · ' + String(origin.request_id ?? '').slice(0, 8)}
        {!live && ' · 本地试算不可用'}
        {choice && live && (!continuationView ? ' · 请返回原会话的重建根版'
          : conflict ? ' · 请先取消指定回复、附件或新选区'
          : !verifiedChoice ? ' · 请核对来源和模型授权' : !draft.pending && !answering && ' · 请说明要再加深多少毫米')}
        {!draft.pending && <button type="button" onClick={() => changeDraft(value =>
          ({ ...pausePocket(value), trialOrigin: undefined, trialReply: undefined, pocketChoice: undefined }))}>取消续改</button>}
      </small>}
      {question && live && !draft.pending && (!answering || !verifiedChoice) &&
        <small className="compose-status" data-pocket-question={question.requestId}>
          {canAnswer ? '这条追问针对 ' + question.parent.after_mm + ' mm 候选，请选回该候选再补答。'
            : !questionChoice ? '请解锁原会话并核对追问来源。'
            : !question.binding || questionChoice !== question.binding.choice
              ? '追问来源或模型设置已变化。请重新选择候选并发送完整要求。'
              : '请返回重建根版并取消冲突附件，再补答原追问。'}
        </small>}
      {draft.trialReply && !origin && !draft.pending && <small className="compose-status">
        {reply?.status === 'awaiting_input' ? '补答指定试算' : isPocket(reply?.source_context)
          ? '此轮试算已无法补答' : reply ? '更正原版总量' : '尚未核对指定试算'}
        {' · ' + draft.trialReply.slice(0, 8)}
        <button type="button" onClick={() => changeDraft(value =>
          ({ ...value, trialReply: undefined }))}>取消指定回复</button>
      </small>}
      {draft.pending && !status?.sending && <small className="compose-status">可重试上次提交，之后的编辑仍保留在草稿。</small>}
    </div>
  </div>
}

export function History({ sessions, current, open, materials, openMaterial }: {
  sessions: SessionReview[]; current?: string; open: (preview: Preview) => void
  materials: Materials; openMaterial: OpenMaterialSection
}) {
  return <div className="history">
    {sessions.flatMap(session => [...session.previews].reverse().map(preview => {
      const base = baseFor(preview, session.previews)
      return <div className="history-item" key={preview.id}>
        <PreviewCard preview={preview} active={current === preview.id} onOpen={() => open(preview)}
          materials={materials.get(preview.id)} openMaterial={openMaterial}/>
        <StepDownload session={session} preview={preview}/>
        <details>
          <summary>{session.name} · {previewName(preview)}</summary>
          <dl>
            <dt>预览 ID</dt><dd>{preview.id}</dd>
            {preview.base_preview_id && <><dt>基准</dt><dd>{base ? previewName(base) : '基准预览不可用'}</dd></>}
            <dt>源 Commit ID</dt><dd>{preview.source_commit_id ?? '未记录'}</dd>
          </dl>
          {preview.source_commit_id && <a href={previewSourcePath(preview.id)} target="_blank" rel="noreferrer">查看源码清单</a>}
        </details>
      </div>
    }))}
  </div>
}

export function AnnotationList({ annotations, error, retry, selected, open }: {
  annotations?: Annotation[]; error?: string; retry: () => void; selected?: string
  open: (annotation: Annotation) => void
}) {
  if (error) return <div className="panel-empty" role="alert">{error} <button onClick={retry}>重试</button></div>
  if (!annotations) return <div className="panel-empty">正在读取标注…</div>
  if (!annotations.length) return <div className="panel-empty">此预览暂无已保存标注</div>
  return <div className="saved-list">{annotations.map(annotation => <button type="button" key={annotation.id}
    aria-pressed={selected === annotation.id} onClick={() => open(annotation)}>
    <FileText size={16}/>
    <span>{annotation.text}<small>{elementName(annotation.reference)}</small></span>
    {selected === annotation.id && <Check size={15}/>}
  </button>)}</div>
}

export function SnapshotDetails({ preview }: { preview?: Preview }) {
  return preview?.cad_identity && <div className="snapshot-label">
    <GitCommitHorizontal size={15}/><span>{previewName(preview)}</span>
  </div>
}
