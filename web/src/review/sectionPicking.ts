import type { Point } from './api'
import type { ExactSection } from './cadReview'
import type { PlaneBasis } from './cutPlanes'
import type { Measurement } from './measurement'
import { closestFraction, edgeTolerance, pointDistance, pointTolerance } from './picking'
import type { ModelTool, PickKind, XY } from './picking'
import { toModel } from './sectionDrawing'
import type { SectionDrawing } from './sectionDrawing'

type Edge = ExactSection['edges'][number]
export interface SectionPick {
  point: Point
  kind: 'vertex' | 'edge'
  edge?: Edge
  endpoint?: 'start' | 'end'
  exactPoint: boolean
}
export interface SectionInteraction {
  key: string
  selection?: SectionPick
  measurementPick?: SectionPick
  measurementPicks?: SectionPick[]
  measurement?: Measurement
}

export function pickSection({
  section, drawing, display, matrix, cursor, kind, measuring, marking,
}: {
  section: ExactSection; drawing: SectionDrawing; display: PlaneBasis; matrix: DOMMatrix;
  cursor: XY; kind: PickKind; measuring: boolean; marking: boolean;
}): SectionPick | undefined {
  const screen = ([x, y]: XY): XY => [
    matrix.a * x + matrix.c * y + matrix.e, matrix.b * x + matrix.d * y + matrix.f,
  ]
  const offset = ([x, y]: XY) => Math.hypot(x - cursor[0], y - cursor[1])
  const at = (point: Point, edge?: Edge, endpoint?: SectionPick['endpoint']) => ({
    point, kind: 'vertex' as const, edge, endpoint, exactPoint: true, distance: offset(screen(drawing.project(point))),
  })
  if (kind !== 'edge') {
    const vertices = section.edges.flatMap(edge => edge.closed ? [] : [
      at(edge.start_mm, edge, 'start'), at(edge.end_mm, edge, 'end'),
    ])
    if (!marking) vertices.push(...section.isolated_points_mm.map(point => at(point)))
    const closest = vertices.sort((a, b) => a.distance - b.distance)[0]
    if (closest && closest.distance <= pointTolerance) return closest
    if (kind === 'point') return
  }

  const edges = section.edges.flatMap((edge, index) => {
    const path = drawing.paths[index]
    const pixels = path.map(screen)
    let closest = edgeTolerance
    let position: XY | undefined
    for (let i = 1; i < pixels.length; i += 1) {
      const [ax, ay] = pixels[i - 1]
      const [bx, by] = pixels[i]
      const t = closestFraction(cursor, pixels[i - 1], pixels[i])
      const distance = offset([ax + t * (bx - ax), ay + t * (by - ay)])
      if (distance > closest) continue
      closest = distance
      const [u, v] = path[i - 1]
      position = [u + t * (path[i][0] - u), v + t * (path[i][1] - v)]
    }
    return position ? [{ edge, position, distance: closest }] : []
  }).sort((a, b) => a.distance - b.distance)
  const best = edges[0]
  if (!best || (edges[1] && edges[1].distance - best.distance < 0.15)) return
  const { edge, position: [u, v] } = best
  let point = toModel(u, -v, display)
  const round = edge.geometry_type === 'CIRCLE' && edge.centre_mm && edge.radius_mm
  if (round && edge.centre_mm && edge.radius_mm) {
    const centre = edge.centre_mm
    const length = pointDistance(point, centre)
    if (length > 0) point = point.map((value, i) => centre[i] + (value - centre[i]) * edge.radius_mm! / length) as Point
  }
  const exactPoint = edge.geometry_type === 'LINE' || Boolean(round)
  if (measuring && !exactPoint) return
  return { point, edge, kind: 'edge' as const, exactPoint }
}

export function measureSection(tool: Extract<ModelTool, { mode: 'measure' }>,
  pick?: SectionPick, previous?: Measurement): Measurement {
  if (tool.method === 'diameter') {
    const edge = pick?.edge
    if (edge?.geometry_type === 'CIRCLE' && edge.radius_mm && pick) return {
      phase: 'diameter', points: [pick.point], mm: edge.radius_mm * 2, radius: edge.radius_mm,
      closed: edge.closed, edge: edge.brep_edge_ordinal,
    }
    return { phase: 'error', detail: '请选择剖面中的真实圆边；直线和椭圆没有圆径' }
  }
  if (!pick?.exactPoint) return previous?.phase === 'first' ? previous
    : { phase: 'error', detail: '请选择剖面端点、直线或圆弧上的位置' }
  if (previous?.phase !== 'first') return { phase: 'first', points: [pick.point] }
  return { phase: 'distance', points: [previous.points[0], pick.point], mm: pointDistance(previous.points[0], pick.point) }
}
