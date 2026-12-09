import { useEffect, useMemo, useRef, useState } from 'react'
import { ArrowLeftRight, Scan } from 'lucide-react'
import type { Point, Preview, Section } from './api'
import { useExactSection } from './cadReview'
import type { ExactSection } from './cadReview'
import { planeBasis } from './cutPlanes'
import type { CutPlane, PlaneBasis } from './cutPlanes'
import { CutFineControls } from './CutControls'
import type { CutPatch } from './CutControls'
import { IconButton, ViewportMessage } from '../workbench/controls'
import type { Motion } from './modelScene'
import { Viewer } from '../workbench/Editors'

import { sectionDrawing, sectionFrame, sectionHome, sectionWindow } from './sectionDrawing'
import type { SectionViewState } from './sectionDrawing'

interface ViewProps {
  id: string
  error?: string
  retry: () => void
  view: SectionViewState
  change: (view: SectionViewState) => void
  motion: Motion
  source: string
  onViewport: (aspect: number) => void
  onFrame: (points: Point[] | null, revision?: number) => void
}
export function ExactSectionViewport({ cut, preview, adjust, ...props }: Omit<ViewProps, 'retry' | 'error'> & {
  cut: CutPlane; preview: Preview; adjust: (patch: CutPatch) => void
}) {
  const { state, retry } = useExactSection(preview, cut)
  return <SectionViewport {...props} cut={cut} adjust={adjust} retry={retry}
    error={state.phase === 'error' || state.phase === 'timeout' ? state.detail : undefined}
    timedOut={state.phase === 'timeout'} section={state.phase === 'ready' ? state.result : undefined}/>
}

