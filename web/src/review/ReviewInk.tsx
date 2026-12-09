import { useLayoutEffect, useRef, useState } from 'react'
import type { CSSProperties, PointerEvent, ReactNode } from 'react'
import type { CadReference, Reference } from './api'
import type { ExactSection } from './cadReview'
import type { SectionFrameCapture } from './conversation'
import type { CameraPose } from './modelData'
import type { XY } from './picking'

export type InkTool = 'lasso' | 'brush' | 'text' | 'arrow'
type InkFrameCapture = { kind: 'model'; pose: CameraPose; glb_sha256: string; hidden_parts?: string[] } |
  ({ kind: 'section' } & SectionFrameCapture)
export type InkAnchor = { kind: 'model'; reference: Reference; cad_reference?: CadReference } |
  { kind: 'section'; edge_ordinal: number; endpoint?: 'start' | 'end' }
export interface InkSnap { point: XY; anchor: InkAnchor }
export interface InkCapture {
  drawing: InkTool
  points: XY[]
  aspect: number
  frame: InkFrameCapture
  text?: string
  anchors?: (InkAnchor | null)[]
}
export type InkSource = { kind: 'view_ink'; section?: ExactSection } & InkCapture
export type ShowInk = (ink: InkCapture, draftId: string) => void

export interface InkInput {
  drawing: InkTool
  cancelToken?: number
  complete: (ink: InkCapture, show: ShowInk) => void
  hasDraft: (id: string) => boolean
}

interface Gesture {
  pointer: number
  rect: DOMRect
  drawing: InkTool
  frame: InkFrameCapture
  origin: XY
  points: XY[]
  anchors: (InkAnchor | null)[]
}

const pointLimit = 1024
const canSnap = (drawing?: InkTool) => drawing === 'text' || drawing === 'arrow'
const clamp = (value: number) => Math.max(0, Math.min(1, value))
const unit = ([x, y]: XY, rect: DOMRect): XY => [
  Number(clamp((x - rect.left) / rect.width).toFixed(6)),
  Number(clamp((y - rect.top) / rect.height).toFixed(6)),
]
const distance = (a: XY, b: XY, rect: DOMRect) =>
  Math.hypot((a[0] - b[0]) * rect.width, (a[1] - b[1]) * rect.height)
const matchSize = (a: DOMRect, b: DOMRect) => a.width === b.width && a.height === b.height
const ratio = ({ width, height }: DOMRect) => width / height
const labels = { lasso: '圈选', brush: '画笔', text: '文字', arrow: '箭头' }

function arrowHead([[x0, y0], [x1, y1]]: XY[], aspect: number) {
  const dx = (x1 - x0) * aspect, dy = y1 - y0
  const length = Math.hypot(dx, dy)
  if (!length) return ''
  const head = Math.min(0.024 * Math.min(1, aspect), length / 2)
  const x = dx / length * head, y = dy / length * head
  return `M ${x1 - (x + y / 2) / aspect} ${y1 - y + x / 2} L ${x1} ${y1} L ${x1 - (x - y / 2) / aspect} ${y1 - y - x / 2}`
}

