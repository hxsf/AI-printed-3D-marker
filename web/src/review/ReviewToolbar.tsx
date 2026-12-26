import { useEffect } from 'react'
import type { ComponentType, SVGProps } from 'react'
import {
  Anchor, ArrowUpRight, Box, Brush, ChevronDown, CircleDashed, Crosshair, Lasso, Layers2, LocateFixed, MousePointer2,
  Move, Rotate3D, ScanLine, Spline, Target, Type, ZoomIn,
} from 'lucide-react'
import { Menu } from '../workbench/controls'
import { Toolbar } from '../workbench/Dock'
import type { ModelTool, Motion, PickKind } from './picking'
import type { CutMode } from './cutPlanes'

export type ToolbarLayout = 'single' | 'double'
export type CutCommand = { mode: CutMode; relation?: 'parallel' | 'perpendicular'; kind?: 'face' | 'edge' }
type Icon = ComponentType<SVGProps<SVGSVGElement> & { size?: number }>
type Command = {
  id: string; label: string; icon: Icon; available: boolean; run: () => void
  current?: boolean; key?: string; unavailable?: string; help?: string
}

function CadIcon({ size = 16, symbol, ...props }: SVGProps<SVGSVGElement> & {
  size?: number; symbol: 'section' | 'distance' | 'diameter'
}) {
  return <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor"
    strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" {...props}>
    {symbol === 'section' ? <>
      <path d="m12 3 8 4.5v9L12 21l-8-4.5v-9L12 3Zm0 9 8-4.5m-8 4.5L4 7.5m8 4.5V21"/>
      <path d="m2 14 19-5"/>
    </> : symbol === 'diameter' ? <>
      <circle cx="12" cy="12" r="7"/><path d="M3 21 21 3"/>
    </> : <>
      <path d="M3 6v12m18-12v12M4 12h16M8 9l-3 3 3 3m8-6 3 3-3 3"/>
    </>}
  </svg>
}
const SectionIcon: Icon = props => <CadIcon {...props} symbol="section"/>
const DistanceIcon: Icon = props => <CadIcon {...props} symbol="distance"/>
const DiameterIcon: Icon = props => <CadIcon {...props} symbol="diameter"/>

