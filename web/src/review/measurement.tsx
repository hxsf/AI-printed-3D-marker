import { useEffect, useRef, useState } from 'react'
import { cadQuery, errorMessage, matchesCadReference } from './api'
import type { CadIdentity, CadReference, Point, Preview, Reference } from './api'
import type { Selection } from './modelData'
import type { ModelTool } from './picking'

type Tool = Extract<ModelTool, { mode: 'measure' }>
export type Measurement = (
  | { phase: 'first'; points: [Point]; elements?: string[] }
  | { phase: 'pending'; points: Point[]; elements?: string[] }
  | { phase: 'gap'; points: [Point, Point]; elements: string[]; mm: number }
  | { phase: 'distance'; points: [Point, Point]; mm: number }
  | { phase: 'diameter'; points: [Point]; edge: string | number; mm: number; radius: number; closed: boolean }
  | { phase: 'error'; detail: string }
) & { references?: Reference[] }

type Anchor = Selection & { point: Point; method: Tool['method'] }
type GapReply = {
  schema: 'cad-element-gap/v1'
  identity: CadIdentity
  status: 'measured'
  units: 'mm'
  references: [CadReference, CadReference]
  points_mm: [Point, Point]
  distance_mm: number
}
type DistanceReply = {
  schema: 'cad-distance-measurement/v1'
  status: 'measured'
  points: [{ reference: CadReference; point_mm: Point }, { reference: CadReference; point_mm: Point }]
  distance_mm: number
}
type CircleReply = { schema: 'cad-circle-measurement/v1'; reference: CadReference } &
  ({ status: 'unsupported' } | { status: 'measured'; diameter_mm: number; radius_mm: number; closed: boolean })

const toleranceMm = 0.15

function sameReference(preview: Preview, api: Reference, cad: CadReference) {
  return matchesCadReference(preview, cad, api)
}

function remove<T>(record: Record<string, T | undefined>, id: string) {
  if (!(id in record)) return record
  const copy = { ...record }
  delete copy[id]
  return copy
}

