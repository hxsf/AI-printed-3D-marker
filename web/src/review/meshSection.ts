import { Vector3 } from 'three'
import type { Mesh } from 'three'
import type { PlaneBasis } from './cutPlanes'

// The verified solid scene is in metres, Y up. Keep one snapshot per preview,
// before visibility, explosion or any other viewport-only transform.
export function packSectionMesh(faces: readonly Mesh[]) {
  const parts = new Map<string, Mesh[]>()
  for (const face of new Set(faces)) {
    const id = face.userData.cad_reference.part_id
    if (!parts.has(id)) parts.set(id, [])
    parts.get(id)!.push(face)
  }
  const point = new Vector3()
  const count = ({ geometry }: Mesh) => geometry.index?.count ?? geometry.getAttribute('position').count
  return [...parts.values()].map(group => {
    const vertices = new Float64Array(group.reduce((n, face) => n + 3 * count(face), 0))
    let offset = 0, scale = 1
    for (const face of group) {
      face.updateWorldMatrix(true, false)
      const positions = face.geometry.getAttribute('position')
      const index = face.geometry.index
      const size = count(face)
      if (size % 3) throw new Error('GLB 三角网格不完整')
      for (let i = 0; i < size; ++i) {
        point.fromBufferAttribute(positions, index ? index.getX(i) : i).applyMatrix4(face.matrixWorld)
        vertices[offset++] = 1000 * point.x
        vertices[offset++] = -1000 * point.z
        vertices[offset++] = 1000 * point.y
        scale = Math.max(scale, 1000 * Math.abs(point.x), 1000 * Math.abs(point.y), 1000 * Math.abs(point.z))
      }
    }
    if (!Number.isFinite(scale)) throw new Error('GLB 网格坐标无效')
    // Allow for float32 storage of the original positions, not CAD modelling tolerance.
    return { vertices, epsilon: scale * 1e-7 }
  })
}

export type SectionMesh = ReturnType<typeof packSectionMesh>

// Display-only independent strokes. No contour closing, curve inference, hit
// targets, material fill or CAD identifiers can be derived from this result.
export function meshSection(parts: SectionMesh, plane: PlaneBasis) {
  const origin = new Vector3(...plane.origin)
  const normal = new Vector3(...plane.normal)
  const horizontal = new Vector3(...plane.horizontal_axis)
  const vertical = new Vector3(...plane.vertical_axis).negate()
  const a = new Vector3(), b = new Vector3(), c = new Vector3()
  const start = new Vector3(), end = new Vector3()
  let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity
  const strokes: string[] = []
  const coordinate = (point: Vector3) => {
    const x = point.dot(horizontal), y = point.dot(vertical)
    minX = Math.min(minX, x); maxX = Math.max(maxX, x)
    minY = Math.min(minY, y); maxY = Math.max(maxY, y)
    return Math.round(x * 1e5) / 1e5 + ',' + Math.round(y * 1e5) / 1e5
  }
  const stroke = (p: Vector3, q: Vector3, epsilon: number) => {
    if (p.distanceToSquared(q) > epsilon * epsilon) strokes.push('M' + coordinate(p) + 'L' + coordinate(q))
  }
  for (const { vertices, epsilon } of parts) {
    const sides = new Map<string, number>()
    const distance = (v: Vector3) => {
      const d = v.dot(normal)
      return Math.abs(d) <= epsilon ? 0 : d
    }
    // Only show a shared edge in the plane if triangles of this same part
    // approach it from opposite sides. Ignore tangencies and coplanar facets.
    const shared = (p: Vector3, q: Vector3, side: number) => {
      const x = p.toArray().join(','), y = q.toArray().join(',')
      const key = x < y ? x + '/' + y : y + '/' + x
      const previous = sides.get(key)
      if (previous === undefined) sides.set(key, side)
      else if (previous * side < 0) {
        stroke(p, q, epsilon)
        sides.set(key, 0)
      }
    }
    const cross = (p: Vector3, q: Vector3, r: Vector3, dp: number, dq: number, dr: number) => {
      start.lerpVectors(p, q, dp / (dp - dq))
      end.lerpVectors(p, r, dp / (dp - dr))
      stroke(start, end, epsilon)
    }
    for (let i = 0; i < vertices.length; i += 9) {
      const da = distance(a.fromArray(vertices, i).sub(origin))
      const db = distance(b.fromArray(vertices, i + 3).sub(origin))
      const dc = distance(c.fromArray(vertices, i + 6).sub(origin))
      if (da * db < 0) {
        if (da * dc < 0) cross(a, b, c, da, db, dc)
        else cross(b, a, c, db, da, dc)
      } else if (da * dc < 0 || db * dc < 0) cross(c, a, b, dc, da, db)
      else if (!da && !db && dc) shared(a, b, dc)
      else if (!db && !dc && da) shared(b, c, da)
      else if (!dc && !da && db) shared(c, a, db)
    }
  }
  return strokes.length ? { path: strokes.join(''), count: strokes.length, minX, minY, maxX, maxY } : null
}
