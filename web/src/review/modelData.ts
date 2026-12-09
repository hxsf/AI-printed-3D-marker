import { Box3, LineSegments, Material, Mesh, Vector3 } from 'three'
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js'
import { loadGlb, loadIndex, RequestError, sameIdentity, sameRevision } from './api'
import type { CadReference, Point, Preview, Reference } from './api'
import type { SnapKind } from './picking'

export interface Selection {
  reference: Reference
  point?: Point // CAD millimetres, Z-up
  snap?: SnapKind
}

export interface CameraPose {
  position: Point
  target: Point
  zoom: number
}

export const cadToWorld = ([x, y, z]: Point) => new Vector3(x / 1000, z / 1000, -y / 1000)
export const worldToCad = ({ x, y, z }: Vector3): Point => [1000 * x, -1000 * z, 1000 * y]

export async function loadModel(preview: Preview, signal: AbortSignal) {
  const invalid = () => new RequestError('invalid_reference', 'GLB、几何索引和预览的 CAD 引用不一致')
  const identity = preview.cad_identity
  if (!identity) throw new Error('此历史预览未绑定 GLB 和 CAD 几何索引')
  const [index, bytes] = await Promise.all([loadIndex(preview, signal), loadGlb(preview, signal)])
  if (signal.aborted) throw signal.reason
  if (index.schema !== 'cad-geometry-index/v1' || !sameIdentity(identity, index.identity)) throw invalid()

  const gltf = await new GLTFLoader().parseAsync(bytes, '')
  const sceneSpecs: { name: string; nodes: number[] }[] = gltf.parser.json.scenes
  const sceneIndex = sceneSpecs.findIndex(scene => scene.name === 'Solid with CAD edges')
  const scene = gltf.scenes[sceneIndex]
  const entries = new Map([...index.faces, ...index.edges].map(entry => [entry.glb_node, entry.reference]))
  const faces: Mesh[] = []
  const edgeTypes = new Map(index.edges.map(entry => [
    `${entry.reference.part_id}/${entry.element_id}`, entry.description?.geometry_type,
  ]))
  const edges: LineSegments[] = []
  const lookup = new Map<string, Mesh | LineSegments>()
  const apiRefs = new Set(preview.geometry_refs.map(ref => `${ref.kind}/${ref.entity_id}`))
  const apiParts = new Set(preview.geometry_refs.filter(ref => ref.kind === 'part').map(ref => ref.entity_id))
  const parts = new Set(index.parts ?? [identity.part_id])
  let valid = Boolean(scene && scene.children.length === sceneSpecs[sceneIndex].nodes.length &&
    apiParts.size === parts.size && [...parts].every(part => apiParts.has(part)))
  const geometries = new Set<Mesh['geometry']>()
  const materials = new Set<Material>()
  for (const source of gltf.scenes) {
    source.traverse(object => {
      if (!(object instanceof Mesh || object instanceof LineSegments)) return
      geometries.add(object.geometry)
      for (const material of [object.material].flat()) materials.add(material)
    })
  }
  function dispose() {
    geometries.forEach(geometry => geometry.dispose())
    materials.forEach(material => material.dispose())
  }

  scene?.children.forEach((object, offset) => {
    if (!(object instanceof Mesh || object instanceof LineSegments)) {
      valid = false
      return
    }
    const kind = object instanceof Mesh ? 'face' : 'edge'
    const mapping = entries.get(sceneSpecs[sceneIndex].nodes[offset])
    const ref = object.userData.cad_reference as CadReference | undefined
    const entity = ref && `${ref.part_id}/${ref.element_id}`
    if (!ref || !mapping || !entity || !sameRevision(ref, identity) || !parts.has(ref.part_id) || !apiRefs.has(`${kind}/${entity}`) ||
        !sameIdentity(mapping, ref) || mapping.element_id !== ref.element_id ||
        mapping.kind !== kind || ref.kind !== kind || lookup.has(entity)) {
      valid = false
      return
    }
    lookup.set(entity, object)
    if (object instanceof Mesh) faces.push(object)
    else edges.push(object)
  })
  if (!valid || !faces.length || lookup.size !== entries.size || signal.aborted) {
    dispose()
    throw signal.aborted ? signal.reason : invalid()
  }
  const bounds = new Box3()
  faces.forEach(face => bounds.expandByObject(face))
  const center = bounds.getCenter(new Vector3())
  const extent = bounds.getSize(new Vector3())
  return { faces, edges, edgeTypes, lookup, identity, previewId: preview.id, bounds, center, extent, dispose }
}

export type ModelData = Awaited<ReturnType<typeof loadModel>>
