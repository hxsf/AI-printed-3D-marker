import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { Box, Crosshair, Move, Scan, ZoomIn } from 'lucide-react'
import type { Point, Preview } from './api'
import { errorMessage } from './api'
import { createModelScene } from './modelScene'
import type { HandlePosition, SceneMarks, SceneState } from './modelScene'
import { snapLabel } from './picking'
import type { ModelTool } from './picking'
import { MeasurementReadout } from './measurement'
import { loadModel } from './modelData'
import type { CameraPose, Selection } from './modelData'
import { elementName, previewName } from './names'
import { IconButton, ViewportMessage } from '../workbench/controls'
import { Viewer } from '../workbench/Editors'
import { CutCoordinates } from './CutControls'
import { CutHandles, CutSelector } from './ModelCutTools'
import type { ModelCutTools } from './ModelCutTools'
import { diffSideName, loadDiffRegion } from './geometricDiff'
import type { DiffHighlight } from './geometricDiff'

import { InkFrame } from './ReviewInk'
import type { InkInput, InkSource } from './ReviewInk'

type SceneHandle = ReturnType<typeof createModelScene>
const initialAxes: [number, number][] = [[1, 0], [0.35, -0.45], [0, -1]]

function Axes({ vectors }: { vectors: [number, number][] }) {
  const axes = ['X', 'Y', 'Z']
  return <svg viewBox="0 0 82 78" className="orientation-axes" aria-label="CAD 模型坐标轴">
    <circle cx="41" cy="39" r="3" className="axis-origin"/>
    {vectors.map(([x, y], index) => {
      const endX = 41 + x * 25
      const endY = 39 + y * 25
      return <g key={axes[index]} className={`axis-${axes[index]}`} opacity={Math.hypot(x, y) > 0.12 ? 1 : 0.3}>
        <line x1="41" y1="39" x2={endX} y2={endY}/>
        <circle cx={endX} cy={endY} r="2.5"/>
        <text x={41 + x * 36} y={39 + y * 36 + 4} textAnchor="middle">{axes[index]}</text>
      </g>
    })}
  </svg>
}

const toolHelp = (tool: ModelTool) => tool.mode === 'move'
  ? { auto: '左拖平移 · 右拖旋转 · 滚轮缩放', orbit: '拖动旋转 · 滚轮缩放', pan: '拖动平移 · 滚轮缩放', zoom: '拖动或滚轮缩放' }[tool.motion]
  : tool.mode === 'ink' ? ({ lasso: '拖动圈出区域', brush: '拖动画线', text: '点选文字位置', arrow: '拖动确定箭头方向' }[tool.drawing])
  : tool.mode === 'loop' ? '点选 CAD 边以查找闭环'
  : tool.mode === 'measure' ? (tool.method === 'diameter' ? '点选 CAD 圆边'
    : tool.method === 'gap' ? '最短距离 · 依次选两个不同的面或边' : '依次点选两个位置')
  : `${tool.mode === 'mark' ? '标注' : '选择'} · ${{ auto: '点／边／面', point: '几何点', face: '表面', edge: '边', part: '零件' }[tool.kind]}`

