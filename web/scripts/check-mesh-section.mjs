// node --test scripts/check-mesh-section.mjs (Node 24)
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { BoxGeometry, BufferGeometry, CylinderGeometry, Float32BufferAttribute, Group, Mesh } from 'three'
import { packSectionMesh, meshSection } from '../src/review/meshSection.ts'
import { adjustCut, createCut, planeBasis } from '../src/review/cutPlanes.ts'

const xy = planeBasis(createCut('plate', 1, [0, 0, 0], [0, 0, 1]))
function face(geometry, id = 'part') {
  const mesh = new Mesh(geometry)
  mesh.userData.cad_reference = { part_id: id }
  return mesh
}
function triangle(points, id) {
  const vertices = points.flatMap(([x, y, z]) => [x / 1000, z / 1000, -y / 1000])
  return face(new BufferGeometry().setAttribute('position', new Float32BufferAttribute(vertices, 3)), id)
}
function close(actual, expected) {
  assert.ok(Math.abs(actual - expected) < 1e-5, [actual, expected])
}

test('indexed instances keep assembly placement, ignore duplicate nodes and later display transforms', () => {
  const shape = new BoxGeometry(0.006, 0.004, 0.002)
  const a = face(shape, 'a'), b = face(shape, 'b')
  const group = new Group()
  group.add(a)
  group.rotation.y = Math.PI / 2
  group.position.set(0.010, 0, -0.005)
  b.position.x = -0.008
  const mesh = packSectionMesh([a, a, b])
  group.position.x = 2
  a.visible = false
  const result = meshSection(mesh, xy)
  assert.equal(result.count, 16)
  close(result.minX, -11)
  close(result.maxX, 11)
  close(result.minY, -8)
  close(result.maxY, 1)
  assert.equal(result.path.split('M').length - 1, 16)
  assert.doesNotMatch(result.path, /[AZ]/i)
  assert.equal(meshSection(mesh, { ...xy, origin: [0, 0, 4] }), null)
})

test('one vertex on plane and opposite signs produce the correct projected stroke', () => {
  const mesh = packSectionMesh([triangle([[2, 4, 0], [1, 1, 1], [5, 1, -1]])])
  const result = meshSection(mesh, { ...xy, origin: [1, 2, 0] })
  close(result.minX, 1)
  close(result.maxX, 2)
  close(result.minY, -2)
  close(result.maxY, 1)
  assert.equal(result.count, 1)
})

test('coplanar, point and edge contacts are not fabricated contours; shared edges are local to one part', () => {
  const base = [[0, 0, 0], [0, 1, 0]]
  const up = triangle([...base, [1, 1, 1]])
  const down = triangle([...base.toReversed(), [1, 1, -1]])
  const other = triangle([...base, [1, 1, -1]], 'other')
  const touch = triangle([base[0], [1, 0, 1], [1, 1, 1]])
  const flat = triangle([...base, [1, 1, 0]])
  assert.equal(meshSection(packSectionMesh([up, other, touch, flat]), xy), null)
  assert.equal(meshSection(packSectionMesh([up, down, flat]), xy).count, 1)
})

test('a 0.4 mm bore stays faceted and changes with plane pose, without CAD references', () => {
  const mesh = packSectionMesh([face(new CylinderGeometry(0.0002, 0.0002, 0.006, 32, 1, true))])
  const result = meshSection(mesh, xy)
  close(result.maxX - result.minX, 0.4)
  assert.equal(result.count, 64)
  assert.deepEqual(Object.keys(result).sort(), ['count', 'maxX', 'maxY', 'minX', 'minY', 'path'])
  const cut = createCut('plate', 1, [0, 0, 0], [0, 0, 1])
  const tilt = planeBasis(adjustCut(cut, { angles: [0, 45, 0] }))
  const tilted = meshSection(mesh, tilt)
  close(tilted.maxX - tilted.minX, 0.4 * Math.SQRT2)
  assert.notEqual(tilted.path, result.path)
})

test('malformed data rejects packing instead of emitting invalid coordinates', () => {
  assert.throws(() => packSectionMesh([triangle([[1, 0, 0]])]), /不完整/)
  assert.throws(() => packSectionMesh([triangle([[NaN, 0, 0], [1, 0, 1], [1, 1, 1]])]), /无效/)
})
