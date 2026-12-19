import { useEffect, useRef, useState, useSyncExternalStore } from 'react'
import { ReleasePublisher } from '../releases/ReleasePanels'
import { Layers2 } from 'lucide-react'
import { errorMessage } from '../review/api'
import type { Preview, SessionReview } from '../review/api'
import { previewName } from '../review/names'
import { useResource } from '../review/useResource'
import { canSlice, cancelQueued, confirmSlice, enqueueSlice, pathKey, readQueue, readSliceHistory, startSlice } from './api'
import type { Metric, QueueItem, ReadySlice, SlicePlan, SliceReference } from './api'
import { queueProblem, queueReference } from './queueReview'
import type { SliceViewInfo, SliceViewState } from './SliceViewer'

// ModelViewport marks the stage ready only after verifying the GLB and creating
// its scene. Observe the focused editor, never the navigator or a cached load.
function modelStage(viewId: string) {
  return document.getElementById(`viewer-${viewId}`)?.querySelector<HTMLElement>('.model-stage')
}

interface SlicePreparation {
  // No target means closed. Opening without a model leaves the selector empty.
  target?: { previewId?: string; manifest?: string }
  twoPlates: boolean
  support: boolean
  busy: boolean
}

// Keep one in-memory form per session across dock remounts. A previous
// handoff must never reopen the form or override a later user selection.
export function useSlicePreparation(sessionId?: string) {
  const [forms, setForms] = useState<Record<string, SlicePreparation>>({})
  const defaults = { twoPlates: true, support: true, busy: false }
  function change(patch: Partial<SlicePreparation>) {
    if (sessionId) setForms(all => ({ ...all, [sessionId]: { ...defaults, ...all[sessionId], ...patch } }))
  }
  function prepare(preview?: Preview) {
    change({ target: { previewId: preview?.id, manifest: preview?.snapshot?.manifest_sha256 } })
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
  const history = useResource(session.id, signal => readSliceHistory(session.id, signal))
  const archived = (history.data ?? []).flatMap(reference => {
    const preview = candidates.find(item => item.id === reference.previewId && item.session_id === reference.sessionId)
    return preview ? [{ ...reference, label: previewName(preview) }] : []
  })
  // Server archives restore the old cards without opening any tab or reporting
  // an action. Keep local newly-created/running jobs until they are archived.
  const visibleJobs = [...archived, ...jobs.filter(job => job.sessionId === session.id &&
    !archived.some(saved => saved.sliceId === job.sliceId))]
  // Only opening the form, an explicit handoff or changing the selector can
  // choose a target. Polling and focus changes may only invalidate approval.
  const { target, twoPlates, support, busy, change } = preparation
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
  const reviewed = useSyncExternalStore(notify => {
    const stage = viewId && modelStage(viewId)
    if (!stage) return () => {}
    const observer = new MutationObserver(notify)
    observer.observe(stage, { attributeFilter: ['data-state', 'data-preview-id'], childList: true, subtree: true })
    return () => observer.disconnect()
  }, ready)
  const form = useRef<HTMLDetailsElement>(null)
  const [error, setError] = useState<string>()
  const pending = useRef(false)
  useEffect(() => {
    setError(undefined)
    if (target) form.current?.scrollIntoView({ block: 'nearest' })
  }, [target])

  async function submit() {
    if (busy || pending.current || !form.current?.open || !preview || !reviewed || !ready()) return
    pending.current = true
    change({ busy: true })
    setError(undefined)
    const plates: SlicePlan['plates'] = [{ center_mm: [100, 110], orientation: 'upright' }]
    if (twoPlates) plates.push({ center_mm: [104, 130], orientation: 'flipped_x' })
    try {
      created(await startSlice(preview, { plates, enable_support: support }))
    } catch (error) {
      setError(errorMessage(error))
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
          <select value={twoPlates ? 'two' : 'one'} onChange={event => change({ twoPlates: event.target.value === 'two' })} disabled={busy}>
            <option value="two">双盘 · 正放 / 翻转 X</option>
            <option value="one">单盘 · 正放</option>
          </select>
        </label>
        <label className="slice-checkbox"><input type="checkbox" checked={support} disabled={busy}
          onChange={event => change({ support: event.target.checked })}/> 启用支撑</label>
        <small role="status">{reviewed ? 'H2C 0.4 mm · PETG Basic · 0.20 mm Standard' : '请先打开所选版本并等待模型加载完成'}</small>
        {error && <p className="error-text" role="alert">{error}</p>}
        <button type="submit" className="primary" disabled={busy || !reviewed}>{busy ? '正在提交…' : '审批模型并切片'}</button>
      </form>
    </details>}
    {history.error && <p className="error-text" role="alert">{history.error}</p>}
    {visibleJobs.map((job, i) => <button type="button" key={job.sliceId} className="preview-card"
      onClick={() => open(job)} aria-label={`打开切片结果 ${i + 1}`}>
      <span className="preview-symbol"><Layers2 size={19}/></span>
      <span>切片结果 {i + 1}<small>{job.label}</small></span>
    </button>)}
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

function SliceActions({ reference, slice, verified, queued, published, sourceCommitId }: {
  reference: SliceReference; slice: ReadySlice; verified: boolean
  queued: (item?: QueueItem) => void; published: () => void; sourceCommitId?: string
}) {
  const [confirmed, setConfirmed] = useState(slice.confirmation)
  const confirmation = confirmed ?? slice.confirmation
  const [item, setItem] = useState<QueueItem>()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string>()
  const pending = useRef(false)

  async function apply(action: () => Promise<void>) {
    if (pending.current || !verified) return
    pending.current = true
    setBusy(true)
    setError(undefined)
    try {
      await action()
    } catch (error) {
      setError(errorMessage(error))
    } finally {
      pending.current = false
      setBusy(false)
    }
  }

  return <div className="slice-actions">
    <button type="button" className={confirmation ? undefined : 'primary'} disabled={!verified || busy || Boolean(confirmation)}
      onClick={() => void apply(async () => setConfirmed(await confirmSlice(slice)))}>
      {confirmation ? '切片结果已确认' : '确认此切片结果'}
    </button>
    {item ? <button type="button" onClick={() => queued()}>查看待打印队列</button>
      : <button type="button" className={confirmation ? 'primary' : undefined} disabled={!verified || busy || !confirmation}
        onClick={() => confirmation && void apply(async () => {
          const entry = await enqueueSlice(confirmation)
          setItem(entry)
          queued(entry)
        })}>加入本机待打印队列</button>}
    {item && <small role="status">队列 #{item.sequence} · {queueState[item.state]}</small>}
    {confirmation && <ReleasePublisher reference={reference} slice={slice} confirmation={confirmation}
      verified={verified} published={published} sourceCommitId={sourceCommitId}/>}
    {error && <p className="error-text" role="alert">{error}</p>}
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
        <dt>STL</dt><dd>{approval.model_stl_sha256}</dd>
        <dt>回执</dt><dd>{selection.receipt_sha256}</dd>
        <dt>生效配置</dt><dd>{item.binding.effective_config_sha256}</dd>
        <dt>3MF</dt><dd>{artifacts['sliced.3mf'].sha256}</dd>
      </dl>
    </details>
  </section>
}

export function SliceResult({ reference, info, state, select, compare, queued, openSource, published, sourceCommitId }: {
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
        {state?.source ? '返回切片刀路' : '打开来源模型'}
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
      {!reference.queue && <SliceActions key={archive.selection.receipt_sha256} reference={reference} slice={archive} queued={queued} published={published} sourceCommitId={sourceCommitId}
        verified={Boolean(selectedPlate && pathKey(archive, selectedPlate) === info?.verifiedKey)}/>}
    </>}
  </div>
}

const grams = (value: number) => `${value.toFixed(2)} g`
const queueState = { pending: '待打印', cancelled: '已取消', blocked: '归档异常' }

export function PrintQueue({ revision, selected, namePreview, open, refresh }: {
  revision: number; selected?: string; namePreview: (previewId: string) => string | undefined
  open?: (reference: SliceReference, plate: number) => void; refresh: () => void
}) {
  const [after, setAfter] = useState<number[]>([0])
  const page = after.at(-1)!
  const queue = useResource(`queue/${page}/${revision}`, signal => readQueue(page, signal))
  const [busy, setBusy] = useState<string>()
  const [error, setError] = useState<string>()
  const pending = useRef(false)
  async function cancel(id: string) {
    if (pending.current) return
    pending.current = true
    setBusy(id)
    setError(undefined)
    try {
      await cancelQueued(id)
      refresh()
    } catch (error) {
      setError(errorMessage(error))
    } finally {
      pending.current = false
      setBusy(undefined)
    }
  }
  return <div className="slice-panel">
    <button type="button" className="slice-secondary" onClick={refresh}>刷新队列</button>
    {error && <p className="error-text" role="alert">{error}</p>}
    {queue.error ? <p className="error-text" role="alert">{queue.error}</p>
      : !queue.data ? <p role="status">正在读取本机队列…</p>
      : !queue.data.items.length ? <p>暂无待打印记录</p>
      : <ul className="queue-items">{queue.data.items.map(item => {
        const problem = queueProblem(item)
        const previewId = item.binding?.approval?.preview_id
        const sliceId = item.binding?.selection?.slice_id
        return <li key={item.id} data-queue-id={item.id} data-selected={item.id === selected || undefined}>
          <header><strong>#{item.sequence} · {queueState[item.state]}</strong></header>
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
