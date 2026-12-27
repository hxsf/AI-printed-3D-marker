import { useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react'
import type { ReactNode } from 'react'
import { Check, Download, FileText, GitCommitHorizontal, GitCompare, Paperclip, Send, X } from 'lucide-react'
import type { Annotation, EditScope, Preview, SessionReview } from './api'
import { archivedAttempt, assetUrl, matchesAcceptance, previewSourcePath, writeError } from './api'
import { elementName, previewName } from './names'
import { IconButton } from '../workbench/controls'
import { modelingHint, useRuntime } from './runtime'
import { useAttemptStop } from './useAttemptStop'
import { activeProvider, managedFilesEnabled, subscribeAccess } from './providerAccess'
import { downloadFile, downloadName, fcstdFile, fcstdType, freecadFile, importStep, sameFiles, stepImportLimit } from './messageFiles'
import type { FileAction, FileReceipt } from './messageFiles'
import { addedPicks, answerProblem, attachmentLabel, canSend, canStartFile, draftAttachment,
  checkedReferences, messageLimit, recallPicks, savedPicksMatch, validScope } from './conversation'
import type { Attachment, Draft, Message, SourceAsk, SourceContext } from './conversation'
import type { SavedChat } from './chatDrafts'
import { HistoryQuote, LiveReply, PreviewCard, SessionRun } from './ConversationCards'
import type { LiveFeed } from './sessionStream'
import { StepDownload } from './StepDownload'
import { SourceCopyReview } from './SourceCopyReview'
import type { Density } from './ConversationCards'
import { baseFor, diffReport } from './geometricDiff'
import type { Materials, OpenMaterialSection } from './previewMaterials'

// Display one number for each attachment, including a whole CAD ring. Ink
// never designates a part, even if the displayed stroke snapped to an edge.
function pickOwner({ source }: Attachment, base?: Preview) {
  if (source.kind === 'annotation') return source.annotation.reference.entity_id.split('/')[0]
  if (source.kind === 'edge_loop') return source.ring.edge_references[0]?.part_id
  if (source.kind === 'section_contour') {
    const parts = base?.geometry_refs.filter(ref => ref.kind === 'part')
    if (parts?.length === 1) return parts[0].entity_id
  }
}

function pickName(item: Attachment, multipart = false) {
  const { source } = item
  if (source.kind === 'view_ink') return attachmentLabel(source) + '（仅供定位）'
  if (source.kind === 'section_contour') return attachmentLabel(source) + ' · 曲线 ' + source.edge_ordinal
  const owner = multipart && (source.kind === 'edge_loop' || source.annotation.reference.kind !== 'part')
    ? pickOwner(item) : undefined
  return (owner ? owner + ' ' : '') + (source.kind === 'annotation'
    ? elementName(source.annotation.reference) : attachmentLabel(source))
}

function AttachmentChip({ item, reveal, edit, origin, number }: {
  number?: number
  item: Attachment
  origin: string
  reveal: (item: Attachment) => void
  edit?: { insert: (text: string) => void; checked: boolean; check: (checked: boolean) => void; remove: () => void }
}) {
  const title = attachmentLabel(item.source)
  const note = item.source.kind === 'annotation' ? item.source.annotation.text
    : item.source.kind === 'view_ink' && item.source.drawing === 'text' ? item.source.text : undefined
  return <div className="attachment-chip">
    {edit && <input type="checkbox" checked={edit.checked} aria-label={`附带标注 ${title}`}
      onChange={event => edit.check(event.target.checked)}/>}
    <button type="button" aria-label={title} title={`${title} · ${origin}`} onClick={() => reveal(item)}>
      <span>{number && number + ' · '}{title}</span><small className="attachment-origin">{origin.split(' · ')[0]}</small>
    </button>
    {edit?.checked && note && <button type="button" className="insert-note"
      title="备注默认不发给模型。点击插入草稿，编辑后再发送。" aria-label={`把备注插入消息 ${note}`}
      onClick={() => edit.insert(note)}>插入备注</button>}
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

function StepImport({ project, id, file, disabled }: {
  project: string; id: string; file: File; disabled: boolean
}) {
  const [sending, setSending] = useState(false)
  const [error, setError] = useState('')
  const [receipt, setReceipt] = useState<Awaited<ReturnType<typeof importStep>>>()
  if (file.size > stepImportLimit) return <>只读导入上限为 512 KiB。</>
  if (receipt) return <>
    {receipt.state === 'failed' ? '导入失败。' : receipt.state === 'cancelled' ? '导入已取消。' : '已提交导入。'}
    <a href={`?project=${project}&session=${receipt.session}`} target="_blank" rel="noopener noreferrer">打开 STEP 只读会话</a>
  </>
  return <>
    <button type="button" className="review-action" disabled={disabled || sending} onClick={async () => {
      setSending(true)
      setError('')
      try { setReceipt(await importStep(project, id, file)) }
      catch (e) { setError(await writeError(e, project)) }
      finally { setSending(false) }
    }}>{sending ? '正在提交…' : '导入为新的 STEP 只读会话'}</button>
    {error && <span role="alert">{error}</span>}
  </>
}

function messageCaption(message: Message) {
  const text = message.text.trim()
  const lead = text.match(/^[^\r\n。！？!?]+[。！？!?]?/)?.[0]
  return lead || text || (message.attachments[0] ? attachmentLabel(message.attachments[0].source) : message.files?.[0] ? downloadName(message.files[0]) : '已发送消息')
}

type OpenDiff = (preview: Preview, pinnedBase?: Preview) => void
function canTarget(preview: Preview) {
  return preview.binding_status === 'bound' &&
    (Boolean(preview.source_commit_id) || preview.cad_identity?.version === 'fcstd-frozen-v1')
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
  const context = message.source_context
  if (dispatch?.status !== 'accepted' || dispatch.decision !== 'fcstd_import' ||
      dispatch.attempt_id !== preview.attempt_id || preview.session_id !== message.session_id ||
      preview.cad_identity?.version !== 'fcstd-frozen-v1' || preview.binding_status !== 'bound' ||
      !context || context.base_preview_id !== null || context.source_commit_id !== null ||
      preview.source_commit_id || preview.base_preview_id !== null || preview.input_revision !== context.expected_input_revision + 1 ||
      file?.media_type !== fcstdType || !saved || saved.sha256 !== file.sha256 ||
      saved.byte_length !== file.byte_length) return null
  const parts = preview.geometry_refs.filter(ref => ref.kind === 'part').map(ref => {
    const name = ref.entity_id
    const label = preview.parameters?.part_labels?.[name]
    return label && label !== name ? label + '（' + name + '）' : name
  })
  return <div className="conversation-reply" data-fcstd-preview={preview.id}>
    <strong>FreeCAD 只读基线 · 修订 {preview.input_revision}</strong><br/>
    {parts.join('、')}<br/>点击上方附件可下载原件。打开预览即可询问整版尺寸，勾选同版标注可查局部几何。
    {Object.keys(preview.parameters?.boxes ?? {}).length > 0
      ? '只选同一件已识别的独立长方体时，还可改长、宽或高。副本保留工件名称、尺寸和位置，不复制视图或文档元数据。'
      : '本版仅支持只读检查。'}
  </div>
}

function BoxCopy({ session, message, preview }: { session?: SessionReview; message: Message; preview: Preview }) {
  const dispatch = message.source_dispatch
  const source = message.source_context
  const parent = session?.previews.find(p => p.id === preview.base_preview_id)
  const file = assetUrl(preview, 'model.FCStd')
  if (!session || !parent || !file || dispatch?.status !== 'accepted' || dispatch.decision !== 'fcstd_parameter' ||
      dispatch.attempt_id !== preview.attempt_id || !archivedAttempt(session, preview, message.id) ||
      source?.base_preview_id !== parent.id || dispatch.base_preview_id !== parent.id ||
      source.source_commit_id !== null || dispatch.source_commit_id !== null || preview.input_revision !== source.expected_input_revision + 1 ||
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

function scopeLabel(scope: EditScope) {
  return `修改 · ${scope.parts.join('、') || '无'}　新增 · ${scope.add.join('、') || '无'}`
}

// History describes the accepted answer, independent of the latest question,
// the current checkbox and the model's own description of its plan.
function approvedLabel(message: Message, session?: SessionReview) {
  const source = message.source_context
  const dispatch = message.source_dispatch
  if (!session || session.id !== message.session_id || !source?.approved_scope || !source.clarification_of ||
      dispatch?.status !== 'accepted' || dispatch.decision !== 'provider_source' ||
      dispatch.base_preview_id !== source.base_preview_id || dispatch.source_commit_id !== source.source_commit_id) return
  const parent = session.previews.find(p => p.session_id === session.id && p.id === source.base_preview_id &&
    p.source_commit_id === source.source_commit_id)
  if (parent && validScope(parent, source.approved_scope))
    return `本次已授权 · 修订 ${parent.input_revision} · ${scopeLabel(source.approved_scope)}`
}

function volumeChanges(edit?: { added_mm3?: number | null; removed_mm3?: number | null }) {
  return (['added_mm3', 'removed_mm3'] as const).flatMap(key => {
    const volume = edit?.[key]
    return typeof volume === 'number' && Number.isFinite(volume) && volume > 0
      ? [(key === 'added_mm3' ? '增料 ' : '去料 ') + Number(volume.toPrecision(6)) + ' mm³'] : []
  })
}

function ManagedSourceArchive({ session, message, preview, openDiff, correct, theme }: {
  theme: string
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
  const run = archivedAttempt(session, preview, message.id)
  if (!run || run.archived_worker_build === true ||
      (run.state === 'awaiting_input' && dispatch.decision !== 'provider_source')) return null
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
  const volumes = volumeChanges(edit)
  const changes = parent && Array.isArray(edit?.part_changes) ? edit.part_changes.filter(row =>
    (row.type === 'added' || row.type === 'modified') &&
    preview.geometry_refs.some(ref => ref.kind === 'part' && ref.entity_id === row.part_id) &&
    parent.geometry_refs.some(ref => ref.kind === 'part' && ref.entity_id === row.part_id) === (row.type === 'modified')) : []
  return <>
    <div className="conversation-reply" data-source-preview={preview.id}>
      {session.sourceCopy && dispatch.decision === 'freecad_file' && preview.input_revision === 1 &&
        sameFiles(session.id, [session.sourceCopy.file], message.files) && <>
        独立副本 · 来源修订 {session.sourceCopy.binding.preview_id.slice(0, 8)} · 提交 {session.sourceCopy.binding.source_commit_id.slice(0, 10)}<br/>
        <SourceCopyReview session={session} root={preview} theme={theme}/>
      </>}
      {edit?.model_intent && <>模型意图 · {edit.model_intent}<br/></>}
      {editable && parent && <>系统确认 · 修订 {parent.input_revision} → {preview.input_revision}
        {edit?.target_part && <> · {edit.target_part}</>}{edit?.target_pick && <> · 标注 {edit.target_pick}</>}<br/></>}
      {(change || volumes.length > 0) && <><strong>实际变化 · {[change, ...volumes].filter(Boolean).join(' · ')}</strong><br/></>}
      {changes.length > 0 && !change && !volumes.length && <strong>实际变化</strong>}
      {changes.map(row => <div key={row.part_id}>
        {row.type === 'added' ? '新增' : '修改'} · {[row.part_id, ...volumeChanges(row)].join(' · ')}
      </div>)}
      {run.state === 'completed' && editable && parent && correct && (savedPicksMatch(parent, message.attachments)
        ? <button type="button" className="review-action" onClick={() => correct(message, preview, parent)}>纠正这次修改</button>
        : <small>原标注与父版不匹配，请回到父版重新标注。</small>)}
      {parent && openDiff && <button className="review-action" type="button" onClick={() => openDiff(preview, parent)}>
        <GitCompare size={14}/>审查修订 {parent.input_revision} → {preview.input_revision}
      </button>}
      {native && <><a href={native} download={`CAD-r${preview.input_revision}-${preview.id}.FCStd`}>
        下载可编辑 FreeCAD 工程</a> · </>}
      <a href={previewSourcePath(preview.id)} target="_blank" rel="noreferrer">查看源码清单</a>
      {model && <> · <a href={model} download="model.py">下载 model.py</a></>}
    </div>
    <StepDownload session={session} preview={preview} managedParent={parent} messageId={message.id}/>
  </>
}

// Historical downloads follow the selected archived preview, never a recipe or a current job.
function ArchiveFiles({ preview }: { preview: Preview }) {
  if (preview.binding_status !== 'bound' || !preview.snapshot) return null
  const files = preview.snapshot.artifacts.filter(a => a.name === 'model.FCStd' ||
    (preview.source_commit_id && /^source\/[a-zA-Z_][a-zA-Z_0-9]*\.py$/.test(a.name)))
  return <>{files.map(({ name }) => {
    const href = assetUrl(preview, name)
    const label = name.split('/').at(-1)!
    return href && <div key={name}><a href={href}
      download={name === 'model.FCStd' ? 'CAD-r' + preview.input_revision + '-' + preview.id + '.FCStd' : label}>
      下载 {label}</a></div>
  })}</>
}


export function Conversation({
  theme, modelLive,
  sourceAsk, waitingForTarget, canChooseViewed, archiveNotice, priorTarget, checkReceipt, abandonRetry,
  session, sessions, switchSession, previewId, density, open, reveal, draft, changeDraft, file, fileError, selectFile, messages, send, status, historyError, retryHistory, namePreview, openDiff, refreshProject, readError, sliceControls, materials, openMaterial, sourceContext,
}: {
  theme: string
  session?: SessionReview; sessions: SessionReview[]; switchSession: (id: string) => void
  materials: Materials; openMaterial: OpenMaterialSection
  previewId?: string; density: Density
  open: (preview: Preview) => void; reveal: (item: Attachment) => void
  draft: Draft; changeDraft: (update: (draft: Draft) => Draft) => void
  file?: File; fileError?: string; selectFile: (file?: File, checked?: boolean) => void
  messages: Message[]; send: (fileAction?: FileAction, approval?: EditScope) => Promise<Message | undefined>
  checkReceipt: () => Promise<Message | undefined>; abandonRetry: () => void
  status?: { sending?: boolean; checking?: boolean; notice?: string; error?: string; recoveries?: SavedChat[] }
  sourceAsk?: SourceAsk
  waitingForTarget?: boolean
  canChooseViewed?: boolean
  archiveNotice?: ReactNode
  priorTarget?: string | null
  modelLive: LiveFeed
  sourceContext: () => SourceContext | undefined
  historyError?: string; retryHistory: () => void
  namePreview: (id: string) => string
  openDiff: OpenDiff; refreshProject: () => void; readError?: string; sliceControls?: ReactNode
}) {
  const scroll = useRef<HTMLDivElement>(null)
  const followNew = useRef(true)
  const composer = useRef<HTMLTextAreaElement>(null)
  const picker = useRef<HTMLInputElement>(null)
  const managedFiles = useSyncExternalStore(subscribeAccess, managedFilesEnabled)
  const frozenFile = draft.file?.checked && fcstdFile(file)
  const sourceFile = draft.file?.checked && freecadFile(file)
  const emptyTarget = session && canStartFile(session)
  const copy = emptyTarget ? session?.sourceCopy : undefined
  const fileName = file?.name ?? '附件'
  const [jumped, setJumped] = useState<{ session?: string; id: number }>()
  const [hint, setHint] = useState<{ session?: string; text: string }>()
  const checked = draft.attachments.filter(item => item.checked)
  const binding = sourceAsk?.binding
  const failedAnswer = binding?.failedAnswer
  const pendingAnswer = draft.pending?.sourceAnswer && !status?.sending
  const inHistory = draft.pending && messages.some(message =>
    message.session_id === session?.id && message.submission_id === draft.pending?.payload.submission_id)
  const parent = binding?.base
  const afterBuild = parent && parent.attempt_id === sourceAsk?.id
  const added = binding && !draft.pending ? addedPicks(binding, checked) : []
  const onOriginal = binding && sourceContext()?.clarification_of === sourceAsk?.id
  const ordinary = useSyncExternalStore(subscribeAccess, activeProvider)
  const checkOnly = inHistory || (!pendingAnswer && draft.pending?.providerVersion && draft.pending.providerVersion !== ordinary?.version)
  const { status: runtime, refresh: refreshRuntime } = useRuntime()
  const localBuild = !!(copy || frozenFile || sourceFile)
  const runtimeHint = [modelingHint(runtime, localBuild),
    !ordinary && !localBuild && !sourceAsk && '普通发送仅保存消息。'].filter(Boolean).join(' · ')
  const replyLocked = sourceAsk && !ordinary
  const resume = sourceAsk?.resume
  const limit = messageLimit(draft, binding)
  const answerError = binding && answerProblem(binding, draft)
  const editContext = !draft.pending && !status?.sending && !historyError && !readError && !draft.file?.checked &&
    ordinary && sourceContext()
  // Viewing an old mark or comparison cannot silently redirect an edit. A
  // restored tab is also only a view until the user explicitly selects it.
  const viewed = session?.previews.find(p => p.id === previewId)
  const target = editContext && session?.previews.find(p => p.id === editContext.base_preview_id)
  const prior = target || session?.previews.find(p => p.id === priorTarget && canTarget(p))
  const ordinaryTurn = session && ordinary && !session.readOnlyStep && !archiveNotice && !copy &&
    !sourceAsk && !draft.correction && !draft.pending && !draft.file?.checked && !status?.sending && !waitingForTarget
  const hasModel = session && (session.status.current_preview_id !== null || session.previews.length > 0)
  const hasTarget = session?.previews.some(canTarget)
  const chooseTarget = ordinaryTurn && hasTarget && (!target || target.id !== viewed?.id)
  const missingMark = !draft.pending && !waitingForTarget && session && checked.some(mark =>
    !session.previews.some(p => p.id === draftAttachment(mark).preview_id))
  const stop = useAttemptStop(session, runtime ? runtime.mode === 'projects' || runtime.mode === 'managed' : undefined, refreshProject)
  // Saved-only messages and receipt lookups never compete for the worker.
  const busy = !draft.pending && !status?.sending && session?.status.state === 'running' &&
    !session.readOnlyStep && ordinary && !draft.file?.checked && Boolean(draft.message.trim())
  const waiting = Boolean(limit) || busy || status?.checking || waitingForTarget || chooseTarget || missingMark || stop.busy ||
    sourceAsk && (!onOriginal || replyLocked || resume?.state !== 'ready' || Boolean(answerError))
  const nativeBase = editContext && session?.previews.find(p => p.id === editContext.base_preview_id &&
    p.source_commit_id === editContext.source_commit_id && p.session_id === session.id && nativeSource(p))
  const importedBase = ordinary && editContext && editContext.source_commit_id === null &&
    session?.previews.find(p => p.id === editContext.base_preview_id && p.session_id === session.id &&
      p.binding_status === 'bound' && !p.source_commit_id && p.cad_identity?.version === 'fcstd-frozen-v1')
  const pickedBase = nativeBase || importedBase || undefined
  const refs = pickedBase ? checkedReferences(pickedBase, checked) : undefined
  const owners = new Set<string>()
  const marks = onOriginal && binding ? [...binding.picks, ...added] : refs
  for (const mark of marks ?? []) {
    const owner = pickOwner(mark, pickedBase)
    if (owner) owners.add(owner)
  }
  const boxes = importedBase ? importedBase.parameters?.boxes : undefined
  const boxName = owners.size === 1 ? [...owners][0] : undefined
  const selectedBox = boxes && boxName && Object.hasOwn(boxes, boxName) ? boxes[boxName] : undefined
  const multipart = pickedBase && pickedBase.geometry_refs.filter(ref => ref.kind === 'part').length > 1
  const newest = messages.at(-1)?.id
  const blocked = Boolean(draft.pending || status?.sending || historyError || readError)
  const scope = binding?.editScope
  const canApprove = Boolean(scope && onOriginal && parent && parent.id === previewId &&
    !blocked && !waitingForTarget && !stop.busy && resume?.state === 'ready')
  // Consent lives only for this visit to this exact proposal. Reopening the
  // parent or recovering an earlier answer never restores a checked control.
  const consent = useMemo(() => Symbol(), [session?.id, sourceAsk?.id, parent?.id, parent?.source_commit_id,
    binding?.context.expected_input_revision, failedAnswer?.id, binding?.question, JSON.stringify(scope), ordinary, canApprove])
  const [checkedConsent, setCheckedConsent] = useState<symbol>()
  const approved = canApprove && consent === checkedConsent
  const anchorId = (id: number) => `user-message-${session?.id}-${id}`
  const selected = jumped?.session === session?.id ? jumped?.id : newest

  const correction = draft.correction
  const restoredCount = correction ? checked.filter(mark => mark.version === correction.restored).length : 0
  const redoParent = correction && session?.previews.find(p => p.id === correction.parent &&
    p.source_commit_id === correction.commit && nativeSource(p))
  const redoCandidate = correction && session?.previews.find(p => p.id === correction.candidate &&
    p.base_preview_id === correction.parent && nativeSource(p))

  function correct(message: Message, candidate: Preview, parent: Preview) {
    const provider = activeProvider()
    if (!provider || !parent.source_commit_id || blocked) return
    const restored = crypto.randomUUID()
    const pin = { candidate: candidate.id, parent: parent.id, commit: parent.source_commit_id,
      providerVersion: provider.version, restored }
    // Keep explicit new selections. Otherwise recall the original numbered picks in order.
    const original = recallPicks(message.attachments, restored)
    open(parent)
    changeDraft(value => {
      if (value.attachments.some(item => item.checked)) return { ...value, correction: pin }
      // Restore the original view and numbering, even when an unchecked chip
      // shares its ID. Keep that draft chip for cancellation, never post both.
      const ids = new Set(original.map(mark => draftAttachment(mark).id))
      const displaced = value.attachments.filter(mark => ids.has(draftAttachment(mark).id))
      const others = value.attachments.filter(mark => !ids.has(draftAttachment(mark).id))
      return { ...value, correction: { ...pin, displaced }, attachments: [...original, ...others] }
    })
    composer.current?.focus({ preventScroll: true })
  }

  function cancelCorrection() {
    changeDraft(value => {
      const pin = value.correction
      if (!pin || pin.restored !== correction?.restored || value.pending) return value
      const previous = new Map(pin.displaced?.map(mark => [draftAttachment(mark).id, mark]))
      return { ...value, correction: undefined, attachments: value.attachments.flatMap(mark => {
        if (mark.version !== pin.restored) return [mark]
        const before = previous.get(draftAttachment(mark).id)
        return before ? [before] : []
      }) }
    })
  }

  function jump(message: Message) {
    const id = message.id
    const target = document.getElementById(anchorId(id))
    if (!target || !scroll.current) return
    setJumped({ session: session?.id, id })
    setHint(undefined)
    target.focus({ preventScroll: true })
    scroll.current.scrollTop += target.getBoundingClientRect().top - scroll.current.getBoundingClientRect().top - 8
  }

  function insertText(text: string) {
    const textVersion = crypto.randomUUID()
    changeDraft(value => ({ ...value, message: value.message ? value.message + '\n' + text : text,
      textVersion, replyingTo: value.pending ? value.replyingTo : sourceAsk?.id }))
    composer.current?.focus({ preventScroll: true })
  }

  const quote = copy || draft.pending || status?.sending ? undefined : insertText

  function recallAnswer() {
    if (!binding || !sourceAsk || !failedAnswer || !resume?.ready() || !onOriginal || blocked) return
    // The question owns its original numbered picks. Only reload the answer's
    // additions, and never replace a new text draft or checked selection.
    const version = crypto.randomUUID()
    const extra = recallPicks(failedAnswer.attachments.slice(binding.picks.length), version)
    const ids = new Set(extra.map(item => draftAttachment(item).id))
    changeDraft(value => value.message || value.file || value.pending || value.attachments.some(a => a.checked)
      ? value : { ...value, message: failedAnswer.text, textVersion: version, replyingTo: sourceAsk.id,
        attachments: [...extra, ...value.attachments.filter(a => !ids.has(draftAttachment(a).id))] })
    composer.current?.focus({ preventScroll: true })
  }

  useEffect(() => { followNew.current = true }, [session?.id])
  useEffect(() => {
    if (followNew.current && newest && scroll.current) scroll.current.scrollTop = scroll.current.scrollHeight
  }, [newest, session?.id])
  const attempts = Object.values(session?.attempts ?? {})
  // Historical jobs can have a plain message receipt. Use the API's
  // original acceptance binding, never message text, order or the latest job.
  const accepted = new Map<number, string>()
  for (const event of session?.events ?? []) {
    const attempt = session?.attempts[event.attempt_id]
    if (attempt?.archived_worker_build === true && event.payload.message_id && matchesAcceptance(event, attempt)) {
      accepted.set(event.payload.message_id, attempt.id)
    }
  }
  function acceptedAttempt(message: Message) {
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
  const progress = running && !stop.accepted && <LiveReply key={running.id} feed={modelLive} attempt={running}/>
  const turns = attempts.filter(attempt => !messageAttemptIds.has(attempt.id) &&
    !(running?.id === attempt.id && draft.pending?.providerVersion) &&
    !attempt.parameter_edit && !attempt.source_dialogue?.message_id)
  const otherCandidates = session?.previews.filter(preview => {
    const attempt = session.attempts[preview.attempt_id]
    return materials.has(preview.id) && attempt?.parameter_edit && !attempt.source_dialogue?.message_id
  })
  return <div className="conversation">
    {sessions.length > 1 && <label className="session-select">当前会话
      <select value={session?.id ?? ''} onChange={event => switchSession(event.target.value)}>
        {sessions.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
      </select>
    </label>}
    <div className="conversation-flow">
      <div className="conversation-scroll" ref={scroll} onScroll={({ currentTarget: list }) => {
        followNew.current = list.scrollHeight - list.scrollTop - list.clientHeight < 48
      }}>
        {session?.beforeRevision && <small role="status">正在加载更早的修订…</small>}
        {!session?.beforeRevision && !running && !turns.length && !messages.length && !otherCandidates?.length && !historyError && <div className="panel-empty">暂无对话记录</div>}
        {turns.map(attempt => {
          const { id } = attempt
          const events = session?.events.filter(event => event.attempt_id === id) ?? []
          const previews = session?.previews.filter(preview => preview.attempt_id === id) ?? []
          return <article className="turn" key={id}>
            {attempt.archived_worker_build !== true && <div className="conversation-user">{attempt.goal}</div>}
            <SessionRun events={events} density={density} insert={quote}/>
            {events.map(event => {
              const preview = event.kind === 'preview' && previews.find(preview => preview.id === event.preview_id)
              return preview && <PreviewCard key={preview.id} session={session} preview={preview}
                active={preview.id === previewId} onOpen={() => open(preview)}
                materials={materials.get(preview.id)} openMaterial={openMaterial}/>
            })}
            {previews.filter(preview => !events.some(event => event.kind === 'preview' && event.preview_id === preview.id))
              .map(preview => <PreviewCard key={preview.id} session={session} preview={preview}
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
          const defaults = dispatch?.status === 'accepted' && dispatch.context_sources
          const permission = approvedLabel(message, session)
          const sourcePreviews = session?.previews.filter(preview => sourceIds.has(preview.attempt_id)) ?? []
          const corrected = message.source_context?.correction_of && session?.previews.find(p =>
            p.id === message.source_context?.correction_of && p.base_preview_id === message.source_context.base_preview_id)
          const sourceAttempt = acceptedId ? session?.attempts[acceptedId] : undefined
          const savedOnly = dispatch ? dispatch.status !== 'accepted'
            : !sourceIds.size && !session?.beforeRevision && !readError && !historyError
          return <article className="turn sent-message" key={message.id} id={anchorId(message.id)} tabIndex={-1}
            aria-label="已发送消息">
          {message.text.trim() && <div className="conversation-user">{message.text}
            {!savedOnly && <HistoryQuote author="我的消息" text={message.text} insert={quote}/>}
          </div>}
          {permission && <small>{permission}</small>}
          {corrected && <small>纠正修订 {corrected.input_revision}</small>}
          {defaults && <small>本轮上下文 · {[defaults.project_note && '项目约定', defaults.preferences && '通用偏好']
            .filter(Boolean).join('、')}</small>}
          {message.attachments.length > 0 && <div className="attachment-list sent-attachments" aria-label="已发送附件">
            {message.attachments.map((item, i) => <AttachmentChip key={item.id} number={i + 1} item={item} reveal={reveal} origin={namePreview(item.preview_id)}/>)}
          </div>}
          {message.files?.map(item => <SentFile key={item.version} message={message} file={item}/>)}
          {savedOnly && <small className="compose-status">
            仅保存，未发送给模型。{dispatch?.status === 'disabled' && '请核对模型设置。'}
            {message.text.trim() && !copy && <button type="button" disabled={Boolean(status?.sending || draft.pending)}
              onClick={() => insertText(message.text)}>取回原文到草稿</button>}
          </small>}
          <SessionRun events={sourceEvents} density={density} insert={quote}/>
          {message === liveMessage && progress}
          {sourcePreviews.map(preview => <PreviewCard key={preview.id} session={session} messageId={message.id} preview={preview}
            caption={nativeSource(preview) && activeProvider() ? `打开修订 ${preview.input_revision} 并选为修改起点` : undefined}
            active={preview.id === previewId} onOpen={() => open(preview)}
            materials={materials.get(preview.id)} openMaterial={openMaterial}/>)}
          {sourcePreviews.map(preview => {
            const owner = session?.attempts[preview.attempt_id]
            if (!session || owner?.archived_worker_build !== true || owner.state !== 'completed' ||
                owner.input_revision !== preview.input_revision || owner.base_preview_id !== preview.base_preview_id ||
                preview.binding_status !== 'bound' || !preview.source_commit_id) return null
            const base = baseFor(preview, session.previews)
            return <details key={preview.id}>
              <summary>归档修订 {preview.input_revision} · 下载与审查</summary>
              <StepDownload session={session} preview={preview}/>
              <a href={previewSourcePath(preview.id)} target="_blank" rel="noreferrer">查看源码清单</a>
              <ArchiveFiles preview={preview}/>
              {base && !historyError && !readError && assetUrl(preview, diffReport) &&
                <button type="button" className="review-action" onClick={() => openDiff(preview, base)}>
                  审查修订 {base.input_revision} → {preview.input_revision}
                </button>}
            </details>
          })}
          {dispatch?.status === 'accepted' && dispatch.decision === 'fcstd_import' &&
            (sourceAttempt?.state === 'failed'
              ? <div className="conversation-reply">未建立只读基线。请确认文件已重算并保存了独立可见实体，不含链接或嵌套装配，再在新会话导入。原附件仍可下载。</div>
              : sourcePreviews.map(p => <FrozenFcstd key={p.id} message={message} preview={p}/>))}
          {dispatch?.status === 'accepted' && dispatch.decision === 'fcstd_parameter' &&
            sourcePreviews.map(p => <BoxCopy key={p.id} session={session} message={message} preview={p}/>)}
          {dispatch?.status === 'accepted' && (dispatch.decision === 'provider_source' || dispatch.decision === 'freecad_file') &&
            sourcePreviews.map(preview => <ManagedSourceArchive key={preview.id} session={session} theme={theme}
              message={message} preview={preview} openDiff={readError || historyError ? undefined : openDiff}
              correct={blocked || correction || draft.file || !ordinary
                ? undefined : correct}/>)}
        </article>})}
        {!liveMessage && progress}
        {otherCandidates?.map(preview => <article className="turn" key={preview.id}>
          <PreviewCard session={session} preview={preview} active={preview.id === previewId} onOpen={() => open(preview)}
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
    {stop.control}
    <div className="conversation-draft">
      {draft.attachments.length > 0 && <div className="attachment-list" aria-label="标注附件">
        {draft.attachments.map(item => {
          const attachment = draftAttachment(item)
          return <AttachmentChip key={attachment.id} item={attachment} reveal={reveal} origin={namePreview(attachment.preview_id)} edit={{
            checked: item.checked, insert: insertText,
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
      {copy && <small className="compose-status">
        来源修订 {copy.binding.preview_id.slice(0, 8)} · 源提交 {copy.binding.source_commit_id.slice(0, 10)}。
        {!managedFiles ? '请在模型设置解锁工作台。' : !draft.pending && <>
          <button type="button" className="review-action" disabled={Boolean(status?.sending || stop.busy || historyError || readError)}
            onClick={() => void send('build_freecad')}>构建独立首版</button>
          在隔离环境执行该版 model.py，原会话不变。
        </>}
      </small>}
      {/* Keep the textarea's native undo history and the file picker scoped to this session. */}
      <form key={session?.id} className="compose" onSubmit={event => {
        event.preventDefault()
        if (waiting) return
        setCheckedConsent(undefined)
        void (checkOnly ? checkReceipt() : send(undefined, approved ? scope : undefined))
      }}>
        {draft.file && <div className="attachment-chip compose-file">
          <input type="checkbox" checked={draft.file.checked} aria-label={`附带文件 ${fileName}`}
            disabled={!file} onChange={event => selectFile(file, event.target.checked)}/>
          <span title={fileName}>{fileName}</span>
          <IconButton type="button" label={`移除文件 ${fileName}`} onClick={() => selectFile()}><X size={13}/></IconButton>
        </div>}
        <textarea ref={composer} onFocus={refreshRuntime} rows={2} value={draft.message} aria-label="对话草稿" disabled={!session || !!copy}
          placeholder={copy ? '构建独立首版后，继续对话修改…' : sourceAsk ? parent
            ? '直接补答或勾选新标注，原标注会保留…' : '直接回答上方追问…'
            : correction ? '补充哪里需要改，可以重新勾选标注…' : archiveNotice
            ? '记录对归档版本的想法…' : session?.readOnlyStep
            ? 'STEP 只读会话，发送仅保存消息与标注…' : !ordinary
            ? '普通发送仅保存消息…' : '描述想建模或修改的内容…'}
          onChange={event => {
            const message = event.target.value
            const textVersion = crypto.randomUUID()
            changeDraft(draft => ({ ...draft, message, textVersion,
              replyingTo: message.trim() && !draft.pending ? sourceAsk?.id : undefined }))
          }}/>
        <input hidden ref={picker} type="file" accept={managedFiles ? '.step,.stp,.py,.FCStd' : '.step,.stp'}
          aria-label={managedFiles ? '选择 STEP、FCStd 或 FreeCAD .py 源文件' : '选择 STEP 文件'}
          onChange={event => {
            const picked = event.currentTarget.files?.[0]
            event.currentTarget.value = ''
            if (picked) selectFile(picked)
          }}/>
        <IconButton type="button" label="添加文件"
          disabled={!session || !!copy || !!correction || !!sourceAsk}
          onClick={() => picker.current?.click()}>
          <Paperclip size={17}/></IconButton>
        <IconButton type="submit" label={checkOnly ? '核对上次发送' : draft.pending && !status?.sending ? '重试上次发送' : '发送消息'}
          disabled={!session || waiting || status?.sending || !canSend(draft, fileError)}>
          <Send size={18}/></IconButton>
      </form>
      {!draft.pending && (archiveNotice || session?.readOnlyStep) && <small className="compose-status" role="status">
        {archiveNotice || 'STEP 会话只读，发送仅保存消息与标注。'}
      </small>}
      {session && !archiveNotice && !session.readOnlyStep && !draft.pending && (!draft.file?.checked || localBuild) && runtimeHint &&
        <small className="compose-status" role="status">{runtimeHint}</small>}
      {draft.file?.checked && file && !frozenFile && !sourceFile && !fileError && !draft.pending &&
        <small className="compose-status">普通发送仅保存 STEP 附件，不自动导入或发送给模型。
          {runtime?.step_import && session?.projectId && session.id === session.status.id &&
            <StepImport key={draft.file.id} project={session.projectId} id={draft.file.id} file={file}
              disabled={Boolean(status?.sending || stop.busy || historyError || readError || sourceAsk || correction)}/>}
        </small>}
      {(frozenFile || sourceFile) && !draft.pending && !fileError && <small className="compose-status">
        {!managedFiles ? '请在模型设置解锁受管工作台，无需模型 Key。' :
          session?.status.state === 'running' || stop.busy ? '请等当前任务结束后再导入。' :
          sourceAsk ? '导入文件请先点「另发新要求」。' :
          !emptyTarget || copy ? '会话已有模型或指定起点，请新建空白会话。' : <>
            <button type="button" className="review-action"
              disabled={Boolean(status?.sending || stop.busy || historyError || readError || checked.length)}
              onClick={() => void send(frozenFile ? 'import_fcstd' : 'build_freecad')}>
              {frozenFile ? '只读导入 FCStd' : '构建 FreeCAD 首版'}</button>
            {checked.length ? '请先取消勾选标注。'
              : frozenFile ? '仅读取已保存的实体，不运行宏。普通发送仅保存附件。'
              : '将所选文件作为 model.py 隔离执行，保留附件原名。普通发送不执行源码。'}
            {draft.message && '导入或构建时保留草稿，不发送文字。'}
          </>}
      </small>}
      {waitingForTarget && <small className="compose-status" role="status">
        {readError ? '未能载入目标，请重试。' : '正在载入所选版本，草稿已保留。'}
      </small>}
      {missingMark && <small className="compose-status" role="alert">标注所属版本已失效。请取消勾选或重新标注。</small>}
      {ordinaryTurn && !missingMark && !hasModel && emptyTarget &&
        <small className="compose-status">本会话暂无模型，可直接提问或描述要新建的模型。</small>}
      {ordinaryTurn && hasModel && !hasTarget &&
        <small className="compose-status">没有可供对话建模的版本，普通文字仅保存为消息。</small>}
      {chooseTarget && <small className="compose-status" role="status">
        {viewed ? '正在查看修订 ' + viewed.input_revision : '未打开建模视图'}
        {readError || historyError ? ' · 暂时无法核对目标，请重试。'
          : prior ? ' · 修改目标为修订 ' + prior.input_revision + '。请确认后再发送。'
          : priorTarget === undefined ? ' · 尚未选择修改目标。请选定修订后再发送。'
          : ' · 原修改目标已关闭或失效。请重新选择修订。'}
        {!readError && !historyError && canChooseViewed && viewed && canTarget(viewed) && <button type="button"
          onClick={() => open(viewed)}>使用当前修订 {viewed.input_revision}</button>}
        {!readError && !historyError && (prior && prior.id !== viewed?.id
          ? <button type="button" onClick={() => open(prior)}>返回目标修订 {prior.input_revision}</button>
          : (!canChooseViewed || !viewed || !canTarget(viewed)) && '请从对话或版本历史中打开目标模型。')}
      </small>}
      {ordinaryTurn && !chooseTarget && target && !pickedBase &&
        <small className="compose-status">本轮目标为修订 {target.input_revision}。</small>}
      {sourceAsk && <small className="compose-status" role="status">
        {binding ? <>
          {failedAnswer && !draft.pending && <>上次补答已受理，但执行失败。
            <button type="button" onClick={() => jump(failedAnswer)}>查看上次补答</button></>}
          {parent ? '补答修订 ' + parent.input_revision : '补答新建模型'}
          {' · '}{binding.question}
          <button type="button" onClick={() => jump(binding.original)}>查看原消息</button>
          {scope && parent && !draft.pending && <>
            <br/>提议范围 · 修订 {parent.input_revision} · {scopeLabel(scope)}<br/>
            <label><input type="checkbox" checked={approved} disabled={!canApprove}
              onChange={event => setCheckedConsent(event.target.checked ? consent : undefined)}/>
              仅本次允许上述范围</label>
            {approved ? !draft.message.trim() && !added.length ? ' 请填写补答后发送。' : ' 发送补答后生效。'
              : ' 未勾选时，补答不会授权此范围。'}
          </>}
          {afterBuild && <> · 针对本轮新预览补答，未沿用旧版标注。</>}
          {binding.picks.length > 0 && <> · 沿用原标注 {binding.picks.map((item, i) =>
            (i + 1) + ' ' + pickName(item, multipart)).join('、')}</>}
          {!answerError && added.length > 0 && <> · 新增标注 {added.map((item, i) =>
            (binding.picks.length + i + 1) + ' ' + pickName(item, multipart)).join('、')}</>}
          {!replyLocked && (!resume || resume.state === 'stale'
            ? ' · 追问已失效，或模型地址和模型 ID 与原配置不符。请另发新要求。'
            : <>
              {!onOriginal && (parent ? <> · 当前视图与追问目标不符，已暂停发送。
                <button type="button" onClick={() => open(parent)}>{afterBuild ? '打开本轮新预览' : '回到原版'}</button></>
                : ' · 请先核对原会话，已暂停发送。')}
              {resume.state === 'checking' && ' · 正在核对追问…'}
              {resume.state === 'error' && <> · 暂时无法核对追问，已保留草稿。
                <button type="button" onClick={resume.refresh}>重新核对</button></>}
              {resume.state === 'authorization_required' && <> · 已核对模型地址和模型 ID。恢复后可沿用原请求与工具结果，不会自动发送。
                <button type="button" disabled={!onOriginal || status?.sending} onClick={resume.authorize}>恢复这条追问</button></>}
              {resume.state === 'authorizing' && ' · 正在恢复追问…'}
              {failedAnswer && !draft.pending && onOriginal && resume.state === 'ready' && <>
                原追问已恢复。可直接改答，点击发送才会重新请求模型。
                {!draft.message && !checked.length && !draft.file &&
                  <button type="button" disabled={blocked} onClick={recallAnswer}>取回上次补答到草稿</button>}
              </>}
              {onOriginal && (checked.length > 0 || draft.file?.checked) && answerError}
            </>)}
        </> : <>尚未核对原追问或版本已变化，已保留草稿。<button type="button" onClick={retryHistory}>刷新历史</button></>}
        {replyLocked && ' 请先在「模型设置」中解锁原配置。'}
        {pendingAnswer && ' 上次补答回执尚未核实。另发新要求不会取消已受理的任务。'}
        <button type="button" disabled={status?.sending || status?.checking} onClick={() => {
          if (pendingAnswer) abandonRetry()
          else changeDraft(value => ({ ...value, replyingTo: undefined, separateRequest: true, pending: undefined }))
          composer.current?.focus({ preventScroll: true })
        }}>另发新要求</button>
      </small>}
      {draft.separateRequest && !draft.pending && !correction && <small className="compose-status">
        已退出补答，不沿用原追问和标注。
        <button type="button" onClick={() => changeDraft(value => ({ ...value, separateRequest: undefined }))}>恢复补答</button>
      </small>}
      {!chooseTarget && importedBase && <small className="compose-status" data-box-base={importedBase.id}>
        FreeCAD 修订 {importedBase.input_revision} · {!sourceAsk && refs?.length
          ? refs.map((item, i) => (i + 1) + ' · ' + pickName(item, multipart)).join('，') + ' · ' : null}
        {!refs ? '请只勾选本版的有效标注'
          : !marks?.length ? '可直接询问工件和整版尺寸。查看局部细节请勾选标注。'
          : !owners.size ? '可询问原视图。要修改零件，请勾选该件的几何标注。'
          : selectedBox ? <>{boxName} · 长 × 宽 × 高 {selectedBox.Length} × {selectedBox.Width} × {selectedBox.Height} mm · 可检查或单改一项，另存副本</>
          : <>{[...owners].join('、')} · 只读几何检查</>}
      </small>}
      {correction && <small className="compose-status" role="status">
        {redoCandidate && redoParent ? <>纠正修订 {redoCandidate.input_revision} · 从父版 {redoParent.input_revision} 重改，保留原候选。
          原要求和改动摘要供参考。
          {!draft.pending && (checked.length ? <>
            {restoredCount > 0 && <>本次从原要求恢复 {restoredCount} 个标注。</>}
            {checked.length > restoredCount && <>本次另行勾选 {checked.length - restoredCount} 个标注。</>}
          </> : '本次未勾选标注。')}
          {!draft.pending && (!nativeBase || nativeBase.id !== redoParent.id) &&
            <button type="button" onClick={() => open(redoParent)}>回到父版</button>}</> : '无法核对纠偏版本。'}
        {!draft.pending && <button type="button" onClick={cancelCorrection}>取消纠偏</button>}
      </small>}
      {!chooseTarget && !sourceAsk && nativeBase && (!correction || nativeBase.id === correction.parent) && <small className="compose-status" data-native-base={nativeBase.id}>
        FreeCAD 修订 {nativeBase.input_revision} · {!refs
          ? '请重新勾选本版的有效标注'
          : !refs.length
            ? multipart ? '可勾选工件标注，联动修改或新增工件需另行确认' : '修改后另存子版'
            : <>{refs.map((item, n) => (n + 1) + ' · ' + pickName(item, multipart)).join('，')}
              {!owners.size ? ' · 要指定工件，请勾选该件的几何标注'
                : owners.size > 1 ? ' · 请说明哪些件要改、哪些仅作参考。联动修改需另行确认' : ' · 修改后另存子版'}
              {owners.size >= 2 && '，也可指定两件检查干涉'}</>}
      </small>}
      {busy && <small className="compose-status" role="status">本轮正在执行，请等待完成或先停止本轮。可继续编辑草稿。</small>}
      {limit && <small className="compose-status error-text" role="alert">{limit}</small>}
      {fileError && <small className="compose-status error-text" role="alert">{fileError}</small>}
      {status?.sending && <small className="compose-status" role="status">正在发送…</small>}
      {!status?.sending && status?.recoveries?.map(item => <small key={item.key} className="compose-status">
        <button type="button" onClick={item.restore}>取回本机草稿</button> {item.label}
      </small>)}
      {status?.checking && <small className="compose-status" role="status">正在核对回执，不会重发…</small>}
      {status?.notice && <small className="compose-status" role="status">{status.notice}</small>}
      {status?.error && <small className="compose-status error-text" role="alert">
        {draft.pending ? '上次发送尚未核实。' : '发送失败。'}{status.error}
      </small>}
      {draft.pending && !status?.sending && !status?.checking && <small className="compose-status">
        {pendingAnswer && draft.pending.payload.source_context?.approved_scope &&
          <>原提交包含一次性授权 · {scopeLabel(draft.pending.payload.source_context.approved_scope)}。<br/></>}
        {inHistory ? '已找到同编号消息，核对时不会重发。'
          : checkOnly ? '模型设置已变化，仅可核对原回执。'
            : '重试沿用原编号与内容，新编辑保留在草稿。'}
        <button type="button" onClick={() => void checkReceipt()}>
          {pendingAnswer ? inHistory ? '核对补答回执' : '查询补答回执' : '只核对上次回执'}
        </button>
        {(!pendingAnswer || !sourceAsk) && <>
          <button type="button" onClick={abandonRetry}>停止重试并保留草稿</button>
          仅停止本地重试，不会取消服务器已受理的任务。
        </>}
      </small>}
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
        <PreviewCard session={session} preview={preview} active={current === preview.id} onOpen={() => open(preview)}
          materials={materials.get(preview.id)} openMaterial={openMaterial}/>
        <StepDownload session={session} preview={preview}/>
        <details>
          <summary>{session.name} · {previewName(preview)}</summary>
          <dl>
            <dt>预览 ID</dt><dd>{preview.id}</dd>
            {preview.base_preview_id && <><dt>基准</dt><dd>{base ? previewName(base) : session.beforeRevision ? '正在加载基准预览' : '基准预览不可用'}</dd></>}
            <dt>源 Commit ID</dt><dd>{preview.source_commit_id ?? '未记录'}</dd>
          </dl>
          {preview.source_commit_id && <a href={previewSourcePath(preview.id)} target="_blank" rel="noreferrer">查看源码清单</a>}
          <ArchiveFiles preview={preview}/>
        </details>
      </div>
    }))}
    {sessions.some(session => session.beforeRevision) && <small role="status">正在加载更早的修订…</small>}
  </div>
}

export function AnnotationList({ annotations, error, retry, selected, open, attach }: {
  attach: (annotation: Annotation) => void
  annotations?: Annotation[]; error?: string; retry: () => void; selected?: string
  open: (annotation: Annotation) => void
}) {
  if (error) return <div className="panel-empty" role="alert">{error} <button onClick={retry}>重试</button></div>
  if (!annotations) return <div className="panel-empty">正在读取标注…</div>
  if (!annotations.length) return <div className="panel-empty">此预览暂无已保存标注</div>
  return <div className="saved-list">{annotations.map(annotation => <div className="saved-annotation" key={annotation.id}>
    <button type="button" aria-pressed={selected === annotation.id} onClick={() => open(annotation)}>
      <FileText size={16}/>
      <span>{annotation.text}<small>{elementName(annotation.reference)}</small></span>
      {selected === annotation.id && <Check size={15}/>}
    </button>
    <IconButton label={`将标注「${annotation.text}」附到对话`} onClick={() => attach(annotation)}>
      <Paperclip size={15}/>
    </IconButton>
  </div>)}</div>
}

export function SnapshotDetails({ preview }: { preview?: Preview }) {
  return preview?.cad_identity && <div className="snapshot-label">
    <GitCommitHorizontal size={15}/><span>{previewName(preview)}</span>
  </div>
}