export function SectionViewport({ id, section, cut, adjust, error, timedOut, retry, view, change, motion, source, onViewport, onFrame }: ViewProps & {
  cut?: CutPlane; adjust?: (patch: CutPatch) => void; section?: Section | ExactSection; timedOut?: boolean
}) {
  const { axis = 1, step = 0.01 } = view
  const [aspect, setAspect] = useState(1)
  const display = useMemo<PlaneBasis | undefined>(() => cut ? planeBasis(cut) : section?.plane, [cut, section?.plane])
  const drawing = useMemo(() => section ? sectionDrawing(section, display) : null, [section, display])
  const latest = useRef({ onFrame, onViewport })
  latest.current = { onFrame, onViewport }
  useEffect(() => {
    latest.current.onFrame(drawing && display ? sectionFrame(drawing, display, view, aspect) : null, cut?.revision)
  }, [drawing, display, view, aspect, cut?.revision])
  const status = section?.schema === 'cad-plane-section/v1' ? section.status : undefined
  const svg = useRef<SVGSVGElement>(null)
  const drag = useRef<{ x: number; y: number; view: SectionViewState } | null>(null)
  useEffect(() => {
    const node = svg.current
    if (!node) return
    const resize = new ResizeObserver(() => {
      if (!node.clientHeight || !node.clientWidth) return
      const next = node.clientWidth / node.clientHeight
      setAspect(next)
      latest.current.onViewport(next)
    })
    resize.observe(node)
    return () => resize.disconnect()
  }, [drawing])
  const controls = <>
    <span className="section-color" style={cut && { background: `var(${cut.color})` }}/>
    <span className="section-equation">{cut?.name ?? (section?.schema === 'cad-section/v1' ? section.plane.equation : '孔位')}</span>
    <IconButton label="适合剖面窗口" onClick={() => change({ ...view, ...sectionHome, flipped: view.flipped })}><Scan size={16}/></IconButton>
    <IconButton label="翻转剖面观察方向" aria-pressed={view.flipped}
      onClick={() => change({ ...view, flipped: !view.flipped })}><ArrowLeftRight size={16}/></IconButton>
  </>
  let content
  if (error) content = <ViewportMessage title={timedOut ? 'CAD 剖切超时' : cut ? 'CAD 剖切失败' : '无法加载归档剖面'} detail={error} action={retry}/>
  else if (!section) content = <ViewportMessage title={cut ? '正在计算 CAD 剖面…' : '正在加载归档剖面…'}/>
  else if (!drawing) content = <ViewportMessage title={status === 'coincident' ? '切面与 CAD 表面重合' : '剖面没有交线'}/>
  else {
    const { paths, contacts, loops, minX, maxX, minY, maxY } = drawing
    const { x, y, w, h, width, middle } = sectionWindow(drawing)
    const patternId = `hatch-${id}`
    content = <svg className="section-canvas" ref={svg} viewBox={`${x} ${y} ${w} ${h}`} data-motion={motion}
      aria-label={cut ? '精确 CAD 剖面图' : '已归档 CAD 剖面图'} tabIndex={0}
      data-section-revision={cut?.revision}
      onKeyDown={event => {
        if (!cut || !adjust || event.altKey || event.ctrlKey || event.metaKey) return
        const delta = ['ArrowUp', 'ArrowRight'].includes(event.key) ? step :
          ['ArrowDown', 'ArrowLeft'].includes(event.key) ? -step : 0
        if (!delta) return
        if (event.shiftKey) {
          if (cut.aligned) return
          const angles: Point = [...cut.angles]
          angles[axis] = Number((angles[axis] + delta).toFixed(8))
          adjust({ angles })
        } else adjust({ offset: Number((cut.offset + delta).toFixed(8)) })
        event.preventDefault()
      }}
      onPointerDown={event => {
        if (event.button !== 0) return
        drag.current = { x: event.clientX, y: event.clientY, view }
        event.currentTarget.setPointerCapture(event.pointerId)
      }}
      onLostPointerCapture={() => { drag.current = null }}
      onPointerMove={event => {
        const start = drag.current
        const matrix = svg.current?.getScreenCTM()
        if (!start || !matrix) return
        if (motion === 'zoom') {
          const zoom = Math.max(0.4, Math.min(8, start.view.zoom * Math.exp((start.y - event.clientY) * 0.006)))
          change({ ...start.view, zoom })
        } else {
          change({ ...start.view, x: start.view.x + (event.clientX - start.x) / matrix.a,
            y: start.view.y + (event.clientY - start.y) / matrix.d })
        }
      }}
      onWheel={event => change({ ...view, zoom: Math.max(0.4, Math.min(8, view.zoom * Math.exp(-event.deltaY * 0.0015))) })}>
      <defs>
        <pattern id={patternId} patternUnits="userSpaceOnUse" width="1.5" height="1.5" patternTransform="rotate(45)">
          <line className="section-hatch" x1="0" y1="0" x2="0" y2="1.5"/>
        </pattern>
      </defs>
      <g transform={`translate(${view.x + middle} ${view.y}) scale(${(view.flipped ? -1 : 1) * view.zoom} ${view.zoom}) translate(${-middle} 0)`}>
        <path fill={`url(#${patternId})`} fillRule="evenodd" d={loops.join(' ')}/>
        {paths.map((points, index) => <polyline className="section-edge" key={index} points={points.map(point => point.join(',')).join(' ')}/>)}
        {contacts.map(([cx, cy], index) => <circle className="section-contact" key={index} {...{ cx, cy }} r={0.45}/>)}
      </g>
      <text className="section-caption" x={middle} y={maxY + width * 0.08} textAnchor="middle">
        {Number((maxX - minX).toFixed(2))} × {Number((maxY - minY).toFixed(2))} mm
      </text>
    </svg>
  }

  const statusText = status === 'coincident' ? '切面与 CAD 表面重合' : status === 'contact' ? '仅有点接触'
    : status === 'empty' ? '空剖面' : cut ? '精确 CAD 剖面' : '归档 CAD 剖面'
  return <Viewer controls={controls} status={<><span>{statusText}</span><span className="status-source">{source}</span></>}>
    <div className="section-stage">
      {cut && adjust && <CutFineControls cut={cut} change={adjust} axis={axis}
        setAxis={axis => change({ ...view, axis })} step={step} setStep={step => change({ ...view, step })}/>}
      <div className="section-picture">{content}</div>
    </div>
  </Viewer>
}
