import { useMemo, useState } from 'react'
import { ArrowLeftRight, Scan } from 'lucide-react'
import { IconButton } from '../workbench/controls'
import { Viewer } from '../workbench/Editors'
import { useExactSection } from './cadReview'
import type { CutPlane } from './cutPlanes'
import { planeBasis } from './cutPlanes'
import type { DiffHighlight } from './geometricDiff'
import { previewName } from './names'
import { sectionDrawing, sectionHome, sectionWindow } from './sectionDrawing'
import type { SectionViewState } from './sectionDrawing'
import { SectionViewport } from './SectionViewport'

export function PairedSections({ highlight, cut }: { highlight: DiffHighlight; cut: CutPlane }) {
  const { pair, region } = highlight
  const base = useExactSection(pair.base, cut)
  const candidate = useExactSection(pair.candidate, cut)
  const [viewOverride, change] = useState<SectionViewState>()
  const a = base.state.phase === 'ready' ? base.state.result : undefined
  const b = candidate.state.phase === 'ready' ? candidate.state.result : undefined
  const window = useMemo(() => {
    if (!a || !b) return
    const basis = planeBasis(cut)
    const before = sectionDrawing(a, basis)
    const after = sectionDrawing(b, basis)
    if (!before || !after) return
    return sectionWindow({
      minX: Math.min(before.minX, after.minX), maxX: Math.max(before.maxX, after.maxX),
      minY: Math.min(before.minY, after.minY), maxY: Math.max(before.maxY, after.maxY),
    })
  }, [a, b, cut])
  const view = viewOverride ?? (window ? focusWindow(window, region.bbox_mm) : sectionHome)
  return <Viewer controls={<>
    <span className="section-equation">{cut.name}</span>
    <IconButton label="适合对比窗口" onClick={() => change({ ...sectionHome, flipped: view.flipped })}><Scan size={16}/></IconButton>
    <IconButton label="翻转剖面观察方向" aria-pressed={view.flipped}
      onClick={() => change({ ...view, flipped: !view.flipped, x: -view.x })}><ArrowLeftRight size={16}/></IconButton>
  </>}>
    <div className="paired-sections">
      {([['基准剖面', pair.base, base, a], ['候选剖面', pair.candidate, candidate, b]] as const)
        .map(([label, preview, query, section], index) => <section key={preview.id} aria-label={label}>
          <header><strong>{label}</strong><span>{previewName(preview)}</span></header>
          <SectionViewport hideControls id={`${cut.id}-${index}`} cut={cut} section={section} drawingWindow={window}
            view={view} change={change} source={previewName(preview)} motion="pan"
            retry={query.retry}
            error={query.state.phase === 'error' || query.state.phase === 'timeout' ? query.state.detail : undefined}
            timedOut={query.state.phase === 'timeout'} onViewport={() => {}} onFrame={() => {}}/>
        </section>)}
    </div>
  </Viewer>
}

function focusWindow(window: ReturnType<typeof sectionWindow>, bounds: DiffHighlight['region']['bbox_mm']) {
  const { min, max } = bounds
  const zoom = Math.max(1, Math.min(3, window.w / (Math.max(7, max[0] - min[0]) * 2.4)))
  const centerX = (min[0] + max[0]) / 2
  const centerY = -(min[2] + max[2]) / 2
  return { ...sectionHome, zoom,
    x: (window.middle - centerX) * zoom,
    y: window.y + window.h / 2 - centerY * zoom }
}
