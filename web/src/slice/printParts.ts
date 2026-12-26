import { json, loadIndex, sameIdentity } from '../review/api'
import type { Preview } from '../review/api'

interface PrintSource {
  preview_id: string
  manifest_sha256: string
  model_stl_sha256: string
}

export interface PrintParts extends PrintSource {
  units: 'mm'
  parts: { part_id: string; part_stl_sha256: string; triangle_count: number }[]
}

export interface PlatePart { part_id?: string; part_stl_sha256?: string }
const sha256 = /^[0-9a-f]{64}$/

export function samePrintSource(a: PrintSource, b: PrintSource) {
  return a.preview_id === b.preview_id && a.manifest_sha256 === b.manifest_sha256 &&
    a.model_stl_sha256 === b.model_stl_sha256
}

export function previewSource(preview: Preview): PrintSource {
  const manifest = preview.snapshot?.manifest_sha256
  const stl = preview.snapshot?.artifacts.find(a => a.name === 'model.stl')
  if (preview.binding_status !== 'bound' || !manifest || !stl ||
      !preview.snapshot?.artifacts.some(a => a.name === 'manifest.json' && a.sha256 === manifest))
    throw new Error('无法核对工件来源的模型归档')
  return { preview_id: preview.id, manifest_sha256: manifest, model_stl_sha256: stl.sha256 }
}

// Only fetch a part catalogue for an open multi-part form or a part-specific
// receipt. A whole-model slice never depends on a new per-part archive.
export async function readPrintParts(source: PrintSource, signal: AbortSignal, preview?: Preview) {
  const [catalog, index] = await Promise.all([
    json<PrintParts>('/v1/previews/' + encodeURIComponent(source.preview_id) + '/print-parts', signal),
    preview && loadIndex(preview, signal),
  ])
  if (!samePrintSource(catalog, source) || !sha256.test(catalog.manifest_sha256) ||
      !sha256.test(catalog.model_stl_sha256) || catalog.units !== 'mm' ||
      !Array.isArray(catalog.parts) || catalog.parts.length < 2 ||
      catalog.parts.some(part => typeof part.part_id !== 'string' || !part.part_id.trim() ||
        typeof part.part_stl_sha256 !== 'string' || !sha256.test(part.part_stl_sha256) ||
        !Number.isSafeInteger(part.triangle_count) || part.triangle_count <= 0) ||
      new Set(catalog.parts.map(p => p.part_id)).size !== catalog.parts.length)
    throw new Error('分件清单与所选模型或 STL 不符')
  if (preview) {
    const ids = new Set(index?.parts)
    if (!samePrintSource(source, previewSource(preview)) || !preview.cad_identity ||
        index?.schema !== 'cad-geometry-index/v1' || !sameIdentity(index.identity, preview.cad_identity) ||
        !Array.isArray(index.parts) || index.parts.length !== ids.size || ids.size !== catalog.parts.length ||
        !catalog.parts.every(p => ids.has(p.part_id) &&
          preview.geometry_refs.some(ref => ref.kind === 'part' && ref.entity_id === p.part_id)))
      throw new Error('分件清单与本版的几何索引不符')
  }
  return catalog
}

export function matchesPlatePart(plate: PlatePart, catalog?: PrintParts) {
  if (!catalog) return plate.part_id === undefined && plate.part_stl_sha256 === undefined
  return catalog.parts.some(part => part.part_id === plate.part_id && part.part_stl_sha256 === plate.part_stl_sha256)
}
