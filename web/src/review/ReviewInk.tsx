import { useLayoutEffect, useRef, useState } from 'react'
import type { CSSProperties, PointerEvent, ReactNode } from 'react'
import type { ExactSection } from './cadReview'
import type { SectionFrameCapture } from './conversation'
import type { CameraPose } from './modelData'
import type { XY } from './picking'

export type InkTool = 'lasso' | 'brush'
type InkFrameCapture = { kind: 'model'; pose: CameraPose; glb_sha256: string } |
  ({ kind: 'section' } & SectionFrameCapture)
export interface InkCapture {
  drawing: InkTool
  points: XY[]
  aspect: number
  frame: InkFrameCapture
}
export type InkSource = { kind: 'view_ink'; section?: ExactSection } & InkCapture

export interface InkInput {
  drawing: InkTool
  cancelToken?: number
  complete: (ink: InkCapture) => string | undefined
  hasDraft: (id: string) => boolean
}

interface Gesture {
  pointer: number
  rect: DOMRect
  drawing: InkTool
  frame: InkFrameCapture
  points: XY[]
}

const pointLimit = 1024
const clamp = (value: number) => Math.max(0, Math.min(1, value))
const unit = (event: PointerEvent, rect: DOMRect): XY => [
  Number(clamp((event.clientX - rect.left) / rect.width).toFixed(6)),
  Number(clamp((event.clientY - rect.top) / rect.height).toFixed(6)),
]
const distance = (a: XY, b: XY, rect: DOMRect) =>
  Math.hypot((a[0] - b[0]) * rect.width, (a[1] - b[1]) * rect.height)
const matchSize = (a: DOMRect, b: DOMRect) => a.width === b.width && a.height === b.height
const ratio = ({ width, height }: DOMRect) => width / height

export function InkFrame({ input, capture, replay, replayReady, frameKey, children }: {
  input?: InkInput
  capture?: () => InkFrameCapture | undefined
  replay?: InkSource
  replayReady?: boolean
  frameKey?: string
  children: ReactNode
}) {
  const overlay = useRef<SVGSVGElement>(null)
  const gesture = useRef<Gesture>(undefined)
  const [line, setLine] = useState<{ drawing: InkTool; points: XY[]; draftId?: string }>()
  const clear = () => {
    const previous = gesture.current
    gesture.current = undefined
    const node = overlay.current
    if (previous && node?.hasPointerCapture(previous.pointer)) node.releasePointerCapture(previous.pointer)
    setLine(undefined)
  }

  useLayoutEffect(() => {
    clear()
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

  function down(event: PointerEvent<SVGSVGElement>) {
    if (!input || event.button !== 0 || !event.isPrimary || gesture.current) return
    const rect = event.currentTarget.getBoundingClientRect()
    const frame = capture?.()
    if (!frame || !rect.width || !rect.height || ratio(rect) < 0.05 || ratio(rect) > 20) return
    event.preventDefault()
    event.currentTarget.setPointerCapture(event.pointerId)
    gesture.current = { pointer: event.pointerId, frame, rect, drawing: input.drawing, points: [unit(event, rect)] }
    setLine({ drawing: input.drawing, points: [...gesture.current.points] })
  }

  function move(event: PointerEvent<SVGSVGElement>) {
    const start = gesture.current
    if (!start || start.pointer !== event.pointerId) return
    const rect = event.currentTarget.getBoundingClientRect()
    if (!matchSize(start.rect, rect) || start.rect.x !== rect.x || start.rect.y !== rect.y) { clear(); return }
    const next = unit(event, rect)
    if (distance(start.points.at(-1)!, next, start.rect) < 2) return
    if (start.points.length >= pointLimit) start.points = start.points.filter((_, index) => index % 2 === 0)
    start.points.push(next)
    setLine({ drawing: start.drawing, points: [...start.points] })
  }

  function up(event: PointerEvent<SVGSVGElement>) {
    const start = gesture.current
    if (!input || !start || start.pointer !== event.pointerId) return
    move(event)
    if (gesture.current !== start) return
    gesture.current = undefined
    const points = start.points
    if (points.length < (start.drawing === 'lasso' ? 3 : 2) ||
        !points.some(point => distance(points[0], point, start.rect) >= 5)) { clear(); return }
    if (start.drawing === 'lasso') {
      const width = Math.max(...points.map(point => point[0])) - Math.min(...points.map(point => point[0]))
      const height = Math.max(...points.map(point => point[1])) - Math.min(...points.map(point => point[1]))
      if (width * start.rect.width < 5 || height * start.rect.height < 5) { clear(); return }
    }
    const draftId = input.complete({ drawing: start.drawing, points, frame: start.frame, aspect: ratio(start.rect) })
    setLine(draftId ? { drawing: start.drawing, points, draftId } : undefined)
  }

  const activeReplay = replayReady ? replay : undefined
  const shown = activeReplay ?? (line?.draftId && !input?.hasDraft(line.draftId) ? undefined : line)
  const coords = shown?.points.map(([x, y]) => `${x} ${y}`).join(' L ')
  const path = shown && coords && `M ${coords}${shown.drawing === 'lasso' && (replay || !gesture.current) ? ' Z' : ''}`
  return <div className="ink-host" data-replay={Boolean(replay) || undefined}
    style={replay ? { '--capture-aspect': replay.aspect } as CSSProperties : undefined}>
    <div className="ink-frame">
      {children}
      {(input || activeReplay) && <svg className="ink-layer" ref={overlay} viewBox="0 0 1 1" preserveAspectRatio="none"
        aria-label={replay ? '原视图笔迹' : input?.drawing === 'lasso' ? '圈选画布' : '画笔画布'}
        data-ink-mode={replay?.drawing ?? input?.drawing} data-ink-replay={Boolean(replay) || undefined}
        onPointerDown={down} onPointerMove={move} onPointerUp={up}
        onPointerCancel={clear} onLostPointerCapture={() => { if (gesture.current) clear() }}
        onContextMenu={event => event.preventDefault()} onWheel={event => event.stopPropagation()}>
        {path && <path className="review-stroke" data-kind={shown?.drawing} d={path}/>}
      </svg>}
    </div>
  </div>
}
