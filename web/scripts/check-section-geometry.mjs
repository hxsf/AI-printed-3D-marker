// Run with Node 24 after installing web dependencies. Exercise the production math.
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { adjustCut, createCut, cutRotation, normalThroughLine, planeBasis } from '../src/review/cutPlanes.ts'

function verify(p, v, q) {
  const n = normalThroughLine(p, v, q)
  const { origin, normal } = planeBasis(createCut('sample', 0, p, n))
  assert.ok(Math.abs(Math.hypot(...normal) - 1) < 1e-12)
  for (const point of [p, q, p.map((value, i) => value + v[i] * 10)]) {
    const distance = normal.reduce((sum, value, i) => sum + value * (point[i] - origin[i]), 0)
    assert.ok(Math.abs(distance) < 1e-9)
  }
  return normal
}

test('a line normal to XY and another point on XY define a vertical section', () => {
  const n = verify([10, 10, 6], [0, 0, 1], [-10, 10, 6])
  assert.deepEqual(n, [0, -1, 0])
})

test('non-unit oblique line, with q off the picked tangent plane', () => {
  verify([-1, 10, 6], [3, -2, 4], [2, 10, 1])
})

test('cut rotation offers only axes that turn the plane and keeps its default through a drag', () => {
  for (const [normal, angles, expected] of [
    [[0, -1, 0], [0, 0, 0], 0],
    [[0, 0, 1], [0, 0, 0], 1],
    [[1, 0, 0], [0, 0, 0], 1],
    [[1, 0, 0], [15, 30, 90], 0],
    [[0, 0, 1], [30, 90, 15], 1],
    [[0.04, -1, 0], [0, 0, 0], 0],
  ]) {
    const cut = adjustCut(createCut('sample', 0, [14, 10, 6], normal), { angles })
    const { axis, enabled } = cutRotation(cut)
    assert.equal(axis, expected)
    for (let i = 0; i < 3; i++) {
      const next = adjustCut(cut, { angles: angles.with(i, angles[i] + 0.01) })
      assert.equal(enabled[i], next.revision > cut.revision)
      assert.equal(cutRotation(cut, i).axis, enabled[i] ? i : axis)
      if (i === axis) assert.equal(cutRotation(next).axis, axis)
    }
  }
})

test('reject coincident, collinear, within-tolerance or invalid picks', () => {
  const p = [0, 0, 6]
  for (const q of [p, [0, 0, -4], [1e-7, 0, 0], [1e-6, 0, 6], [NaN, 1, 0]]) {
    assert.equal(normalThroughLine(p, [0, 0, 5], q), undefined)
  }
  assert.equal(normalThroughLine(p, [0, 0, 0], [1, 0, 0]), undefined)
  verify(p, [0, 0, 1], [2e-6, 0, 6])
})
