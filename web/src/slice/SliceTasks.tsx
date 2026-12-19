import { useEffect } from 'react'
import { Layers2 } from 'lucide-react'
import type { SessionReview } from '../review/api'
import { previewName } from '../review/names'
import { useResource } from '../review/useResource'
import { canSlice } from './api'
import type { SliceReference } from './api'
import { readSliceTask, readSliceTasks } from './tasks'
import type { SliceTask } from './tasks'

interface Props {
  session: SessionReview
  jobs: readonly SliceReference[]
  open: (job: SliceReference) => void
}

export function SliceTasks({ session, jobs, open }: Props) {
  // Stored references can order newly submitted cards and trigger a refresh.
  // Only the API can identify a job and the session's own preview can label it.
  const order = new Map(jobs.filter(job => job.sessionId === session.id).map((job, i) => [job.sliceId, i]))
  const tasks = useResource(JSON.stringify([session.projectId, session.id]), signal => readSliceTasks(session, signal),
    JSON.stringify([...order.keys()]))
  const previews = new Map(session.previews.filter(p => p.session_id === session.id && canSlice(p)).map(p => [p.id, p]))
  const rows = [...(tasks.data ?? [])].sort((a, b) => (order.get(a.sliceId) ?? -1) - (order.get(b.sliceId) ?? -1))

  return <>
    <small>
      {tasks.error ? <span className="error-text" role="alert">无法读取切片任务 · {tasks.error}</span>
        : <span role="status">{!tasks.data ? '正在读取切片任务…' : rows.length ? '切片任务' : '暂无切片任务'}</span>}
      {' '}<button type="button" className="slice-text-button" aria-label="刷新切片任务" onClick={tasks.retry}>刷新</button>
    </small>
    {rows.map((task, index) => {
      const preview = previews.get(task.previewId)
      if (!preview || (task.revision !== undefined && task.revision !== preview.input_revision)) {
        return <small key={task.sliceId} className="error-text" role="alert">无法核对切片任务的归档版本</small>
      }
      return <TaskCard key={task.sliceId} task={task} session={session} label={previewName(preview)}
        number={index + 1} open={open}/>
    })}
  </>
}

function TaskCard({ session, task, label, number, open }: Omit<Props, 'jobs'> & {
  task: SliceTask; label: string; number: number
}) {
  const key = task.state === 'running' ? `${session.id}/${task.sliceId}` : undefined
  const { data, error, retry } = useResource(key, signal => readSliceTask(session, task, signal))
  useEffect(() => {
    if (data?.state !== 'running') return
    const timer = window.setTimeout(retry, 1000)
    return () => clearTimeout(timer)
  }, [data, retry])

  const { sliceId, sessionId, previewId, state, interrupted } = data ?? task
  const status = error ? '状态不可用' : state === 'running' ? '运行中'
    : state === 'ready' ? '已完成' : interrupted ? '失败 · 已中断' : '失败'
  return <>
    <button type="button" className="preview-card" data-slice-id={sliceId} data-preview-id={previewId}
      aria-label={`打开切片结果 ${number}`} aria-description={`${status} · ${label}`} title={`切片 ${sliceId} · 预览 ${previewId}`}
      disabled={Boolean(error)} onClick={() => open({ sliceId, sessionId, previewId, label })}>
      <span className="preview-symbol"><Layers2 size={19}/></span>
      <span>切片结果 {number} · {status}<small>{label} · {previewId.slice(0, 8)}</small></span>
    </button>
    {error && <small className="error-text" role="alert">{error}</small>}
  </>
}
