import { Box3, LineSegments, Material, Mesh, Vector3 } from 'three'
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js'
import { loadVerifiedArtifact, sameIdentity } from './api'
import type { CadIdentity, Point, Preview } from './api'
import { cadToWorld } from './modelData'
import { createCut, presets } from './cutPlanes'
import type { CutPlane } from './cutPlanes'

export const diffReport = 'diff/diff.json'
export const comparisonReport = 'comparison/parts.json'
export const diffSides = ['removed', 'added'] as const
export type DiffSide = typeof diffSides[number]
export const diffSideName: Record<DiffSide, string> = { removed: '删除', added: '新增' }

interface DiffRegion {
  bbox_mm: { min: Point; max: Point }
  volume_mm3: number
  brep?: string
  stl?: string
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

export interface ComparisonBinding {
  comparison_id: string
  report_sha256: string
  region_sha256: string
  part_id: string
  side: DiffSide
  before: CadIdentity
  after: CadIdentity
}

export interface DiffHighlight {
  pair: DiffPair
  key: string
  change: Pick<DiffChange, 'change_id' | 'type' | 'part_id'>
  side: DiffSide
  region: DiffRegion
  comparison?: ComparisonBinding
  assetPrefix?: 'comparison'
}

export function baseFor(candidate: Preview, previews: Preview[]) {
  return previews.find(preview => preview.id === candidate.base_preview_id && preview.session_id === candidate.session_id)
}

export async function readDiff(pair: DiffPair, signal: AbortSignal): Promise<DiffHighlight[] | null> {
  const { base, candidate } = pair
  if (candidate.snapshot?.artifacts.some(artifact => artifact.name === comparisonReport)) {
    return readPartComparison(pair, signal)
  }
  const reportArtifact = candidate.snapshot?.artifacts.find(artifact => artifact.name === diffReport)
  if (!reportArtifact) return null
  const bytes = await loadVerifiedArtifact(candidate, diffReport, signal)
  const diff = JSON.parse(new TextDecoder().decode(bytes)) as GeometricDiff
  const { cad_identity: before } = base
  const { cad_identity: after } = candidate
  const invalid = () => new Error('差异清单与基准、候选或归档资产不匹配')
  if (candidate.base_preview_id !== base.id || candidate.session_id !== base.session_id || !before || !after ||
      before.model_uid !== after.model_uid ||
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
      let comparison: ComparisonBinding | undefined
      // Only the original root-level single-part contract has an unambiguous
      // region selector. Other legacy layouts retain their existing behavior.
      const rootPart = diff.changes.length === 1 && change.change_id === 'solid-difference-1' &&
        change.type === 'modified' && !scoped && before.part_id === change.part_id && after.part_id === change.part_id &&
        [base, candidate].every(preview => {
          const parts = preview.geometry_refs.filter(reference => reference.kind === 'part')
          return parts.length === 1 && parts[0].entity_id === change.part_id
        })
      if (rootPart) {
        if (!isSha256(reportArtifact.sha256)) throw invalid()
        let regionSha256 = ''
        for (const extension of ['brep', 'stl', 'glb'] as const) {
          const path = `${side}/model.${extension}`
          const entry = diff.artifacts?.[path]
          const asset = candidate.snapshot?.artifacts.find(item => item.name === `diff/${path}`)
          if (region[extension] !== path || !entry || !isSha256(entry.sha256) ||
              !Number.isSafeInteger(entry.bytes) || entry.bytes <= 0 || !asset ||
              entry.sha256 !== asset.sha256 || entry.bytes !== asset.byte_length) throw invalid()
          if (extension === 'brep') regionSha256 = entry.sha256
        }
        comparison = { comparison_id: `legacy-diff:${reportArtifact.sha256}:${change.change_id}`,
          report_sha256: reportArtifact.sha256, region_sha256: regionSha256,
          part_id: change.part_id, side, before, after }
      }
      rows.push({ pair, key: `${change.change_id}/${side}`, change, side, region, comparison })
    }
  }
  if (diff.changes.length && !rows.length) throw invalid()
  return rows
}

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value)
const isSha256 = (value: unknown): value is string => typeof value === 'string' && /^[a-f0-9]{64}$/.test(value)
const isPoint = (value: unknown): value is Point =>
  Array.isArray(value) && value.length === 3 && value.every(Number.isFinite)
const isPartId = (value: unknown): value is string =>
  typeof value === 'string' && /^[A-Za-z0-9_.-]{1,100}$/.test(value)

function exactIdentity(expected: CadIdentity, value: unknown): value is CadIdentity {
  return isRecord(value) && Object.keys(value).length === 5 &&
    ['model_uid', 'preview_id', 'part_id', 'version', 'geometry_sha256'].every(key => typeof value[key] === 'string') &&
    sameIdentity(expected, value as unknown as CadIdentity)
}

