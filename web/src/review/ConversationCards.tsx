import { Box, ChevronDown, Download, Layers2, Play, Quote } from 'lucide-react'
import { IconButton } from '../workbench/controls'
import { useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react'
import type { Preview, SessionAttempt, SessionEvent, SessionReview } from './api'
import { archivedAttempt, archiveContextAvailable, archiveContextMessage, assetUrl, loadVerifiedArtifact } from './api'
import { saveArchiveFile } from './messageFiles'
import type { LiveFeed } from './sessionStream'
import { stopStatus } from './useAttemptStop'
import { previewName } from './names'
import { materialAssetUrl, sectionPlacement } from './previewMaterials'
import type { OpenMaterialSection, PreviewMaterial } from './previewMaterials'

export type Density = 'brief' | 'summary' | 'detail'

const eventLabels: Record<string, string> = {
  attempt_started: '开始执行', attempt_resumed: '恢复保存的计划', attempt_corrected: '接收修正',
  checkpoint: '保存检查点', preview: '归档模型预览', attempt_finished: '执行结束',
  progress: '进展', attempt_stop_requested: '用户请求停止', attempt_stop_recovery_ready: '已准备清理',
  attempt_stop_cleanup: '核对清理状态',
}

function isReply(event: SessionEvent) {
  return event.payload.stage === 'model_comment' || event.payload.stage === 'model_reply' ||
    (event.kind === 'progress' && !event.payload.stage && Boolean(event.payload.message))
}

type QuoteTarget = { insert?: (text: string) => void }

// A quotation is editable text, not a source version, picks or a scope approval.
export function HistoryQuote({ author, text, insert }: QuoteTarget & {
  author: '我的消息' | '模型回复'; text?: string
}) {
  if (!insert || !text?.trim()) return null
  return <IconButton label={`引用${author}到草稿，仅含文字`}
    onClick={() => insert(`引用之前的${author}（仅供参考）\n${text.replace(/^/gm, '> ')}\n`)}>
    <Quote size={13}/>
  </IconButton>
}

export function AgentReplies({ events, insert }: QuoteTarget & { events: SessionEvent[] }) {
  return <>{events.filter(isReply).map(({ id, payload }) =>
    <div className="conversation-reply" key={id}>{payload.message}
      {payload.stage === 'model_reply' && <HistoryQuote author="模型回复" text={payload.message} insert={insert}/>}
    </div>)}</>
}

const toolLabels = new Map([
  ['inspect_freecad', '查看 FreeCAD 能力'], ['inspect_model', '查看模型'], ['inspect_part', '查看零件'],
  ['ask', '补充提问'], ['read_source', '读取源码'], ['inspect_pick', '查看选区几何'],
  ['measure_gap', '测量最短距离'], ['check_interference', '检查干涉'], ['create_and_build', '创建并构建模型'],
  ['patch_and_build', '修改源码并构建'], ['set_box_dimension', '调整长方体尺寸'],
])

export function LiveReply({ feed, attempt }: { feed: LiveFeed; attempt: SessionAttempt }) {
  const frame = useSyncExternalStore(feed.subscribe, feed.read)
  const line = useRef<HTMLDivElement>(null)
  const height = useRef(0)
  useLayoutEffect(() => {
    const node = line.current
    const pane = node?.closest('.conversation-scroll')
    const growth = (node?.offsetHeight ?? 0) - height.current
    height.current = node?.offsetHeight ?? 0
    // Follow growing replies without pulling a reader away from older turns.
    if (pane && pane.scrollHeight - pane.clientHeight - pane.scrollTop <= Math.max(0, growth) + 32)
      pane.scrollTop = pane.scrollHeight
  }, [frame])
  if (!frame || frame.phase === 'clear' || frame.session_id !== attempt.session_id ||
      frame.attempt_id !== attempt.id || frame.input_revision !== attempt.input_revision) return null
  const tool = frame.tool && toolLabels.get(frame.tool)
  const label = frame.phase === 'thinking' ? '模型正在思考…' : frame.phase === 'text' ? '正在回复…'
    : (frame.phase === 'preparing' ? '准备调用' : '正在执行') + (tool ? ' · ' + tool : '工具…')
  return <div ref={line} className="conversation-reply" data-model-live={frame.phase} data-tool={frame.tool}
    data-session-id={frame.session_id} data-attempt-id={attempt.id} data-input-revision={attempt.input_revision}>
    <small className="compose-status" role="status">{label}</small>
    {frame.text && <span data-live-text="" style={{ whiteSpace: 'pre-wrap' }}>{frame.text}</span>}
  </div>
}

export function SessionRun({ events, density, insert }: QuoteTarget & { events: SessionEvent[]; density: Density }) {
  const stopped = stopStatus(events)
  const outcome = events.filter(event => event.kind === 'attempt_finished').at(-1)?.payload.outcome
  return <>
    <AgentReplies events={events} insert={insert}/>
    {stopped && <small role="status" className="compose-status">{stopped === 'cleaned' ? '本轮已停止，清理完成。'
      : stopped === 'blocked' ? '本轮已停止，清理受阻。' : '已接受停止，正在清理本轮任务。'}</small>}
    <OperationLog events={events} density={density} stopped={!!stopped}
      summary={stopped ? '运行过程 · 用户停止' : outcome === 'failed' ? '运行过程 · 执行失败' : '运行过程'}/>
  </>
}

function OperationLog({ events, density, summary, stopped }: {
  events: SessionEvent[]; density: Density; summary: string; stopped: boolean
}) {
  const steps = events.filter(event => event.kind !== 'preview' && event.kind !== 'supplement' && !isReply(event))
  if (!steps.length) return null
  const highlights = steps.filter(event => Boolean(event.payload.stage) || event.payload.outcome === 'failed' || event.kind === 'attempt_resumed')
  const visible = density === 'detail' ? steps : highlights.length ? highlights : steps.filter(event => event.kind !== 'checkpoint')
  return <details className="operation-log" key={density} open={density !== 'brief'}>
    <summary><ChevronDown size={14}/>{summary} · {steps.length} 步</summary>
    {visible.length > 0 && <ul>{visible.map(event => <li key={event.id}>
      <span>{event.payload.message ?? eventLabels[event.kind] ?? event.kind}</span>
      {event.payload.outcome === 'failed' && !stopped && <span className="error-text">失败</span>}
      {density === 'detail' && <small>#{event.id}</small>}
    </li>)}</ul>}
  </details>
}

function StlDownload({ preview }: { preview: Preview }) {
  const [state, setState] = useState<'ready' | 'checking' | 'error'>('ready')
  const active = useRef<AbortController | null>(null)
  useLayoutEffect(() => () => active.current?.abort(), [])
  if (preview.binding_status !== 'bound' || !preview.cad_identity || !assetUrl(preview, 'model.stl')) return null
  async function download() {
    if (active.current) return
    const request = new AbortController()
    active.current = request
    setState('checking')
    try {
      const bytes = await loadVerifiedArtifact(preview, 'model.stl', request.signal)
      request.signal.throwIfAborted()
      saveArchiveFile(bytes, `CAD-r${preview.input_revision}-${preview.id}.stl`)
      setState('ready')
    } catch {
      if (!request.signal.aborted) setState('error')
    } finally {
      active.current = null
    }
  }
  return <div className="step-download">
    <button type="button" className="review-action" onClick={download} disabled={state === 'checking'}>
      <Download size={14}/>{state === 'checking' ? '正在核对归档…' : `下载修订 ${preview.input_revision} 的整模 STL`}
    </button>
    {state === 'error' && <small role="alert" className="error-text">{archiveContextAvailable()
      ? '无法核对该版 STL，未下载。请刷新后重试。' : archiveContextMessage}</small>}
  </div>
}

export function PreviewCard({ session, messageId, preview, onOpen, active, caption, materials, openMaterial }: {
  session?: SessionReview; messageId?: number; preview: Preview; onOpen: () => void; active: boolean; caption?: string; materials?: PreviewMaterial[]; openMaterial?: OpenMaterialSection
}) {
  const review = session && preview.binding_status === 'bound' && preview.snapshot && preview.cad_identity
    ? archivedAttempt(session, preview, messageId ?? session.attempts[preview.attempt_id]?.source_dialogue?.message_id)?.build_review
    : undefined
  const notice = review === 'draft' ? '已保留上一次有效草稿，后续修改未完成。'
    : review === 'incomplete' ? '已构建，模型复核中断。' : undefined
  return <>
    {notice && <small className="compose-status" role="status" data-build-review={review}>
      修订 {preview.input_revision} · {notice}
    </small>}
    <button type="button" className="preview-card" data-current={active || undefined}
      aria-label={`打开预览 ${previewName(preview)}`} onClick={onOpen}>
      <span className="preview-symbol"><Box size={21} strokeWidth={1.55}/></span>
      <span>{previewName(preview)}<small>{caption ?? (review === 'draft' ? '查看已保留的草稿' : '查看预览')}</small></span>
      <Play className="preview-play" size={14}/>
    </button>
    <StlDownload key={preview.id} preview={preview}/>
    {!!materials?.length && <ul className="preview-materials" aria-label={`补充材料 · ${previewName(preview)}`} data-preview-id={preview.id}>
      {materials.map(item => <li key={item.id} data-material-kind={item.kind}>
        {item.kind === 'text' ? <p className="conversation-reply">{item.text}</p>
          : item.kind === 'image' ? <figure>
            {materialAssetUrl(preview.id, item) && <img loading="lazy" src={materialAssetUrl(preview.id, item)} alt={item.alt}/>}
            <figcaption>示意图片 · {item.alt}</figcaption>
          </figure>
          : <div className="preview-material-section">
            <button type="button" onClick={() => openMaterial?.(preview, item)} disabled={!openMaterial}>
              <Layers2 size={15} aria-hidden="true"/>{item.title}
            </button>
            <small>精确 CAD 剖面 · {sectionPlacement(item.plane)}</small>
          </div>}
      </li>)}
    </ul>}
  </>
}