export function InkFrame({ input, capture, snap, replay, replayReady, frameKey, children }: {
  input?: InkInput
  capture?: () => InkFrameCapture | undefined
  snap?: (location: XY) => InkSnap | undefined
  replay?: InkSource
  replayReady?: boolean
  frameKey?: string
  children: ReactNode
}) {
  const overlay = useRef<SVGSVGElement>(null)
  const gesture = useRef<Gesture>(undefined)
  const generation = useRef(0)
  const [line, setLine] = useState<{ drawing: InkTool; points: XY[]; aspect: number; text?: string; draftId?: string }>()
  const [hover, setHover] = useState<XY>()
  const clear = () => {
    generation.current++
    const previous = gesture.current
    gesture.current = undefined
    const node = overlay.current
    if (previous && node?.hasPointerCapture(previous.pointer)) node.releasePointerCapture(previous.pointer)
    setLine(undefined)
    setHover(undefined)
  }

  useLayoutEffect(() => {
    clear()
    return () => { generation.current++ }
  }, [input?.cancelToken, input?.drawing, frameKey])

  useLayoutEffect(() => {
    const node = overlay.current
    if (!node || !input) return
    let size = node.getBoundingClientRect()
    const observer = new ResizeObserver(() => {
      const next = node.getBoundingClientRect()
      if (!matchSize(size, next)) clear()
      size = next
    })
    observer.observe(node)
    return () => observer.disconnect()
  }, [input?.drawing, frameKey])

  function sample(event: PointerEvent<SVGSVGElement>, rect: DOMRect, drawing?: InkTool) {
    const cursor: XY = [event.clientX, event.clientY]
    const hit = canSnap(drawing) ? snap?.(cursor) : undefined
    const within = hit && hit.point[0] >= rect.left && hit.point[0] <= rect.right &&
      hit.point[1] >= rect.top && hit.point[1] <= rect.bottom
    return { point: unit(within ? hit.point : cursor, rect), anchor: within ? hit.anchor : null }
  }

  function down(event: PointerEvent<SVGSVGElement>) {
    if (!input || event.button !== 0 || !event.isPrimary || gesture.current) return
    const rect = event.currentTarget.getBoundingClientRect()
    const frame = capture?.()
    if (!frame || !rect.width || !rect.height || ratio(rect) < 0.05 || ratio(rect) > 20) return
    event.preventDefault()
    event.currentTarget.setPointerCapture(event.pointerId)
    const { drawing } = input
    const { point, anchor } = sample(event, rect, drawing)
    gesture.current = { pointer: event.pointerId, frame, rect, drawing,
      origin: [event.clientX, event.clientY], points: [point], anchors: [anchor] }
    setLine({ drawing, points: [point], aspect: ratio(rect) })
    setHover(anchor ? point : undefined)
  }

  function move(event: PointerEvent<SVGSVGElement>) {
    const rect = event.currentTarget.getBoundingClientRect()
    const start = gesture.current
    if (!start) {
      if (canSnap(input?.drawing)) {
        const { point, anchor } = sample(event, rect, input?.drawing)
        setHover(anchor ? point : undefined)
      }
      return
    }
    if (start.pointer !== event.pointerId) return
    if (!matchSize(start.rect, rect) || start.rect.x !== rect.x || start.rect.y !== rect.y) { clear(); return }
    if (start.drawing === 'text') return
    const { point, anchor } = sample(event, rect, start.drawing)
    if (start.drawing === 'arrow') {
      start.points = [start.points[0], point]
      start.anchors[1] = anchor
      setHover(anchor ? point : undefined)
    } else {
      if (distance(start.points.at(-1)!, point, start.rect) < 2) return
      if (start.points.length >= pointLimit) start.points = start.points.filter((_, index) => index % 2 === 0)
      start.points.push(point)
    }
    setLine({ drawing: start.drawing, points: [...start.points], aspect: ratio(rect) })
  }

  function up(event: PointerEvent<SVGSVGElement>) {
    const start = gesture.current
    if (!input || !start || start.pointer !== event.pointerId) return
    move(event)
    if (gesture.current !== start) return
    gesture.current = undefined
    setHover(undefined)
    const { drawing, points } = start
    if (drawing === 'text') {
      if (Math.hypot(event.clientX - start.origin[0], event.clientY - start.origin[1]) > 5) { clear(); return }
    } else if (points.length < (drawing === 'lasso' ? 3 : 2) ||
        !points.some(point => distance(points[0], point, start.rect) >= 5)) { clear(); return }
    if (drawing === 'lasso') {
      const width = Math.max(...points.map(point => point[0])) - Math.min(...points.map(point => point[0]))
      const height = Math.max(...points.map(point => point[1])) - Math.min(...points.map(point => point[1]))
      if (width * start.rect.width < 5 || height * start.rect.height < 5) { clear(); return }
    }
    const aspect = ratio(start.rect)
    const anchors = canSnap(drawing) && start.anchors.some(Boolean) ? start.anchors : undefined
    const completedGeneration = generation.current
    setLine(undefined)
    input.complete({ drawing, points, frame: start.frame, aspect, anchors }, (ink, draftId) => {
      if (generation.current === completedGeneration) setLine({ ...ink, draftId })
    })
  }

  const activeReplay = replayReady ? replay : undefined
  const shown = activeReplay ?? (line?.draftId && !input?.hasDraft(line.draftId) ? undefined : line)
  const coords = shown?.points.map(([x, y]) => `${x} ${y}`).join(' L ')
  const path = shown && shown.drawing !== 'text' && coords &&
    `M ${coords}${shown.drawing === 'lasso' && (replay || !gesture.current) ? ' Z' : ''}`
  const arrow = shown?.drawing === 'arrow' && shown.points.length === 2 ? arrowHead(shown.points, shown.aspect) : undefined
  const textPoint = shown?.text ? shown.points[0] : undefined
  return <div className="ink-host" data-replay={Boolean(replay) || undefined}
    style={replay ? { '--capture-aspect': replay.aspect } as CSSProperties : undefined}>
    <div className="ink-frame">
      {children}
      {(input || activeReplay) && <svg className="ink-layer" ref={overlay} viewBox="0 0 1 1" preserveAspectRatio="none"
        aria-label={replay ? '原视图笔迹' : input && `${labels[input.drawing]}画布`}
        data-ink-mode={replay?.drawing ?? input?.drawing} data-ink-replay={Boolean(replay) || undefined}
        onPointerDown={down} onPointerMove={move} onPointerUp={up} onPointerLeave={() => setHover(undefined)}
        onPointerCancel={clear} onLostPointerCapture={() => { if (gesture.current) clear() }}
        onContextMenu={event => event.preventDefault()} onWheel={event => event.stopPropagation()}>
        {path && <path className="review-stroke" data-kind={shown?.drawing} d={path}/>}
        {arrow && <path className="review-stroke" data-arrowhead d={arrow}/>}
        {hover && <g transform={`translate(${hover[0]} ${hover[1]})`} className="review-ink-snap" aria-hidden="true">
          <path d="M -.009 0 H .009 M 0 -.009 V .009"/>
        </g>}
      </svg>}
      {textPoint && <div className="review-ink-text" data-kind="text" style={{
        left: `${100 * textPoint[0]}%`, top: `${100 * textPoint[1]}%`,
        transform: `translate(${textPoint[0] > 0.55 ? 'calc(-100% - 6px)' : '6px'}, ${textPoint[1] > 0.6 ? 'calc(-100% - 6px)' : '6px'})`,
      }}>{shown?.text}</div>}
    </div>
  </div>
}
