import assert from 'node:assert/strict'
import { parseToolpath } from '../src/slice/gcode.ts'

const fixture = `; BambuStudio test
; EXECUTABLE_BLOCK_START
G90
M83
; FEATURE: Custom
G1 X100 Y100 Z0.23 E4
; CHANGE_LAYER
; Z_HEIGHT: 0.23
G1 X10 Y0
; FEATURE: Outer wall
G3 X0 Y10 I-10 J0 E0.5
G1 X70 Y70 E-0.8
G3 Z0.90 I1 J0 P1
G1 X0 Y10 Z0.23
G1 E0.8
; CHANGE_LAYER
; Z_HEIGHT: 0.42
G1 Z0.42
; FEATURE: Support interface
M82
G92 E1
G2 X10 Y0 I0 J-10 E1.5
G1 X30 Y30 E1.5
; FEATURE: Custom
G1 X100 Y100 E9
; EXECUTABLE_BLOCK_END
`

const trace = parseToolpath(fixture)
assert.equal(trace.arcMoves, 2)
assert.deepEqual(trace.layers.map(layer => layer.z), [0.23, 0.42])
assert.equal(trace.layers[0].end.support, 0)
assert.equal(trace.layers[0].end.wall, trace.layers[1].end.wall)
assert.equal(trace.layers[1].end.support, trace.positions.support.length / 3)
assert.equal(trace.positions.fill.length + trace.positions.other.length, 0)

function checkQuarterCircle(vertices, start, end) {
  assert.ok(vertices.length > 12, 'arc has a tessellated interior')
  const near = (actual, expected) => assert.ok(Math.abs(actual - expected) < 0.00001)
  const last = vertices.length - 3
  for (let axis = 0; axis < 3; axis++) {
    near(vertices[axis], start[axis])
    near(vertices[last + axis], end[axis])
  }
  for (let i = 0; i < vertices.length; i += 3) {
    near(Math.hypot(vertices[i], vertices[i + 1]), 10)
    near(vertices[i + 2], start[2])
    assert.ok(vertices[i] >= 0 && vertices[i + 1] >= 0)
  }
}
checkQuarterCircle(trace.positions.wall, [10, 0, 0.23], [0, 10, 0.23])
checkQuarterCircle(trace.positions.support, [0, 10, 0.42], [10, 0, 0.42])
const radiusArc = fixture.replace('I-10 J0 E0.5', 'R10 E0.5')
checkQuarterCircle(parseToolpath(radiusArc).positions.wall, [10, 0, 0.23], [0, 10, 0.23])
assert.throws(() => parseToolpath(fixture.replace('G3 X0', 'G18\nG3 X0')), /仅支持 XY 平面/)
assert.throws(() => parseToolpath(fixture.replace('I-10 J0', 'I-3 J0')), /圆弧端点与圆心不匹配/)
assert.throws(() => parseToolpath(fixture.replace('; EXECUTABLE_BLOCK_END', '')), /缺少完整/)
assert.throws(() => parseToolpath(fixture.replace('; BambuStudio test', '; unsupported')), /仅支持 Bambu Studio/)
console.log('G-code: CW/CCW arc coordinates, travel exclusion, cumulative layer bounds, support and rejection verified.')

function layered(commands) {
  return `; BambuStudio test
; CHANGE_LAYER
; Z_HEIGHT: 0.20
G1 Z0.20
; FEATURE: Outer wall
${commands}
; EXECUTABLE_BLOCK_END
`
}

const travel = parseToolpath(layered(`M83
G1 X1 E1
G1 Z0.40 E0.20
M82
G1 X2 E1.20
G1 X3 E1.40`))
assert.deepEqual([...travel.positions.wall], [
  0, 0, Math.fround(0.2), 1, 0, Math.fround(0.2),
  2, 0, Math.fround(0.4), 3, 0, Math.fround(0.4),
])

const relative = parseToolpath(layered(`G90
M82
G92 E1
G91
G1 X1 E0.2
G90
G1 X2 E1.2
G1 X3 E1.4`))
assert.deepEqual([...relative.positions.wall], [
  0, 0, Math.fround(0.2), 1, 0, Math.fround(0.2),
  2, 0, Math.fround(0.2), 3, 0, Math.fround(0.2),
])

for (const command of ['G2', 'G3']) {
  const fullCircle = parseToolpath(layered(`${command} I1 J0 E0.5`))
  const vertices = fullCircle.positions.wall
  assert.equal(fullCircle.arcMoves, 1)
  assert.ok(vertices.length > 12)
  assert.deepEqual([...vertices.slice(0, 3)], [...vertices.slice(-3)])
}
console.log('G-code: Z-only travel, relative E under G91 and full circles verified.')
