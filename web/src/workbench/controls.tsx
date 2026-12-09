import { useEffect, useRef, useState } from 'react'
import type { ButtonHTMLAttributes, ReactNode } from 'react'

export function IconButton({ label, children, ...props }: ButtonHTMLAttributes<HTMLButtonElement> & {
  label: string; children: ReactNode
}) {
  return <button type="button" className="icon-button" aria-label={label} title={label} {...props}>{children}</button>
}

export function Menu({ label, trigger, children, className = '', align = 'start', pressed, floating }: {
  label: string; trigger: ReactNode; children: (close: () => void) => ReactNode
  className?: string; align?: 'start' | 'end'; pressed?: boolean; floating?: boolean
}) {
  const ref = useRef<HTMLDivElement>(null)
  const button = useRef<HTMLButtonElement>(null)
  const [open, setOpen] = useState(false)
  const [anchor, setAnchor] = useState<{ left: number; top?: number; bottom?: number }>()
  useEffect(() => {
    if (!floating || !open) return
    function place() {
      const node = button.current
      if (!node) return
      const box = node.getBoundingClientRect()
      const parent = node.closest('.tool-group')?.getBoundingClientRect() ?? box
      const above = node.closest('.dock-bottom, .shared-toolbar[data-placement="bottom"]') || window.innerHeight - box.bottom < 265
      const left = Math.max(4, Math.min(parent.left, window.innerWidth - 220))
      setAnchor(above ? { left, bottom: window.innerHeight - box.top + 4 } : { left, top: box.bottom + 4 })
    }
    place()
    window.addEventListener('resize', place)
    window.addEventListener('scroll', place, true)
    return () => {
      window.removeEventListener('resize', place)
      window.removeEventListener('scroll', place, true)
    }
  }, [floating, open])
  useEffect(() => {
    if (!open) return
    function outside(event: PointerEvent) {
      if (!ref.current?.contains(event.target as Node)) setOpen(false)
    }
    function escape(event: KeyboardEvent) {
      if (event.key === 'Escape') {
        event.stopPropagation()
        setOpen(false)
        button.current?.focus()
      }
    }
    document.addEventListener('pointerdown', outside)
    document.addEventListener('keydown', escape, true)
    return () => {
      document.removeEventListener('pointerdown', outside)
      document.removeEventListener('keydown', escape, true)
    }
  }, [open])
  return <div className={`menu ${className}`} ref={ref}>
    <button type="button" ref={button} title={label} aria-label={label} aria-expanded={open}
      data-current={pressed || undefined} onClick={() => setOpen(!open)}>{trigger}</button>
    {open && <div className={`menu-popover menu-${align}${floating ? ' menu-floating' : ''}`} style={floating ? anchor : undefined}>
      {children(() => { setOpen(false); button.current?.focus() })}
    </div>}
  </div>
}

export function ResizeHandle({ direction, value, label, onStep, onDrag, grip }: {
  direction: 'horizontal' | 'vertical'; value: number; label: string; grip?: boolean
  onStep: (delta: number) => void; onDrag: (delta: number) => void
}) {
  const start = useRef<{ position: number; update: typeof onDrag } | null>(null)
  const position = (event: { clientX: number; clientY: number }) =>
    direction === 'horizontal' ? event.clientX : event.clientY
  return <div className={`resize-handle resize-${direction}`} tabIndex={0} role="separator" data-grip={grip || undefined}
    aria-label={label} aria-valuenow={value} aria-orientation={direction === 'horizontal' ? 'vertical' : 'horizontal'}
    onPointerDown={event => {
      if (event.button !== 0) return
      if (grip) event.preventDefault()
      start.current = { position: position(event), update: onDrag }
      event.currentTarget.setPointerCapture(event.pointerId)
    }}
    onPointerMove={event => start.current?.update(position(event) - start.current.position)}
    onLostPointerCapture={() => { start.current = null }}
    onKeyDown={event => {
      const keys = direction === 'horizontal' ? ['ArrowLeft', 'ArrowRight'] : ['ArrowUp', 'ArrowDown']
      if (!keys.includes(event.key)) return
      event.preventDefault()
      onStep(event.key === keys[0] ? -1 : 1)
    }} />
}

export function ViewportMessage({ title, detail, action }: { title: string; detail?: string; action?: () => void }) {
  return <div className="viewport-message" role="status">
    <strong>{title}</strong>
    {detail && <p>{detail}</p>}
    {action && <button type="button" onClick={action}>重试</button>}
  </div>
}
