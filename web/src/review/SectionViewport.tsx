import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { ArrowLeftRight, Scan } from 'lucide-react'
import type { Point, Preview, Section } from './api'
import { useExactSection, useSectionQuery } from './cadReview'
import { loadMaterialSection, materialTabId, sectionPlacement } from './previewMaterials'
import type { SectionMaterial } from './previewMaterials'
import { useResource } from './useResource'
import { loadSectionMesh } from './modelData'
import { meshSection } from './meshSection'
import type { SectionMesh } from './meshSection'
import type { ExactSection } from './cadReview'
import type { ComparisonBinding } from './geometricDiff'
import { cutRotation, planeBasis } from './cutPlanes'
import type { CutPlane } from './cutPlanes'
import { CutFineControls } from './CutControls'
import type { CutPatch } from './CutControls'
import type { SectionCapture, SectionFrameCapture } from './conversation'
import { IconButton, ViewportMessage } from '../workbench/controls'
import { pickKind, sectionDefault } from './picking'
import type { ModelTool, Motion, XY } from './picking'
import { MeasurementReadout } from './measurement'
import { measureSection, pickSection } from './sectionPicking'
import type { SectionInteraction, SectionPick } from './sectionPicking'
import { Viewer } from '../workbench/Editors'

import { sectionDrawing, sectionFrame, sectionHome, sectionWindow } from './sectionDrawing'
import type { SectionViewState } from './sectionDrawing'

import { InkFrame } from './ReviewInk'
import type { InkInput, InkSource } from './ReviewInk'

interface ViewProps {
  id: string
  error?: string
  retry: () => void
  view: SectionViewState
  change: (view: SectionViewState) => void
  motion: Motion
  tool?: ModelTool
  interaction?: SectionInteraction
  onInteraction?: (value: SectionInteraction) => void
  cancelToken?: number
  source: string
  onViewport: (aspect: number) => void
  onFrame: (points: Point[] | null, revision?: number) => void
  attachContours?: (captures: SectionCapture[], reading?: string) => void
  selectedContour?: SectionCapture
  ink?: InkInput; inkReplay?: InkSource
}
export function ExactSectionViewport({ cut, preview, adjust, dragging, ...props }: Omit<ViewProps, 'retry' | 'error'> & {
  cut: CutPlane; preview: Preview; adjust: (patch: CutPatch) => void
  dragging: boolean; beginDrag: (pointer: number) => void
}) {
  const key = JSON.stringify([preview.session_id, preview.id, preview.cad_identity, preview.snapshot?.manifest_sha256])
  const mesh = useResource(key, signal => loadSectionMesh(preview, signal))
  const { state, retry } = useExactSection(preview, cut, !dragging || !mesh.data)
  return <SectionViewport {...props} cut={cut} adjust={adjust} mesh={mesh.data} previewId={preview.id}
    retry={() => { if (mesh.error) mesh.retry(); retry() }}
    error={state.phase === 'error' || state.phase === 'timeout' ? state.detail : undefined}
    timedOut={state.phase === 'timeout'} section={state.phase === 'ready' ? state.result : undefined}/>
}

export function ArchivedSectionViewport({ preview, archive, ...props }: ViewProps & { preview: Preview; archive: Section }) {
  const exactRequired = preview.binding_status === 'bound' && Boolean(props.interaction || (props.tool && props.tool.mode !== 'move'))
  const { state, retry } = useSectionQuery(preview, props.id, 0, archive.plane, undefined, exactRequired)
  if (!exactRequired) return <SectionViewport {...props} section={archive}/>
  return <SectionViewport {...props} retry={retry} section={state.phase === 'ready' ? state.result : undefined}
    error={state.phase === 'error' || state.phase === 'timeout' ? state.detail : undefined} timedOut={state.phase === 'timeout'}/>
}

