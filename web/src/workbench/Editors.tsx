import { useEffect, useId, useState } from 'react'
import type { CSSProperties, DragEvent, PointerEventHandler, ReactNode } from 'react'
import { Ellipsis, PanelBottom, PanelRight, X } from 'lucide-react'
import type { LucideIcon } from 'lucide-react'
import { IconButton, Menu, ResizeHandle } from './controls'
import { groups } from './editorTree'
import type { EditorTree, Placement } from './editorTree'

export type TabLabels = 'icon' | 'prefix' | 'both'

export interface TabDescriptor {
  id: string; name: string; typeName: string; source: string; icon: LucideIcon; color?: string; archiveId?: string
}

export function Editors({ tree, tabs, focused, labels, versionMarks, activate, close, move, resize, render }: {
  tree: EditorTree; tabs: Record<string, TabDescriptor>; focused: string | null; labels: TabLabels; versionMarks: 'auto' | 'off'
  activate: (tab: string, selectTarget?: boolean) => void; close: (tab: string) => void
  move: (tab: string, group: string, placement: Placement, before?: string) => void
  resize: (splitId: string, ratio: number) => void; render: (tab: string) => ReactNode
}) {
  const [drag, setDrag] = useState<string | null>(null)
  const [hover, setHover] = useState<string | null>(null)

  useEffect(() => {
    if (!focused) return
    const tab = document.getElementById(`tab-${focused}`)?.parentElement
    const strip = tab?.parentElement
    if (!tab || !strip) return
    const label = tab.getBoundingClientRect()
    const visible = strip.getBoundingClientRect()
    if (label.left < visible.left) strip.scrollLeft += label.left - visible.left
    else if (label.right > visible.right) strip.scrollLeft += label.right - visible.right
  }, [focused, tree])

  function target(group: string, placement: Placement, before?: string) {
    const id = `${group}/${placement}/${before ?? ''}`
    return {
      'data-drop-hover': hover === id || undefined,
      onDragOver: (event: DragEvent) => {
        if (!drag) return
        event.preventDefault()
        event.stopPropagation()
        event.dataTransfer.dropEffect = 'move'
        setHover(id)
      },
      onDragLeave: () => setHover(value => value === id ? null : value),
      onDrop: (event: DragEvent) => {
        if (!drag) return
        event.preventDefault()
        event.stopPropagation()
        move(drag, group, placement, before)
        setDrag(null)
        setHover(null)
      },
    }
  }

  const archives = versionMarks === 'auto'
    ? [...new Set(groups(tree).flatMap(group => group.tabs.map(id => tabs[id]?.archiveId))
        .filter((id): id is string => Boolean(id)))].sort()
    : []
  const badges = new Map<string, { short: string; hue: number }>()
  const usedHues = new Set<number>()
  if (archives.length > 1) {
    for (const id of archives) {
      let length = 6
      while (length < id.length && archives.some(other => other !== id && other.startsWith(id.slice(0, length)))) length += 1
      let hue = [...id].reduce((sum, char) => (sum * 31 + char.charCodeAt(0)) % 360, 0)
      while (usedHues.has(hue) && usedHues.size < 360) hue = (hue + 47) % 360
      usedHues.add(hue)
      badges.set(id, { short: id.slice(0, length), hue })
    }
  }

  function node(tree: EditorTree): ReactNode {
    if (tree.type === 'split') {
      const horizontal = tree.direction === 'horizontal'
      return <div className={`editor-split split-${tree.direction}`} key={tree.id} id={`split-${tree.id}`}>
        <div className="split-child" style={{ flex: tree.ratio }}>{node(tree.first)}</div>
        <ResizeHandle direction={tree.direction} label={horizontal ? '调整分屏宽度' : '调整分屏高度'}
          value={Math.round(tree.ratio * 100)} onStep={step => resize(tree.id, tree.ratio + step * 0.05)}
          onDrag={delta => {
            const container = document.getElementById(`split-${tree.id}`)
            const length = horizontal ? container?.clientWidth : container?.clientHeight
            if (length) resize(tree.id, tree.ratio + delta / length)
          }}/>
        <div className="split-child" style={{ flex: 1 - tree.ratio }}>{node(tree.second)}</div>
      </div>
    }

    const active = tree.active
    return <section className="editor-pane" key={tree.id} data-focused={focused === active || undefined}
      onPointerDown={() => { if (active) activate(active) }}
      onFocus={() => { if (active && active !== focused) activate(active) }}>
      <div className="editor-tabs">
        <div role="tablist" className="tab-list" {...target(tree.id, 'tabs')}
          onKeyDown={event => {
            const offset = event.key === 'ArrowRight' ? 1 : event.key === 'ArrowLeft' ? -1 : 0
            if (!offset || !active || tree.tabs.length < 2) return
            event.preventDefault()
            const next = tree.tabs[(tree.tabs.indexOf(active) + offset + tree.tabs.length) % tree.tabs.length]
            activate(next, true)
            document.getElementById(`tab-${next}`)?.focus()
          }}>
          {tree.tabs.map(id => {
            const tab = tabs[id]
            if (!tab) return null
            const title = `${tab.typeName} · ${tab.name} · ${tab.source}`
            const badge = tab.archiveId ? badges.get(tab.archiveId) : undefined
            return <div className="tab" key={id} data-active={active === id || undefined}
              draggable onDragStart={event => {
                event.dataTransfer.setData('application/x-workbench-tab', id)
                event.dataTransfer.effectAllowed = 'move'
                setDrag(id)
              }} onDragEnd={() => { setDrag(null); setHover(null) }} {...target(tree.id, 'tabs', id)}>
              <button type="button" role="tab" id={`tab-${id}`} aria-controls={`viewer-${id}`}
                title={title} aria-label={title} aria-selected={active === id}
                // Let an inactive tab finish its click before the pane can scroll
                // the previous active tab into view. Keyboard focus still enters
                // a group's active tab via its existing tabIndex.
                onPointerDown={event => event.stopPropagation()}
                onFocus={event => {
                  event.stopPropagation()
                  if (id === active && id !== focused) activate(id, true)
                }}
                tabIndex={active === id ? 0 : -1} onClick={() => activate(id, true)}>
                {labels !== 'prefix' ? <tab.icon size={15} style={{ color: tab.color }}/> :
                  tab.color && <span className="tab-color" style={{ background: tab.color }} aria-hidden="true"/>}
                <span>{labels !== 'icon' && `${tab.typeName}：`}{tab.name}</span>
                {badge && <span className="tab-version" aria-hidden="true" title={tab.archiveId}
                  style={{ '--version-hue': badge.hue } as CSSProperties}>{badge.short}</span>}
              </button>
              <IconButton label={`关闭标签 ${tab.name}`} onClick={() => close(id)}><X size={13}/></IconButton>
            </div>
          })}
        </div>
        {active && tree.tabs.length > 1 && <Menu label="拆分视图" align="end" trigger={<Ellipsis size={17}/>}>
          {done => <>
            <button onClick={() => { move(active, tree.id, 'right'); done() }}><PanelRight size={16}/>左右分屏</button>
            <button onClick={() => { move(active, tree.id, 'bottom'); done() }}><PanelBottom size={16}/>上下分屏</button>
          </>}
        </Menu>}
      </div>
      <div className="editor-body" role="tabpanel" id={active ? `viewer-${active}` : undefined}
        aria-labelledby={active ? `tab-${active}` : undefined}>
        {active ? render(active) : <div className="viewport-message">从对话或项目版本历史打开预览</div>}
        {drag && <div className="split-targets">
          {(['left', 'right', 'top', 'bottom', 'tabs'] as const).map(placement =>
            <div key={placement} className={`split-target split-target-${placement}`} {...target(tree.id, placement)} />)}
        </div>}
      </div>
    </section>
  }

  return <div className="editors">{node(tree)}</div>
}

