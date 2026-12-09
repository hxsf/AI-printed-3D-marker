import { useEffect, useState } from 'react'
import { cadQuery, RequestError } from './api'
import type { CadReference, Point, Preview, Reference } from './api'
import { planeBasis } from './cutPlanes'
import type { CutPlane, PlaneBasis } from './cutPlanes'

export interface ExactSection {
  schema: 'cad-plane-section/v1'
  section_id: string
  revision: number
  plane: PlaneBasis
  status: 'intersected' | 'coincident' | 'empty' | 'contact'
  edges: { display_polyline_uv_mm: [number, number][] }[]
  isolated_points_mm: Point[]
  coincident_faces: CadReference[]
}

export interface EdgeLoop {
  loop_id: string
  edge_references: CadReference[]
  face_boundaries: { face_reference: CadReference; role: string }[]
}

export interface LoopsResult {
  schema: 'cad-edge-loops/v1'
  status: 'resolved' | 'ambiguous' | 'not_found'
  candidates: EdgeLoop[]
}

export interface DirectionResult {
  schema: 'cad-pick-direction/v1'
  status: 'resolved'
  direction_kind: 'face_normal' | 'edge_tangent'
  point_mm: Point
  direction: Point
}

export function pickDirection(preview: Preview, reference: Reference, point: Point, signal: AbortSignal) {
  return cadQuery<DirectionResult>(preview, 'cad-pick-direction/v1',
    { operation: 'pick_direction', reference, point_mm: point, max_distance_mm: 0.15 }, signal)
}

export function edgeLoops(preview: Preview, edge: Reference, signal: AbortSignal) {
  return cadQuery<LoopsResult>(preview, 'cad-edge-loops/v1', { operation: 'edge_loops', edge }, signal)
}

type QueryState =
  | { phase: 'pending' }
  | { phase: 'ready'; result: ExactSection }
  | { phase: 'timeout' | 'error'; detail: string }

export function useExactSection(preview: Preview, cut: CutPlane) {
  const [retryCount, setRetryCount] = useState(0)
  const key = `${preview.id}/${cut.id}/${cut.revision}/${retryCount}`
  const [answer, setAnswer] = useState<{ key: string; state: QueryState }>()
  const { origin, normal } = planeBasis(cut)

  useEffect(() => {
    const controller = new AbortController()
    const query = async () => {
      try {
        const result = await cadQuery<ExactSection>(preview, 'cad-plane-section/v1', {
          operation: 'section', section_id: cut.id, revision: cut.revision, origin_mm: origin, normal,
        }, controller.signal)
        if (controller.signal.aborted) return
        if (result.section_id !== cut.id || result.revision !== cut.revision ||
            result.plane.origin.some((value, index) => Math.abs(value - origin[index]) > 1e-8) ||
            result.plane.normal.some((value, index) => Math.abs(value - normal[index]) > 1e-8)) {
          throw new RequestError('invalid_reference', '返回的剖面与当前切面或修订不一致')
        }
        setAnswer({ key, state: { phase: 'ready', result } })
      } catch (error) {
        if (controller.signal.aborted) return
        const timeout = error instanceof RequestError && error.code === 'cad_timeout'
        const detail = error instanceof Error ? error.message : 'CAD 剖切失败'
        setAnswer({ key, state: { phase: timeout ? 'timeout' : 'error', detail } })
      }
    }
    const timer = window.setTimeout(query, 270)
    return () => { clearTimeout(timer); controller.abort() }
  }, [key, preview, cut.id, cut.revision, ...origin, ...normal])

  const state: QueryState = answer?.key === key ? answer.state : { phase: 'pending' }
  return { state, retry: () => setRetryCount(value => value + 1) }
}
