import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { Viewer } from '../workbench/Editors'
import { ViewportMessage } from '../workbench/controls'
import { errorMessage } from '../review/api'
import { ModelViewport } from '../review/ModelViewport'
import { partIds } from '../review/PartTree'
import { useResource } from '../review/useResource'
import type { Motion } from '../review/picking'
import type { CameraPose } from '../review/modelData'
import type { Theme } from '../theme/ThemeSwitch'
import { pathKey, readSlice, readToolpath } from './api'
import type { Plate, ReadySlice, SliceArchive, SliceReference } from './api'
import type { SliceOpenIntent } from './useSliceWorkspace'
import { createSliceScene } from './sliceScene'
import { roles } from './gcode'
import type { Toolpath } from './gcode'

interface PlateView { layer?: number; pose?: CameraPose }
export interface SliceViewState { plate?: number; source?: boolean; motion?: Motion; views?: Record<number, PlateView> }
export interface SliceViewInfo { archive?: SliceArchive; verifiedKey?: string; error?: string }

const roleLabels = { wall: '轮廓', fill: '填充', support: '支撑', other: '其他挤出' }

function ToolpathCanvas({ path, plate, state, motion, theme, cancelToken, change, rendered }: {
  path: Toolpath; plate: Plate; state?: PlateView; motion: Motion; theme: Theme; cancelToken?: number
  change: (update: PlateView) => void; rendered: (ready: boolean) => void
}) {
  const host = useRef<HTMLDivElement>(null)
  const scene = useRef<ReturnType<typeof createSliceScene>>(null)
  const latest = useRef({ state, change, rendered })
  latest.current = { state, change, rendered }
  const [error, setError] = useState<string>()
  const [retry, setRetry] = useState(0)
  const max = path.layers.length
  const layer = Math.max(1, Math.min(max, state?.layer ?? max))
  const currentZ = path.layers[layer - 1].z.toFixed(2)
  const maxZ = path.layers[max - 1].z.toFixed(2)

  useEffect(() => {
    const mount = host.current
    if (!mount) return
    const ready = latest.current.rendered
    try {
      scene.current = createSliceScene(mount, path, plate.center_mm, latest.current.state?.pose,
        pose => latest.current.change({ pose }), () => {
          ready(false)
          setError('WebGL 2 图形上下文已丢失')
        })
      setError(undefined)
      ready(true)
    } catch (error) {
      setError(errorMessage(error))
    }
    return () => {
      ready(false)
      scene.current?.dispose()
      scene.current = null
    }
  }, [path, plate, retry])

  useEffect(() => { scene.current?.theme() }, [theme, retry])
  useEffect(() => { scene.current?.setLayer(layer) }, [layer, path, retry])
  useEffect(() => { scene.current?.setMotion(motion) }, [motion, path, plate, retry])
  useEffect(() => { if (cancelToken) scene.current?.cancelGesture() }, [cancelToken])

  return <>
    <div className="slice-canvas" ref={host} data-arc-moves={path.arcMoves}
      data-motion={motion} data-wall-segments={path.layers[layer - 1].end.wall / 2}
      data-fill-segments={path.layers[layer - 1].end.fill / 2}
      data-support-segments={path.layers[layer - 1].end.support / 2}/>
    {error ? <ViewportMessage title="无法显示刀路" detail={error} action={() => setRetry(value => value + 1)}/> : <>
      <div className="slice-layer-control">
        <div className="slice-layer-readout">
          <span>层 {layer} / {max}</span>
          <span>Z {currentZ} / {maxZ} mm</span>
        </div>
        <input type="range" className="slice-layer-rail" aria-label="显示至切片层"
          aria-orientation="vertical" aria-valuetext={`第 ${layer} 层，共 ${max} 层，Z ${currentZ} 毫米`}
          min={1} max={max} step={1} value={layer} disabled={max === 1}
          onChange={event => change({ layer: event.target.valueAsNumber })}/>
      </div>
      <ul className="slice-legend" aria-label="刀路图例">
        {roles.filter(role => path.positions[role].length).map(role =>
          <li key={role}><span style={{ background: `var(--slice-${role})` }}/>{roleLabels[role]}</li>)}
      </ul>
    </>}
  </>
}

