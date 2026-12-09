import { useEffect, useRef, useState } from 'react'
import { cadQuery, errorMessage, sameIdentity } from './api'
import type { CadReference, Point, Preview, Reference } from './api'
import type { Selection } from './modelData'
import type { ModelTool } from './picking'

type Tool = Extract<ModelTool, { mode: 'measure' }>
export type Measurement =
  | { phase: 'first'; points: [Point] }
  | { phase: 'pending'; points: Point[] }
  | { phase: 'distance'; points: [Point, Point]; mm: number }
  | { phase: 'diameter'; points: [Point]; edge: string | number; mm: number; radius: number; closed: boolean }
  | { phase: 'error'; detail: string }

type Anchor = Selection & { point: Point }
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
  return preview.cad_identity && api.preview_id === preview.id && sameIdentity(preview.cad_identity, cad) &&
    api.kind === cad.kind && api.entity_id === `${cad.part_id}/${cad.element_id}`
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
    stop(id)
    if (!hit?.point || hit.reference.kind === 'part' || hit.reference.preview_id !== preview.id ||
        !preview.geometry_refs.some(ref => ref.kind === hit.reference.kind && ref.entity_id === hit.reference.entity_id)) {
      // An empty click leaves a first distance anchor available for the next valid pick.
      if (isDiameter || !first.current.has(id)) {
        setPicks(previous => ({ ...previous, [id]: undefined }))
        show(id, { phase: 'error', detail: isDiameter ? '请选择可见 CAD 圆边' : '请选择可见 CAD 几何上的位置' })
      }
      return
    }
    const anchor: Anchor = { ...hit, point: hit.point }
    setPicks(previous => ({ ...previous, [id]: anchor }))
    const previous = first.current.get(id)
    if (!isDiameter && previous?.reference.preview_id !== preview.id) {
      first.current.set(id, anchor)
      show(id, { phase: 'first', points: [anchor.point] })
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
            phase: 'diameter', points: [anchor.point], edge: anchor.reference.entity_id,
            mm: result.diameter_mm, radius: result.radius_mm, closed: result.closed,
          })
        } else {
          setPicks(previous => ({ ...previous, [id]: undefined }))
          show(id, { phase: 'error', detail: '该边没有可确认的圆径' })
        }
      } else if (previous) {
        const anchors = [previous, anchor]
        show(id, { phase: 'pending', points: [previous.point, anchor.point] })
        const result = await cadQuery<DistanceReply>(preview, 'cad-distance-measurement/v1', {
          operation: 'measure_distance',
          points: anchors.map(({ reference, point }) => ({ reference, point_mm: point, max_distance_mm: toleranceMm })),
        }, signal)
        if (signal.aborted) return
        if (!result.points.every((point, index) => sameReference(preview, anchors[index].reference, point.reference))) {
          throw new Error('CAD 吸附位置与请求的引用不一致')
        }
        show(id, { phase: 'distance', points: [result.points[0].point_mm, result.points[1].point_mm], mm: result.distance_mm })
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

export function MeasurementReadout({ value }: { value?: Measurement }) {
  if (!value) return null
  const text = value.phase === 'first' ? '请选择第二点'
    : value.phase === 'pending' ? '正在读取精确 CAD 测量…'
    : value.phase === 'error' ? value.detail
    : value.phase === 'distance' ? `距离 ${value.mm.toFixed(2)} mm`
    : `${value.closed ? '圆径' : '开弧'} Ø${value.mm.toFixed(2)} mm · R${value.radius.toFixed(2)} mm`
  return <output className="measurement-readout" aria-label="测量读数" data-phase={value.phase}
    data-reference={value.phase === 'diameter' ? value.edge : undefined}>{text}</output>
}
