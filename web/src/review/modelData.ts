import { Box3, LineSegments, Material, Matrix4, Mesh, Vector3 } from 'three'
import type { Object3D } from 'three'
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js'
import { loadGlb, loadIndex, loadVerifiedBytes, RequestError, sameIdentity, sameRevision } from './api'
import type { CadReference, GeometryIndex, Point, Preview, Reference, TrialCandidate } from './api'
import type { SnapKind } from './picking'
import { packSectionMesh } from './meshSection'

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

type Placement = { object: Object3D; origin: Vector3; offset: Vector3 }
type ExplosionGeometry = { placements: Placement[]; reason?: never } | { reason: string; placements?: never }

// Match the flat CAD exporter within its mesh deflection and floating-point conversion.
const boundsTolerance = 0.00006
const unsupportedGeometry = { reason: '此模型的零件归属或包围盒无法验证' }

function explodedGeometry(index: GeometryIndex, objects: ReadonlyMap<string, Object3D>): ExplosionGeometry {
  const ids = index.parts
  if (!ids || ids.length < 2) return { reason: '需要带有独立标识的多工件模型' }
  if (index.units !== 'mm' || new Set(ids).size !== ids.length) return unsupportedGeometry
  const entries = [...index.faces, ...index.edges]
  if (entries.length !== objects.size || new Set(entries.map(entry => entry.glb_node)).size !== entries.length) return unsupportedGeometry

  const parts = new Map(ids.map(id => [id, { cad: new Box3(), mesh: new Box3(), edges: new Box3(), objects: [] as Object3D[] }]))
  for (const entry of entries) {
    const ref = entry.reference
    const part = parts.get(ref.part_id)
    const object = objects.get(`${ref.part_id}/${ref.element_id}`)
    if (!part || !object || object.children.length || object.type !== (ref.kind === 'face' ? 'Mesh' : 'LineSegments')) return unsupportedGeometry
    const box = new Box3().setFromObject(object, true)
    if (box.isEmpty() || ![...box.min.toArray(), ...box.max.toArray()].every(Number.isFinite)) return unsupportedGeometry
    part.objects.push(object)
    if (ref.kind !== 'face') { part.edges.union(box); continue }

    const bounds = entry.description?.bbox_mm
    if (!bounds || !Array.isArray(bounds.min) || !Array.isArray(bounds.max) || bounds.min.length !== 3 || bounds.max.length !== 3 ||
        !bounds.min.every((value, axis) => Number.isFinite(value) && Number.isFinite(bounds.max[axis]) && value <= bounds.max[axis])) return unsupportedGeometry
    part.cad.expandByPoint(cadToWorld(bounds.min)).expandByPoint(cadToWorld(bounds.max))
    part.mesh.union(box)
  }

  const assembly = new Box3()
  const centers: Vector3[] = []
  const placements: Placement[] = []
  for (const { cad, mesh, edges } of parts.values()) {
    const padded = cad.clone().expandByScalar(boundsTolerance)
    if (cad.isEmpty() || mesh.isEmpty() || !padded.containsBox(mesh) || (!edges.isEmpty() && !padded.containsBox(edges)) ||
        !mesh.clone().expandByScalar(boundsTolerance).containsBox(cad)) return unsupportedGeometry
    assembly.union(cad)
  }
  const center = assembly.getCenter(new Vector3())
  for (const { cad, objects } of parts.values()) {
    const partCenter = cad.getCenter(new Vector3())
    if (centers.some(other => other.distanceToSquared(partCenter) <= 1e-18)) return { reason: '零件中心重合，无法确定各自的展开方向' }
    centers.push(partCenter)
    const offset = partCenter.clone().sub(center)
    for (const object of objects) {
      placements.push({ object, origin: object.position.clone(), offset })
    }
  }
  return { placements }
}

type ViewSource = Preview | TrialCandidate

async function trialBuffers(candidate: TrialCandidate, signal: AbortSignal): Promise<[GeometryIndex, ArrayBuffer]> {
  // The receipt already matched both URLs against the exact session/request.
  // Verify the immutable bytes again before the shared GLB parser sees them.
  const read = (name: string) => {
    const item = candidate.artifacts.find(a => a.name === name)!
    return loadVerifiedBytes(item.download_url, item, signal)
  }
  const [index, bytes] = await Promise.all([read('geometry-index.json'), read('model.glb')])
  return [JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(index)), bytes]
}

