import { Box, ChevronDown, Play } from 'lucide-react'
import type { Preview, SessionEvent } from './api'
import { previewName } from './names'

export type Density = 'brief' | 'summary' | 'detail'

const eventLabels: Record<string, string> = {
  attempt_started: '开始执行', attempt_resumed: '恢复保存的计划', attempt_corrected: '接收新孔深',
  checkpoint: '保存检查点', preview: '归档模型预览', attempt_finished: '执行结束',
  progress: '进展', supplement: '补充说明',
}

export function OperationLog({ events, density, summary }: {
  events: SessionEvent[]; density: Density; summary: string
}) {
  return <details className="operation-log" key={density} open={density !== 'brief'}>
    <summary><ChevronDown size={14}/>{density === 'brief' ? summary : density === 'summary' ? '操作要点' : '操作记录'}</summary>
    <ul>{events.filter(event => density === 'detail' || event.payload.stage === 'cad_build' || !['checkpoint', 'supplement', 'progress'].includes(event.kind))
      .map(event => <li key={event.id}>
        <span>{event.payload.message ?? eventLabels[event.kind] ?? event.kind}</span>
        {event.payload.outcome === 'failed' && <span className="error-text">失败</span>}
        {density === 'detail' && <small>#{event.id}</small>}
      </li>)}</ul>
  </details>
}

export function PreviewCard({ preview, onOpen, active, caption = '查看预览' }: {
  preview: Preview; onOpen: () => void; active: boolean; caption?: string
}) {
  return <button type="button" className="preview-card" data-current={active || undefined}
    aria-label={`打开预览 ${previewName(preview)}`} onClick={onOpen}>
    <span className="preview-symbol"><Box size={21} strokeWidth={1.55}/></span>
    <span>{previewName(preview)}<small>{caption}</small></span>
    <Play className="preview-play" size={14}/>
  </button>
}