interface SliceViewerProps {
  id: string; reference: SliceReference; theme: Theme; state?: SliceViewState; cancelToken?: number
  change: (plate: number, state: PlateView) => void
  report: (id: string, info: SliceViewInfo) => void
  openResult: () => void
  openIntent?: SliceOpenIntent
  viewed: (id: string, intent: SliceOpenIntent, reference: SliceReference, archive: ReadySlice, plate: Plate, verifiedKey: string) => void
}

export function SliceViewer(props: SliceViewerProps) {
  const { reference, state } = props
  const job = useResource(reference.sliceId, signal => readSlice(reference, signal))
  // Keep the validated receipt visible while switching plates. A new consumer
  // cannot reuse a previous canvas, even for a quick A → B → A switch.
  const target = reference.queue ? (state?.source ? 'source' : state?.plate) : undefined
  return <SliceContent key={target} {...props} job={job}/>
}

function SliceContent({ id, reference, theme, state, cancelToken, change, report, openResult, openIntent, viewed, job }:
  SliceViewerProps & { job: ReturnType<typeof useResource<SliceArchive>> }) {
  const ready = job.data?.state === 'ready' ? job.data : undefined
  const plates = ready?.receipt.slicer_observations.plates
  // Restoring a review without its selection must not silently open plate 1.
  const selected = reference.queue ? state?.plate : state?.plate ?? 1
  const plate = plates?.find(plate => plate.plate === selected)
  const source = state?.source && ready?.review?.preview
  const invalidPlate = ready && !plate ? '所选打印盘不在切片回执中，请重新选盘' : undefined
  const key = ready && plate && !source ? pathKey(ready, plate) : undefined
  const path = useResource(key, signal => readToolpath(ready!, plate!, signal))
  const [renderedKey, setRenderedKey] = useState<string>()
  const verifiedKey = path.data && renderedKey === key ? key : undefined

  useLayoutEffect(() => {
    report(id, { archive: job.data, verifiedKey, error: job.error ?? invalidPlate ?? path.error })
  }, [id, job.data, job.error, invalidPlate, path.error, report, verifiedKey])

  useEffect(() => {
    if (openIntent && ready && plate && verifiedKey) viewed(id, openIntent, reference, ready, plate, verifiedKey)
  }, [id, openIntent, reference, ready, plate, verifiedKey, viewed])

  if (source && !invalidPlate) return <ModelViewport preview={source} theme={theme} selection={null}
    hiddenParts={plate?.part_id ? partIds(source).filter(id => id !== plate.part_id) : undefined}
    tool={{ mode: 'move', motion: state?.motion ?? 'auto' }} cancelToken={cancelToken}/>

  return <Viewer status={<>
    <span>{plate ? `盘 ${plate.plate} · ${plate.part_id ?? '整份模型'} · 归档 G-code` : '切片归档'}</span>
    <button type="button" className="slice-text-button" onClick={openResult}>切片结果</button>
  </>}>
    <div className="slice-view" data-slice-id={reference.sliceId} data-preview-id={reference.previewId} data-plate={plate?.plate}
      data-gcode-sha256={plate && ready?.receipt.artifacts[plate.gcode_artifact].sha256}>
      {job.error ? <ViewportMessage title={reference.queue ? '队列归档复核受阻' : '无法读取切片归档'} detail={job.error} action={job.retry}/>
        : job.data?.state === 'failed' ? <ViewportMessage title="切片失败" detail={job.data.failure.code}/>
        : !ready ? <ViewportMessage title="等待切片归档…"/>
        : invalidPlate ? <ViewportMessage title={invalidPlate}/>
        : path.error ? <ViewportMessage title="无法读取该盘刀路" detail={path.error} action={path.retry}/>
        : !path.data || !plate ? <ViewportMessage title="正在校验并读取刀路…"/>
        : <ToolpathCanvas key={key} path={path.data} plate={plate} theme={theme} cancelToken={cancelToken}
            state={state?.views?.[plate.plate]} motion={state?.motion ?? 'auto'} change={update => change(plate.plate, update)}
            rendered={value => setRenderedKey(value ? key : current => current === key ? undefined : current)}/>}
    </div>
  </Viewer>
}
