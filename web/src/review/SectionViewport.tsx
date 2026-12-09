import { useEffect, useMemo, useRef, useState } from 'react'
import { ArrowLeftRight, Scan } from 'lucide-react'
import type { Point, Preview, Section } from './api'
import { useExactSection, useSectionQuery } from './cadReview'
import type { ExactSection } from './cadReview'
import { planeBasis } from './cutPlanes'
import type { CutPlane, PlaneBasis } from './cutPlanes'
import { CutFineControls } from './CutControls'
import type { CutPatch } from './CutControls'
import type { SectionCapture } from './conversation'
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
  selectContour?: (capture: SectionCapture) => void
  selectedContour?: SectionCapture
}
export function ExactSectionViewport({ cut, preview, adjust, ...props }: Omit<ViewProps, 'retry' | 'error'> & {
  cut: CutPlane; preview: Preview; adjust: (patch: CutPatch) => void
}) {
  const { state, retry } = useExactSection(preview, cut)
  return <SectionViewport {...props} cut={cut} adjust={adjust} retry={retry}
    error={state.phase === 'error' || state.phase === 'timeout' ? state.detail : undefined}
    timedOut={state.phase === 'timeout'} section={state.phase === 'ready' ? state.result : undefined}/>
}

export function SectionReplayViewport({ capture, preview, ...props }: Pick<ViewProps, 'id' | 'source' | 'onFrame' | 'onViewport'> & {
  capture: SectionCapture & { section?: ExactSection }
  preview: Preview
}) {
  const { state, retry } = useSectionQuery(preview, capture.section_id, capture.revision, capture.plane,
    capture.brep_sha256, !capture.section)
  const section = capture.section ?? (state.phase === 'ready' ? state.result : undefined)
  return <SectionViewport {...props} replay={capture} selectedContour={capture} section={section}
    view={capture.view} change={() => {}} motion="pan" retry={retry}
    error={state.phase === 'error' || state.phase === 'timeout' ? state.detail : undefined}
    timedOut={state.phase === 'timeout'}/>
}

function verticalMeasure(section?: ExactSection, cut?: CutPlane) {
  const target = cut?.verticalMeasure
  if (!target || cut.revision !== 0 || section?.status !== 'intersected') return
  const close = (a: number, b: number) => Math.abs(a - b) < 1e-7
  const matches = section.edges.filter(({ geometry_type, start_mm: a, end_mm: b }) =>
    geometry_type === 'LINE' && close(a[0], target.xMm) && close(b[0], target.xMm) &&
    close(a[1], b[1]) && close(Math.max(a[2], b[2]), target.topMm))
  if (matches.length === 1) return { label: target.label, edge: matches[0] }
}

