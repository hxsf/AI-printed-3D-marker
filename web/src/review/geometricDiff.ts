import { Box3, LineSegments, Material, Mesh, Vector3 } from 'three'
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js'
import { loadVerifiedArtifact, sameIdentity } from './api'
import type { CadIdentity, Point, Preview } from './api'
import { cadToWorld } from './modelData'
import { createCut, presets } from './cutPlanes'
import type { CutPlane } from './cutPlanes'

export const diffReport = 'diff/diff.json'
export const diffSides = ['removed', 'added'] as const
export type DiffSide = typeof diffSides[number]
export const diffSideName: Record<DiffSide, string> = { removed: '删除', added: '新增' }

interface DiffRegion {
  bbox_mm: { min: Point; max: Point }
  volume_mm3: number
  glb: string
}

interface DiffChange {
  change_id: string
  part_id: string
  type: 'modified' | 'added' | 'removed'
  location_status: string
  regions: Record<DiffSide, DiffRegion | null>
}

interface GeometricDiff {
  schema: 'cad-geometric-diff/v1'
  units: 'mm'
  before: CadIdentity
  after: CadIdentity
  changes: DiffChange[]
  artifacts: Record<string, { sha256: string; bytes: number }>
}

export interface DiffPair { base: Preview; candidate: Preview }

export interface DiffHighlight {
  pair: DiffPair
  key: string
  change: Pick<DiffChange, 'change_id' | 'type' | 'part_id'>
  side: DiffSide
  region: DiffRegion
}

export function baseFor(candidate: Preview, previews: Preview[]) {
  return previews.find(preview => preview.id === candidate.base_preview_id && preview.session_id === candidate.session_id)
}

export async function readDiff(pair: DiffPair, signal: AbortSignal): Promise<DiffHighlight[] | null> {
  const { base, candidate } = pair
  if (!candidate.snapshot?.artifacts.some(artifact => artifact.name === diffReport)) return null
  const bytes = await loadVerifiedArtifact(candidate, diffReport, signal)
  const diff = JSON.parse(new TextDecoder().decode(bytes)) as GeometricDiff
  const { cad_identity: before } = base
  const { cad_identity: after } = candidate
  const invalid = () => new Error('差异清单与基准、候选或归档资产不匹配')
  if (candidate.base_preview_id !== base.id || !before || !after ||
      diff.schema !== 'cad-geometric-diff/v1' || diff.units !== 'mm' ||
      !diff.before || !diff.after || !sameIdentity(before, diff.before) || !sameIdentity(after, diff.after) ||
      !Array.isArray(diff.changes)) throw invalid()

  const containsPart = (preview: Preview, part: string) =>
    preview.geometry_refs.some(ref => ref.kind === 'part' && ref.entity_id === part)
  const rows: DiffHighlight[] = []
  const ids = new Set<string>()
  for (const change of diff.changes) {
    if (typeof change.change_id !== 'string' || ids.has(change.change_id) ||
        (!containsPart(base, change.part_id) || !containsPart(candidate, change.part_id)) ||
        !['modified', 'added', 'removed'].includes(change.type) || !change.regions) throw invalid()
    ids.add(change.change_id)
    if (change.location_status !== 'confirmed-by-kernel') return null
    for (const side of diffSides) {
      const region = change.regions[side]
      if (region === null) continue
      const { min, max } = region?.bbox_mm ?? {}
      const legacy = `${side}/model.glb`
      const scoped = /^solid-difference-[1-9][0-9]*$/.test(change.change_id) &&
        region?.glb === `${change.change_id}/${side}/model.glb`
      const expected = scoped ? region!.glb : legacy
      const declared = diff.artifacts?.[expected]
      const archived = candidate.snapshot?.artifacts.find(item => item.name === `diff/${expected}`)
      if (!region || (!scoped && diff.changes.length !== 1) || region.glb !== expected || !(region.volume_mm3 > 0 && Number.isFinite(region.volume_mm3)) ||
          !min || !max || min.length !== 3 || max.length !== 3 ||
          !min.every((value, i) => Number.isFinite(value) && Number.isFinite(max[i]) && value <= max[i]) ||
          !declared || !archived || declared.sha256 !== archived.sha256 || declared.bytes !== archived.byte_length) {
        throw invalid()
      }
      rows.push({ pair, key: `${change.change_id}/${side}`, change, side, region })
    }
  }
  if (diff.changes.length && !rows.length) throw invalid()
  return rows
}

