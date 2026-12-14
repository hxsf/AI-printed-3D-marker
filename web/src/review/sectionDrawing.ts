import type { Point, Section } from './api'
import type { ExactSection } from './cadReview'
import type { PlaneBasis } from './cutPlanes'

export interface SectionViewState { x: number; y: number; zoom: number; flipped: boolean; axis?: number; step?: number }
export const sectionHome: SectionViewState = { x: 0, y: 0, zoom: 1, flipped: false }
type UV = [number, number]

function dot(a: Point, b: Point) {
  return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]
}

export function toModel(u: number, v: number, plane: PlaneBasis): Point {
  const { origin, horizontal_axis, vertical_axis } = plane
  return origin.map((value, i) => value + u * horizontal_axis[i] + v * vertical_axis[i]) as Point
}

export function sectionDrawing(section: Section | ExactSection, display: PlaneBasis = section.plane) {
  const project = (point: Point): UV => {
    const relative = point.map((v, index) => v - display.origin[index]) as Point
    return [dot(relative, display.horizontal_axis), -dot(relative, display.vertical_axis)]
  }
  const paths = section.schema === 'cad-plane-section/v1'
    ? section.edges.map(edge => edge.display_polyline_uv_mm.map(([u, v]) => project(toModel(u, v, section.plane))))
    : section.edges.filter(edge => edge.geometry_type === 'LINE').map(edge => [project(edge.start_mm), project(edge.end_mm)])
  const contacts = section.schema === 'cad-plane-section/v1' ? section.isolated_points_mm.map(project) : []
  const points = [...paths.flat(), ...contacts]
  if (!points.length) return null
  const xs = points.map(([x]) => x)
  const ys = points.map(([, y]) => y)
  const minX = Math.min(...xs)
  const maxX = Math.max(...xs)
  const minY = Math.min(...ys)
  const maxY = Math.max(...ys)
  const near = (a: UV, b: UV) => Math.hypot(a[0] - b[0], a[1] - b[1]) < 0.00001
  const tail = (path: UV[]) => path[path.length - 1]
  // Hatch connected display paths only when they close. CAD curves remain individually visible.
  const remaining = paths.filter(path => path.length > 1)
  const loops: string[] = []
  while (remaining.length) {
    const chain = [...remaining.pop()!]
    while (!near(chain[0], tail(chain))) {
      const end = tail(chain)
      const next = remaining.findIndex(path => near(path[0], end) || near(tail(path), end))
      if (next < 0) break
      const [path] = remaining.splice(next, 1)
      const ordered = near(path[0], end) ? path : [...path].reverse()
      chain.push(...ordered.slice(1))
    }
    if (chain.length > 3 && near(chain[0], tail(chain))) {
      loops.push(`M ${chain.map(point => point.join(' ')).join(' L ')} Z`)
    }
  }
  return { paths, loops, contacts, project, minX, maxX, minY, maxY }
}

export type SectionDrawing = NonNullable<ReturnType<typeof sectionDrawing>>

type SectionBounds = Pick<SectionDrawing, 'minX' | 'maxX' | 'minY' | 'maxY'>

export function sectionWindow(drawing: SectionBounds) {
  const { minX, maxX, minY, maxY } = drawing
  const width = Math.max(maxX - minX, 10)
  const middle = (maxX + minX) / 2
  const h = Math.max(width * 0.65, (maxY - minY) * 1.36)
  return { width, middle, x: middle - width * 0.63, y: (minY + maxY - h) / 2, w: width * 1.26, h }
}

export function sectionFrame(drawing: SectionBounds, plane: PlaneBasis, view: SectionViewState, aspect: number): Point[] {
  const { x, y, w, h, middle } = sectionWindow(drawing)
  const width = Math.max(w, h * aspect)
  const height = Math.max(h, w / aspect)
  const left = x + (w - width) / 2
  const top = y + (h - height) / 2
  return [[left, top], [left + width, top], [left + width, top + height], [left, top + height]].map(([x, y]) => {
    const u = middle + (x - view.x - middle) / (view.zoom * (view.flipped ? -1 : 1))
    const v = -(y - view.y) / view.zoom
    return toModel(u, v, plane)
  })
}
