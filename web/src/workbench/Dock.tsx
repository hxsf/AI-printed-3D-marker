import { Fragment, useLayoutEffect, useRef, useState } from 'react'
import type { CSSProperties, DragEvent, ReactNode } from 'react'
import { ChevronDown, ChevronRight, Grip, Pin, Plus, X } from 'lucide-react'
import type { LucideIcon } from 'lucide-react'
import { IconButton, Menu, ResizeHandle } from './controls'

export type Side = 'left' | 'right' | 'bottom'
const sides: Side[] = ['left', 'right', 'bottom']
const sideName: Record<Side, string> = { left: '左侧', right: '右侧', bottom: '底部' }

export interface ToolWindow {
  id: string
  title: string
  icon: LucideIcon
  initialSide: Side
  collapsible?: boolean
  framed?: boolean
  railLabel?: string
  headerActions?: ReactNode
  render: () => ReactNode
}

export interface DockLayout {
  slots: Record<Side, string[]>
  open: string[]
  floating: string[]
  collapsed?: string[]
  sizes: Record<Side, number>
  panelSplit?: number
}

export function Dock({ windows, layout, change, leading, children }: {
  leading?: ReactNode
  windows: ToolWindow[]; layout: DockLayout; change: (change: (value: DockLayout) => DockLayout) => void
  children: (lift: (event: DragEvent, id: string) => void, end: () => void) => ReactNode
}) {
  const [drag, setDrag] = useState<string | null>(null)
  const [over, setOver] = useState<string | null>(null)
  const center = useRef<HTMLElement>(null)
  const floatingStack = useRef<HTMLDivElement>(null)

  useLayoutEffect(() => {
    const stack = floatingStack.current
    const frame = center.current
    if (!frame || !stack?.childElementCount) return
    const controls = Array.from(frame.querySelectorAll('[data-avoid-floating-tools]'))
    let shift = 0
    const placeFloatingTools = () => {
      const panel = stack.getBoundingClientRect()
      const contentHeight = stack.scrollHeight
      const originalTop = panel.top - shift
      let top = originalTop
      // Keep the floating position unless it covers controls, including wrapped rows.
      const bounds = controls.map(control => control.getBoundingClientRect()).sort((a, b) => a.top - b.top)
      for (const control of bounds) {
        if (control.height && panel.left < control.right && control.left < panel.right &&
            top < control.bottom && control.top < top + contentHeight) top = control.bottom + 8
      }
      shift = top - originalTop
      stack.style.translate = shift ? `0 ${shift}px` : ''
      const bottomToolbar = frame.querySelector(':scope > .shared-toolbar[data-placement="bottom"]')
      const visibleBottom = Math.min(bottomToolbar?.getBoundingClientRect().top ??
        frame.getBoundingClientRect().bottom, window.innerHeight)
      const availableHeight = Math.max(0, Math.floor(visibleBottom - top - 8))
      const constrained = contentHeight > availableHeight
      stack.style.maxHeight = constrained ? `${availableHeight}px` : ''
      stack.toggleAttribute('data-scrollable', constrained)
    }
    placeFloatingTools()
    const resize = new ResizeObserver(placeFloatingTools)
    resize.observe(frame)
    resize.observe(stack)
    controls.forEach(control => resize.observe(control))
    window.addEventListener('resize', placeFloatingTools)
    return () => {
      resize.disconnect()
      window.removeEventListener('resize', placeFloatingTools)
      stack.style.translate = ''
      stack.style.maxHeight = ''
      stack.removeAttribute('data-scrollable')
    }
  }, [children, layout])

  const tools = new Map(windows.map(window => [window.id, window]))
  const slots = (side: Side) => layout.slots[side].filter(id => tools.has(id))
  const visible = (side: Side) => slots(side).filter(id => layout.open.includes(id) && !layout.floating.includes(id))
  const hasBottom = slots('bottom').length > 0

  function toggle(id: string) {
    change(layout => ({ ...layout, open: layout.open.includes(id)
      ? layout.open.filter(item => item !== id) : [...layout.open, id] }))
  }

  function move(id: string, side: Side, before?: string) {
    change(layout => {
      const slots = { left: layout.slots.left.filter(item => item !== id),
        right: layout.slots.right.filter(item => item !== id),
        bottom: layout.slots.bottom.filter(item => item !== id) }
      const index = before ? slots[side].indexOf(before) : -1
      slots[side].splice(index < 0 ? slots[side].length : index, 0, id)
      return { ...layout, slots, floating: layout.floating.filter(item => item !== id),
        open: layout.open.includes(id) ? layout.open : [...layout.open, id] }
    })
  }

  function start(event: DragEvent, id: string) {
    event.dataTransfer.setData('application/x-workbench-window', id)
    event.dataTransfer.effectAllowed = 'move'
    setDrag(id)
  }

  function end() {
    setDrag(null)
    setOver(null)
  }

  function target(side: Side, before?: string) {
    const key = before ?? side
    return {
      'data-drop-hover': over === key || undefined,
      onDragOver: (event: DragEvent) => {
        if (!drag || drag === before) return
        event.preventDefault()
        event.stopPropagation()
        event.dataTransfer.dropEffect = 'move'
        setOver(key)
      },
      onDragLeave: () => { setOver(value => value === key ? null : value) },
      onDrop: (event: DragEvent) => {
        if (!drag || drag === before) return
        event.preventDefault()
        event.stopPropagation()
        move(drag, side, before)
        end()
      },
    }
  }

  function panel(id: string, side: Side, floating = false, style?: CSSProperties) {
    const tool = tools.get(id)!
    const collapsed = Boolean(tool.collapsible && layout.collapsed?.includes(id))
    const content = `tool-content-${id}`
    return <section key={id} data-tool={id} data-collapsible={tool.collapsible || undefined} data-collapsed={collapsed || undefined}
      className={`tool-window ${floating ? 'tool-floating' : ''}`} data-framed={tool.framed || undefined} style={style} aria-label={tool.title}>
      <header className="tool-window-header" draggable onDragStart={event => start(event, id)} onDragEnd={end}
        {...target(side, id)}>
        <strong>{tool.title}</strong>
        {tool.headerActions}
        <div className="window-actions">
          {tool.collapsible && <IconButton label={`${collapsed ? '展开' : '折叠'}${tool.title}`} aria-expanded={!collapsed}
            aria-controls={content} onClick={() => change(layout => ({ ...layout, collapsed: collapsed
              ? layout.collapsed?.filter(item => item !== id) : [...(layout.collapsed ?? []), id] }))}>
            {collapsed ? <ChevronRight size={15}/> : <ChevronDown size={15}/>}
          </IconButton>}
          {floating && <IconButton label={`钉住${tool.title}`} onClick={() => move(id, side)}><Pin size={15}/></IconButton>}
          <IconButton label={`关闭${tool.title}`} onClick={() => toggle(id)}><X size={15}/></IconButton>
        </div>
      </header>
      <div className="tool-window-content" id={content} hidden={collapsed}>{!collapsed && tool.render()}</div>
    </section>
  }

  function size(side: Side, delta: number) {
    const max = side === 'bottom' ? 430 : 510
    const min = side === 'bottom' ? 120 : 210
    const value = Math.max(min, Math.min(max, layout.sizes[side] + delta))
    change(layout => ({ ...layout, sizes: { ...layout.sizes, [side]: value } }))
  }

  function dock(side: Side) {
    const ids = visible(side)
    if (!ids.length) return null
    const bottom = side === 'bottom'
    const sign = side === 'left' ? 1 : -1
    const handle = <ResizeHandle direction={bottom ? 'vertical' : 'horizontal'} value={layout.sizes[side]}
      label={`调整${sideName[side]}工具窗尺寸`} onStep={step => size(side, sign * step * 20)}
      onDrag={delta => size(side, sign * delta)}/>
    const pair = ids.filter(id => tools.get(id)?.framed)
    const adjacent = pair.length === 2 && ids.indexOf(pair[1]) === ids.indexOf(pair[0]) + 1
    const split = Math.max(.30, Math.min(.75, layout.panelSplit ?? .64))
    const setSplit = (ratio: number) => change(value => ({
      ...value, panelSplit: Math.max(.30, Math.min(.75, ratio)),
    }))
    return <div className={`dock-group dock-${side}`}>
      {side !== 'left' && handle}
      <div className="dock-stack" style={bottom ? { height: layout.sizes[side] } : { width: layout.sizes[side] }}>
        {ids.map(id => <Fragment key={id}>
          {adjacent && id === pair[1] && <ResizeHandle grip direction={bottom ? 'horizontal' : 'vertical'}
            label="调整对话与项目版本历史分隔" value={Math.round(split * 100)}
            onStep={step => setSplit(split + step * .05)}
            onDrag={delta => {
              const first = document.getElementById(`tool-content-${pair[0]}`)?.parentElement
              const second = document.getElementById(`tool-content-${pair[1]}`)?.parentElement
              if (!first || !second) return
              const size = bottom ? first.offsetWidth + second.offsetWidth : first.offsetHeight + second.offsetHeight
              if (size) setSplit(split + delta / size)
            }}/>}
          {panel(id, side, false, adjacent && pair.includes(id) ? { flex: 2 * (id === pair[0] ? split : 1 - split) } : undefined)}
        </Fragment>)}
      </div>
      {side === 'left' && handle}
    </div>
  }

  function rail(side: Side) {
    return <div className={`tool-rail rail-${side}`} aria-label={`${sideName[side]}工具栏`}>
      <div className="tool-rail-items">{slots(side).map(id => {
        const tool = tools.get(id)!
        const Icon = tool.icon
        return <IconButton key={id} label={tool.title} aria-pressed={layout.open.includes(id)} draggable
          onDragStart={event => start(event, id)} onDragEnd={end} onClick={() => toggle(id)}>
          <Icon size={side === 'bottom' ? 21 : 15} strokeWidth={1.55}/>
          {side !== 'bottom' && <span aria-hidden="true">{tool.railLabel ?? tool.title}</span>}
        </IconButton>
      })}</div>
      {side === 'right' && <Menu label="添加控件" align="end" trigger={<Plus size={23} strokeWidth={1.5}/>}>
        {close => windows.map(tool => <button type="button" key={tool.id} onClick={() => {
          const present = sides.some(side => slots(side).includes(tool.id))
          if (!present) move(tool.id, tool.initialSide)
          else if (!layout.open.includes(tool.id)) toggle(tool.id)
          close()
        }} disabled={layout.open.includes(tool.id)}><tool.icon size={16}/>{tool.title}</button>)}
      </Menu>}
    </div>
  }

  return <div className="dock-root">
    <div className="dock-row">
      {rail('left')}
      {leading}
      {dock('left')}
      <main className="dock-center" ref={center}>
        {children(start, end)}
        <div className="floating-stack" ref={floatingStack}>
          {sides.flatMap(side => slots(side).filter(id => layout.open.includes(id) && layout.floating.includes(id))
            .map(id => panel(id, side, true)))}
        </div>
        {drag && <div className="dock-targets">
          {sides.map(side => <div className={`dock-target target-${side}`} key={side} {...target(side)}>
            {sideName[side]}
          </div>)}
        </div>}
      </main>
      {dock('right')}
      {rail('right')}
    </div>
    {dock('bottom')}
    {hasBottom && rail('bottom')}
  </div>
}

export function Toolbar({ children, onLift, onEnd, density, placement }: {
  children: ReactNode; onLift?: (event: DragEvent) => void; onEnd?: () => void; density?: 'single' | 'double'; placement?: 'top' | 'bottom'
}) {
  return <div className="shared-toolbar" data-density={density} data-placement={placement} role="toolbar" aria-label="公共工具栏">
    {onLift && <span className="toolbar-grip" draggable title="拖动工具栏" onDragStart={onLift} onDragEnd={onEnd}>
      <Grip size={16}/>
    </span>}
    {children}
  </div>
}
