// Run with Node 24 after installing web dependencies. Exercise the production math.
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createCut, normalThroughLine, planeBasis } from '../src/review/cutPlanes.ts'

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

test('reject coincident, collinear, within-tolerance or invalid picks', () => {
  const p = [0, 0, 6]
  for (const q of [p, [0, 0, -4], [1e-7, 0, 0], [1e-6, 0, 6], [NaN, 1, 0]]) {
    assert.equal(normalThroughLine(p, [0, 0, 5], q), undefined)
  }
  assert.equal(normalThroughLine(p, [0, 0, 0], [1, 0, 0]), undefined)
  verify(p, [0, 0, 1], [2e-6, 0, 6])
})
