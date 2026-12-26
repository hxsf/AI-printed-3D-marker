import { Box, Eye, EyeOff, Focus, Paperclip } from 'lucide-react'
import { IconButton } from '../workbench/controls'
import type { Preview, Reference } from './api'

export const partIds = (preview: Preview) => preview.geometry_refs.filter(ref => ref.kind === 'part').map(ref => ref.entity_id)
export const partOf = (ref: Reference) => (ref.kind === 'part' ? ref.entity_id : ref.entity_id.split('/')[0])

export function hiddenPartIds(preview: Preview, hidden?: string[], solo?: string) {
  const parts = partIds(preview)
  if (solo && parts.includes(solo)) return parts.filter(part => part !== solo)
  return hidden?.filter(part => parts.includes(part))
}

export function PartTree({ preview, hidden, solo, selected, select, toggle, isolate, attach }: {
  preview?: Preview; hidden?: string[]; solo?: string; selected?: string
  attach?: (part: string) => void
  select: (part: string) => void; toggle: (part: string) => void; isolate: (part: string) => void
}) {
  if (!preview) return <div className="panel-empty">在当前窗格打开模型以管理零件</div>
  const parts = partIds(preview)
  if (!parts.length) return <div className="panel-empty">此模型没有已绑定的零件</div>
  return <ul className="part-tree" aria-label="当前模型的零件">
    {parts.map(part => {
      const visible = !hidden?.includes(part)
      return <li className="part-row" key={part} data-part-id={part}>
        <button type="button" className="part-name" aria-pressed={selected === part}
          disabled={!visible} onClick={() => select(part)}><Box size={15}/><span>{part}</span></button>
        {attach && visible && selected === part && <IconButton label={`将零件 ${part} 附到对话`}
          onClick={() => attach(part)}><Paperclip size={15}/></IconButton>}
        <IconButton label={`${visible ? '隐藏' : '显示'} ${part}`} onClick={() => toggle(part)}>
          {visible ? <Eye size={15}/> : <EyeOff size={15}/>}
        </IconButton>
        <IconButton label={`${solo === part ? '恢复显隐' : '独看'} ${part}`}
          aria-pressed={solo === part} onClick={() => isolate(part)}><Focus size={15}/></IconButton>
      </li>
    })}
  </ul>
}