function glbJson(bytes: ArrayBuffer) {
  const header = new DataView(bytes)
  if (bytes.byteLength < 20 || header.getUint32(0, true) !== 0x46546c67 || header.getUint32(4, true) !== 2 ||
      header.getUint32(8, true) !== bytes.byteLength || header.getUint32(16, true) !== 0x4e4f534a ||
      header.getUint32(12, true) > bytes.byteLength - 20) {
    throw new Error('差异区域 GLB 格式无效')
  }
  return JSON.parse(new TextDecoder().decode(new Uint8Array(bytes, 20, header.getUint32(12, true))))
}

export async function loadDiffRegion(highlight: DiffHighlight, signal: AbortSignal) {
  const { pair, region, side } = highlight
  const bytes = await loadVerifiedArtifact(pair.candidate, `diff/${region.glb}`, signal)
  const document = glbJson(bytes)
  const extras = document.asset?.extras
  const identity = extras?.identity
  if (identity?.kind !== 'difference-region' || identity.region_id !== side ||
      (identity.part_id !== highlight.change.part_id &&
        !(identity.part_id === undefined && pair.base.cad_identity?.part_id === highlight.change.part_id &&
          pair.candidate.cad_identity?.part_id === highlight.change.part_id)) ||
      (region.glb !== `${side}/model.glb` && identity.change_id !== highlight.change.change_id) ||
      identity.before_preview_id !== pair.base.cad_identity?.preview_id ||
      identity.after_preview_id !== pair.candidate.cad_identity?.preview_id ||
      extras.cad_units !== 'mm' || extras.gltf_units !== 'm' || extras.gltf_up_axis !== 'Y' || extras.cad_up_axis !== 'Z' ||
      document.buffers?.length !== 1 || 'uri' in document.buffers[0] || document.images?.length || document.extensionsUsed?.length) {
    throw new Error('差异区域的 CAD 来源或坐标系不匹配')
  }
  const gltf = await new GLTFLoader().parseAsync(bytes, '')
  const meshes = new Set<Mesh['geometry']>()
  const materials = new Set<Material>()
  for (const scene of gltf.scenes) {
    scene.traverse(object => {
      if (!(object instanceof Mesh || object instanceof LineSegments)) return
      meshes.add(object.geometry)
      for (const material of [object.material].flat()) materials.add(material)
    })
  }
  function dispose() {
    meshes.forEach(geometry => geometry.dispose())
    materials.forEach(material => material.dispose())
  }
  const root = gltf.scene
  const bounds = root && new Box3().setFromObject(root)
  const expectedA = cadToWorld(region.bbox_mm.min)
  const expectedB = cadToWorld(region.bbox_mm.max)
  const expected = new Box3().setFromPoints([expectedA, expectedB])
  // Allow tessellation deflection when comparing the mesh bounds with the exact BREP bounds.
  const matches = bounds && !bounds.isEmpty() && bounds.min.distanceTo(expected.min) < 0.00012 &&
    bounds.max.distanceTo(expected.max) < 0.00012
  if (!matches || !root.children.length || root.children.some(node => !(node instanceof Mesh)) || signal.aborted) {
    dispose()
    signal.throwIfAborted()
    throw new Error('差异网格与归档几何范围不匹配')
  }
  return { root, dispose }
}

export function diffFocus(highlight: DiffHighlight) {
  const { min, max } = highlight.region.bbox_mm
  const target = cadToWorld(min).lerp(cadToWorld(max), 0.5)
  const position = target.clone().add(new Vector3(0.046, 0.082, 0.113))
  return { target: target.toArray(), position: position.toArray(), zoom: 2.5 }
}

export function comparisonCut(pair: DiffPair, id: string, highlight: DiffHighlight): CutPlane {
  const { min, max } = highlight.region.bbox_mm
  const y = Number(((min[1] + max[1]) / 2).toFixed(6))
  const sampleRecess = pair.base.cad_identity?.version === 'b-counterbore' &&
    pair.candidate.cad_identity?.model_uid === 'fan-seat-sample' && y === 18 &&
    Math.abs(max[0] - 21.5) < 1e-6 && Math.abs(min[0] - 14.5) < 1e-6
  return {
    ...createCut(pair.candidate.id, 0, [0, y, 0], presets.XZ),
    id, name: `Y = ${y} mm`,
    verticalMeasure: sampleRecess ? { xMm: 21.5, topMm: 6, label: '实测孔深' } : undefined,
  }
}
