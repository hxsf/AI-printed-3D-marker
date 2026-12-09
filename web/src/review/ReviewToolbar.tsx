import {
  Anchor, ArrowUpRight, Box, ChevronDown, CircleDashed, Crosshair, Layers2, LocateFixed,
  MousePointer2, Move, PenLine, Rotate3D, ScanLine, Spline, Target, Type, ZoomIn,
} from 'lucide-react'
import { Menu } from '../workbench/controls'
import { Toolbar } from '../workbench/Dock'
import type { EntityKind } from './api'
import type { ModelTool, Motion } from './modelScene'
import { kindName } from './names'
import type { CutMode } from './cutPlanes'

export function ReviewToolbar({ active, setTool, write, contour, setContour, sectionReady, openSection, archiveReady, openArchive, cadReady, cutMode, setCutMode, newCut, onLift, onEnd }: {
  active?: { kind: 'model' | 'section'; tool: ModelTool }
  setTool: (tool: ModelTool) => void; write: () => void; sectionReady: boolean
  openSection: () => void
  contour?: boolean; setContour?: () => void
  archiveReady: boolean; openArchive: () => void
  cadReady: boolean; cutMode?: CutMode
  setCutMode: (mode: CutMode, relation?: 'parallel' | 'perpendicular', kind?: 'face' | 'edge') => void
  newCut: () => void
  onLift?: Parameters<typeof Toolbar>[0]['onLift']
  onEnd?: () => void
}) {
  const isModel = active?.kind === 'model'
  const pickers = { face: Layers2, edge: Spline, part: Box }
  const motion = [['orbit', '旋转视图', Rotate3D], ['pan', '平移视图', Move], ['zoom', '缩放视图', ZoomIn]] as const
  const trigger = (Icon: typeof Box, label: string) => <><Icon size={20} strokeWidth={1.6}/><span>{label}</span><ChevronDown size={14}/></>

  return <Toolbar onLift={onLift} onEnd={onEnd}>
    <Menu label="移动" trigger={trigger(Move, '移动')} pressed={active?.tool.mode === 'move'}>
      {close => motion.map(([value, label, Icon]) => <button type="button" key={value}
        disabled={!active || (active.kind === 'section' && value === 'orbit')}
        data-current={active?.tool.mode === 'move' && active.tool.motion === value || undefined}
        onClick={() => { setTool({ mode: 'move', motion: value as Motion }); close() }}><Icon size={17}/>{label}</button>)}
    </Menu>
    <Menu label="选择" trigger={trigger(MousePointer2, '选择')} pressed={active?.tool.mode === 'pick'}>
      {close => (['face', 'edge', 'part'] as const).map(kind => {
        const Icon = pickers[kind]
        return <button type="button" key={kind} disabled={!isModel}
          data-current={active?.tool.mode === 'pick' && active.tool.kind === kind || undefined}
          onClick={() => { setTool({ mode: 'pick', kind }); close() }}><Icon size={17}/>{kindName[kind]}</button>
      })}
    </Menu>
    <Menu label="标注" trigger={trigger(ScanLine, '标注')} pressed={active?.tool.mode === 'mark' || active?.tool.mode === 'loop' || contour}>
      {close => <>
        <button type="button" disabled title="顶点引用尚未接入"><Crosshair size={16}/>点</button>
        {(['edge', 'face'] as const).map(kind => {
          const Icon = pickers[kind]
          return <button type="button" key={kind} disabled={!isModel}
            onClick={() => { setTool({ mode: 'mark', kind: kind as EntityKind }); close() }}>
            <Icon size={16}/>{kind === 'edge' ? '线' : '面'}</button>
        })}
        <button type="button" disabled={!cadReady} data-current={active?.tool.mode === 'loop' || undefined}
          onClick={() => { setTool({ mode: 'loop', kind: 'edge' }); close() }}><CircleDashed size={16}/>环选</button>
        <button type="button" disabled={!setContour} data-current={contour || undefined}
          onClick={() => { setContour?.(); close() }}><Spline size={16}/>轮廓</button>
        <hr/>
        <button type="button" disabled><CircleDashed size={16}/>圈选</button>
        <button type="button" disabled><PenLine size={16}/>画笔</button>
        <button type="button" disabled={!isModel} onClick={() => { write(); close() }}><Type size={16}/>文字</button>
        <button type="button" disabled><ArrowUpRight size={16}/>箭头</button>
      </>}
    </Menu>
    <Menu label="剖面" trigger={trigger(Layers2, '剖面')} pressed={Boolean(cutMode)}>
      {close => <>
        <div className="menu-heading">设置切面</div>
        <button type="button" disabled={!cadReady} onClick={() => { newCut(); close() }}><Layers2 size={16}/>新建切面</button>
        <button type="button" disabled={!cadReady} onClick={() => { setCutMode('surface'); close() }}><Box size={16}/>贴合表面</button>
        <button type="button" disabled={!cadReady} onClick={() => { setCutMode('normal-face'); close() }}><Anchor size={16}/>法向 · 选面</button>
        <button type="button" disabled={!cadReady} onClick={() => { setCutMode('normal-edge'); close() }}><Spline size={16}/>法向 · 选线</button>
        <button type="button" disabled={!cadReady} onClick={() => { setCutMode('drag'); close() }}><Move size={16}/>三维拖动</button>
        <button type="button" disabled={!cadReady} onClick={() => { setCutMode('coordinates'); close() }}><Target size={16}/>坐标／角度</button>
        <button type="button" disabled={!cadReady} onClick={() => { setCutMode('align', 'parallel', 'face'); close() }}>
          <LocateFixed size={16}/>对齐参照 · 平行面</button>
        <button type="button" disabled={!cadReady} onClick={() => { setCutMode('align', 'perpendicular', 'face'); close() }}>
          <LocateFixed size={16}/>对齐参照 · 垂直面</button>
        <button type="button" disabled={!cadReady} onClick={() => { setCutMode('align', 'parallel', 'edge'); close() }}>
          <LocateFixed size={16}/>对齐参照 · 平行线</button>
        <button type="button" disabled={!cadReady} onClick={() => { setCutMode('align', 'perpendicular', 'edge'); close() }}>
          <LocateFixed size={16}/>对齐参照 · 垂直线</button>
        <hr/>
        <button type="button" disabled={!sectionReady} onClick={() => { openSection(); close() }}>
          <Layers2 size={16}/>打开剖面
        </button>
        <button type="button" disabled={!archiveReady} onClick={() => { openArchive(); close() }}>
          <Layers2 size={16}/>打开剖面 <small>归档</small>
        </button>
      </>}
    </Menu>
  </Toolbar>
}
