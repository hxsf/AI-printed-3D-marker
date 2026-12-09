export type Direction = 'horizontal' | 'vertical'
export type Placement = 'tabs' | 'left' | 'right' | 'top' | 'bottom'

export interface TabGroup {
  type: 'group'
  id: string
  tabs: string[]
  active: string | null
}

interface Split {
  type: 'split'
  id: string
  direction: Direction
  ratio: number
  first: EditorTree
  second: EditorTree
}

export type EditorTree = TabGroup | Split
export const group = (id: string, tabs: string[] = []): TabGroup =>
  ({ type: 'group', id, tabs, active: tabs[0] ?? null })

export function groups(tree: EditorTree): TabGroup[] {
  return tree.type === 'group' ? [tree] : [...groups(tree.first), ...groups(tree.second)]
}

function transform(tree: EditorTree, id: string, update: (tree: EditorTree) => EditorTree): EditorTree {
  if (tree.id === id) return update(tree)
  if (tree.type === 'group') return tree
  return { ...tree, first: transform(tree.first, id, update), second: transform(tree.second, id, update) }
}

export function activateTab(tree: EditorTree, id: string) {
  const parent = groups(tree).find(group => group.tabs.includes(id))
  return parent ? transform(tree, parent.id, node => ({ ...node, active: id })) : tree
}

function collapse(tree: EditorTree): EditorTree {
  if (tree.type === 'group') return tree
  const first = collapse(tree.first)
  const second = collapse(tree.second)
  if (first.type === 'group' && !first.tabs.length) return second
  if (second.type === 'group' && !second.tabs.length) return first
  return { ...tree, first, second }
}

function remove(tree: EditorTree, id: string): EditorTree {
  if (tree.type === 'split') return { ...tree, first: remove(tree.first, id), second: remove(tree.second, id) }
  const index = tree.tabs.indexOf(id)
  if (index < 0) return tree
  const tabs = tree.tabs.filter(tab => tab !== id)
  return { ...tree, tabs, active: tree.active === id ? tabs[Math.min(index, tabs.length - 1)] ?? null : tree.active }
}

export function closeTab(tree: EditorTree, id: string) {
  return collapse(remove(tree, id))
}

export function placeTab(tree: EditorTree, id: string, target: string, placement: Placement, before?: string) {
  if (id === before) return tree
  const tabGroup = groups(tree).find(group => group.id === target)
  if (!tabGroup) return tree
  const stripped = remove(tree, id)
  return collapse(transform(stripped, target, node => {
    if (node.type !== 'group') return node
    if (placement === 'tabs' || !node.tabs.length) {
      const tabs = [...node.tabs]
      const index = before ? tabs.indexOf(before) : -1
      tabs.splice(index < 0 ? tabs.length : index, 0, id)
      return { ...node, tabs, active: id }
    }
    const leading = placement === 'left' || placement === 'top'
    const newGroup = group(crypto.randomUUID(), [id])
    return {
      type: 'split',
      id: crypto.randomUUID(),
      direction: placement === 'left' || placement === 'right' ? 'horizontal' : 'vertical',
      ratio: 0.5,
      first: leading ? newGroup : node,
      second: leading ? node : newGroup,
    }
  }))
}

export function resizeSplit(tree: EditorTree, id: string, ratio: number) {
  return transform(tree, id, node => node.type === 'split'
    ? { ...node, ratio: Math.max(0.17, Math.min(0.83, ratio)) } : node)
}