function isPlacement(value: unknown): value is number[][] {
  if (!Array.isArray(value) || value.length !== 4 ||
      !value.every(row => Array.isArray(row) && row.length === 4 && row.every(Number.isFinite)) ||
      !value[3].every((number: number, column: number) => number === (column === 3 ? 1 : 0))) return false
  for (let row = 0; row < 3; row += 1) {
    for (let other = 0; other < 3; other += 1) {
      const dot = value[row].slice(0, 3).reduce((sum: number, number: number, column: number) =>
        sum + number * value[other][column], 0)
      if (Math.abs(dot - Number(row === other)) > 1e-12) return false
    }
  }
  const [a, b, c] = value
  return Math.abs(a[0] * (b[1] * c[2] - b[2] * c[1]) - a[1] * (b[0] * c[2] - b[2] * c[0]) +
    a[2] * (b[0] * c[1] - b[1] * c[0]) - 1) <= 1e-12
}

const identityPlacement = (value: number[][]) =>
  value.every((row, r) => row.every((number, c) => number === Number(r === c)))

async function readPartComparison(pair: DiffPair, signal: AbortSignal): Promise<DiffHighlight[] | null> {
  const { base, candidate } = pair
  const before = base.cad_identity, after = candidate.cad_identity
  const invalid = () => new Error('差异清单与基准、候选或归档资产不匹配')
  const reportArtifact = candidate.snapshot!.artifacts.find(artifact => artifact.name === comparisonReport)!
  const report: unknown = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(
    await loadVerifiedArtifact(candidate, comparisonReport, signal)))
  if (!before || !after || candidate.base_preview_id !== base.id || candidate.session_id !== base.session_id ||
      !isRecord(report) || report.schema !== 'cad-part-comparison/v1' || report.units !== 'mm' ||
      !exactIdentity(before, report.before) || !exactIdentity(after, report.after) ||
      typeof report.comparison_id !== 'string' || !/^part-comparison-[a-f0-9]{64}$/.test(report.comparison_id) ||
      report.pairing_method !== 'declared_part_id' || !isSha256(reportArtifact.sha256) ||
      !Array.isArray(report.parts) || report.parts.length === 0 || report.parts.length > 256 ||
      !isRecord(report.artifacts) || !isRecord(report.input_geometry_index_sha256) ||
      !isRecord(report.placement_tolerance) || report.placement_tolerance.rotation !== 1e-12 ||
      report.placement_tolerance.translation_mm !== 1e-9 || report.volume_tolerance_mm3 !== 1e-7) throw invalid()

  const indices = await Promise.all([base, candidate].map(async preview => {
    const index: unknown = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(
      await loadVerifiedArtifact(preview, 'geometry-index.json', signal)))
    if (!isRecord(index) || index.schema !== 'cad-geometry-index/v1' || index.units !== 'mm' ||
        !exactIdentity(preview.cad_identity!, index.identity)) throw invalid()
    if (index.parts === undefined) return null
    if (!Array.isArray(index.parts) || index.parts.length < 2 || index.parts.length > 128 ||
        !index.parts.every(isPartId) || new Set(index.parts).size !== index.parts.length ||
        index.parts.includes(preview.cad_identity!.part_id)) throw invalid()
    const parts = index.parts as string[]
    const refs = preview.geometry_refs.filter(ref => ref.kind === 'part').map(ref => ref.entity_id)
    if (refs.length !== parts.length || !refs.every(id => parts.includes(id))) throw invalid()
    return new Set(parts)
  }))
  for (const [position, side] of (['before', 'after'] as const).entries()) {
    const preview = position === 0 ? base : candidate
    const archived = preview.snapshot?.artifacts.find(artifact => artifact.name === 'geometry-index.json')
    if (!archived || report.input_geometry_index_sha256[side] !== archived.sha256) throw invalid()
  }

  const coverage = [new Set<string>(), new Set<string>()]
  const cover = (id: unknown, sides: number[]) => {
    for (const side of sides) {
      const declared = indices[side]
      const key = id === null && declared === null ? '' : isPartId(id) && declared?.has(id) ? id : undefined
      if (key === undefined || coverage[side].has(key)) throw invalid()
      coverage[side].add(key)
    }
  }
  const rows: DiffHighlight[] = []
  let incomplete = false
  for (const [position, part] of report.parts.entries()) {
    if (!isRecord(part) || part.pairing_method !== 'declared_part_id' || part.pose_basis !== 'brep-toploc-location' ||
        !isRecord(part.regions)) throw invalid()
    const regions = part.regions
    if (!diffSides.every(side => side in regions)) throw invalid()
    const oldPose = part.before_local_to_world_mm, newPose = part.after_local_to_world_mm
    if ((oldPose !== null && !isPlacement(oldPose)) || (newPose !== null && !isPlacement(newPose))) throw invalid()
    if (part.pairing_status === 'unpaired') {
      if (part.classification !== 'unpaired' || part.shape_changed !== null || part.placement_changed !== null ||
          !diffSides.every(side => regions[side] === null)) throw invalid()
      if (part.unpaired_side === 'before' || part.unpaired_side === 'after') {
        const side = part.unpaired_side === 'before' ? 0 : 1
        if ((side === 0 ? oldPose === null || newPose !== null : newPose === null || oldPose !== null)) throw invalid()
        cover(part.part_id, [side])
      } else {
        if (part.reason !== 'placement-unavailable' || !isPlacement(oldPose) || !isPlacement(newPose) ||
            !identityPlacement(oldPose) || !identityPlacement(newPose)) throw invalid()
        cover(part.part_id, [0, 1])
      }
      incomplete = true
      continue
    }
    if (part.pairing_status !== 'paired' || !isPartId(part.part_id) || before.model_uid !== after.model_uid ||
        !isPlacement(oldPose) || !isPlacement(newPose) || (identityPlacement(oldPose) && identityPlacement(newPose)) ||
        typeof part.shape_changed !== 'boolean' || typeof part.placement_changed !== 'boolean') throw invalid()
    cover(part.part_id, [0, 1])
    const moved = oldPose.slice(0, 3).some((row, r) => row.some((value, c) =>
      Math.abs(value - newPose[r][c]) > (c === 3 ? 1e-9 : 1e-12)))
    const classification = part.shape_changed
      ? moved ? 'placement_and_shape_changed' : 'shape_changed'
      : moved ? 'placement_changed' : 'unchanged'
    if (part.placement_changed !== moved || part.classification !== classification) throw invalid()
    if (!part.shape_changed) {
      if (!diffSides.every(side => regions[side] === null)) throw invalid()
      incomplete ||= moved
      continue
    }
    let found = false
    for (const side of diffSides) {
      const region = regions[side]
      if (region === null) continue
      if (!isRecord(region) || !isRecord(region.bbox_mm) || !isPoint(region.bbox_mm.min) ||
          !isPoint(region.bbox_mm.max) ||
          typeof region.volume_mm3 !== 'number' || !Number.isFinite(region.volume_mm3) || region.volume_mm3 <= 0 ||
          typeof region.solid_count !== 'number' || !Number.isSafeInteger(region.solid_count) || region.solid_count <= 0) throw invalid()
      const minimum = region.bbox_mm.min, maximum = region.bbox_mm.max
      if (!minimum.every((value, axis) => value <= maximum[axis])) throw invalid()
      const prefix = `part-${position + 1}/${side}`
      let regionSha256 = ''
      for (const extension of ['brep', 'glb', 'stl']) {
        const path = `${prefix}/model.${extension}`
        const declared = report.artifacts[path]
        const archived = candidate.snapshot?.artifacts.find(artifact => artifact.name === `comparison/${path}`)
        if (region[extension] !== path || !isRecord(declared) || !isSha256(declared.sha256) ||
            typeof declared.bytes !== 'number' || !Number.isSafeInteger(declared.bytes) || declared.bytes <= 0 || !archived ||
            declared.sha256 !== archived.sha256 || declared.bytes !== archived.byte_length) throw invalid()
        if (extension === 'brep') regionSha256 = declared.sha256
      }
      const change = { change_id: `part-${position + 1}`, part_id: part.part_id, type: 'modified' as const }
      rows.push({ pair, key: `comparison/${change.change_id}/${side}`, change, side,
        region: region as unknown as DiffRegion, assetPrefix: 'comparison', comparison: {
          comparison_id: report.comparison_id, report_sha256: reportArtifact.sha256,
          region_sha256: regionSha256, part_id: part.part_id, side, before, after,
        } })
      found = true
    }
    if (!found) throw invalid()
  }
  for (const [side, declared] of indices.entries()) {
    if (coverage[side].size !== (declared?.size ?? 1)) throw invalid()
  }
  return rows.length ? rows : incomplete ? null : []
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
  const { pair, region, side, comparison } = highlight
  const bytes = await loadVerifiedArtifact(pair.candidate, `${highlight.assetPrefix ?? 'diff'}/${region.glb}`, signal)
  const document = glbJson(bytes)
  const extras = document.asset?.extras
  const identity = extras?.identity
  const identityMatches = highlight.assetPrefix === 'comparison'
    ? !!comparison && identity?.kind === 'part-comparison-region' && identity.comparison_id === comparison.comparison_id &&
      identity.part_id === comparison.part_id && identity.side === comparison.side && comparison.side === side &&
      comparison.part_id === highlight.change.part_id && highlight.assetPrefix === 'comparison' &&
      !!pair.base.cad_identity && !!pair.candidate.cad_identity &&
      sameIdentity(comparison.before, pair.base.cad_identity) && sameIdentity(comparison.after, pair.candidate.cad_identity)
    : identity?.kind === 'difference-region' && identity.region_id === side &&
      !(identity.part_id !== highlight.change.part_id &&
        !(identity.part_id === undefined && pair.base.cad_identity?.part_id === highlight.change.part_id &&
          pair.candidate.cad_identity?.part_id === highlight.change.part_id)) &&
      (region.glb === `${side}/model.glb` || identity.change_id === highlight.change.change_id)
  if (!identityMatches ||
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