async function parseModel(preview: ViewSource, signal: AbortSignal) {
  const invalid = () => new RequestError('invalid_reference', 'GLB、几何索引和预览的 CAD 引用不一致')
  const trial = 'candidate_id' in preview
  const identity = trial ? preview.identity : preview.cad_identity
  if (!identity) throw new Error('此历史预览未绑定 GLB 和 CAD 几何索引')
  const [index, bytes] = trial ? await trialBuffers(preview, signal) : await Promise.all([loadIndex(preview, signal), loadGlb(preview, signal)])
  if (signal.aborted) throw signal.reason
  if (index.schema !== 'cad-geometry-index/v1' || !sameIdentity(identity, index.identity)) throw invalid()
  // A single solid omits parts. An explicit list always declares an assembly.
  const ids = index.parts
  if (ids !== undefined && (!Array.isArray(ids) || ids.length < 2 || ids.length > 128 ||
    new Set(ids).size !== ids.length || ids.some(id => typeof id !== 'string' || !id || id === identity.part_id))) throw invalid()
  const partIds = ids ?? [identity.part_id]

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
  const refs: Preview['geometry_refs'] = trial ? [
    ...partIds.map(entity_id => ({ kind: 'part' as const, entity_id })),
    ...[...index.faces, ...index.edges].map(({ reference: r }) => ({ kind: r.kind, entity_id: r.part_id + '/' + r.element_id })),
  ] : preview.geometry_refs
  const apiRefs = new Set(refs.map(ref => `${ref.kind}/${ref.entity_id}`))
  const apiParts = new Set(refs.filter(ref => ref.kind === 'part').map(ref => ref.entity_id))
  const parts = new Set(partIds)
  const embedded = gltf.parser.json.asset?.extras?.identity
  let valid = Boolean((!trial || (embedded && sameIdentity(identity, embedded))) && scene && scene.children.length === sceneSpecs[sceneIndex].nodes.length &&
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
  scene.updateMatrixWorld(true)
  const bounds = new Box3()
  faces.forEach(face => bounds.expandByObject(face))
  const center = bounds.getCenter(new Vector3())
  const extent = bounds.getSize(new Vector3())
  const canExplode = scene.matrixWorld.equals(new Matrix4()) &&
    lookup.size === refs.filter(ref => ref.kind === 'face' || ref.kind === 'edge').length
  let mesh: ReturnType<typeof packSectionMesh> | undefined
  return { index, faces, edges, edgeTypes, identity, bounds, center, extent, canExplode, dispose,
    sectionMesh: () => mesh ??= packSectionMesh(faces) }
}

// The catalogue preserves each immutable Preview object across polls. Share
// verified buffers only while at least one viewport of this snapshot is alive.
const sources = new WeakMap<ViewSource, {
  controller: AbortController; users: number; promise: ReturnType<typeof parseModel>
}>()

async function acquireModel(preview: ViewSource, signal: AbortSignal) {
  signal.throwIfAborted()
  let entry = sources.get(preview)
  if (!entry) {
    const controller = new AbortController()
    entry = { controller, users: 0, promise: parseModel(preview, controller.signal) }
    sources.set(preview, entry)
  }
  const source = entry
  source.users++
  let released = false
  const release = () => {
    if (released) return
    released = true
    signal.removeEventListener('abort', release)
    if (--source.users) return
    sources.delete(preview)
    source.controller.abort()
    void source.promise.then(model => model.dispose(), () => {})
  }
  signal.addEventListener('abort', release, { once: true })
  try {
    const model = await source.promise
    signal.throwIfAborted()
    return { model, release }
  } catch (error) {
    release()
    throw error
  }
}

export async function loadSectionMesh(preview: Preview, signal: AbortSignal) {
  const { model, release } = await acquireModel(preview, signal)
  try {
    return model.sectionMesh()
  } catch (error) {
    release()
    throw error
  }
}

export async function loadModel(preview: ViewSource, signal: AbortSignal, checkExplosion = false) {
  const { model, release } = await acquireModel(preview, signal)
  // Geometry is immutable. Materials, placement and visibility belong to a
  // single viewer, and must never affect the navigator or the section plane.
  const faces = model.faces.map(face => face.clone(false))
  const edges = model.edges.map(edge => edge.clone(false))
  const lookup = new Map<string, Mesh | LineSegments>()
  for (const object of [...faces, ...edges]) {
    const ref = object.userData.cad_reference as CadReference
    lookup.set(`${ref.part_id}/${ref.element_id}`, object)
  }
  let explosion: ExplosionGeometry | undefined
  if (checkExplosion) explosion = model.canExplode ? explodedGeometry(model.index, lookup) : unsupportedGeometry
  const { edgeTypes, identity, bounds, center, extent } = model
  return { faces, edges, edgeTypes, lookup, identity, previewId: 'candidate_id' in preview ? preview.candidate_id : preview.id, bounds, center, extent, explosion, dispose: release }
}

export type ModelData = Awaited<ReturnType<typeof loadModel>>
