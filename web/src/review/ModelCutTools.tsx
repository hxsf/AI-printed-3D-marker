import { useRef, useState } from 'react'
import type { PointerEvent } from 'react'
import { ArrowUp, Eye, EyeOff, Move, RotateCw, Trash2 } from 'lucide-react'
import { IconButton } from '../workbench/controls'
import type { Point } from './api'
import { cutRotation } from './cutPlanes'
import type { CutMode, CutPlane } from './cutPlanes'
import { CutAxisSelect } from './CutControls'
import type { CutPatch } from './CutControls'
import type { HandlePosition } from './modelScene'

export interface ModelCutTools {
  cuts: CutPlane[]
  selected?: CutPlane
  mode?: CutMode
  prompt?: string
  normalLine?: { point: Point; normal: Point }
  remove: (id: string) => void
  select: (id: string) => void
  toggle: (id: string) => void
  adjust: (patch: CutPatch) => void
  beginDrag: (pointer: number) => void
  dragging: boolean
  dismiss: () => void
}

export function CutSelector({ cuts, selected, select, toggle, remove }: ModelCutTools) {
  if (!cuts.length) return null
  return <div className="cut-selector">
    <select aria-label="当前切面" value={selected?.id ?? ''} onChange={event => select(event.target.value)}>
      {!selected && <option value="" disabled>选择切面</option>}
      {cuts.map(cut => <option key={cut.id} value={cut.id}>{cut.name}</option>)}
    </select>
    {selected && <span className="section-color" style={{ background: `var(${selected.color})` }}/>}
    {selected && <IconButton label={selected.visible ? '隐藏选中切面' : '显示选中切面'} onClick={() => toggle(selected.id)}>
      {selected.visible ? <Eye size={16}/> : <EyeOff size={16}/>}</IconButton>}
    {selected && <>
      <IconButton label="移动选中切面" onClick={() => select(selected.id)}><Move size={16}/></IconButton>
      <IconButton label={`删除${selected.name}`} onClick={() => remove(selected.id)}><Trash2 size={16}/></IconButton>
    </>}
  </div>
}

export function CutHandles({ tools, position }: { tools: ModelCutTools; position: HandlePosition; }) {
  const [requestedAxis, setAxis] = useState<number>()
  const gesture = useRef<{
    x: number; y: number; offset: number; angles: Point; mode: 'move' | 'rotate'; position: HandlePosition
  }>(null)
  const cut = tools.selected
  if (!cut?.visible) return null
  const rotation = cutRotation(cut, requestedAxis)

  function start(event: PointerEvent<HTMLButtonElement>, mode: 'move' | 'rotate') {
    if (!cut || event.button !== 0) return
    gesture.current = { x: event.clientX, y: event.clientY, offset: cut.offset, angles: cut.angles, position, mode }
    event.currentTarget.setPointerCapture(event.pointerId)
    tools.beginDrag(event.pointerId)
  }

  function rotate(angles: Point, delta: number) {
    const next: Point = [...angles]
    next[rotation.axis] = Number((next[rotation.axis] + delta).toFixed(4))
    tools.adjust({ angles: next })
  }

  function move(event: PointerEvent<HTMLButtonElement>) {
    const drag = gesture.current
    if (!drag || !event.currentTarget.hasPointerCapture(event.pointerId)) return
    const dx = event.clientX - drag.x
    const dy = event.clientY - drag.y
    if (drag.mode === 'rotate') rotate(drag.angles, (dx - dy) * 0.4)
    else {
      const [x, y] = drag.position.direction
      tools.adjust({ offset: Number((drag.offset + (dx * x + dy * y) * drag.position.mmPerPixel).toFixed(4)) })
    }
  }

  const [x, y] = position.anchor
  const [mx, my] = position.move
  const twistX = x - 37
  const twistY = y + 16
  const angle = Math.atan2(position.direction[1], position.direction[0]) * 180 / Math.PI + 90
  const reset = () => { gesture.current = null }
  const prevent = (event: PointerEvent) => event.stopPropagation()
  return <div className="cut-handles" style={{ color: `var(${cut.color})` }} onPointerDown={prevent}>
    <svg className="cut-handle-leaders" aria-hidden="true">
      <line x1={x} y1={y} x2={mx} y2={my}/>
      {!cut.aligned && <line x1={x} y1={y} x2={twistX} y2={twistY}/>}
      <circle cx={x} cy={y} r={3}/>
    </svg>
    <button type="button" className="cut-handle" aria-label="拖动切面法向箭头" title="沿法向拖动切面"
      style={{ left: mx, top: my }} onPointerDown={event => start(event, 'move')}
      onPointerMove={move} onLostPointerCapture={reset}
      onKeyDown={event => {
        if (!['ArrowUp', 'ArrowDown'].includes(event.key)) return
        tools.adjust({ offset: cut.offset + (event.key === 'ArrowUp' ? 0.1 : -0.1) })
        event.preventDefault()
      }}><ArrowUp size={17} style={{ rotate: `${angle}deg` }}/></button>
    {!cut.aligned && <button type="button" className="cut-handle" aria-label="拖动切面旋转手柄" title="拖动以旋转切面"
      style={{ left: twistX, top: twistY }} onPointerDown={event => start(event, 'rotate')}
      onPointerMove={move} onLostPointerCapture={reset}
      onKeyDown={event => {
        if (!['ArrowUp', 'ArrowDown'].includes(event.key)) return
        rotate(cut.angles, event.key === 'ArrowUp' ? 0.1 : -0.1)
        event.preventDefault()
      }}><RotateCw size={16}/></button>}
    {!cut.aligned && <CutAxisSelect className="cut-rotation-axis" aria-label="三维旋转轴"
      style={{ left: twistX - 32, top: twistY + 18 }} rotation={rotation} setAxis={setAxis}/>}
  </div>
}
