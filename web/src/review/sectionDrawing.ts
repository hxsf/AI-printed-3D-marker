import type { Point, Section } from './api'

export interface SectionViewState { x: number; y: number; zoom: number; flipped: boolean }
export const sectionHome: SectionViewState = { x: 0, y: 0, zoom: 1, flipped: false }

function dot(a: Point, b: Point) {
  return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]
}

export function sectionDrawing(section: Section) {
  if (section.edges.some(edge => edge.geometry_type !== 'LINE')) return null
  const project = (point: Point): [number, number] => {
    const relative = point.map((v, index) => v - section.plane.origin[index]) as Point
    return [dot(relative, section.plane.horizontal_axis), -dot(relative, section.plane.vertical_axis)]
  }
  const lines = section.edges.map(edge => [project(edge.start_mm), project(edge.end_mm)] as const)
  const xs = lines.flat().map(([x]) => x)
  const ys = lines.flat().map(([, y]) => y)
  const minX = Math.min(...xs)
  const maxX = Math.max(...xs)
  const minY = Math.min(...ys)
  const maxY = Math.max(...ys)
  const same = (a: number[], b: number[]) => Math.hypot(a[0] - b[0], a[1] - b[1]) < 0.000001
  // Hatch closed components only. All exported segments remain visible.
  const remaining = [...lines]
  const loops: string[] = []
  while (remaining.length) {
    const [start, end] = remaining.pop()!
    const points = [start, end]
    while (!same(points[0], points[points.length - 1])) {
      const tail = points[points.length - 1]
      const next = remaining.findIndex(([a, b]) => same(a, tail) || same(b, tail))
      if (next < 0) break
      const [[a, b]] = remaining.splice(next, 1)
      points.push(same(a, tail) ? b : a)
    }
    if (points.length > 3 && same(points[0], points[points.length - 1])) {
      loops.push(`M ${points.map(point => point.join(' ')).join(' L ')} Z`)
    }
  }
  return { lines, loops, minX, maxX, minY, maxY }
}

export function sectionWindow(drawing: NonNullable<ReturnType<typeof sectionDrawing>>) {
  const { minX, maxX, minY } = drawing
  const width = Math.max(maxX - minX, 10)
  const middle = (maxX + minX) / 2
  return { width, middle, x: middle - width * 0.63, y: minY - width * 0.28, w: width * 1.26, h: width * 0.65 }
}

export function sectionFrame(section: Section, view: SectionViewState, aspect: number): Point[] | null {
  const drawing = sectionDrawing(section)
  if (!drawing?.lines.length) return null
  const { x, y, w, h, middle } = sectionWindow(drawing)
  const width = Math.max(w, h * aspect)
  const height = Math.max(h, w / aspect)
  const left = x + (w - width) / 2
  const top = y + (h - height) / 2
  const { origin, horizontal_axis, vertical_axis } = section.plane
  return [[left, top], [left + width, top], [left + width, top + height], [left, top + height]].map(([x, y]) => {
    const u = middle + (x - view.x - middle) / (view.zoom * (view.flipped ? -1 : 1))
    const v = -(y - view.y) / view.zoom
    return origin.map((value, i) => value + u * horizontal_axis[i] + v * vertical_axis[i]) as Point
  })
}
