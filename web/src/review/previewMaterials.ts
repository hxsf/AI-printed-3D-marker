import { RequestError, loadVerifiedBytes, sameIdentity } from './api'
import type { CadIdentity, Preview, SessionEvent } from './api'
import type { ExactSection } from './cadReview'
import type { PlaneBasis } from './cutPlanes'

interface Asset {
  url: string
  media_type: string
  sha256: string
  byte_length: number
}

export interface SectionMaterial {
  kind: 'section'
  id: string
  title: string
  plane: PlaneBasis & { units: 'mm'; coordinate_system: string }
  asset: Asset
}

export type PreviewMaterial =
  | { kind: 'text'; id: string; text: string }
  | { kind: 'image'; id: string; alt: string; asset: Asset }
  | SectionMaterial

export type Materials = Map<string, PreviewMaterial[]>
export type OpenMaterialSection = (preview: Preview, material: SectionMaterial) => void

export function previewMaterials(events: SessionEvent[]) {
  const materials: Materials = new Map()
  for (const { kind, id, preview_id: previewId, payload } of events) {
    if (kind !== 'supplement' || !previewId) continue
    const item = payload.material ?? (payload.message ? { kind: 'text' as const, id: String(id), text: payload.message } : undefined)
    if (!item) continue
    const list = materials.get(previewId)
    if (list) list.push(item)
    else materials.set(previewId, [item])
  }
  return materials
}

export function materialAssetUrl(previewId: string, material: Exclude<PreviewMaterial, { kind: 'text' }>) {
  const expected = `/v1/previews/${encodeURIComponent(previewId)}/supplements/${encodeURIComponent(material.id)}/asset`
  return expected === material.asset.url ? expected : undefined
}

export const materialTabId = (preview: Preview, material: SectionMaterial) => `supplement-${preview.id}-${material.id}`

export function sectionPlacement(plane: SectionMaterial['plane']) {
  const vector = (v: number[]) => `(${v.join(', ')})`
  return `模型 XYZ · 原点 ${vector(plane.origin)} mm · 法向 ${vector(plane.normal)}`
}

export async function loadMaterialSection(preview: Preview, material: SectionMaterial, signal: AbortSignal) {
  const path = materialAssetUrl(preview.id, material)
  const wrong = () => new RequestError('invalid_reference', '补充剖面与指定预览或平面不匹配')
  if (!path || material.asset.media_type !== 'application/json') throw wrong()
  const bytes = await loadVerifiedBytes(path, material.asset, signal)
  const { preview_id: owner, cad_identity: identity, result } = JSON.parse(new TextDecoder().decode(bytes)) as {
    preview_id: string; cad_identity: CadIdentity; result: ExactSection
  }
  if (owner !== preview.id || !preview.cad_identity || !sameIdentity(identity, preview.cad_identity) ||
      !sameIdentity(result.identity, identity) || result.schema !== 'cad-plane-section/v1' ||
      result.section_id !== material.id || result.revision !== 0 ||
      JSON.stringify(result.plane) !== JSON.stringify(material.plane)) throw wrong()
  return result
}