export function Viewer({ controls, status, onPointerDownCapture, children }: {
  controls?: ReactNode; status?: ReactNode; children: ReactNode
  onPointerDownCapture?: PointerEventHandler<HTMLDivElement>
}) {
  return <div className="viewer" onPointerDownCapture={onPointerDownCapture}>
    {controls && <div className="viewer-controls">{controls}</div>}
    <div className="viewer-content">{children}</div>
    {status && <div className="viewer-status">{status}</div>}
  </div>
}

export function Modal({ title, children, dismiss, closeLabel = '关闭标注编辑', trapFocus }: {
  title: string; children: ReactNode; dismiss: () => void; closeLabel?: string; trapFocus?: boolean
}) {
  const titleId = useId()
  useEffect(() => {
    function key(event: KeyboardEvent) { if (event.key === 'Escape') dismiss() }
    document.addEventListener('keydown', key)
    return () => document.removeEventListener('keydown', key)
  }, [dismiss])
  return <div className="editor-popover">
    <section className="editor-popover-card" role="dialog" aria-labelledby={titleId} aria-modal={trapFocus || undefined}
      onKeyDown={event => {
        if (!trapFocus || event.key !== 'Tab') return
        const items = event.currentTarget.querySelectorAll<HTMLElement>('button:not([disabled]), textarea:not([disabled])')
        const edge = event.shiftKey ? items[0] : items[items.length - 1]
        if (event.target !== edge) return
        event.preventDefault()
        const target = event.shiftKey ? items[items.length - 1] : items[0]
        target?.focus()
      }}>
      <header><strong id={titleId}>{title}</strong><IconButton label={closeLabel} onClick={dismiss}><X size={16}/></IconButton></header>
      {children}
    </section>
  </div>
}