export function useModelMeasurements() {
  const [results, setResults] = useState<Record<string, Measurement | undefined>>({})
  const [picks, setPicks] = useState<Record<string, Selection | undefined>>({})
  const requests = useRef(new Map<string, AbortController>())
  const first = useRef(new Map<string, Anchor>())

  const show = (id: string, value?: Measurement) => setResults(previous => ({ ...previous, [id]: value }))

  function stop(id: string) {
    const query = requests.current.get(id)
    if (query) {
      query.abort()
      requests.current.delete(id)
      show(id)
    }
  }

  function clear(id: string) {
    stop(id)
    first.current.delete(id)
    setPicks(previous => remove(previous, id))
    setResults(previous => remove(previous, id))
  }

  useEffect(() => {
    const running = requests.current
    return () => { running.forEach(controller => controller.abort()); running.clear() }
  }, [])

  async function pick(id: string, preview: Preview, tool: Tool, hit: Selection | null) {
    const isDiameter = tool.method === 'diameter'
    const gap = tool.method === 'gap'
    stop(id)
    const previous = first.current.get(id)
    if (previous && (previous.method !== tool.method || previous.reference.preview_id !== preview.id)) clear(id)
    if (!hit?.point || hit.reference.kind === 'part' || hit.reference.preview_id !== preview.id ||
        !preview.geometry_refs.some(ref => ref.kind === hit.reference.kind && ref.entity_id === hit.reference.entity_id)) {
      // An empty click leaves a first distance anchor available for the next valid pick.
      if (isDiameter || !first.current.has(id)) {
        setPicks(previous => ({ ...previous, [id]: undefined }))
        show(id, { phase: 'error', detail: isDiameter ? '请选择可见 CAD 圆边'
          : gap ? '请点选面内或边上，避开交点' : '请选择可见 CAD 几何上的位置' })
      }
      return
    }
    const anchor: Anchor = { ...hit, point: hit.point, method: tool.method }
    if (gap && first.current.has(id) && previous?.reference.kind === anchor.reference.kind &&
        previous.reference.entity_id === anchor.reference.entity_id) return
    setPicks(previous => ({ ...previous, [id]: anchor }))
    if (!isDiameter && !first.current.has(id)) {
      first.current.set(id, anchor)
      show(id, { phase: 'first', points: [anchor.point], elements: gap ? [anchor.reference.entity_id] : undefined })
      return
    }
    first.current.delete(id)
    const controller = new AbortController()
    requests.current.set(id, controller)
    const { signal } = controller
    try {
      if (isDiameter) {
        if (anchor.reference.kind !== 'edge') return
        show(id, { phase: 'pending', points: [anchor.point] })
        const result = await cadQuery<CircleReply>(preview, 'cad-circle-measurement/v1',
          { operation: 'measure_circle', edge: anchor.reference }, signal)
        if (signal.aborted) return
        if (!sameReference(preview, anchor.reference, result.reference)) throw new Error('CAD 圆边与请求的引用不一致')
        if (result.status === 'measured') {
          show(id, {
            phase: 'diameter', points: [anchor.point], references: [anchor.reference], edge: anchor.reference.entity_id,
            mm: result.diameter_mm, radius: result.radius_mm, closed: result.closed,
          })
        } else {
          setPicks(previous => ({ ...previous, [id]: undefined }))
          show(id, { phase: 'error', detail: '该边没有可确认的圆径' })
        }
      } else if (gap && previous) {
        // Picks identify whole elements. Only the kernel's nearest points
        // can define this measurement line, never the two mouse positions.
        const references = [previous.reference, anchor.reference]
        const elements = references.map(ref => ref.entity_id)
        show(id, { phase: 'pending', points: [], elements })
        const result = await cadQuery<GapReply>(preview, 'cad-element-gap/v1',
          { operation: 'measure_gap', references }, signal)
        if (signal.aborted) return
        if (!result.identity || result.status !== 'measured' || result.units !== 'mm' ||
            !Number.isFinite(result.distance_mm) || result.distance_mm < 0 ||
            result.references?.length !== 2 || !result.references.every((ref, index) =>
              sameReference(preview, references[index], ref)) ||
            result.points_mm?.length !== 2 || !result.points_mm.every(point =>
              Array.isArray(point) && point.length === 3 && point.every(Number.isFinite))) {
          throw new Error('最短距离与所选版本或面、边不匹配')
        }
        setPicks(picks => ({ ...picks, [id]: { ...anchor, point: result.points_mm[1] } }))
        show(id, { phase: 'gap', points: result.points_mm, mm: result.distance_mm, elements, references })
      } else if (previous) {
        const anchors = [previous, anchor]
        show(id, { phase: 'pending', points: [previous.point, anchor.point] })
        const result = await cadQuery<DistanceReply>(preview, 'cad-distance-measurement/v1', {
          operation: 'measure_distance',
          points: anchors.map(({ reference, point }) => ({ reference, point_mm: point, max_distance_mm: toleranceMm })),
        }, signal)
        if (signal.aborted) return
        if (result.points.length !== 2 || !result.points.every((point, index) =>
            sameReference(preview, anchors[index].reference, point.reference))) {
          throw new Error('CAD 吸附位置与请求的引用不一致')
        }
        show(id, { phase: 'distance', points: [result.points[0].point_mm, result.points[1].point_mm],
          mm: result.distance_mm, references: anchors.map(a => a.reference) })
      }
    } catch (error) {
      if (!signal.aborted) {
        setPicks(previous => ({ ...previous, [id]: undefined }))
        show(id, { phase: 'error', detail: errorMessage(error) })
      }
    } finally {
      if (requests.current.get(id) === controller) requests.current.delete(id)
    }
  }
  return { results, picks, pick, clear, stop }
}

// Keep sub-hundredth clearances visible next to the conversation receipt.
const gapMm = new Intl.NumberFormat('zh-CN', {
  useGrouping: false, minimumFractionDigits: 2, maximumFractionDigits: 6,
})

export function MeasurementReadout({ value, attach }: { value?: Measurement; attach?: (reading: string) => void }) {
  if (!value) return null
  const text = value.phase === 'first' ? value.elements ? '请再选一个不同的面或边，避开交点' : '请选择第二点'
    : value.phase === 'pending' ? '正在读取精确 CAD 测量…'
    : value.phase === 'error' ? value.detail
    : value.phase === 'distance' ? `距离 ${value.mm.toFixed(2)} mm`
    : value.phase === 'gap' ? `最短距离 ${value.mm > 0 && value.mm < 0.000001 ? value.mm.toExponential(3) : gapMm.format(value.mm)} mm` +
      (value.mm === 0 ? ' · 未判断体积干涉' : '')
    : `${value.closed ? '圆径' : '开弧'} Ø${value.mm.toFixed(2)} mm · R${value.radius.toFixed(2)} mm`
  // Keep unrounded values in explicit draft inserts.
  const reading = 'mm' in value && Number.isFinite(value.mm) && value.mm >= 0
    ? (value.phase === 'gap' ? '最短距离' : value.phase === 'distance' ? '两点距离' :
        value.closed ? '圆径' : '开弧直径') + ' ' + value.mm + ' mm'
    : undefined
  return <output className="measurement-readout" aria-label="测量读数" data-phase={value.phase}
    data-reference={value.phase === 'diameter' ? value.edge : undefined}>{text}
    {reading && attach && <button type="button" aria-label="把测量和引用附到对话"
      onClick={() => attach(reading + (value.phase === 'distance' ?
        ' · 端点 XYZ (mm) ' + value.points.map(point => '(' + point.join(', ') + ')').join(' → ') : ''))}>附到对话</button>}
  </output>
}
