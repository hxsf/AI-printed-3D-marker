import { useState } from 'react'
import type { Point } from './api'
import { presets } from './cutPlanes'
import type { CutPlane, PlanePreset } from './cutPlanes'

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

function FineRow({ title, name, unit, value, limit, step, change, disabled, children }: {
  title: string; name: string; unit: string; value: number; limit: number; step: number
  change: (value: number) => void; disabled?: boolean; children?: React.ReactNode
}) {
  return <div className="cut-fine-row">
    <span>{title}</span>
    {children}
    <input type="range" aria-label={name + '滑块'} disabled={disabled}
      min={Math.min(-limit, value)} max={Math.max(limit, value)} step={step}
      value={value} onChange={event => change(event.currentTarget.valueAsNumber)}/>
    <label><NumberField label={name + '（' + unit + '）'} value={value} disabled={disabled}
      step={step} change={change}/><small>{unit}</small></label>
  </div>
}

export function CutFineControls({ cut, change, axis, setAxis, step, setStep, beginDrag }: Controls & {
  beginDrag?: (pointer: number) => void
  axis: number; setAxis: (axis: number) => void; step: number; setStep: (step: number) => void
}) {
  const changeAngle = (value: number) => change({ angles: replace(cut.angles, axis, value) })
  return <div className="cut-fine" data-avoid-floating-tools onPointerDownCapture={event => {
    if (event.button === 0 && event.target instanceof HTMLInputElement && event.target.type === 'range') {
      beginDrag?.(event.pointerId)
    }
  }}>
    <strong>{cut.name} · 实时精调</strong>
    <label>步进 <NumberField label="剖面精调步进" value={step} step={0.01}
      change={value => { if (value > 0 && value <= 10) setStep(value) }}/></label>
    {cut.aligned && <button type="button" onClick={() => change({ aligned: false, alignment: undefined })}>解除对齐</button>}
    <FineRow key={cut.id} title="偏移" name="法向偏移" unit="mm" value={cut.offset}
      limit={100} step={step} change={offset => change({ offset })}/>
    <FineRow key={cut.id + ':' + axis} title="倾角" name="倾角" unit="°" disabled={cut.aligned}
      value={cut.angles[axis]} limit={180} step={step} change={changeAngle}>
      <select aria-label="精调旋转轴" value={axis} onChange={event => setAxis(Number(event.currentTarget.value))}>
        {axes.map((name, index) => <option key={name} value={index}>绕 {name}</option>)}
      </select>
    </FineRow>
  </div>
}