export function ModelViewport({
  preview, pose, theme, tool, selection: requestedSelection, measurement, measurementPick, cancelToken, planes, dragPlane, loopEdges, hiddenParts, navigator, cutTools, highlight, onPick, onAttach, onPose, onViewport, mini = false, ink, inkReplay, explosion, reportExplosion, onGesture,
}: {
  preview: Preview; pose?: CameraPose; theme: string; tool: ModelTool; selection: Selection | null
  measurement?: SceneState['measurement']; measurementPick?: Selection; cancelToken?: number
  planes?: SceneState['planes']; dragPlane?: SceneState['dragPlane']; loopEdges?: string[]; hiddenParts?: readonly string[]
  navigator?: SceneState['navigator']; mini?: boolean; cutTools?: ModelCutTools
  highlight?: DiffHighlight
  ink?: InkInput; inkReplay?: InkSource
  explosion?: number; reportExplosion?: (reason: string | null) => void; onGesture?: (held: boolean) => void
  onAttach?: (picks: Selection[], reading?: string) => void
  onPick?: (selection: Selection | null) => void; onPose?: (pose: CameraPose) => void
  onViewport?: (aspect: number) => void
}) {
  const previewId = preview.id
  const label = previewName(preview)
  const selection = requestedSelection?.reference.preview_id === preview.id &&
    preview.geometry_refs.some(reference => reference.kind === requestedSelection.reference.kind &&
      reference.entity_id === requestedSelection.reference.entity_id) ? requestedSelection : null
  const mount = useRef<HTMLDivElement>(null)
  const scene = useRef<SceneHandle | null>(null)
  const normalLine = cutTools?.normalLine
  const latest = useRef({ pose, tool, selection, measurement, planes, normalLine, dragPlane, loopEdges, hiddenParts, navigator, cutTools, onPick, onPose, onViewport, explosion, reportExplosion, onGesture })
  latest.current = { pose, tool, selection, measurement, planes, normalLine, dragPlane, loopEdges, hiddenParts, navigator, cutTools, onPick, onPose, onViewport, explosion, reportExplosion, onGesture }
  const [result, setResult] = useState<{ state: 'loading' | 'ready' | 'error'; detail?: string }>({ state: 'loading' })
  const [retry, setRetry] = useState(0)
  const [extent, setExtent] = useState<Point>()
  const [cursor, setCursor] = useState<Point>()
  const [axes, setAxes] = useState(initialAxes)
  const [handles, setHandles] = useState<HandlePosition>()
  const [hover, setHover] = useState<Selection | null>(null)
  const [marks, setMarks] = useState<SceneMarks>({ measurement: [] })
  const pointer = useRef<number>(undefined)

  useEffect(() => {
    if (!onGesture) return
    function release(event?: PointerEvent) {
      if (pointer.current === undefined || (event && event.pointerId !== pointer.current)) return
      pointer.current = undefined
      latest.current.onGesture?.(false)
    }
    const blur = () => release()
    window.addEventListener('pointerup', release, true)
    window.addEventListener('pointercancel', release, true)
    window.addEventListener('lostpointercapture', release, true)
    window.addEventListener('blur', blur)
    return () => {
      window.removeEventListener('pointerup', release, true)
      window.removeEventListener('pointercancel', release, true)
      window.removeEventListener('lostpointercapture', release, true)
      window.removeEventListener('blur', blur)
      release()
    }
  }, [Boolean(onGesture)])

  useEffect(() => {
    const controller = new AbortController()
    let disposeModel: (() => void) | undefined
    setResult({ state: 'loading' })
    setCursor(undefined)
    setHover(null)
    loadModel(preview, controller.signal, Boolean(latest.current.reportExplosion)).then(data => {
      disposeModel = data.dispose
      if (controller.signal.aborted || !mount.current) {
        data.dispose()
        return
      }
      const host = mount.current
      scene.current = createModelScene({
        host, data, readOnly: mini, initialPose: latest.current.pose,
        onPick: pick => latest.current.onPick?.(pick),
        onSnap: setHover,
        onMarks: setMarks,
        onPlanePick: id => latest.current.cutTools?.select(id),
        onPose: value => latest.current.onPose?.(value),
        onViewport: aspect => latest.current.onViewport?.(aspect),
        onCursor: setCursor,
        onHandles: setHandles,
        onLost: () => {
          latest.current.reportExplosion?.('模型画布暂不可用')
          setResult({ state: 'error', detail: 'WebGL 2 图形上下文已丢失' })
        },
        onRendered: vectors => { if (!mini) setAxes(vectors) },
      })
      scene.current.setState(latest.current)
      latest.current.reportExplosion?.(data.explosion?.reason ?? null)
      setExtent([data.extent.x * 1000, data.extent.z * 1000, data.extent.y * 1000])
      setResult({ state: 'ready' })
    }).catch(error => {
      if (!controller.signal.aborted) {
        latest.current.reportExplosion?.('无法验证当前模型的展开数据')
        setResult({ state: 'error', detail: errorMessage(error) })
      }
    })
    return () => {
      controller.abort()
      scene.current?.dispose()
      scene.current = null
      disposeModel?.()
    }
  }, [preview, mini, retry])

  useEffect(() => { scene.current?.theme() }, [theme])
  useEffect(() => { if (pose) scene.current?.setPose(pose) }, [pose])
  useLayoutEffect(() => { scene.current?.setState({ tool, selection, measurement, planes, normalLine, dragPlane, loopEdges, hiddenParts, navigator, explosion }) },
    [tool, selection, measurement, planes, normalLine, dragPlane, loopEdges, hiddenParts, navigator, explosion])
  useEffect(() => { scene.current?.cancel() }, [cancelToken])

  const [diffStatus, setDiffStatus] = useState<{ ready?: boolean; error?: string }>({})
  const [diffRetry, setDiffRetry] = useState(0)
  useEffect(() => {
    const target = scene.current
    if (!target || !highlight || result.state !== 'ready') return
    const controller = new AbortController()
    let dispose: (() => void) | undefined
    setDiffStatus({})
    loadDiffRegion(highlight, controller.signal).then(overlay => {
      if (controller.signal.aborted || scene.current !== target) {
        overlay.dispose()
        return
      }
      dispose = overlay.dispose
      target.setDifference(overlay.root, highlight.side)
      setDiffStatus({ ready: true })
    }).catch(error => {
      if (!controller.signal.aborted) setDiffStatus({ error: errorMessage(error) })
    })
    return () => {
      controller.abort()
      if (scene.current === target) target.setDifference()
      dispose?.()
    }
  }, [highlight, result.state, diffRetry, retry])

  const confirmed = tool.mode === 'measure' ? measurementPick : selection
  const visiblePick = hover ?? confirmed
  const readout = explosion ? undefined : visiblePick?.point ?? cursor
  const [first, second] = marks.measurement
  const measured = measurement && 'mm' in measurement && measurement.references?.length === measurement.points.length
    ? measurement.references.map((reference, index) => ({ reference, point: measurement.points[index] })) : undefined
  const glb = preview.snapshot?.artifacts.find(item => item.name === 'model.glb')
  const content = <div className={`model-stage ${mini ? 'model-mini' : ''}`} data-state={result.state}>
    <div className="model-canvas" data-preview-id={previewId} data-explosion={explosion} ref={mount}
      data-hover-reference={hover?.reference.entity_id} data-hover-anchor={hover?.point?.join(',')} data-hover-kind={hover?.snap}
      data-pick-reference={confirmed?.reference.entity_id} data-pick-anchor={confirmed?.point?.join(',')} data-pick-kind={confirmed?.snap}/>
    {result.state === 'loading' && <ViewportMessage title="正在加载模型…"/>}
    {result.state === 'error' && <ViewportMessage title="无法加载模型" detail={result.detail} action={() => setRetry(retry + 1)}/>}
    {!mini && result.state === 'ready' && <Axes vectors={axes}/>}
    {!mini && result.state === 'ready' && <>
      <svg className="model-pick-overlay" aria-hidden="true">
        {first && second && <line className="measurement-line" x1={first[0]} y1={first[1]} x2={second[0]} y2={second[1]}/>}
        {marks.measurement.map(([cx, cy], index) => <circle key={index} className="measurement-point" {...{ cx, cy }} r={5}/>)}
        {marks.selection && <circle className="snap-point" cx={marks.selection[0]} cy={marks.selection[1]} r={4}/>}
        {marks.hover && <circle className="snap-point snap-hover" cx={marks.hover[0]} cy={marks.hover[1]} r={5}/>}
      </svg>
      <MeasurementReadout value={measurement} attach={onAttach && measured ? reading => onAttach(measured, reading) : undefined}/>
    </>}
    {cutTools?.selected && cutTools.mode === 'coordinates' && <CutCoordinates key={cutTools.selected.id}
      cut={cutTools.selected} change={cutTools.adjust} dismiss={cutTools.dismiss}/>}
    {cutTools?.mode === 'drag' && handles && <CutHandles key={cutTools.selected?.id} tools={cutTools} position={handles}/>}
    {cutTools?.prompt && <div className="cut-pick-prompt" role="status">{cutTools.prompt}</div>}
  </div>

  if (mini) return content

  const MotionIcon = tool.mode === 'move' && tool.motion === 'pan' ? Move :
    tool.mode === 'move' && tool.motion === 'zoom' ? ZoomIn : Crosshair
  return <Viewer onPointerDownCapture={onGesture && (event => {
    if (!event.isPrimary) return
    pointer.current = event.pointerId
    onGesture(true)
  })}
    controls={<>
      <IconButton label="适合窗口" disabled={result.state !== 'ready' || Boolean(inkReplay)} onClick={() => scene.current?.fit()}><Scan size={16}/></IconButton>
      <IconButton label="顶视图" disabled={result.state !== 'ready' || Boolean(inkReplay)} onClick={() => scene.current?.top()}><Box size={16}/></IconButton>
      <span className="viewer-help"><MotionIcon size={13}/>{inkReplay ? '原视图笔迹回放' : toolHelp(tool)}</span>
      {Boolean(explosion) && <span className="explosion-indicator">爆炸预览 · {explosion}%</span>}
      {highlight && <span className="diff-marker" data-side={highlight.side}>{diffSideName[highlight.side]}区域</span>}
      {cutTools && <CutSelector {...cutTools}/>}
    </>}
    status={<>
      {highlight && result.state === 'ready' ? <span className="diff-asset-status" role={diffStatus.error ? 'alert' : 'status'}>
        {diffStatus.error ? <>差异区域加载失败 · {diffStatus.error} <button onClick={() => setDiffRetry(value => value + 1)}>重试</button></>
          : diffStatus.ready ? '已显示归档 CAD 变更' : '正在读取归档差异…'}
      </span> : <span data-selection={confirmed?.reference.kind}>
        {visiblePick ? `${visiblePick.snap ? `${snapLabel[visiblePick.snap]} · ` : ''}${elementName(visiblePick.reference)}` : '未选中几何'}
      </span>}
      {result.state === 'ready' && selection && tool.mode !== 'measure' && onAttach &&
        <button type="button" aria-label={`将选中的${elementName(selection.reference)}附到对话`}
          onClick={() => onAttach([selection])}>附到对话</button>}
      {result.state === 'ready' && <span className="coordinates">{readout ? readout.map((v, i) =>
        `${'XYZ'[i]} ${v.toFixed(2)}`).join('  ·  ') + ' mm' : `${explosion ? '原模型尺寸 · ' : ''}${extent?.map(v => Number(v.toFixed(2))).join(' × ')} mm`}</span>}
      <span className="status-source" title={label}>{label}</span>
    </>}>
    <InkFrame input={!explosion && result.state === 'ready' && glb ? ink : undefined} replay={inkReplay} replayReady={result.state === 'ready'}
      snap={location => scene.current?.snapAt(location)} frameKey={`${previewId}/${JSON.stringify(pose)}/${hiddenParts?.join(',') ?? ''}`} capture={() => scene.current && glb ?
        { kind: 'model', pose: scene.current.pose(), glb_sha256: glb.sha256,
            hidden_parts: hiddenParts?.length ? [...hiddenParts] : undefined } : undefined}>
      {content}
    </InkFrame>
  </Viewer>
}
