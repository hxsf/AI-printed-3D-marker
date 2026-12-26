import type { InkTool } from './ReviewInk'
import type { EntityKind, Point } from './api'

export type Motion = 'auto' | 'orbit' | 'pan' | 'zoom'
export type PickKind = EntityKind | 'auto' | 'point'
export type SnapKind = 'vertex' | 'edge' | 'face' | 'part'
export type ModelTool =
  | { mode: 'move'; motion: Motion }
  | { mode: 'pick' | 'mark'; kind: PickKind }
  | { mode: 'ink'; drawing: InkTool }
  | { mode: 'loop'; kind: 'edge' }
  | { mode: 'measure'; method: 'auto' | 'distance' | 'diameter' | 'gap' }

export const modelDefault: ModelTool = { mode: 'pick', kind: 'face' }
export const sectionDefault: ModelTool = { mode: 'move', motion: 'auto' }

export function pickKind(tool: ModelTool) {
  if (tool.mode === 'move' || tool.mode === 'ink') return
  if (tool.mode === 'measure') return tool.method === 'diameter' ? 'edge' : 'auto'
  return tool.kind
}

export const edgeTolerance = 8
export const pointTolerance = 6
export type XY = [number, number]

export function closestFraction([x, y]: XY, [ax, ay]: XY, [bx, by]: XY) {
  const dx = bx - ax
  const dy = by - ay
  const lengthSquared = dx * dx + dy * dy
  return lengthSquared ? Math.min(1, Math.max(0, ((x - ax) * dx + (y - ay) * dy) / lengthSquared)) : 0
}

export const pointDistance = (a: Point, b: Point) => Math.hypot(a[0] - b[0], a[1] - b[1], a[2] - b[2])

export const snapLabel: Record<SnapKind, string> = {
  vertex: '顶点', edge: '边上落点', face: '面内落点', part: '零件',
}
