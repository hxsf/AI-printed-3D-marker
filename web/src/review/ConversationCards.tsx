import { Box, ChevronDown, Layers2, Play } from 'lucide-react'
import { useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react'
import { ownsSubmission } from '../parameters/draftStorage'
import { queued, QueueWithdrawal } from '../parameters/QueueWithdrawal'
import { RequestError } from './api'
import type { Preview, SessionAttempt, SessionEvent, SessionReview } from './api'
import { cancelQueuedJob } from './modelJob'
import type { ModelJob } from './modelJob'
import type { LiveFeed } from './sessionStream'
import { previewName } from './names'
import { materialAssetUrl, sectionPlacement } from './previewMaterials'
import type { OpenMaterialSection, PreviewMaterial } from './previewMaterials'

export type Density = 'brief' | 'summary' | 'detail'

const eventLabels: Record<string, string> = {
  attempt_started: '开始执行', attempt_resumed: '恢复保存的计划', attempt_corrected: '接收新孔深',
  checkpoint: '保存检查点', preview: '归档模型预览', attempt_finished: '执行结束',
  progress: '进展',
}

function isReply(event: SessionEvent) {
  return event.payload.stage === 'scripted_reply' || event.payload.stage === 'model_comment' ||
    (event.kind === 'progress' && !event.payload.stage && Boolean(event.payload.message))
}

export function AgentReplies({ events }: { events: SessionEvent[] }) {
  return <>{events.filter(isReply).map(event =>
    <div className="conversation-reply" key={event.id}>{event.payload.message}</div>)}</>
}

const toolLabels = new Map([
  ['ask', '补充提问'], ['read_source', '读取源码'], ['inspect_pick', '查看选区几何'],
  ['create_square_washer', '生成方垫片'], ['create_pocket_plate', '生成带槽板'],
  ['edit_pocket_depth', '调整槽深'], ['add_through_holes', '添加通孔'],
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

const phaseLabels: Record<ModelJob['phase'], string> = {
  queued: '排队中，等待领取', reserved: '已预约，等待确认', authorized: '已授权，等待建模进展',
  running: '正在建模', settling: '等待 Worker 确认结束', completed: '建模完成', failed: '建模失败',
  superseded: '已被接替', cancelled: '已取消排队', unknown: '执行状态待核实',
}

// The job can arrive after the newest message has already scrolled into view.
function revealQueuedJob(row: HTMLDivElement | null) {
  row?.scrollIntoView({ block: 'nearest' })
}

// A hung poll produces neither a replacement session nor a read error.
function useFreshRejection(until?: number) {
  const [expired, setExpired] = useState<number>()
  useEffect(() => {
    if (until === undefined) return
    const timer = window.setTimeout(() => setExpired(until), Math.ceil(until - performance.now()))
    return () => window.clearTimeout(timer)
  }, [until])
  return until !== undefined && until !== expired && performance.now() < until
}

function ModelJobState({ session, attempt, refresh, readError, manual }: {
  session: SessionReview; attempt: SessionAttempt; refresh: () => void; readError?: string; manual?: boolean
}) {
  const [stopState, setStopState] = useState<'idle' | 'pending' | 'cancelled'>('idle')
  const [error, setError] = useState('')
  const job = attempt.worker_job
  const status = session.status
  const fresh = useFreshRejection(status.current_attempt_id === attempt.id ? session.claimRejectionUntil : undefined)
  if (!job || attempt.session_id !== session.id) return null
  const phase = stopState === 'cancelled' ? 'cancelled' : job.phase
  // A message can also produce parameter_edit, even without source_dialogue.
  // Only the standalone parameter run can expose draft recovery.
  const waiting = phase === 'queued' && queued(status, attempt)
  const canStop = waiting && (manual || ownsSubmission(attempt))
  const rejected = waiting && !readError && fresh
  async function stop() {
    if (!canStop || stopState !== 'idle' || readError || (!manual && !ownsSubmission(attempt))) return
    setStopState('pending')
    setError('')
    try {
      await cancelQueuedJob(attempt)
      setStopState('cancelled')
    } catch (e) {
      setError(e instanceof RequestError && e.status === 409
        ? '作业状态已变，未取消排队。' : '未确认取消结果，请核对状态后重试。')
      setStopState('idle')
    } finally {
      refresh()
    }
  }
  return <>
    <div className="sample-edit-state" role="status" ref={canStop ? revealQueuedJob : undefined}>
      {attempt.parameter_edit?.parameter_id === 'recess_depth_mm' &&
        <strong>孔深 {attempt.parameter_edit.value} mm</strong>}
      <span>{rejected ? '排队中，领取请求多次被拒（身份不匹配）' : phaseLabels[phase]}</span>
      {waiting && <span>{rejected
        ? '请查 Worker 日志，核对数据卷是否配套。'
        : 'Worker 状态未知，若持续等待请查日志。'}</span>}
      {canStop && (manual
        ? !readError && <QueueWithdrawal session={session} attempt={attempt} pending={stopState === 'pending'}
            stop={stop} refresh={refresh}/>
        : <button type="button" className="sample-section-button" disabled={stopState === 'pending' || Boolean(readError)}
            onClick={stop}>{stopState === 'pending' ? '正在取消…' : '取消排队'}</button>)}
    </div>
    {canStop && error && <small className="error-text" role="alert">{error}</small>}
  </>
}

export function SessionRun({ session, attempt, events, density, refresh, readError, manual }: {
  session?: SessionReview; attempt?: SessionAttempt; events: SessionEvent[]; density: Density
  refresh: () => void; readError?: string; manual?: boolean
}) {
  const outcome = events.filter(event => event.kind === 'attempt_finished').at(-1)?.payload.outcome
  const job = attempt?.worker_job
  return <>
    <AgentReplies events={events}/>
    {session && attempt && job && outcome !== 'cancelled' &&
      <ModelJobState key={attempt.id} session={session} attempt={attempt} refresh={refresh} readError={readError} manual={manual}/>}
    <OperationLog events={events} density={density} modeling={Boolean(job)}
      summary={outcome === 'failed' && !job ? '运行过程 · 执行失败' : '运行过程'}/>
  </>
}

export function OperationLog({ events, density, summary, modeling }: {
  events: SessionEvent[]; density: Density; summary: string; modeling?: boolean
}) {
  const steps = events.filter(event => event.kind !== 'preview' && event.kind !== 'supplement' && !isReply(event))
  if (!steps.length) return null
  const highlights = steps.filter(event => Boolean(event.payload.stage) || event.payload.outcome === 'failed' || event.kind === 'attempt_resumed')
  const visible = density === 'detail' ? steps : highlights.length ? highlights : steps.filter(event => event.kind !== 'checkpoint')
  return <details className="operation-log" key={density} open={density !== 'brief'}>
    <summary><ChevronDown size={14}/>{summary} · {steps.length} 步</summary>
    {visible.length > 0 && <ul>{visible.map(event => <li key={event.id}>
      <span>{modeling && event.kind === 'attempt_started' ? '已接收建模请求' :
        modeling && event.payload.outcome === 'cancelled' ? '已取消排队' :
        event.payload.message ?? eventLabels[event.kind] ?? event.kind}</span>
      {event.payload.outcome === 'failed' && <span className="error-text">失败</span>}
      {density === 'detail' && <small>#{event.id}</small>}
    </li>)}</ul>}
  </details>
}

export function PreviewCard({ preview, onOpen, active, caption = '查看预览', materials, openMaterial }: {
  preview: Preview; onOpen: () => void; active: boolean; caption?: string; materials?: PreviewMaterial[]; openMaterial?: OpenMaterialSection
}) {
  return <><button type="button" className="preview-card" data-current={active || undefined}
    aria-label={`打开预览 ${previewName(preview)}`} onClick={onOpen}>
    <span className="preview-symbol"><Box size={21} strokeWidth={1.55}/></span>
    <span>{previewName(preview)}<small>{caption}</small></span>
    <Play className="preview-play" size={14}/>
  </button>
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