export function SectionViewport({ id, section, cut, adjust, error, timedOut, retry, view, change, motion, source, onViewport, onFrame, replay, selectContour, selectedContour, drawingWindow, hideControls }: ViewProps & {
  hideControls?: boolean; drawingWindow?: ReturnType<typeof sectionWindow>; cut?: CutPlane; adjust?: (patch: CutPatch) => void; section?: Section | ExactSection; timedOut?: boolean; replay?: SectionCapture
}) {
  const { axis = 1, step = 0.01 } = view
  const [aspect, setAspect] = useState(1)
  const display = useMemo<PlaneBasis | undefined>(() => replay?.plane ?? (cut ? planeBasis(cut) : section?.plane), [cut, replay, section?.plane])
  const drawing = useMemo(() => section ? sectionDrawing(section, display) : null, [section, display])
  const latest = useRef({ onFrame, onViewport })
  latest.current = { onFrame, onViewport }
  const revision = cut?.revision ?? replay?.revision
  useEffect(() => {
    latest.current.onFrame(drawing && display ? sectionFrame(drawing, display, view, aspect) : null, revision)
  }, [drawing, display, view, aspect, revision])
  const exact = section?.schema === 'cad-plane-section/v1' ? section : undefined
  const status = exact?.status
  const measurement = verticalMeasure(exact, cut)
  const selected = selectedContour && selectedContour.brep_sha256 === exact?.brep?.sha256 && selectedContour?.revision === revision
    ? selectedContour.edge_ordinal : undefined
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
    <span className="section-equation">{replay ? `${replay.name} · 修订 ${replay.revision}` : cut?.name ?? (section?.schema === 'cad-section/v1' ? section.plane.equation : '孔位')}</span>
    {!replay && <><IconButton label="适合剖面窗口" onClick={() => change({ ...view, ...sectionHome, flipped: view.flipped })}><Scan size={16}/></IconButton>
    <IconButton label="翻转剖面观察方向" aria-pressed={view.flipped}
      onClick={() => change({ ...view, flipped: !view.flipped })}><ArrowLeftRight size={16}/></IconButton></>}
  </>
  let content
  if (error) content = <ViewportMessage title={timedOut ? 'CAD 剖切超时' : cut || replay ? '无法读取精确剖面' : '无法加载归档剖面'} detail={error} action={retry}/>
  else if (!section) content = <ViewportMessage title={cut || replay ? '正在读取精确剖面…' : '正在加载归档剖面…'}/>
  else if (!drawing) content = <ViewportMessage title={status === 'coincident' ? '切面与 CAD 表面重合' : '剖面没有交线'}/>
  else {
    const { paths, contacts, loops, minX, maxX, minY, maxY } = drawing
    const { x, y, w, h, width, middle } = drawingWindow ?? sectionWindow(drawing)
    const patternId = `hatch-${id}`
    content = <svg className="section-canvas" ref={svg} viewBox={`${x} ${y} ${w} ${h}`} data-motion={motion}
      aria-label={replay ? '只读剖面回放' : cut ? '精确 CAD 剖面图' : '已归档 CAD 剖面图'} tabIndex={0}
      data-section-revision={revision} data-observation-flipped={view.flipped}
      data-section-digest={exact?.brep?.sha256}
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
        if (replay || event.button !== 0) return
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
      onWheel={event => !replay && change({ ...view, zoom: Math.max(0.4, Math.min(8, view.zoom * Math.exp(-event.deltaY * 0.0015))) })}>
      <defs>
        <pattern id={patternId} patternUnits="userSpaceOnUse" width="1.5" height="1.5" patternTransform="rotate(45)">
          <line className="section-hatch" x1="0" y1="0" x2="0" y2="1.5"/>
        </pattern>
      </defs>
      <g transform={`translate(${view.x + middle} ${view.y}) scale(${(view.flipped ? -1 : 1) * view.zoom} ${view.zoom}) translate(${-middle} 0)`}>
        <path fill={`url(#${patternId})`} fillRule="evenodd" d={loops.join(' ')}/>
        {paths.map((points, index) => {
          const ordinal = exact?.edges[index].brep_edge_ordinal
          const coordinates = points.map(point => point.join(',')).join(' ')
          return <polyline className="section-edge" key={index} points={coordinates}
            data-selected={ordinal !== undefined && selected === ordinal || undefined}
            data-measured={measurement && ordinal === measurement.edge.brep_edge_ordinal || undefined}/>
        })}
        {cut && exact?.brep && display && selectContour && paths.map((points, index) => {
          const pick = () => selectContour({
            section_id: cut.id, revision: cut.revision, name: cut.name, plane: display,
            view: { x: view.x, y: view.y, zoom: view.zoom, flipped: view.flipped },
            brep_sha256: exact.brep!.sha256, edge_ordinal: exact.edges[index].brep_edge_ordinal,
          })
          return <path className="section-edge-hit" key={index} role="button" tabIndex={0}
            aria-label={`标注剖面轮廓 ${exact.edges[index].brep_edge_ordinal}`}
            d={`M ${points.map(point => point.join(' ')).join(' L ')}`}
            onPointerDown={event => event.stopPropagation()} onClick={pick}
            onKeyDown={event => {
              if (event.key !== 'Enter' && event.key !== ' ') return
              event.preventDefault()
              pick()
            }}/>
        })}
        {contacts.map(([cx, cy], index) => <circle className="section-contact" key={index} {...{ cx, cy }} r={0.45}/>)}
      </g>
      <text className="section-caption" x={middle} y={maxY + width * 0.08} textAnchor="middle">
        {Number((maxX - minX).toFixed(2))} × {Number((maxY - minY).toFixed(2))} mm
      </text>
    </svg>
  }

  const statusText = replay ? '只读剖面回放' : status === 'coincident' ? '切面与 CAD 表面重合' : status === 'contact' ? '仅有点接触'
    : status === 'empty' ? '空剖面' : cut ? '精确 CAD 剖面' : '归档 CAD 剖面'
  return <Viewer controls={hideControls ? undefined : controls} status={<><span>{statusText}</span>
    {measurement && <strong>{measurement.label} {measurement.edge.length_mm.toFixed(2)} mm</strong>}
    <span className="status-source">{source}</span></>}>
    <div className="section-stage">
      {selectContour && <div className="section-mark-help">点选剖面轮廓以添加到对话草稿</div>}
      {cut && adjust && <CutFineControls cut={cut} change={adjust} axis={axis}
        setAxis={axis => change({ ...view, axis })} step={step} setStep={step => change({ ...view, step })}/>}
      <div className="section-picture">{content}</div>
    </div>
  </Viewer>
}
