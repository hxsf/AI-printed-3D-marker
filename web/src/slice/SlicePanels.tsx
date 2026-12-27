import { useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react'
import { ReleasePublisher } from '../releases/ReleasePanels'
import { SliceTasks } from './SliceTasks'
import { useRuntime } from '../review/runtime'
import { errorMessage } from '../review/api'
import type { Preview, SessionReview } from '../review/api'
import { previewName } from '../review/names'
import { useResource } from '../review/useResource'
import { pendingSliceFor, canSlice, cancelQueued, confirmSlice, enqueueSlice, pathKey, readConfirmation, readQueuedSlice, startSlice } from './api'
import type { Metric, QueueItem, ReadySlice, SlicePlan, SliceReference } from './api'
import { queueProblem, queueReference } from './queueReview'
import { previewSource, readPrintParts } from './printParts'
import { partIds } from '../review/PartTree'
import type { SliceViewInfo, SliceViewState } from './SliceViewer'
import type { useQueuePage } from './useSliceWorkspace'

interface QueueProps {
  queue: ReturnType<typeof useQueuePage>
  refresh: () => void
}

// ModelViewport marks the stage ready only after verifying the GLB and creating
// its scene. Observe the focused editor, never the navigator or a cached load.
function modelStage(viewId: string) {
  return document.getElementById(`viewer-${viewId}`)?.querySelector<HTMLElement>('.model-stage')
}

interface SlicePreparation {
  // No target means closed. Opening without a model leaves the selector empty.
  target?: { previewId?: string; manifest?: string }
  placement?: 'whole' | [string, string]
  twoPlates: boolean
  support: boolean
  busy: boolean
}

// Keep one in-memory form per session across dock remounts. A previous
// handoff must never reopen the form or override a later user selection.
export function useSlicePreparation(sessionId?: string) {
  const [forms, setForms] = useState<Record<string, SlicePreparation>>({})
  const defaults = { twoPlates: false, support: true, busy: false }
  function change(patch: Partial<SlicePreparation>) {
    if (sessionId) setForms(all => ({ ...all, [sessionId]: { ...defaults, ...all[sessionId], ...patch } }))
  }
  function prepare(preview?: Preview) {
    // A new handoff must never inherit a second copy or another version's parts.
    change({ target: { previewId: preview?.id, manifest: preview?.snapshot?.manifest_sha256 },
      placement: undefined, twoPlates: defaults.twoPlates })
  }
  return { ...defaults, ...(sessionId ? forms[sessionId] : undefined), change, prepare }
}

export function SliceConversation({ session, jobs, preparation, created, open, model, select }: {
  session: SessionReview; jobs: SliceReference[]; created: (job: SliceReference) => void
  preparation: ReturnType<typeof useSlicePreparation>
  open: (job: SliceReference) => void
  model?: { id: string; preview: Preview }
  select: (preview: Preview) => void
}) {
  const candidates = session.previews.filter(canSlice)
  // Only opening the form, an explicit handoff or changing the selector can
  // choose a target. Polling and focus changes may only invalidate approval.
  const { target, placement, twoPlates, support, busy, change } = preparation
  const preview = candidates.find(item => item.id === target?.previewId && target.manifest &&
    item.snapshot?.manifest_sha256 === target.manifest &&
    item.snapshot.artifacts.some(file => file.name === 'manifest.json' && file.sha256 === target.manifest) &&
    item.snapshot.artifacts.some(file => file.name === 'model.stl'))
  const viewId = model && model.preview === preview ? model.id : undefined
  function ready() {
    if (!viewId || !preview) return false
    const stage = modelStage(viewId)
    const canvas = stage?.querySelector<HTMLElement>('.model-canvas')
    return stage?.dataset.state === 'ready' && canvas?.dataset.previewId === preview.id && !!canvas.querySelector('canvas')
  }
  const modelReviewed = useSyncExternalStore(notify => {
    const stage = viewId && modelStage(viewId)
    if (!stage) return () => {}
    const observer = new MutationObserver(notify)
    observer.observe(stage, { attributeFilter: ['data-state', 'data-preview-id'], childList: true, subtree: true })
    return () => observer.disconnect()
  }, ready)
  const partCount = preview ? partIds(preview).length : 0
  const multi = partCount > 1
  const parts = useResource(multi && preview ? JSON.stringify([session.id, preview.id, target?.manifest]) : undefined,
    signal => readPrintParts(previewSource(preview!), signal, preview))
  const selected = Array.isArray(placement) ? placement.slice(0, twoPlates ? 2 : 1) : undefined
  const chosen = new Set(selected?.filter(id => parts.data?.parts.some(part => part.part_id === id)))
  const reviewed = modelReviewed && (multi ? placement === 'whole' || selected?.every(id => chosen.has(id)) : !selected)
  const plates: SlicePlan['plates'] = [{ center_mm: [100, 110], orientation: 'upright' }]
  if (twoPlates) plates.push({ center_mm: [104, 130], orientation: 'flipped_x' })
  if (selected) plates.forEach((plate, i) => { plate.part_id = selected[i] })
  const plan: SlicePlan = { plates, enable_support: support }
  function partName(id: string) {
    const name = preview?.parameters?.part_labels?.[id]
    return name && name !== id ? name + '（' + id + '）' : id
  }
  const whole = !multi || placement === 'whole'
  const contents = whole ? (twoPlates ? '整份模型共 2 份' : '整份模型 1 份')
    : !selected ? '请选择打印内容'
    : twoPlates && chosen.size === 1 && selected[0] === selected[1] ? '同一工件共 2 份'
    : `分件 · 已选 ${chosen.size}/${partCount} 个工件`
  const { status: runtime, refresh } = useRuntime()
  const blocked = runtime === undefined || (runtime?.slicing === 'disabled' && !(preview && pendingSliceFor(preview, plan)))
  useEffect(() => { if (target) refresh() }, [target, refresh])
  const form = useRef<HTMLDetailsElement>(null)
  const [error, setError] = useState<string>()
  const [taskRefresh, setTaskRefresh] = useState(0)
  const pending = useRef(false)
  useEffect(() => {
    setError(undefined)
    if (target) form.current?.scrollIntoView({ block: 'nearest' })
  }, [target])

  async function submit() {
    if (blocked || busy || pending.current || !form.current?.open || !preview || !reviewed || !ready()) return
    pending.current = true
    change({ busy: true })
    setError(undefined)
    try {
      created(await startSlice(preview, plan, selected ? parts.data : undefined))
    } catch (error) {
      // The API may already have accepted a job. Re-read the directory without
      // adopting a matching row, consuming the pending UUID or sending another POST.
      setTaskRefresh(value => value + 1)
      setError(error instanceof TypeError || error instanceof SyntaxError
        ? '未收到可核对的切片回执。请查看下方任务。如需重试，请在本标签页使用原版本和原设置。'
        : errorMessage(error))
    } finally {
      pending.current = false
      change({ busy: false })
    }
  }

  return <section className="slice-conversation" aria-label="切片">
    {(candidates.length > 0 || target) && <details ref={form} className="slice-start" open={!!target}>
      <summary onClick={event => {
        event.preventDefault()
        if (target) change({ target: undefined })
        else preparation.prepare(model?.preview)
      }}>准备切片</summary>
      <form onSubmit={event => { event.preventDefault(); void submit() }}>
        <label>归档模型
          <select value={preview?.id ?? ''} onChange={event => {
            const chosen = candidates.find(item => item.id === event.target.value)
            if (chosen) select(chosen)
          }} disabled={busy}>
            {!preview && <option value="" disabled>请选择归档模型</option>}
            {candidates.map(candidate => <option key={candidate.id} value={candidate.id}>{previewName(candidate)}</option>)}
          </select>
        </label>
        <label>摆放
          <select value={twoPlates ? 'two' : 'one'} onChange={event => {
            const two = event.target.value === 'two'
            change({ twoPlates: two, placement: !two && Array.isArray(placement) ? [placement[0], ''] : placement })
          }} disabled={busy || !preview}>
            <option value="one">单盘 · 正放</option>
            <option value="two">{whole && preview ? '双盘 · 整份模型 2 份' : '双盘 · 正放 / 翻转 X'}</option>
          </select>
        </label>
        {multi && <>
          <label>打印内容
            <select required disabled={busy} value={selected ? 'parts' : placement === 'whole' ? 'whole' : ''}
              onChange={event => change({ placement: event.target.value === 'parts' ? ['', ''] : 'whole' })}>
              <option value="" disabled>请选择整模或分件</option>
              <option value="whole">{twoPlates ? '整份模型 · 每盘一份' : '整份模型'}</option>
              <option value="parts">分件 · 每盘一个工件</option>
            </select>
          </label>
          {parts.error && <small role="alert" className="error-text">无法核对本版分件清单。
            <button type="button" className="slice-text-button" onClick={parts.retry}>重试</button></small>}
          {selected && !parts.data && !parts.error && <small role="status">正在核对本版工件…</small>}
          {selected && Array.isArray(placement) && selected.map((id, i) => <label key={i}>盘 {i + 1} 工件
            <select required disabled={busy || !parts.data} value={id} onChange={event => {
              const next: [string, string] = [...placement]
              next[i] = event.target.value
              change({ placement: next })
            }}>
              <option value="" disabled>请选择工件</option>
              {parts.data?.parts.map(({ part_id }) => <option key={part_id} value={part_id}>{partName(part_id)}</option>)}
            </select>
          </label>)}
        </>}
        {preview && <small role="status" style={{ overflowWrap: 'anywhere' }}>
          <strong>修订 {preview.input_revision} · {plan.plates.length} 盘 · {contents}</strong>
          {plan.plates.map(({ part_id, orientation }, i) => <span key={i}>
            <br/>盘 {i + 1} · {orientation === 'upright' ? '正放' : '绕 X 轴翻转 180°'} · {whole
              ? multi ? `全部 ${partCount} 个工件` : '整份模型'
              : part_id && chosen.has(part_id) ? partName(part_id) : '待选择'}
          </span>)}
          {multi && <><br/>隐藏和爆炸预览不影响切片内容。</>}
        </small>}
        <label className="slice-checkbox"><input type="checkbox" checked={support} disabled={busy || !preview}
          onChange={event => change({ support: event.target.checked })}/> 启用支撑</label>
        <small role="status">{modelReviewed ? 'H2C 0.4 mm · PETG Basic · 0.20 mm Standard' : '请先打开所选版本并等待模型加载完成'}</small>
        {error && <p className="error-text" role="alert">{error}</p>}
        <small role="status">{runtime?.slicing === 'disabled' ? blocked
          ? '未启用切片，无法审批并新建切片任务。'
          : '未启用切片，仅可用上次提交的设置核对回执。'
          : runtime?.slicing === 'worker' ? '已配置切片 Worker，是否空闲以提交时为准。'
          : runtime?.slicing === 'local' ? '已配置本机切片，尚未检查运行状态。'
          : runtime === null ? '切片配置未知，请检查 API 连接。' : '正在读取切片配置…'}</small>
        <button type="submit" className="primary" disabled={busy || !reviewed || blocked}>
          {busy ? '正在提交…' : runtime?.slicing === 'disabled' && !blocked ? '核对上次切片回执' : '审批模型并切片'}
        </button>
      </form>
    </details>}
    <SliceTasks key={taskRefresh} session={session} jobs={jobs} open={open}/>
  </section>
}

const unavailable = '不可用'
function metric(value: Metric, format: (value: number) => string) {
  return value.status === 'reported' && value.value !== null ? format(value.value) : unavailable
}

function duration(seconds: number) {
  const rounded = Math.round(seconds)
  const hours = Math.floor(rounded / 3600)
  return `${hours ? `${hours} 小时 ` : ''}${Math.floor(rounded % 3600 / 60)} 分 ${rounded % 60} 秒`
}

type WriteWarning<T> = { message: string; expected?: T }

// Only an uncertain transport result can be resolved by a later GET.
// Preserve explicit API refusals and failed archive checks.
function writeWarning<T>(error: unknown, expected: T): WriteWarning<T> {
  return error instanceof TypeError || error instanceof SyntaxError
    ? { message: '未收到操作回执，请核对最新状态。', expected }
    : { message: errorMessage(error) }
}

function SliceActions({ reference, slice, verified, queue, refresh, queued, published, sourceCommitId }: QueueProps & {
  reference: SliceReference; slice: ReadySlice; verified: boolean
  queued: (item?: QueueItem) => void; published: () => void; sourceCommitId?: string
}) {
  const [confirmed, setConfirmed] = useState(slice.confirmation)
  const current = useResource(confirmed ? undefined : queue.key, signal => readConfirmation(slice, signal))
  const confirmation = confirmed ?? current.data
  const check = useResource(confirmation && (!queue.open || queue.data) ? `${queue.key}/${confirmation.id}` : undefined,
    signal => readQueuedSlice(reference, slice, confirmation!, signal, queue.data))
  const item = check.data?.item
  const problem = item && queueProblem(item)
  const readError = current.error ?? (confirmation && (queue.error ?? check.error))
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<WriteWarning<'confirm' | 'enqueue'>>()
  useEffect(() => {
    if ((error?.expected === 'confirm' && confirmation) || (error?.expected === 'enqueue' && item)) {
      setError(undefined)
    }
  }, [error, confirmation, item])
  const pending = useRef(false)
  // A late write may invalidate the global list, but must never select a row
  // or open a dock on behalf of a different Viewer.
  const active = useRef<string | null>(null)
  useLayoutEffect(() => {
    active.current = queue.key
    return () => { active.current = null }
  }, [queue.key])

  function show(entry: QueueItem) {
    if (active.current !== queue.key) return refresh()
    if (check.data) queue.setAfter(check.data.cursors)
    queued(entry)
  }

  async function apply(expected: 'confirm' | 'enqueue', action: () => Promise<void>) {
    if (pending.current || !verified) return
    pending.current = true
    setBusy(true)
    setError(undefined)
    try {
      await action()
    } catch (error) {
      setError(writeWarning(error, expected))
      refresh()
    } finally {
      pending.current = false
      setBusy(false)
    }
  }

  return <div className="slice-actions">
    <button type="button" className={confirmation ? undefined : 'primary'} disabled={!verified || busy || confirmation !== null}
      onClick={() => void apply('confirm', async () => {
        setConfirmed(await confirmSlice(slice))
        // A different client may have already confirmed and queued this job.
        refresh()
      })}>
      {confirmation ? '切片结果已确认' : '确认此切片结果'}
    </button>
    {readError ? <p className="error-text" role="alert">无法核对队列 · {readError}{' '}
      <button type="button" onClick={refresh}>重试</button></p>
      : item ? <button type="button" onClick={() => show(item)}>{item.state === 'pending' ? '查看待打印队列' : '查看队列记录'}</button>
      : confirmation === null || item === null ? <button type="button" className={confirmation ? 'primary' : undefined}
        disabled={!verified || busy || !confirmation} onClick={() => confirmation && void apply('enqueue', async () => {
          show(await enqueueSlice(confirmation))
        })}>加入本机待打印队列</button>
      : <small role="status">正在核对队列…</small>}
    {item && <small role="status">队列 #{item.sequence} · {queueState[item.state]}</small>}
    {problem && <p role="alert" className="error-text">{problem}</p>}
    {confirmation && <ReleasePublisher reference={reference} slice={slice} confirmation={confirmation}
      verified={verified} published={published} sourceCommitId={sourceCommitId}/>}
    {error && <p className="error-text" role="alert">{error.message}</p>}
  </div>
}

function QueueReceipt({ item, preview }: NonNullable<ReadySlice['review']>) {
  const { approval, selection, cad_identity, artifacts } = item.binding
  return <section className="slice-plate-summary" aria-label="队列复核">
    <header><strong>队列 #{item.sequence} · {queueState[item.state]}</strong><small>只读复核</small></header>
    <small>审批 {approval.id.slice(0, 8)} · 确认 {selection.confirmation_id.slice(0, 8)}</small>
    <details>
      <summary>审批与切片回执</summary>
      <dl>
        <dt>队列</dt><dd>{item.id}</dd>
        <dt>会话</dt><dd>{preview.session_id}</dd>
        <dt>模型</dt><dd>{item.binding.model_uid}</dd>
        <dt>原预览</dt><dd>{preview.id}</dd>
        <dt>CAD 工件</dt><dd>{cad_identity.model_uid} · {cad_identity.part_id}</dd>
        <dt>CAD 版本</dt><dd>{cad_identity.version}</dd>
        <dt>CAD 预览</dt><dd>{cad_identity.preview_id}</dd>
        <dt>源提交</dt><dd>{preview.source_commit_id ?? '未登记'}</dd>
        <dt>模型审批</dt><dd>{approval.id}</dd>
        <dt>切片</dt><dd>{selection.slice_id}</dd>
        <dt>切片确认</dt><dd>{selection.confirmation_id}</dd>
      </dl>
      <strong>归档摘要 · SHA-256</strong>
      <dl>
        <dt>清单</dt><dd>{approval.manifest_sha256}</dd>
        <dt>几何</dt><dd>{cad_identity.geometry_sha256}</dd>
        <dt>整模 STL</dt><dd>{approval.model_stl_sha256}</dd>
        <dt>回执</dt><dd>{selection.receipt_sha256}</dd>
        <dt>生效配置</dt><dd>{item.binding.effective_config_sha256}</dd>
        <dt>3MF</dt><dd>{artifacts['sliced.3mf'].sha256}</dd>
      </dl>
    </details>
  </section>
}

export function SliceResult({ reference, info, state, select, compare, queue, refresh, queued, openSource, published, sourceCommitId }: QueueProps & {
  reference?: SliceReference; info?: SliceViewInfo; state?: SliceViewState
  select: (plate: number | 'source') => void; compare: () => void; queued: (item?: QueueItem) => void; openSource?: () => void
  published: () => void; sourceCommitId?: string
}) {
  if (!reference) return <div className="panel-empty">从对话打开切片标签</div>
  const archive = info?.archive
  const review = archive?.state === 'ready' && archive.review
  const plates = archive?.state === 'ready' ? archive.receipt.slicer_observations.plates : []
  const currentPlate = reference.queue ? state?.plate : state?.plate ?? 1
  const selectedPlate = plates.find(plate => plate.plate === currentPlate)
  const summaries = review ? [...plates].sort((a, b) => Number(b.plate === currentPlate) - Number(a.plate === currentPlate)) : plates
  return <div className="slice-panel">
    <div className="slice-panel-heading">
      <strong>{review ? previewName(review.preview) : reference.label}</strong>
      <small title={reference.sliceId}>切片 {reference.sliceId.slice(0, 8)}</small>
    </div>
    {review && <>
      <QueueReceipt {...review}/>
      <button type="button" className="slice-secondary" disabled={!selectedPlate}
        onClick={() => selectedPlate && select(state?.source ? selectedPlate.plate : 'source')}>
        {state?.source ? '返回切片刀路' : selectedPlate?.part_id ? '打开本盘来源工件' : '打开来源模型'}
      </button>
    </>}
    {!reference.queue && openSource && <button type="button" className="slice-secondary" onClick={openSource}>打开来源模型</button>}
    {archive?.state === 'failed' && <div role="alert">
      <p className="error-text">切片失败 · {archive.failure.code}</p>
      {archive.failure.log_url && <a href={archive.failure.log_url} download>下载切片日志</a>}
      <p>可从对话重新发起切片。</p>
    </div>}
    {info?.error && <p className="error-text" role="alert">{info.error}</p>}
    {!archive && !info?.error && <p role="status">等待切片归档…</p>}
    {archive?.state === 'ready' && <>
      <div className="segments slice-plates" aria-label="查看打印盘">
        {plates.map(plate => <button type="button" key={plate.plate}
          aria-pressed={!state?.source && plate.plate === currentPlate} onClick={() => select(plate.plate)}>盘 {plate.plate}</button>)}
      </div>
      {summaries.map(plate => {
        const selected = !state?.source && plate.plate === currentPlate
        const { presets } = archive
        return <section key={plate.plate} aria-label={`盘 ${plate.plate} 切片数据`}
          className="slice-plate-summary" data-selected={selected || undefined}>
          <header><strong>盘 {plate.plate}</strong><small>{plate.orientation === 'upright' ? '正放' : '翻转 X'}</small></header>
          <dl>
            <dt>打印内容</dt><dd>{plate.part_id ?? '整份模型'}</dd>
            {plate.part_id && <><dt>工件 STL</dt><dd>{plate.part_stl_sha256}</dd></>}
            <dt>机型</dt><dd>{presets.printer_settings_id}</dd>
            <dt>工艺</dt><dd>{presets.print_settings_id}</dd>
            <dt>材料</dt><dd>{presets.filament_settings_id.join('、')}</dd>
            <dt>构建板</dt><dd>{presets.curr_bed_type}</dd>
            {review && <><dt>启用支撑</dt><dd>{presets.enable_support === '1' ? '是' : '否'}</dd></>}
            <dt>预计用时</dt><dd title={plate.estimated_seconds.source}>{metric(plate.estimated_seconds, duration)}</dd>
            <dt>总用料</dt><dd title={plate.total_filament_g.source}>{metric(plate.total_filament_g, grams)}</dd>
            <dt>支撑报告</dt><dd>{plate.support_used === true ? '有支撑' : plate.support_used === false ? '无支撑' : unavailable}</dd>
            <dt>支撑用料</dt><dd title={plate.support_filament_g.source}>{metric(plate.support_filament_g, grams)}</dd>
            {review && <><dt>G-code</dt><dd>{archive.receipt.artifacts[plate.gcode_artifact].sha256}</dd></>}
          </dl>
          {plate.warning && <p role="status">{plate.warning}</p>}
        </section>
      })}
      <button type="button" className="slice-secondary" disabled={!selectedPlate} onClick={compare}>并排查看切片</button>
      {!reference.queue && <SliceActions key={archive.selection.receipt_sha256} reference={reference} slice={archive}
        queue={queue} refresh={refresh} queued={queued} published={published} sourceCommitId={sourceCommitId}
        verified={Boolean(selectedPlate && pathKey(archive, selectedPlate) === info?.verifiedKey)}/>}
    </>}
  </div>
}

const grams = (value: number) => `${value.toFixed(2)} g`
const queueState = { pending: '待打印', cancelled: '已取消', blocked: '归档异常' }

export function PrintQueue({ queue, selected, namePreview, open, refresh }: QueueProps & {
  selected?: string; namePreview: (previewId: string) => string | undefined
  open?: (reference: SliceReference, plate: number) => void
}) {
  const { after, setAfter } = queue
  const [busy, setBusy] = useState<string>()
  const [error, setError] = useState<WriteWarning<string>>()
  useEffect(() => {
    if (error?.expected && queue.data?.items.some(item =>
      item.id === error.expected && item.state === 'cancelled' && !queueProblem(item))) setError(undefined)
  }, [error, queue.data])
  const pending = useRef(false)
  async function cancel(id: string) {
    if (pending.current) return
    pending.current = true
    setBusy(id)
    setError(undefined)
    try {
      await cancelQueued(id)
    } catch (error) {
      setError(writeWarning(error, id))
    } finally {
      refresh()
      pending.current = false
      setBusy(undefined)
    }
  }
  return <div className="slice-panel">
    <button type="button" className="slice-secondary" onClick={refresh}>刷新队列</button>
    {error && <p className="error-text" role="alert">{error.message}</p>}
    {queue.error ? <p className="error-text" role="alert">无法核对队列 · {queue.error}</p>
      : !queue.data ? <p role="status">正在读取本机队列…</p>
      : !queue.data.items.length ? <p>暂无待打印记录</p>
      : <ul className="queue-items">{queue.data.items.map(item => {
        const problem = queueProblem(item)
        const previewId = item.binding?.approval?.preview_id
        const sliceId = item.binding?.selection?.slice_id
        return <li key={item.id} data-queue-id={item.id} data-selected={item.id === selected || undefined}>
          <header><strong>#{item.sequence} · {problem && item.state === 'pending' ? '无法核对' : queueState[item.state]}</strong></header>
          {typeof previewId === 'string' && typeof sliceId === 'string' && <small title={previewId}>
            {namePreview(previewId) ?? `${item.binding.cad_identity?.version} · ${previewId.slice(0, 8)}`}
            {' · 切片 '}{sliceId.slice(0, 8)}
          </small>}
          {problem ? <p role="alert" className="error-text">{problem}</p> : <>
            <div className="segments slice-plates">
              {[1, 2].filter(n => item.binding.artifacts[`plate_${n}.gcode`]).map(n =>
                <button type="button" key={n} disabled={!open || Boolean(busy)}
                  onClick={() => open?.(queueReference(item), n)}>复核盘 {n} 刀路</button>)}
            </div>
            <details>
              <summary>下载归档</summary>
              <ul>{Object.keys(item.binding.artifacts).map(name =>
                <li key={name}><a href={item.artifact_base_url + encodeURIComponent(name)} download>{name}</a></li>)}</ul>
            </details>
          </>}
          {item.state !== 'cancelled' && <button type="button" className="slice-secondary" disabled={Boolean(busy)}
            onClick={() => void cancel(item.id)}>{busy === item.id ? '正在取消…' : '取消待打印'}</button>}
        </li>
      })}</ul>}
    <div className="queue-pages">
      {after.length > 1 && <button type="button" onClick={() => setAfter(pages => pages.slice(0, -1))}>上一页</button>}
      {queue.data?.next_after != null && <button type="button" onClick={() => {
        const next = queue.data?.next_after
        if (next != null) setAfter(pages => [...pages, next])
      }}>下一页</button>}
    </div>
  </div>
}
