import { useEffect, useMemo, useRef } from 'react'
import { ArrowLeftRight, Scan } from 'lucide-react'
import type { Section } from './api'
import { IconButton, ViewportMessage } from '../workbench/controls'
import type { Motion } from './modelScene'
import { Viewer } from '../workbench/Editors'

import { sectionDrawing, sectionHome, sectionWindow } from './sectionDrawing'
import type { SectionViewState } from './sectionDrawing'

export function SectionViewport({ id, section, error, retry, view, change, motion, source, onViewport }: {
  id: string; section?: Section; error?: string; retry: () => void; view: SectionViewState
  change: (view: SectionViewState) => void; motion: Motion; source: string
  onViewport: (aspect: number) => void
}) {
  const drawing = useMemo(() => section ? sectionDrawing(section) : null, [section])
  const svg = useRef<SVGSVGElement>(null)
  const drag = useRef<{ x: number; y: number; view: SectionViewState } | null>(null)
  useEffect(() => {
    const node = svg.current
    if (!node) return
    const resize = new ResizeObserver(() => {
      if (node.clientHeight) onViewport(node.clientWidth / node.clientHeight)
    })
    resize.observe(node)
    return () => resize.disconnect()
  }, [drawing])
  const controls = <>
    <span className="section-color"/>
    <span className="section-equation">{section?.plane.equation ?? '孔位'}</span>
    <IconButton label="适合剖面窗口" onClick={() => change({ ...sectionHome, flipped: view.flipped })}><Scan size={16}/></IconButton>
    <IconButton label="翻转剖面观察方向" aria-pressed={view.flipped}
      onClick={() => change({ ...view, flipped: !view.flipped })}><ArrowLeftRight size={16}/></IconButton>
  </>
  let content
  if (error) content = <ViewportMessage title="无法加载归档剖面" detail={error} action={retry}/>
  else if (!section) content = <ViewportMessage title="正在加载归档剖面…"/>
  else if (!drawing) content = <ViewportMessage title="此剖面包含暂不支持的曲线"/>
  else if (!drawing.lines.length) content = <ViewportMessage title="剖面没有交线"/>
  else {
    const { lines, loops, minX, maxX, minY, maxY } = drawing
    const { x, y, w, h, width, middle } = sectionWindow(drawing)
    const patternId = `hatch-${id}`
    content = <svg className="section-canvas" ref={svg} viewBox={`${x} ${y} ${w} ${h}`} data-motion={motion}
      aria-label="已归档 CAD 剖面图" tabIndex={0}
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
        {lines.map(([[x1, y1], [x2, y2]], index) => <line className="section-edge" key={index} {...{ x1, x2, y1, y2 }}/>)}
      </g>
      <text className="section-caption" x={middle} y={maxY + width * 0.13} textAnchor="middle">
        {Number((maxX - minX).toFixed(2))} × {Number((maxY - minY).toFixed(2))} mm
      </text>
    </svg>
  }

  return <Viewer controls={controls} status={<><span>归档 CAD 剖面</span><span className="status-source">{source}</span></>}>
    {content}
  </Viewer>
}