export function SectionReplayViewport({ capture, preview, ...props }: Omit<ViewProps, 'retry' | 'error' | 'selectedContour' | 'attachContours'> & {
  capture: SectionFrameCapture & { section?: ExactSection }
  preview: Preview
}) {
  const { state, retry } = useSectionQuery(preview, capture.section_id, capture.revision, capture.plane,
    capture.brep_sha256, !capture.section)
  const section = capture.section ?? (state.phase === 'ready' ? state.result : undefined)
  return <SectionViewport {...props} replay={capture} selectedContour={'edge_ordinal' in capture ? capture as SectionCapture : undefined} section={section}
    retry={retry}
    error={state.phase === 'error' || state.phase === 'timeout' ? state.detail : undefined}
    timedOut={state.phase === 'timeout'}/>
}

export function SupplementSectionViewport({ preview, material, ...props }: Omit<ViewProps, 'retry' | 'error'> & {
  preview: Preview; material: SectionMaterial
}) {
  const section = useResource(materialTabId(preview, material), signal => loadMaterialSection(preview, material, signal))
  return <SectionViewport {...props} section={section.data} error={section.error} retry={section.retry}
    replay={{ name: material.title, plane: material.plane, revision: 0 }} placement={sectionPlacement(material.plane)}/>
}

