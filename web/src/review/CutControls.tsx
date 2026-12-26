import { useLayoutEffect, useState } from 'react'
import type { Point } from './api'
import { presets } from './cutPlanes'
import type { CutPlane, PlanePreset, cutRotation } from './cutPlanes'

export type CutPatch = Partial<Pick<CutPlane, 'anchor' | 'baseNormal' | 'angles' | 'offset' | 'aligned' | 'source' | 'alignment'>>

export function NumberField({ label, value, change, step = 0.01, disabled }: {
  label: string; value: number; change: (value: number) => void; step?: number; disabled?: boolean
}) {
  const [editing, setEditing] = useState<string>()
  return <input type="number" aria-label={label} step={step} disabled={disabled} value={editing ?? Number(value.toFixed(8))}
    onChange={event => {
      const input = event.currentTarget
      setEditing(input.value)
      if (Number.isFinite(input.valueAsNumber)) change(input.valueAsNumber)
    }}
    onBlur={() => setEditing(undefined)}
    onKeyDown={event => { if (event.key === 'Enter') event.currentTarget.blur() }}/>
}

interface Controls {
  cut: CutPlane
  change: (patch: CutPatch) => void
}

const axes = ['X', 'Y', 'Z'] as const
type AxisProps = { rotation: ReturnType<typeof cutRotation>; setAxis: (axis: number) => void }

export function CutAxisSelect({ rotation, setAxis, ...props }: AxisProps & {
  'aria-label': string; className?: string; style?: React.CSSProperties; disabled?: boolean
}) {
  const { axis, enabled, requested } = rotation
  // Another view can change the preset or turn a previously usable axis
  // into a no-op. Don't switch back to it mid-drag as soon as it works again.
  useLayoutEffect(() => {
    if (requested !== undefined && requested !== axis) setAxis(axis)
  }, [requested, axis, setAxis])
  return <select {...props} value={axis} onChange={event => setAxis(Number(event.currentTarget.value))}>
    {axes.map((name, index) => <option key={name} value={index} disabled={!enabled[index]}
      title={!enabled[index] ? '绕此轴旋转不改变切面方向' : undefined}>绕 {name}</option>)}
  </select>
}

function replace(point: Point, index: number, value: number): Point {
  const next: Point = [...point]
  next[index] = value
  return next
}

export function CutCoordinates({ cut, change, dismiss }: Controls & { dismiss: () => void }) {
  return <div className="cut-coordinates" aria-label="坐标与角度">
    <div className="cut-editor-heading"><strong>坐标／角度</strong><button type="button" onClick={dismiss}>完成</button></div>
    <div className="cut-presets" aria-label="坐标平面">
      {(Object.keys(presets) as PlanePreset[]).map(preset => <button type="button" key={preset}
        onClick={() => change({ baseNormal: presets[preset], angles: [0, 0, 0], aligned: false, alignment: undefined })}>{preset}</button>)}
    </div>
    <div className="cut-axis-fields">
      {axes.map((axis, index) => <label key={axis}>{axis} · mm
        <NumberField label={`锚点 ${axis}（mm）`} value={cut.anchor[index]} step={0.1}
          change={value => change({ anchor: replace(cut.anchor, index, value) })}/>
      </label>)}
      {axes.map((axis, index) => <label key={axis}>{axis} · °
        <NumberField label={`绕 ${axis}（°）`} value={cut.angles[index]}
          change={value => change({ angles: replace(cut.angles, index, value), aligned: false, alignment: undefined })}/>
      </label>)}
    </div>
    <label>法向偏移 · mm <NumberField label="切面法向偏移（mm）" value={cut.offset} change={offset => change({ offset })}/></label>
  </div>
}

type FineProps = { step: number; beginDrag?: (pointer: number) => void }

function FineRow({ title, name, unit, value, limit, step, change, disabled, beginDrag, children }: FineProps & {
  title: string; name: string; unit: string; value: number; limit: number
  change: (value: number) => void; disabled?: boolean; children?: React.ReactNode
}) {
  // Give each step room on the track even in a narrow split. Keep the
  // starting value fixed during a gesture, then centre on the result.
  const [drag, setDrag] = useState<{ start: number; ticks: number }>()
  const center = drag?.start ?? value
  const span = Math.min(drag?.ticks ?? 100, Math.floor(limit / step)) * step
  const reset = () => setDrag(undefined)
  return <div className="cut-fine-row">
    <span>{title}</span>
    {children}
    <input type="range" aria-label={name + '滑块'} aria-valuetext={Number(value.toFixed(8)) + ' ' + unit} disabled={disabled}
      title="从当前值按步进微调，松开后滑块回中。大幅调整可直接输入数值。"
      min={Number((center - span).toFixed(8))} max={Number((center + span).toFixed(8))} step={step}
      onPointerDown={event => {
        if (event.button !== 0 || !event.isPrimary) return
        const track = event.currentTarget.clientWidth - 16 // Allow for the native thumb.
        setDrag({ start: value, ticks: Math.max(1, Math.floor(track / 2)) })
        beginDrag?.(event.pointerId)
      }}
      onPointerUp={reset} onPointerCancel={reset} onLostPointerCapture={reset} onBlur={reset}
      value={value} onChange={event => change(event.currentTarget.valueAsNumber)}/>
    <label><NumberField label={name + '（' + unit + '）'} value={value} disabled={disabled}
      step={step} change={change}/><small>{unit}</small></label>
  </div>
}

export function CutFineControls({ cut, change, rotation, setAxis, step, setStep, beginDrag }: Controls & AxisProps & FineProps & {
  setStep: (step: number) => void
}) {
  const { axis } = rotation
  const changeAngle = (value: number) => change({ angles: replace(cut.angles, axis, value) })
  return <div className="cut-fine" data-avoid-floating-tools>
    <strong>{cut.name} · 实时精调</strong>
    <label>步进 <NumberField label="剖面精调步进" value={step} step={0.01}
      change={value => { if (value > 0 && value <= 10) setStep(value) }}/></label>
    {cut.aligned && <button type="button" onClick={() => change({ aligned: false, alignment: undefined })}>解除对齐</button>}
    <FineRow key={cut.id} title="偏移" name="法向偏移" unit="mm" value={cut.offset}
      limit={100} step={step} beginDrag={beginDrag} change={offset => change({ offset })}/>
    <FineRow key={cut.id + ':' + axis} title="倾角" name="倾角" unit="°" disabled={cut.aligned}
      value={cut.angles[axis]} limit={180} step={step} beginDrag={beginDrag} change={changeAngle}>
      <CutAxisSelect aria-label="精调旋转轴" rotation={rotation} setAxis={setAxis} disabled={cut.aligned}/>
    </FineRow>
  </div>
}
