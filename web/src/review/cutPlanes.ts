import { Euler, Quaternion, Vector3 } from 'three'
import type { Point, Reference } from './api'

export type PlanePreset = 'XY' | 'XZ' | 'YZ'
export type CutMode = 'auto' | 'surface' | 'normal-face' | 'normal-edge' | 'drag' | 'coordinates' | 'align'
export interface PlaneBasis {
  origin: Point
  normal: Point
  horizontal_axis: Point
  vertical_axis: Point
}

export interface CutPlane {
  id: string
  previewId: string
  name: string
  color: string
  visible: boolean
  revision: number
  anchor: Point
  baseNormal: Point
  angles: Point
  offset: number
  horizontal: Point
  aligned?: boolean
  verticalMeasure?: { xMm: number; topMm: number; label: string }
  source?: { reference: Reference; point: Point }
  alignment?: { reference: Reference; relation: 'parallel' | 'perpendicular' }
}

export const presets: Record<PlanePreset, Point> = { XY: [0, 0, 1], XZ: [0, -1, 0], YZ: [1, 0, 0] }
const colors = ['--section-accent', '--section-secondary', '--section-tertiary', '--section-quaternary']
const vector = (point: Point) => new Vector3(...point)
const radians = Math.PI / 180

// CAD lengths are in mm. With v normalized the cross product measures q's
// perpendicular distance from the picked line, independent of v's magnitude.
export function normalThroughLine(p: Point, v: Point, q: Point): Point | undefined {
  if (![...p, ...v, ...q].every(Number.isFinite)) return
  const delta = vector(q).sub(vector(p))
  const normal = vector(v).normalize().cross(delta)
  if (normal.length() <= Math.max(1e-6, delta.length() * 1e-10)) return
  return normal.normalize().toArray()
}

export function cutNormal(cut: CutPlane): Point {
  const [x, y, z] = cut.angles
  return vector(cut.baseNormal).applyEuler(new Euler(x * radians, y * radians, z * radians)).normalize().toArray()
}

export function cutRotation(cut: CutPlane, requested?: number) {
  // XYZ Euler angles act on the normal in Z, Y, X order. Check each axis
  // against its input vector, not just the final (already rotated) normal.
  const [, y, z] = cut.angles
  const beforeZ = vector(cut.baseNormal)
  const beforeY = beforeZ.clone().applyEuler(new Euler(0, 0, z * radians))
  const beforeX = beforeY.clone().applyEuler(new Euler(0, y * radians, 0))
  const enabled = [
    Math.hypot(beforeX.y, beforeX.z),
    Math.hypot(beforeY.x, beforeY.z),
    Math.hypot(beforeZ.x, beforeZ.y),
  ].map(length => length > 1e-6)
  // Either default tilts by at least 1/√2 of the input angle locally.
  // Neither X nor Y changes the choice partway through a drag.
  const fallback = Math.abs(beforeY.y) > Math.SQRT1_2 ? 0 : 1
  return { axis: requested !== undefined && enabled[requested] ? requested : fallback, enabled, requested }
}

export function planeBasis(cut: CutPlane): PlaneBasis {
  const normal = vector(cutNormal(cut))
  return {
    origin: vector(cut.anchor).addScaledVector(normal, cut.offset).toArray(),
    normal: normal.toArray(),
    horizontal_axis: cut.horizontal,
    vertical_axis: normal.cross(vector(cut.horizontal)).normalize().toArray(),
  }
}

export function createCut(previewId: string, serial: number, anchor: Point, normal: Point): CutPlane {
  const n = vector(normal).normalize()
  const right = Math.abs(n.x) < 0.9 ? new Vector3(1, 0, 0) : new Vector3(0, 1, 0)
  return {
    id: crypto.randomUUID(), previewId, name: `切面 ${serial + 1}`, color: colors[serial % colors.length],
    visible: true, revision: 0, anchor, baseNormal: n.toArray(), angles: [0, 0, 0], offset: 0,
    horizontal: right.addScaledVector(n, -right.dot(n)).normalize().toArray(),
  }
}

export function adjustCut(cut: CutPlane, patch: Partial<Pick<CutPlane, 'anchor' | 'baseNormal' | 'angles' | 'offset' | 'aligned' | 'source' | 'alignment'>>) {
  const next = { ...cut, ...patch }
  const before = planeBasis(cut)
  const normal = vector(cutNormal(next))
  const origin = vector(next.anchor).addScaledVector(normal, next.offset)
  if (origin.distanceToSquared(vector(before.origin)) < 1e-20 && normal.distanceToSquared(vector(before.normal)) < 1e-20) return next

  // Transport the label's horizontal direction by the physical change in the plane.
  const rotation = new Quaternion().setFromUnitVectors(vector(before.normal), normal)
  const right = vector(cut.horizontal).applyQuaternion(rotation)
  next.horizontal = right.addScaledVector(normal, -right.dot(normal)).normalize().toArray()
  next.revision += 1
  return next
}

export function alignedNormal(current: Point, direction: Point, kind: 'face' | 'edge', relation: 'parallel' | 'perpendicular') {
  const normal = vector(current)
  const reference = vector(direction).normalize()
  const cosine = normal.dot(reference)
  const along = kind === 'face' ? relation === 'parallel' : relation === 'perpendicular'
  if (along) return Math.abs(cosine) < 1e-9 ? null : reference.multiplyScalar(Math.sign(cosine)).toArray()
  const projected = normal.addScaledVector(reference, -cosine)
  return projected.lengthSq() < 1e-12 ? null : projected.normalize().toArray()
}
