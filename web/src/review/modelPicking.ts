import { LineSegments, Raycaster, Vector2, Vector3 } from 'three'
import type { OrthographicCamera } from 'three'
import type { ModelData, Selection } from './modelData'
import { worldToCad } from './modelData'
import type { CadReference } from './api'
import { edgeTolerance, pointTolerance } from './picking'
import type { PickKind, SnapKind } from './picking'

// Edge and face meshes are tessellated independently. Use a fixed CAD-space depth tolerance,
// independent of zoom, when comparing a curve sample with the visible solid.
const depthTolerance = 0.00006
const depthTie = 0.000001

type Candidate = { object: LineSegments; point: Vector3; screen: Vector3; offset: number; depth: number; snap: 'edge' | 'vertex' }

export function createModelPicker(data: ModelData, camera: OrthographicCamera) {
  const ray = new Raycaster()
  const visibility = new Raycaster()
  // A straight indexed CAD edge has two geometric endpoints. Curved GLB samples provide
  // display locations only, including coincident endpoints for closed seams.
  const vertices = data.edges.flatMap(object => {
    const cad = object.userData.cad_reference as CadReference
    if (data.edgeTypes.get(`${cad.part_id}/${cad.element_id}`) !== 'LINE') return []
    const attr = object.geometry.attributes.position
    if (attr.count !== 2) return []
    return [0, 1].map(index => ({
      object, point: object.localToWorld(new Vector3().fromBufferAttribute(attr, index)),
    }))
  })

  function pick(ndc: Vector2, width: number, height: number, kind?: PickKind | 'element', referenceOnly = false) {
    camera.updateMatrixWorld()
    ray.setFromCamera(ndc, camera)
    const faces = data.faces.filter(face => face.visible)
    const face = ray.intersectObjects(faces, false)[0]
    if (referenceOnly) {
      const cad = face?.object.userData.cad_reference as CadReference | undefined
      const selection: Selection | null = kind === 'part' && cad ? {
        reference: { preview_id: data.previewId, kind: 'part', entity_id: cad.part_id }, snap: 'part',
      } : null
      return { face, selection }
    }
    const makeSelection = (reference: CadReference, point: Vector3, snap: SnapKind): Selection => ({
      reference: {
        preview_id: data.previewId, kind: snap === 'part' ? 'part' : reference.kind,
        entity_id: snap === 'part' ? reference.part_id : `${reference.part_id}/${reference.element_id}`,
      },
      point: worldToCad(point), snap,
    })

    const wholeEdge = kind === 'edge' || kind === 'element'
    if (kind === 'auto' || kind === 'point' || wholeEdge) {
      ray.params.Line.threshold = (camera.top - camera.bottom) / (camera.zoom * height) * edgeTolerance
      function candidate(object: LineSegments, point: Vector3, snap: Candidate['snap']): Candidate {
        const screen = point.clone().project(camera)
        return { object, point, screen, snap,
          offset: Math.hypot((screen.x - ndc.x) * width / 2, (screen.y - ndc.y) * height / 2),
          depth: point.clone().sub(ray.ray.origin).dot(ray.ray.direction) }
      }
      const hasVisibleLength = (object: LineSegments) => {
        const positions = object.geometry.attributes.position
        if (positions.count !== 2) return true
        const project = (index: number) => object.localToWorld(new Vector3().fromBufferAttribute(positions, index)).project(camera)
        const a = project(0)
        const b = project(1)
        return Math.hypot((a.x - b.x) * width / 2, (a.y - b.y) * height / 2) > 0.5
      }
      const edges = ray.intersectObjects(data.edges.filter(edge => edge.visible), false)
        .filter(hit => hasVisibleLength(hit.object as LineSegments))
        .map(hit => candidate(hit.object as LineSegments, hit.point, 'edge'))
        .filter(hit => hit.offset <= edgeTolerance)
      const points = wholeEdge ? [] : vertices
        .filter(vertex => vertex.object.visible)
        .map(hit => candidate(hit.object, hit.point, 'vertex')).filter(hit => hit.offset <= pointTolerance)
      const visible = (hit: Candidate) => {
        visibility.setFromCamera(new Vector2(hit.screen.x, hit.screen.y), camera)
        const covering = visibility.intersectObjects(faces, false)[0]
        if (covering && hit.depth > covering.distance + depthTolerance) return false
        // An adjacent surface can miss a ray by a tessellation sliver at a silhouette or rim.
        // Resolve coincident projected curves by depth even when that ray misses the surface.
        return !edges.some(other => other.object !== hit.object && other.depth + depthTolerance < hit.depth &&
          Math.hypot((other.screen.x - hit.screen.x) * width / 2, (other.screen.y - hit.screen.y) * height / 2) <= 1)
      }
      function nearest(hits: Candidate[]) {
        let best: Candidate | undefined
        let nearestOffset = Infinity
        for (const hit of hits.sort((a, b) => a.offset - b.offset)) {
          if (hit.offset > nearestOffset + 0.5) break
          if (!visible(hit)) continue
          nearestOffset = Math.min(nearestOffset, hit.offset)
          if (!best || hit.depth < best.depth) best = hit
        }
        return best
      }
      const vertex = nearest(points)
      const edge = vertex ?? nearest(edges)
      if (edge) {
        // Equal projected and depth hits at a junction identify a point by location. For an
        // explicit edge pick at a genuinely ambiguous junction, require moving along the curve.
        if (wholeEdge && edges.some(other => other.object !== edge.object &&
            Math.abs(other.offset - edge.offset) < 0.15 && Math.abs(other.depth - edge.depth) < depthTie &&
            visible(other))) return { face, selection: null }
        return { face, selection: makeSelection(edge.object.userData.cad_reference, edge.point, edge.snap) }
      }
    }

    const selection = face && kind && kind !== 'edge' && kind !== 'point'
      ? makeSelection(face.object.userData.cad_reference, face.point, kind === 'part' ? 'part' : 'face') : null
    if (selection?.snap === 'face' && face.faceIndex != null && face.barycoord) {
      const weights = face.barycoord.toArray()
      if (weights.every(w => w >= -1e-7 && w <= 1 + 1e-7) && Math.abs(weights.reduce((a, b) => a + b) - 1) < 1e-7)
        selection.mesh_hit = { triangle: face.faceIndex, weights }
    }
    return { face, selection }
  }

  return { pick, ray }
}
