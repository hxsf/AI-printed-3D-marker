import { Box, ChevronDown, Layers2, Play } from 'lucide-react'
import type { Preview, SessionEvent } from './api'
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
  return event.payload.stage === 'scripted_reply' ||
    (event.kind === 'progress' && !event.payload.stage && Boolean(event.payload.message))
}

export function AgentReplies({ events }: { events: SessionEvent[] }) {
  return <>{events.filter(isReply).map(event =>
    <div className="conversation-reply" key={event.id}>{event.payload.message}</div>)}</>
}

export function OperationLog({ events, density, summary }: {
  events: SessionEvent[]; density: Density; summary: string
}) {
  const steps = events.filter(event => event.kind !== 'preview' && event.kind !== 'supplement' && !isReply(event))
  if (!steps.length) return null
  const highlights = steps.filter(event => Boolean(event.payload.stage) || event.payload.outcome === 'failed' || event.kind === 'attempt_resumed')
  const visible = density === 'detail' ? steps : highlights.length ? highlights : steps.filter(event => event.kind !== 'checkpoint')
  return <details className="operation-log" key={density} open={density !== 'brief'}>
    <summary><ChevronDown size={14}/>{summary} · {steps.length} 步</summary>
    {visible.length > 0 && <ul>{visible.map(event => <li key={event.id}>
      <span>{event.payload.message ?? eventLabels[event.kind] ?? event.kind}</span>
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
