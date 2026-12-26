import type { EntityKind, Preview } from './api'

export const kindName: Record<EntityKind, string> = { face: '表面', edge: '边', part: '零件' }

export function previewName(preview: Preview) {
  const version = preview.cad_identity?.version
  return '修订 ' + preview.input_revision + ' · ' + (version ?? preview.id.slice(0, 8))
}

export function elementName(entity: { kind: EntityKind; entity_id: string }) {
  return `${kindName[entity.kind]} ${entity.entity_id.split('/').at(-1)}`
}