export function SectionViewport({ id, section, mesh, previewId, cut, adjust, beginDrag, error, timedOut, retry, view, change, motion,
  tool = sectionDefault, interaction, onInteraction, cancelToken, source, onViewport, onFrame, replay, attachContours,
  selectedContour, drawingWindow, hideControls, placement, ink, inkReplay, comparison }: ViewProps & {
  comparison?: ComparisonBinding
  mesh?: SectionMesh; previewId?: string; beginDrag?: (pointer: number) => void
  hideControls?: boolean; drawingWindow?: ReturnType<typeof sectionWindow>; cut?: CutPlane; adjust?: (patch: CutPatch) => void; section?: Section | ExactSection; timedOut?: boolean; replay?: Pick<SectionCapture, 'name' | 'plane' | 'revision'>; placement?: string
}) {
  const { step = 0.01 } = view
  const rotation = cut && cutRotation(cut, view.axis)
  const [aspect, setAspect] = useState(1)
  // A parameter draft can strip stale references without changing its pose.
  const basis = useMemo(() => cut && planeBasis(cut),
    [cut?.anchor, cut?.baseNormal, cut?.angles, cut?.horizontal, cut?.offset])
  const display = replay?.plane ?? basis ?? section?.plane
  // Display only the current render's cut. Exact results wholly replace it,
  // including empty, coincident and contact-only CAD answers.
  const rough = useMemo(() => mesh && basis && !section ? meshSection(mesh, basis) : undefined,
    [mesh, basis, section])
  const drawing = useMemo(() => section ? sectionDrawing(section, display) : null, [section, display])
  const bounds = drawing ?? rough
  const latest = useRef({ onFrame, onViewport })
  latest.current = { onFrame, onViewport }
  const revision = cut?.revision ?? replay?.revision ?? (section?.schema === 'cad-plane-section/v1' ? section.revision : undefined)
  useEffect(() => {
    latest.current.onFrame(bounds && display ? sectionFrame(bounds, display, view, aspect) : null, cut?.revision ?? replay?.revision)
  }, [bounds, display, view, aspect, previewId, cut?.revision, replay?.revision])
  const exact = section?.schema === 'cad-plane-section/v1' ? section : undefined
  const status = exact?.status
  const geometryKey = exact && `${exact.identity.preview_id}/${exact.section_id}/${exact.revision}/${exact.brep?.sha256}`
  const current = interaction?.key === geometryKey ? interaction : undefined
  const [hover, setHover] = useState<{ key: string; hit: SectionPick }>()
  const hovering = hover?.key === geometryKey ? hover?.hit : undefined
  const measurement = current?.measurement
  const picked = current?.selection
  const selectContour = tool.mode === 'mark' && attachContours
  function capture(edge: number, endpoint?: SectionCapture['endpoint']): SectionCapture | undefined {
    if (!exact?.brep || !display || !attachContours || replay || inkReplay || comparison) return
    return {
      section_id: exact.section_id, revision: exact.revision, name: cut?.name ?? '归档剖面', plane: display,
      view: { x: view.x, y: view.y, zoom: view.zoom, flipped: view.flipped },
      brep_sha256: exact.brep.sha256, edge_ordinal: edge, endpoint,
    }
  }
  const pickedContour = picked?.edge && capture(picked.edge.brep_edge_ordinal, picked.endpoint)
  const measured = current?.measurementPicks?.flatMap(pick => {
    const ref = pick.edge && capture(pick.edge.brep_edge_ordinal, pick.endpoint)
    return ref ? [ref] : []
  })
  const confirmed = tool.mode === 'measure' ? current?.measurementPick : picked
  const selected = selectedContour && selectedContour.brep_sha256 === exact?.brep?.sha256 && selectedContour?.revision === revision
    ? selectedContour.edge_ordinal : undefined
  const svg = useRef<SVGSVGElement>(null)
  const geometry = useRef<SVGGElement>(null)
  const drag = useRef<{ x: number; y: number; id: number; view: SectionViewState; moved: boolean } | null>(null)
  const latestChange = useRef(change)
  latestChange.current = change
  useLayoutEffect(() => {
    // A gesture belongs to the tool and exact section that received pointerdown.
    drag.current = null
    setHover(undefined)
  }, [tool, geometryKey])
  useEffect(() => {
    if (drag.current?.moved) latestChange.current(drag.current.view)
    drag.current = null
    setHover(undefined)
  }, [cancelToken])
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
  }, [Boolean(bounds)])
  const controls = <>
    <span className="section-color" style={cut && { background: `var(${cut.color})` }}/>
    <span className="section-equation">{replay ? `${replay.name} · 修订 ${replay.revision}` : cut?.name ?? (section?.schema === 'cad-section/v1' ? section.plane.equation : '归档剖面')}</span>
    <IconButton label="适合剖面窗口" disabled={Boolean(inkReplay)} onClick={() => change({ ...view, ...sectionHome, flipped: view.flipped })}><Scan size={16}/></IconButton>
    <IconButton label="翻转剖面观察方向" disabled={Boolean(inkReplay)} aria-pressed={view.flipped}
      onClick={() => change({ ...view, flipped: !view.flipped })}><ArrowLeftRight size={16}/></IconButton>
    {placement && <span className="viewer-help" title={placement}>{placement}</span>}
    {selectContour && drawing && <span className="viewer-help section-mark-help">点选剖面几何以添加到对话草稿</span>}
    {drawing && tool.mode === 'ink' && <span className="viewer-help">{{ lasso: '拖动圈出区域', brush: '拖动画线', text: '点选文字位置', arrow: '拖动确定箭头方向' }[tool.drawing]}</span>}
    {drawing && tool.mode === 'measure' && <span className="viewer-help">{tool.method === 'diameter' ? '点选剖面圆边' : '依次点选两个位置'}</span>}
  </>
  let content
  if (error && !rough) content = <ViewportMessage title={timedOut ? 'CAD 剖切超时' : cut || replay ? '无法读取精确剖面' : '无法加载归档剖面'} detail={error} action={retry}/>
  else if (rough === null) content = <ViewportMessage title="网格未见交线，等待精确剖面…"/>
  else if (!section && !rough) content = <ViewportMessage title={cut || replay ? '正在读取精确剖面…' : '正在加载归档剖面…'}/>
  else if (!bounds) content = <ViewportMessage title={status === 'coincident' ? '切面与 CAD 表面重合' : '剖面没有交线'}/>
  else {
    const { paths = [], contacts = [], loops = [] } = drawing ?? {}
    const { minX, maxX, minY, maxY } = bounds
    const { x, y, w, h, width, middle } = drawingWindow ?? sectionWindow(bounds)
    const patternId = `hatch-${id}`
    const kind = rough ? undefined : pickKind(tool)
    const resolve = (event: { clientX: number; clientY: number }) => {
      const matrix = geometry.current?.getScreenCTM()
      if (!matrix || !exact || !drawing || !display || !kind || !onInteraction) return
      return pickSection({ section: exact, drawing, display, matrix, cursor: [event.clientX, event.clientY], kind,
        measuring: tool.mode === 'measure' && tool.method !== 'diameter', marking: tool.mode === 'mark' })
    }
    const confirmContour = (edge: number, endpoint?: SectionCapture['endpoint']) => {
      const result = capture(edge, endpoint)
      if (selectContour && result) selectContour([result])
    }
    const mark = (point: Point, className: string, key: string | number) => {
      if (!drawing) return null
      const [cx, cy] = drawing.project(point)
      // The marker radius stays constant in screen pixels at any pan, zoom, or split width.
      const scale = geometry.current?.getScreenCTM()
      return <circle key={key} className={className} cx={cx} cy={cy} r={5 / Math.max(0.01, Math.abs(scale?.a ?? 5))}/>
    }
    const points = drawing && measurement && measurement.phase !== 'error' ? measurement.points.map(drawing.project) : []
    const [first, second] = points
    content = <svg className="section-canvas" ref={svg} viewBox={`${x} ${y} ${w} ${h}`} data-motion={motion}
      data-preview-id={previewId} data-section-id={cut?.id} data-mesh-segments={rough?.count}
      aria-label={rough ? 'GLB 网格粗剖预览' : replay ? '只读剖面回放' : cut ? '精确 CAD 剖面图' : '已归档 CAD 剖面图'} tabIndex={0}
      data-section-revision={revision} data-observation-flipped={view.flipped}
      data-section-digest={exact?.brep?.sha256} data-hover-reference={hovering?.edge?.brep_edge_ordinal}
      data-comparison-id={comparison?.comparison_id} data-comparison-report-digest={comparison?.report_sha256}
      data-comparison-region-digest={comparison?.region_sha256}
      data-hover-anchor={hovering?.point.join(',')} data-hover-kind={hovering?.kind}
      data-pick-reference={confirmed?.edge?.brep_edge_ordinal} data-pick-anchor={confirmed?.point.join(',')}
      data-pick-kind={confirmed?.kind} data-picking={Boolean(kind && onInteraction)}
      onKeyDown={event => {
        if (!cut || !adjust || !rotation || event.altKey || event.ctrlKey || event.metaKey) return
        const delta = ['ArrowUp', 'ArrowRight'].includes(event.key) ? step :
          ['ArrowDown', 'ArrowLeft'].includes(event.key) ? -step : 0
        if (!delta) return
        if (event.shiftKey) {
          if (cut.aligned) return
          const { axis } = rotation
          const angles: Point = [...cut.angles]
          angles[axis] = Number((angles[axis] + delta).toFixed(8))
          adjust({ angles })
        } else adjust({ offset: Number((cut.offset + delta).toFixed(8)) })
        event.preventDefault()
      }}
      onPointerDown={event => {
        if (event.button !== 0) return
        drag.current = { x: event.clientX, y: event.clientY, id: event.pointerId, view, moved: false }
        event.currentTarget.setPointerCapture(event.pointerId)
      }}
      onLostPointerCapture={() => { drag.current = null }}
      onPointerCancel={() => { drag.current = null; setHover(undefined) }}
      onPointerLeave={() => setHover(undefined)}
      onPointerMove={event => {
        const start = drag.current
        if (!start) {
          const hit = resolve(event)
          const visible = tool.mode !== 'measure' || tool.method !== 'diameter' || hit?.edge?.geometry_type === 'CIRCLE'
          setHover(geometryKey && hit && visible ? { key: geometryKey, hit } : undefined)
          return
        }
        const matrix = svg.current?.getScreenCTM()
        if (!matrix || (!start.moved && Math.hypot(event.clientX - start.x, event.clientY - start.y) <= 4)) return
        start.moved = true
        setHover(undefined)
        if (motion === 'zoom') {
          const zoom = Math.max(0.4, Math.min(8, start.view.zoom * Math.exp((start.y - event.clientY) * 0.006)))
          change({ ...start.view, zoom })
        } else {
          change({ ...start.view, x: start.view.x + (event.clientX - start.x) / matrix.a,
            y: start.view.y + (event.clientY - start.y) / matrix.d })
        }
      }}
      onPointerUp={event => {
        const start = drag.current
        drag.current = null
        if (!start || start.id !== event.pointerId || start.moved || !geometryKey || !kind) return
        const hit = resolve(event)
        if (tool.mode === 'measure') {
          const next = measureSection(tool, hit, measurement)
          const measurementPicks = next === measurement ? current?.measurementPicks :
            !hit || next.phase === 'error' ? undefined :
            next.phase === 'distance' ? [...(current?.measurementPicks ?? []), hit] : [hit]
          onInteraction?.({ ...current, key: geometryKey, measurementPick: measurementPicks?.at(-1), measurementPicks, measurement: next })
        } else if (tool.mode === 'mark') {
          if (hit?.edge) {
            onInteraction?.({ ...current, key: geometryKey, selection: hit })
            confirmContour(hit.edge.brep_edge_ordinal, hit.endpoint)
          }
        } else onInteraction?.({ ...current, key: geometryKey, selection: hit })
      }}
      onWheel={event => change({ ...view, zoom: Math.max(0.4, Math.min(8, view.zoom * Math.exp(-event.deltaY * 0.0015))) })}>
      {!rough && <defs>
        <pattern id={patternId} patternUnits="userSpaceOnUse" width="1.5" height="1.5" patternTransform="rotate(45)">
          <line className="section-hatch" x1="0" y1="0" x2="0" y2="1.5"/>
        </pattern>
      </defs>}
      <g ref={geometry} transform={`translate(${view.x + middle} ${view.y}) scale(${(view.flipped ? -1 : 1) * view.zoom} ${view.zoom}) translate(${-middle} 0)`}>
        {rough ? <path className="section-edge" pointerEvents="none" d={rough.path}/> : <path fill={`url(#${patternId})`} fillRule="evenodd" d={loops.join(' ')}/>}
        {paths.map((points, index) => {
          const ordinal = exact?.edges[index].brep_edge_ordinal
          const coordinates = points.map(point => point.join(',')).join(' ')
          return <polyline className="section-edge" key={index} points={coordinates}
            data-selected={ordinal !== undefined && ((selected === ordinal && !selectedContour?.endpoint) ||
              (picked?.kind === 'edge' && picked.edge?.brep_edge_ordinal === ordinal)) || undefined}
            data-hover={ordinal !== undefined && hovering?.kind === 'edge' && hovering.edge?.brep_edge_ordinal === ordinal || undefined}
            data-measured={ordinal !== undefined && measurement?.phase === 'diameter' && ordinal === measurement.edge || undefined}/>
        })}
        {exact?.brep && selectContour && paths.map((points, index) => {
          const ordinal = exact.edges[index].brep_edge_ordinal
          return <path className="section-edge-hit" key={index} role="button" tabIndex={0}
            aria-label={`标注剖面轮廓 ${ordinal}`}
            d={`M ${points.map(point => point.join(' ')).join(' L ')}`}
            onKeyDown={event => {
              if (event.key !== 'Enter' && event.key !== ' ') return
              event.preventDefault()
              const edge = exact.edges[index]
              if (!geometryKey || (kind === 'point' && edge.closed)) return
              const endpoint = kind === 'point' ? 'start' : undefined
              onInteraction?.({ ...current, key: geometryKey, selection: {
                edge, point: edge.start_mm, kind: endpoint ? 'vertex' : 'edge', exactPoint: true, endpoint,
              } })
              confirmContour(ordinal, endpoint)
            }}/>
        })}
        {first && second && <line className="measurement-line" x1={first[0]} y1={first[1]} x2={second[0]} y2={second[1]}/>}
        {measurement && measurement.phase !== 'error' &&
          measurement.points.map((point, index) => mark(point, 'measurement-point', index))}
        {picked?.kind === 'vertex' && mark(picked.point, 'snap-point', 'selected')}
        {selected !== undefined && selectedContour?.endpoint && exact?.edges.filter(edge => edge.brep_edge_ordinal === selected)
          .map(edge => mark(selectedContour.endpoint === 'start' ? edge.start_mm : edge.end_mm, 'snap-point', 'replayed'))}
        {hovering && mark(hovering.point, 'snap-point snap-hover', 'hover')}
        {contacts.map(([cx, cy], index) => <circle className="section-contact" key={index} {...{ cx, cy }} r={0.45}/>)}
      </g>
      {!rough && <text className="section-caption" x={middle} y={maxY + width * 0.08} textAnchor="middle">
        {Number((maxX - minX).toFixed(2))} × {Number((maxY - minY).toFixed(2))} mm
      </text>}
    </svg>
  }

  function snapInk(cursor: XY) {
    const matrix = geometry.current?.getScreenCTM()
    if (!matrix || !exact || !drawing || !display) return
    const hit = pickSection({ section: exact, drawing, display, matrix, cursor,
      kind: 'auto', measuring: false, marking: true })
    if (!hit?.edge || !hit.exactPoint) return
    const [x, y] = drawing.project(hit.point)
    const screen = new DOMPoint(x, y).matrixTransform(matrix)
    return { point: [screen.x, screen.y] as XY,
      anchor: { kind: 'section' as const, edge_ordinal: hit.edge.brep_edge_ordinal, endpoint: hit.endpoint } }
  }

  const statusText = rough ? (error ? '网格预览' : '网格预览 · 等待精确剖面')
    : cut && !section ? '精确剖面未就绪' : inkReplay ? '原视图笔迹回放' : replay ? '只读剖面回放' : status === 'coincident' ? '切面与 CAD 表面重合' : status === 'contact' ? '仅有点接触'
    : status === 'empty' ? '空剖面' : cut ? '精确 CAD 剖面' : '归档 CAD 剖面'
  return <Viewer controls={hideControls ? undefined : controls} status={<><span>{statusText}</span>
    {rough && error && <><span title={error}>{timedOut ? 'CAD 剖切超时' : '无法读取精确剖面'}</span>
      <button type="button" onClick={retry}>重试</button></>}
    {!cut && <span>{replay || inkReplay ? '回放' : '归档'} · 切面只读</span>}
    {picked && <span>{picked.kind === 'vertex' ? '剖面端点' : '剖面曲线'} {picked.edge?.brep_edge_ordinal}</span>}
    {pickedContour && tool.mode === 'pick' && <button type="button" onClick={() => attachContours?.([pickedContour])}>附到对话</button>}
    <span className="status-source">{source}</span></>}>
    <div className="section-stage">
      {cut && adjust && rotation && <CutFineControls cut={cut} change={adjust} rotation={rotation} beginDrag={beginDrag}
        setAxis={axis => change({ ...view, axis })} step={step} setStep={step => change({ ...view, step })}/>}
      <div className="section-picture"><InkFrame input={drawing && exact?.brep && display ? ink : undefined}
        replay={inkReplay} replayReady={Boolean(drawing && exact?.brep)} snap={snapInk} frameKey={`${geometryKey}/${view.x}/${view.y}/${view.zoom}/${view.flipped}`}
        capture={() => exact?.brep && display ? {
          kind: 'section', section_id: exact.section_id, revision: exact.revision,
          name: cut?.name ?? replay?.name ?? '归档剖面', plane: {
            origin: display.origin, normal: display.normal, horizontal_axis: display.horizontal_axis,
            vertical_axis: display.vertical_axis,
          },
          view: { x: view.x, y: view.y, zoom: view.zoom, flipped: view.flipped }, brep_sha256: exact.brep.sha256,
        } : undefined}>
        {content}<MeasurementReadout value={measurement} attach={measurement && 'mm' in measurement &&
          measured?.length === measurement.points.length ? reading => attachContours?.(measured, reading) : undefined}/>
      </InkFrame></div>
    </div>
  </Viewer>
}
