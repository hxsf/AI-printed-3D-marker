import type { EntityKind, Preview } from './api'

const names: Record<string, string> = {
  'a-countersink': '初版 · 沉头孔',
  'b-counterbore': '修订版 · 平底沉孔',
}

export const kindName: Record<EntityKind, string> = { face: '表面', edge: '边', part: '零件' }

export function previewName(preview: Preview) {
  const version = preview.cad_identity?.version
  return version ? names[version] ?? version : `历史预览 · ${preview.id.slice(0, 8)}`
}

export function elementName(entity: { kind: EntityKind; entity_id: string }) {
  return `${kindName[entity.kind]} ${entity.entity_id.split('/').at(-1)}`
}
