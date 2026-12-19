import { createCut } from '../review/cutPlanes'
import type { CutPlane } from '../review/cutPlanes'
import type { Section } from '../review/api'
import { activateTab, groups, placeTab } from '../workbench/editorTree'
import type { EditorTree } from '../workbench/editorTree'

export function cloneDraftCut(cut: CutPlane, owner: string): CutPlane {
  // Keep the physical plane and its revision. Archive-specific references belong
  // to the frozen preview, so draft cuts continue from their resolved coordinates.
  const { source: _source, alignment: _alignment, aligned: _aligned, ...plane } = cut
  return { ...plane, id: `${owner}-${cut.id}`, previewId: owner }
}

export function cutForRevision(cut: CutPlane, previewId: string): CutPlane {
  const staleSource = cut.source && cut.source.reference.preview_id !== previewId
  const staleAlignment = cut.alignment && cut.alignment.reference.preview_id !== previewId
  return staleSource || staleAlignment ? { ...cut, ...(staleSource && { source: undefined }),
    ...(staleAlignment && { aligned: undefined, alignment: undefined }) } : cut
}

export function archivedDraftCut(owner: string, section: Section): CutPlane {
  const cut = createCut(owner, 0, section.plane.origin, section.plane.normal)
  return { ...cut, id: `${owner}-archive-cut`, name: section.plane.equation, horizontal: section.plane.horizontal_axis }
}

export function placeDraftViews(tree: EditorTree, model: string, sourceModel: string, focused: string | null,
  sections: { id: string; from: string; visible: boolean }[], isSection: (id: string) => boolean) {
  const panes = groups(tree)
  const existing = panes.find(group => group.tabs.includes(model))
  const modelPane = existing ?? panes.find(group => group.tabs.includes(sourceModel)) ??
    panes.find(group => focused && group.tabs.includes(focused)) ?? panes[0]
  let next = existing ? tree : placeTab(tree, model, modelPane.id, 'tabs')
  for (const section of sections.filter(section => section.visible)) {
    const group = groups(next)
    if (group.some(pane => pane.tabs.includes(section.id))) {
      next = activateTab(next, section.id)
      continue
    }
    const neighbor = group.find(pane => pane.id !== modelPane.id && pane.tabs.includes(section.from)) ??
      group.find(pane => pane.id !== modelPane.id && pane.tabs.some(isSection))
    next = placeTab(next, section.id, neighbor?.id ?? modelPane.id, neighbor ? 'tabs' : 'right')
  }
  return activateTab(next, model)
}
