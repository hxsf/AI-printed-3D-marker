import { useEffect, useRef, useState } from 'react'
import { ReleasePublisher } from '../releases/ReleasePanels'
import { Layers2 } from 'lucide-react'
import { errorMessage } from '../review/api'
import type { Preview, SessionReview } from '../review/api'
import { previewName } from '../review/names'
import { useResource } from '../review/useResource'
import { canSlice, cancelQueued, confirmSlice, enqueueSlice, pathKey, readQueue, readSliceHistory, startSlice } from './api'
import type { Metric, QueueItem, ReadySlice, SlicePlan, SliceReference } from './api'
import type { SliceViewInfo, SliceViewState } from './SliceViewer'

export function SliceConversation({ session, jobs, handoff, created, open, preferredPreviewId }: {
  session: SessionReview; jobs: SliceReference[]; handoff?: { previewId: string }; created: (job: SliceReference) => void
  open: (job: SliceReference) => void
  preferredPreviewId?: string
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
  const [selection, setSelection] = useState<{ id: string; source: typeof handoff }>()
  const selectedId = (selection && selection.source === handoff ? selection.id : handoff?.previewId) ?? preferredPreviewId ?? session.status.current_preview_id
  const preview = candidates.find(item => item.id === selectedId) ?? (!handoff && !preferredPreviewId ? candidates.at(-1) : undefined)
  const form = useRef<HTMLDetailsElement>(null)
  useEffect(() => {
    if (!handoff || !form.current) return
    form.current.open = true
    form.current.scrollIntoView({ block: 'nearest' })
  }, [handoff])
  const [twoPlates, setTwoPlates] = useState(true)
  const [support, setSupport] = useState(true)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string>()
  const pending = useRef(false)

  async function submit(preview: Preview) {
    if (pending.current) return
    pending.current = true
    setBusy(true)
    setError(undefined)
    const plates: SlicePlan['plates'] = [{ center_mm: [100, 110], orientation: 'upright' }]
    if (twoPlates) plates.push({ center_mm: [104, 130], orientation: 'flipped_x' })
    try {
      created(await startSlice(preview, { plates, enable_support: support }))
    } catch (error) {
      setError(errorMessage(error))
    } finally {
      pending.current = false
      setBusy(false)
    }
  }

  return <section className="slice-conversation" aria-label="切片">
    {preview && <details ref={form} className="slice-start">
      <summary>准备切片</summary>
      <form onSubmit={event => { event.preventDefault(); void submit(preview) }}>
        <label>归档模型
          <select value={preview.id} onChange={event => setSelection({ id: event.target.value, source: handoff })} disabled={busy}>
            {candidates.map(candidate => <option key={candidate.id} value={candidate.id}>{previewName(candidate)}</option>)}
          </select>
        </label>
        <label>摆放
          <select value={twoPlates ? 'two' : 'one'} onChange={event => setTwoPlates(event.target.value === 'two')} disabled={busy}>
            <option value="two">双盘 · 正放 / 翻转 X</option>
            <option value="one">单盘 · 正放</option>
          </select>
        </label>
        <label className="slice-checkbox"><input type="checkbox" checked={support} disabled={busy}
          onChange={event => setSupport(event.target.checked)}/> 启用支撑</label>
        <small>H2C 0.4 mm · PETG Basic · 0.20 mm Standard</small>
        {error && <p className="error-text" role="alert">{error}</p>}
        <button type="submit" className="primary" disabled={busy}>{busy ? '正在提交…' : '审批模型并切片'}</button>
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

export function SliceResult({ reference, info, state, select, compare, queued, openSource, published, sourceCommitId }: {
  reference?: SliceReference; info?: SliceViewInfo; state?: SliceViewState
  select: (plate: number) => void; compare: () => void; queued: (item?: QueueItem) => void; openSource?: () => void
  published: () => void; sourceCommitId?: string
}) {
  if (!reference) return <div className="panel-empty">从对话打开切片标签</div>
  const archive = info?.archive
  return <div className="slice-panel">
    <div className="slice-panel-heading">
      <strong>{reference.label}</strong>
      <small title={reference.sliceId}>切片 {reference.sliceId.slice(0, 8)}</small>
    </div>
    {openSource && <button type="button" className="slice-secondary" onClick={openSource}>打开来源模型</button>}
    {archive?.state === 'failed' && <div role="alert">
      <p className="error-text">切片失败 · {archive.failure.code}</p>
      {archive.failure.log_url && <a href={archive.failure.log_url} download>下载切片日志</a>}
      <p>可从对话重新发起切片。</p>
    </div>}
    {info?.error && <p className="error-text" role="alert">{info.error}</p>}
    {!archive && !info?.error && <p role="status">等待切片归档…</p>}
    {archive?.state === 'ready' && <>
      <div className="segments slice-plates" aria-label="查看打印盘">
        {archive.receipt.slicer_observations.plates.map(plate => <button type="button" key={plate.plate}
          aria-pressed={plate.plate === (state?.plate ?? 1)} onClick={() => select(plate.plate)}>盘 {plate.plate}</button>)}
      </div>
      {archive.receipt.slicer_observations.plates.map(plate => {
        const selected = plate.plate === (state?.plate ?? 1)
        const { presets } = archive
        return <section key={plate.plate} aria-label={`盘 ${plate.plate} 切片数据`}
          className="slice-plate-summary" data-selected={selected || undefined}>
          <header><strong>盘 {plate.plate}</strong><small>{plate.orientation === 'upright' ? '正放' : '翻转 X'}</small></header>
          <dl>
            <dt>机型</dt><dd>{presets.printer_settings_id}</dd>
            <dt>工艺</dt><dd>{presets.print_settings_id}</dd>
            <dt>材料</dt><dd>{presets.filament_settings_id.join('、')}</dd>
            <dt>构建板</dt><dd>{presets.curr_bed_type}</dd>
            <dt>预计用时</dt><dd title={plate.estimated_seconds.source}>{metric(plate.estimated_seconds, duration)}</dd>
            <dt>总用料</dt><dd title={plate.total_filament_g.source}>{metric(plate.total_filament_g, grams)}</dd>
            <dt>支撑报告</dt><dd>{plate.support_used === true ? '有支撑' : plate.support_used === false ? '无支撑' : unavailable}</dd>
            <dt>支撑用料</dt><dd title={plate.support_filament_g.source}>{metric(plate.support_filament_g, grams)}</dd>
          </dl>
          {plate.warning && <p role="status">{plate.warning}</p>}
        </section>
      })}
      <button type="button" className="slice-secondary" onClick={compare}>并排查看切片</button>
      <SliceActions key={archive.selection.receipt_sha256} reference={reference} slice={archive} queued={queued} published={published} sourceCommitId={sourceCommitId}
        verified={archive.receipt.slicer_observations.plates.some(plate =>
          plate.plate === (state?.plate ?? 1) && pathKey(archive, plate) === info?.verifiedKey)}/>
    </>}
  </div>
}

const grams = (value: number) => `${value.toFixed(2)} g`
const queueState = { pending: '待打印', cancelled: '已取消', blocked: '归档异常' }

export function PrintQueue({ revision, selected, namePreview }: {
  revision: number; selected?: string; namePreview: (previewId: string) => string | undefined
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
      queue.retry()
    } catch (error) {
      setError(errorMessage(error))
    } finally {
      pending.current = false
      setBusy(undefined)
    }
  }
  return <div className="slice-panel">
    <button type="button" className="slice-secondary" onClick={queue.retry}>刷新队列</button>
    {error && <p className="error-text" role="alert">{error}</p>}
    {queue.error ? <p className="error-text" role="alert">{queue.error}</p>
      : !queue.data ? <p role="status">正在读取本机队列…</p>
      : !queue.data.items.length ? <p>暂无待打印记录</p>
      : <ul className="queue-items">{queue.data.items.map(item => <li key={item.id}
        data-queue-id={item.id} data-selected={item.id === selected || undefined}>
        <header><strong>#{item.sequence} · {queueState[item.state]}</strong></header>
        <small title={item.binding.approval.preview_id}>
          {namePreview(item.binding.approval.preview_id) ??
            `${item.binding.cad_identity.version} · ${item.binding.approval.preview_id.slice(0, 8)}`}
          {' · 切片 '}{item.binding.selection.slice_id.slice(0, 8)}
        </small>
        {item.archive.error && <p role="alert" className="error-text">{item.archive.error.message}</p>}
        {item.archive.status === 'verified' && <details>
          <summary>下载归档</summary>
          <ul>{Object.keys(item.binding.artifacts).map(name =>
            <li key={name}><a href={item.artifact_base_url + encodeURIComponent(name)} download>{name}</a></li>)}</ul>
        </details>}
        {item.state !== 'cancelled' && <button type="button" className="slice-secondary" disabled={Boolean(busy)}
          onClick={() => void cancel(item.id)}>{busy === item.id ? '正在取消…' : '取消待打印'}</button>}
      </li>)}</ul>}
    <div className="queue-pages">
      {after.length > 1 && <button type="button" onClick={() => setAfter(pages => pages.slice(0, -1))}>上一页</button>}
      {queue.data?.next_after != null && <button type="button" onClick={() => {
        const next = queue.data?.next_after
        if (next != null) setAfter(pages => [...pages, next])
      }}>下一页</button>}
    </div>
  </div>
}