export function ReviewToolbar({ active, density, setTool, sectionReady, openSection, archiveReady, openArchive,
  cut, setCutMode, newCut, shortcutEnabled, onLift, onEnd, placement }: {
  active?: { kind: 'model' | 'section' | 'slice'; tool: ModelTool; cad: boolean; writable: boolean; sectionMark: boolean; ink: boolean; exploded?: boolean; gap?: boolean }
  density: ToolbarLayout
  setTool: (tool: ModelTool) => void
  sectionReady: boolean; openSection: () => void
  archiveReady: boolean; openArchive: () => void
  cut?: CutCommand
  setCutMode: (mode: CutMode, relation?: CutCommand['relation'], kind?: CutCommand['kind']) => void
  newCut: () => void
  shortcutEnabled: boolean
  placement?: Parameters<typeof Toolbar>[0]['placement']
  onLift?: Parameters<typeof Toolbar>[0]['onLift']
  onEnd?: () => void
}) {
  const tool = !cut ? active?.tool : undefined
  const isModel = active?.kind === 'model'
  const rotates = isModel || active?.kind === 'slice'
  const cad = Boolean(active?.cad)
  const editableModel = Boolean(isModel && active?.writable)
  const canMarkModel = editableModel && cad
  const canMarkSection = Boolean(active?.sectionMark)
  const unavailable = active?.exploded ? '复位后可使用精确 CAD 工具' : '当前视图没有此工具所需的可用几何'
  const motion = (value: Motion, label: string, icon: Icon, key?: string, help?: string): Command => ({
    id: `move-${value}`, label, icon, available: Boolean(active && (value !== 'orbit' || rotates)),
    current: tool?.mode === 'move' && tool.motion === value,
    run: () => setTool({ mode: 'move', motion: value }), key, help,
    unavailable: '当前视图不支持三维绕转',
  })
  const pick = (mode: 'pick' | 'mark', kind: PickKind, label: string, icon: Icon, key?: string): Command => ({
    id: `${mode}-${kind}`, label, icon, key,
    available: mode === 'mark' ? canMarkModel || (canMarkSection && kind !== 'face') :
      (kind === 'part' && Boolean(active?.exploded)) || (cad && ((kind !== 'face' && kind !== 'part') || isModel)),
    current: tool?.mode === mode && tool.kind === kind,
    run: () => setTool({ mode, kind }),
  })
  const measure = (method: Extract<ModelTool, { mode: 'measure' }>['method'], label: string, icon: Icon, key?: string): Command => ({
    id: `measure-${method}`, label, icon, key, available: cad,
    current: tool?.mode === 'measure' && tool.method === method,
    run: () => setTool({ mode: 'measure', method }),
  })
  const section = (mode: CutMode, label: string, icon: Icon, relation?: CutCommand['relation'],
    kind?: CutCommand['kind'], key?: string): Command => ({
    id: ['cut', mode, relation, kind].filter(Boolean).join('-'), label, icon, key,
    available: Boolean(isModel && cad && (sectionReady || !['drag', 'coordinates', 'align'].includes(mode))),
    unavailable: isModel && cad ? '请先完成拾取并选择切面' : undefined,
    current: cut?.mode === mode && cut.relation === relation && cut.kind === kind,
    run: () => setCutMode(mode, relation, kind),
  })
  const groups: { label: string; auto: Command; extras: Command[] }[] = [
    { label: '移动', auto: motion('auto', '移动 Auto', Move, 'h', rotates ? '左拖平移 · 右拖旋转 · 滚轮缩放' : '左拖平移 · 滚轮缩放'),
      extras: [motion('orbit', '旋转视图', Rotate3D), motion('pan', '平移视图', Move), motion('zoom', '缩放视图', ZoomIn)] },
    { label: '选择', auto: pick('pick', 'auto', '选择 Auto', MousePointer2, 'v'),
      extras: [pick('pick', 'point', '点', Crosshair), pick('pick', 'edge', '边', Spline),
        pick('pick', 'face', '表面', Layers2), pick('pick', 'part', '零件', Box)] },
    { label: '测量', auto: measure('auto', '测量 Auto', DistanceIcon, 'm'),
      extras: [measure('distance', '两点距离', DistanceIcon),
        ...(isModel && cad && active?.gap ? [measure('gap', '最短距离', DistanceIcon)] : []),
        measure('diameter', '孔径', DiameterIcon)] },
    { label: '标注', auto: pick('mark', 'auto', '标注 Auto', ScanLine, 'a'), extras: [
      pick('mark', 'point', '点', Crosshair), pick('mark', 'edge', '线', Spline), pick('mark', 'face', '面', Layers2),
      { id: 'mark-loop', label: '环选', icon: CircleDashed, available: canMarkModel,
        current: tool?.mode === 'loop', run: () => setTool({ mode: 'loop', kind: 'edge' }) },
      { ...pick('mark', 'edge', '轮廓', Spline), id: 'mark-contour', available: canMarkSection,
        run: () => setTool({ mode: 'mark', kind: 'edge' }) },
      { id: 'mark-lasso', label: '圈选', icon: Lasso, available: Boolean(active?.ink),
        current: tool?.mode === 'ink' && tool.drawing === 'lasso', run: () => setTool({ mode: 'ink', drawing: 'lasso' }) },
      { id: 'mark-brush', label: '画笔', icon: Brush, available: Boolean(active?.ink),
        current: tool?.mode === 'ink' && tool.drawing === 'brush', run: () => setTool({ mode: 'ink', drawing: 'brush' }) },
      { id: 'mark-text', label: '文字', icon: Type, available: Boolean(active?.ink),
        current: tool?.mode === 'ink' && tool.drawing === 'text', run: () => setTool({ mode: 'ink', drawing: 'text' }) },
      { id: 'mark-arrow', label: '箭头', icon: ArrowUpRight, available: Boolean(active?.ink),
        current: tool?.mode === 'ink' && tool.drawing === 'arrow', run: () => setTool({ mode: 'ink', drawing: 'arrow' }) },
    ].filter(command => command.id !== (isModel ? 'mark-contour' : 'mark-edge')) },
    { label: '剖面', auto: section('auto', '剖面 Auto', SectionIcon, undefined, undefined, 's'), extras: [
      { id: 'cut-new', label: '新建切面', icon: SectionIcon, available: Boolean(isModel && cad), run: newCut },
      section('surface', '贴合表面', Box), section('normal-face', '法向 · 选面', Anchor),
      section('normal-edge', '法向 · 选线', Spline), section('drag', '三维拖动', Move),
      section('coordinates', '坐标／角度', Target),
      section('align', '对齐参照 · 平行面', LocateFixed, 'parallel', 'face'),
      section('align', '对齐参照 · 垂直面', LocateFixed, 'perpendicular', 'face'),
      section('align', '对齐参照 · 平行线', LocateFixed, 'parallel', 'edge'),
      section('align', '对齐参照 · 垂直线', LocateFixed, 'perpendicular', 'edge'),
      { id: 'cut-open', label: '打开剖面', icon: SectionIcon, available: sectionReady, run: openSection,
        unavailable: '请先在当前模型选择切面' },
      { id: 'cut-archive', label: '打开剖面 归档', icon: SectionIcon, available: archiveReady, run: openArchive },
    ] },
  ]

  useEffect(() => {
    if (!shortcutEnabled) return
    function activate(event: KeyboardEvent) {
      if (event.defaultPrevented || event.repeat || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey ||
          event.isComposing || (event.target instanceof Element &&
            event.target.closest('input, textarea, select, [contenteditable]:not([contenteditable="false"]), .menu-popover'))) return
      const command = groups.find(({ auto }) => auto.key === event.key.toLowerCase())?.auto
      if (command?.available) { event.preventDefault(); command.run() }
    }
    document.addEventListener('keydown', activate)
    return () => document.removeEventListener('keydown', activate)
  })

  function button(command: Command, label = command.label, close?: () => void) {
    const Icon = command.icon
    return <button type="button" key={command.id} data-command={command.id} data-current={command.current || undefined}
      aria-pressed={command.current} aria-keyshortcuts={command.key?.toUpperCase()} disabled={!command.available}
      title={command.available ? [command.help ?? command.label, command.key?.toUpperCase()].filter(Boolean).join(' · ')
        : command.unavailable ?? unavailable}
      onClick={() => { command.run(); close?.() }}><Icon size={16} aria-hidden="true"/><span>{label}</span></button>
  }

  return <Toolbar placement={placement} density={density} onLift={onLift} onEnd={onEnd}>
    <div className="tool-groups">
      {groups.map(({ label, auto, extras }) => (
        <div className="tool-group" role="group" aria-label={label} key={auto.id}>
          {density === 'double' ? [auto, ...extras].map(command => button(command)) : <>
            {button(auto, label)}
            <Menu label={`${label}工具菜单`} floating pressed={extras.some(command => command.current)}
              trigger={<ChevronDown size={14} aria-hidden="true"/>}>
              {close => extras.map(command => button(command, command.label, close))}
            </Menu>
          </>}
        </div>
      ))}
    </div>
  </Toolbar>
}
