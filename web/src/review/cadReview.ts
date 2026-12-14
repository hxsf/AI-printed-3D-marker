import { useEffect, useState } from 'react'
import { cadQuery, RequestError, sameIdentity } from './api'
import type { CadIdentity, CadReference, Point, Preview, Reference } from './api'
import { planeBasis } from './cutPlanes'
import type { CutPlane, PlaneBasis } from './cutPlanes'
import type { ComparisonBinding, DiffHighlight } from './geometricDiff'

export interface ExactSection {
  schema: 'cad-plane-section/v1'
  identity: CadIdentity
  section_id: string
  revision: number
  plane: PlaneBasis
  status: 'intersected' | 'coincident' | 'empty' | 'contact'
  brep: { sha256: string } | null
  edges: { brep_edge_ordinal: number; display_polyline_uv_mm: [number, number][];
    geometry_type: string; start_mm: Point; end_mm: Point; length_mm: number;
    closed: boolean; centre_mm?: Point; radius_mm?: number }[]
  isolated_points_mm: Point[]
  coincident_faces: CadReference[]
  comparison?: ComparisonBinding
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

export function useExactSection(preview: Preview, cut: CutPlane, enabled = true) {
  return useSectionQuery(preview, cut.id, cut.revision, planeBasis(cut), undefined, enabled)
}

export function useComparisonSection(highlight: DiffHighlight, cut: CutPlane) {
  return useSectionQuery(highlight.pair.candidate, cut.id, cut.revision, planeBasis(cut),
    undefined, Boolean(highlight.comparison), highlight.comparison)
}

export function useSectionQuery(preview: Preview, id: string, revision: number, plane: PlaneBasis,
  expectedHash?: string, enabled = true, comparison?: ComparisonBinding) {
  const [retryCount, setRetryCount] = useState(0)
  const { origin, normal } = plane
  const key = JSON.stringify([preview.session_id, preview.id, preview.cad_identity, preview.snapshot?.manifest_sha256,
    id, revision, retryCount, expectedHash, enabled,
    origin, normal, comparison])
  const [answer, setAnswer] = useState<{ key: string; state: QueryState }>()

  useEffect(() => {
    if (!enabled) return
    const controller = new AbortController()
    const query = async () => {
      try {
        const result = await cadQuery<ExactSection>(preview, 'cad-plane-section/v1', {
          operation: comparison ? 'comparison_section' : 'section',
          ...(comparison && { comparison_id: comparison.comparison_id, part_id: comparison.part_id, side: comparison.side }),
          section_id: id, revision, origin_mm: origin, normal,
        }, controller.signal)
        if (controller.signal.aborted) return
        if (result.section_id !== id || result.revision !== revision ||
            (expectedHash && result.brep?.sha256 !== expectedHash) ||
            result.plane.origin.some((value, index) => Math.abs(value - origin[index]) > 1e-8) ||
            result.plane.normal.some((value, index) => Math.abs(value - normal[index]) > 1e-8)) {
          throw new RequestError('invalid_reference', '返回的剖面与当前切面或修订不一致')
        }
        if (comparison && !sameComparison(comparison, result.comparison)) {
          throw new RequestError('invalid_reference', '返回的差异剖面与当前归档区域不一致')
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
  }, [key, preview, id, revision, expectedHash, enabled, comparison, ...origin, ...normal])

  const state: QueryState = answer?.key === key ? answer.state : { phase: 'pending' }
  return { state, retry: () => setRetryCount(value => value + 1) }
}

function sameComparison(expected: ComparisonBinding, actual?: ComparisonBinding) {
  return actual && actual.comparison_id === expected.comparison_id &&
    actual.report_sha256 === expected.report_sha256 && actual.region_sha256 === expected.region_sha256 &&
    actual.part_id === expected.part_id && actual.side === expected.side &&
    actual.before && actual.after && sameIdentity(expected.before, actual.before) && sameIdentity(expected.after, actual.after)
}
