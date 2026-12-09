import { useEffect, useMemo, useRef, useState } from 'react'
import {
  Box, ChevronDown, History as HistoryIcon, Layers2, LayoutTemplate, MessageSquare,
  PanelBottom, PanelLeft, PanelRight, RotateCcw, Tags, Wrench,
} from 'lucide-react'
import { ThemeSwitch } from '../theme/ThemeSwitch'
import type { Theme } from '../theme/ThemeSwitch'
import { Dock } from '../workbench/Dock'
import type { DockLayout, ToolWindow } from '../workbench/Dock'
import { Editors, Modal } from '../workbench/Editors'
import type { TabDescriptor, TabLabels } from '../workbench/Editors'
import { activateTab, closeTab, group, groups, placeTab, resizeSplit } from '../workbench/editorTree'
import type { EditorTree, Placement } from '../workbench/editorTree'
import { Menu, ViewportMessage } from '../workbench/controls'
import { usePreference } from '../workbench/preferences'
import { assetUrl, checkReference, errorMessage, loadProject, loadSection, readAnnotations, saveAnnotation } from './api'
import type { Annotation, Preview } from './api'
import { elementName, previewName } from './names'
import { ModelViewport } from './ModelViewport'
import type { CameraPose, Selection } from './modelData'
import type { ModelTool } from './modelScene'
import { SectionViewport } from './SectionViewport'
import { sectionHome } from './sectionDrawing'
import type { SectionViewState } from './sectionDrawing'
import { AnnotationList, Conversation, emptyDraft, History, SnapshotDetails } from './ReviewPanels'
import type { Density, Draft } from './ReviewPanels'
import { ReviewToolbar } from './ReviewToolbar'
import { useResource } from './useResource'

type ViewKind = 'model' | 'section'
interface View {
  id: string
  preview: Preview
  kind: ViewKind
}
interface ViewState {
  pose?: CameraPose
  sectionView?: SectionViewState
  tool?: ModelTool
  selection?: Selection | null
  annotationId?: string
}
interface EditorLayout { tree: EditorTree; focused: string | null; initialized: boolean }
interface AnnotationEditor { view: View; selection: Selection; text: string }
interface AnnotationView { pose?: CameraPose; point?: Selection['point'] }

const defaultTool: ModelTool = { mode: 'pick', kind: 'face' }
const viewId = (previewId: string, kind: ViewKind) => `${kind}-${previewId}`
const defaultDock: DockLayout = {
  slots: { left: ['chat', 'history'], right: ['navigator'], bottom: [] },
  open: ['chat', 'navigator', 'toolbar'],
  floating: ['navigator'],
  sizes: { left: 290, right: 254, bottom: 220 },
}
const bottomDock: DockLayout = {
  ...defaultDock,
  slots: { left: ['history'], right: ['navigator'], bottom: ['chat'] },
  open: ['chat', 'navigator', 'toolbar'],
  floating: [],
}
const reviewDock: DockLayout = {
  ...defaultDock,
  slots: { left: ['chat', 'history'], right: ['navigator', 'annotations'], bottom: [] },
  open: ['history', 'annotations', 'toolbar'],
  floating: ['navigator'],
}

function ReviewCanvas({ view, state, theme, showPlane, onChange, onPick, onViewport }: {
  view: View; state: ViewState; theme: Theme; showPlane: boolean
  onChange: (change: Partial<ViewState>) => void; onPick: (selection: Selection | null) => void
  onViewport: (ratio: number) => void
}) {
  const section = useResource(view.kind === 'section' || showPlane ? view.preview.id : undefined,
    signal => loadSection(view.preview, signal))
  const tool = state.tool ?? defaultTool
  if (view.kind === 'section') return <SectionViewport id={view.id} section={section.data} error={section.error}
    retry={section.retry} view={state.sectionView ?? sectionHome}
    change={sectionView => onChange({ sectionView })} motion={tool.mode === 'move' ? tool.motion : 'pan'} onViewport={onViewport}
    source={previewName(view.preview)}/>
  return <ModelViewport preview={view.preview} theme={theme} tool={tool} pose={state.pose}
    selection={state.selection ?? null} section={section.data} onPick={onPick}
    onPose={pose => onChange({ pose })} onViewport={onViewport}/>
}

function Navigator({ active, state, theme, aspect, showPlane }: {
  active?: View; state: ViewState; theme: Theme; aspect: number; showPlane: boolean
}) {
  const section = useResource(active && (active.kind === 'section' || showPlane) ? active.preview.id : undefined,
    signal => loadSection(active!.preview, signal))
  const sectionView = active?.kind === 'section' ? state.sectionView ?? sectionHome : undefined
  const pose = active?.kind === 'model' ? state.pose : undefined
  const camera = useMemo(() => ({ pose, aspect, sectionView }), [pose, aspect, sectionView])
  if (!active) return <div className="panel-empty">打开一个视图以查看总览</div>
  return <div className="navigator-content">
    <ModelViewport key={active.preview.id} mini preview={active.preview} theme={theme}
      tool={defaultTool} selection={state.selection ?? null} section={section.data}
      navigator={camera}/>
    <div className="navigator-caption">
      {active.kind === 'section' ? section.data?.plane.equation ?? '归档剖面' : '模型总览'}
      <small>{previewName(active.preview)}</small>
    </div>
  </div>
}

export function App() {
  const [theme, setTheme] = usePreference<Theme>('theme', 'light')
  const [dock, setDock] = usePreference('dock-v1', defaultDock)
  const [labels, setLabels] = usePreference<TabLabels>('tab-labels', 'icon')
  const [density, setDensity] = usePreference<Density>('density', 'summary')
  const [editors, setEditors] = usePreference<EditorLayout>('editors-v1',
    { tree: group('primary'), focused: null, initialized: false })
  const [viewState, setViewState] = usePreference<Record<string, ViewState>>('views-v1', {})
  const [sessionId, setSessionId] = usePreference<string | null>('session', null)
  const [drafts, setDrafts] = usePreference<Record<string, Draft>>('drafts-v1', {})
  const [annotationViews, setAnnotationViews] = usePreference<Record<string, AnnotationView>>('annotation-views', {})
  const [annotationRevision, setAnnotationRevision] = useState(0)
  const [annotationEditor, setAnnotationEditor] = useState<AnnotationEditor | null>(null)
  const [message, setMessage] = useState('')
  const [modalError, setModalError] = useState('')
  const [saving, setSaving] = useState(false)
  const pendingSave = useRef(false)
  const [aspects, setAspects] = useState<Record<string, number>>({})
  const revealRequest = useRef(0)

  const data = useResource('project', loadProject)
  const sessions = data.data?.sessions ?? []
  const session = sessions.find(session => session.id === sessionId) ?? sessions[0]
  const available = sessions.flatMap(session => session.previews)
  const panes = groups(editors.tree)
  const views: Record<string, View> = Object.fromEntries(available.flatMap(preview =>
    (['model', 'section'] as const).filter(kind => kind === 'model' || assetUrl(preview, 'section.json'))
      .map(kind => [viewId(preview.id, kind), { id: viewId(preview.id, kind), preview, kind }])))
  const first = panes.find(pane => pane.active && views[pane.active])?.active
  const active = views[editors.focused ?? first ?? '']
  const activeState = viewState[active?.id] ?? {}
  const activeTool = activeState.tool ?? defaultTool
  const annotations = useResource(active?.preview.id, signal => readAnnotations(active.preview.id, signal), annotationRevision)
  const toolbarDocked = Object.values(dock.slots).some(list => list.includes('toolbar'))

  useEffect(() => {
    const project = data.data
    if (!project) return
    setEditors(layout => {
      const validIds = new Set(project.sessions.flatMap(session => session.previews.flatMap(preview => [
        viewId(preview.id, 'model'), ...(assetUrl(preview, 'section.json') ? [viewId(preview.id, 'section')] : []),
      ])))
      const open = groups(layout.tree).flatMap(pane => pane.tabs)
      const invalid = open.filter(id => !validIds.has(id))
      if (layout.initialized && open.length !== invalid.length) {
        if (!invalid.length) return layout
        const tree = invalid.reduce(closeTab, layout.tree)
        return { ...layout, tree, focused: groups(tree)[0].active }
      }
      // Preserve an intentionally empty workspace. Reinitialize if its saved sessions no longer exist.
      if (layout.initialized && !open.length) return layout
      const preview = project.sessions[0]?.previews.find(preview => preview.binding_status === 'bound') ??
        project.sessions[0]?.previews[0]
      if (!preview) return { ...layout, initialized: true }
      const model = viewId(preview.id, 'model')
      const left = group('primary', [model])
      const tree = assetUrl(preview, 'section.json')
        ? placeTab(left, viewId(preview.id, 'section'), left.id, 'right')
        : left
      return { tree, focused: model, initialized: true }
    })
  }, [data.data, setEditors])

  function updateView(id: string, patch: Partial<ViewState>) {
    setViewState(state => ({ ...state, [id]: { ...state[id], ...patch } }))
  }

  function updateDraft(id: string, update: (draft: Draft) => Draft) {
    setDrafts(drafts => ({ ...drafts, [id]: update(drafts[id] ?? emptyDraft) }))
  }

  function focus(id: string) {
    revealRequest.current += 1
    setMessage('')
    setEditors(layout => layout.focused === id ? layout : ({
      ...layout, focused: id, tree: activateTab(layout.tree, id),
    }))
  }

  function openView(preview: Preview, kind: ViewKind) {
    revealRequest.current += 1
    const id = viewId(preview.id, kind)
    setMessage('')
    setEditors(layout => {
      const panes = groups(layout.tree)
      if (panes.some(pane => pane.tabs.includes(id))) {
        return { ...layout, focused: id, tree: activateTab(layout.tree, id) }
      }
      const sibling = kind === 'section' ? viewId(preview.id, 'model') : layout.focused
      const target = panes.find(pane => sibling && pane.tabs.includes(sibling)) ?? panes[0]
      const placement: Placement = kind === 'section' && panes.length === 1 ? 'right' : 'tabs'
      const sectionGroup = kind === 'section' && panes.find(pane => pane.active?.startsWith('section-'))
      const destination = sectionGroup || target
      return { ...layout, focused: id, tree: placeTab(layout.tree, id, destination.id, placement) }
    })
    return id
  }

  function editAnnotation(view: View, selection: Selection | null | undefined) {
    if (!selection) {
      setMessage('请先在当前模型上选择表面、边或零件')
      return
    }
    setModalError('')
    setAnnotationEditor({ view, selection, text: '' })
  }

  function pick(view: View, selection: Selection | null) {
    updateView(view.id, { selection, annotationId: undefined })
    if ((viewState[view.id]?.tool ?? defaultTool).mode === 'mark') editAnnotation(view, selection)
  }

  async function submitAnnotation(event: React.FormEvent) {
    event.preventDefault()
    if (!annotationEditor || pendingSave.current) return
    const { view, selection } = annotationEditor
    const text = annotationEditor.text.trim()
    if (!text) return
    if (new TextEncoder().encode(text).length > 32768) {
      setModalError('标注文字超过 32 KiB')
      return
    }
    pendingSave.current = true
    setSaving(true)
    setModalError('')
    try {
      await checkReference(view.preview, selection.reference)
      const annotation = await saveAnnotation(selection.reference, text)
      setAnnotationViews(state => ({ ...state, [annotation.id]: { pose: viewState[view.id]?.pose, point: selection.point } }))
      updateDraft(view.preview.session_id, draft => ({ ...draft,
        attachments: [...draft.attachments, { annotation, checked: true }],
      }))
      updateView(view.id, { annotationId: annotation.id })
      setAnnotationRevision(value => value + 1)
      setAnnotationEditor(null)
      setMessage('标注已保存，并附加到所属会话的草稿')
    } catch (error) {
      setModalError(errorMessage(error))
    } finally {
      setSaving(false)
      pendingSave.current = false
    }
  }

  async function reveal(annotation: Annotation) {
    const sequence = ++revealRequest.current
    const preview = available.find(preview => preview.id === annotation.reference.preview_id)
    try {
      if (!preview) throw new Error('原标注引用的预览不可用')
      await checkReference(preview, annotation.reference)
      if (sequence !== revealRequest.current) return
      const id = openView(preview, 'model')
      const saved = annotationViews[annotation.id]
      updateView(id, { selection: { reference: annotation.reference, point: saved?.point },
        annotationId: annotation.id, ...(saved?.pose ? { pose: saved.pose } : {}) })
    } catch (error) {
      if (sequence === revealRequest.current) setMessage(errorMessage(error))
    }
  }

  function dismissEditor() {
    if (!pendingSave.current) setAnnotationEditor(null)
  }

  function toolbar(lift?: Parameters<typeof ReviewToolbar>[0]['onLift'], end?: () => void) {
    return <ReviewToolbar active={active && { kind: active.kind, tool: activeTool }}
      setTool={tool => { if (active) updateView(active.id, { tool }); setMessage('') }}
      write={() => { if (active?.kind === 'model') editAnnotation(active, activeState.selection) }}
      sectionReady={Boolean(active && assetUrl(active.preview, 'section.json'))}
      openSection={() => { if (active) openView(active.preview, 'section') }} onLift={lift} onEnd={end}/>
  }

  function hasSection(preview: Preview) {
    return panes.some(pane => pane.tabs.includes(viewId(preview.id, 'section')))
  }

  const windows: ToolWindow[] = [
    { id: 'chat', title: '对话', icon: MessageSquare, initialSide: 'left', render: () =>
      <Conversation session={session} sessions={sessions} switchSession={setSessionId} previewId={active?.preview.id}
        density={density} setDensity={setDensity} open={preview => openView(preview, 'model')} reveal={reveal}
        draft={session ? drafts[session.id] ?? emptyDraft : emptyDraft}
        changeDraft={update => { if (session) updateDraft(session.id, update) }}/> },
    { id: 'history', title: '项目版本历史', icon: HistoryIcon, initialSide: 'left', render: () =>
      <History sessions={sessions} current={active?.preview.id} open={preview => openView(preview, 'model')}/> },
    { id: 'navigator', title: '导航器', icon: Box, initialSide: 'right', render: () =>
      <Navigator active={active} state={activeState} theme={theme} aspect={aspects[active?.id] ?? 1}
        showPlane={Boolean(active && hasSection(active.preview))}/> },
    { id: 'annotations', title: '已保存标注', icon: Tags, initialSide: 'right', render: () =>
      <><SnapshotDetails preview={active?.preview}/>
        <AnnotationList annotations={active ? annotations.data : []} error={annotations.error}
          retry={annotations.retry} selected={activeState.annotationId} open={reveal}/></> },
    { id: 'toolbar', title: '公共工具栏', icon: Wrench, initialSide: 'bottom', render: () => toolbar() },
  ]

  const tabs: Record<string, TabDescriptor> = Object.fromEntries(Object.values(views).map(view => [
    view.id,
    view.kind === 'model'
      ? { id: view.id, name: '风扇座', typeName: '模型', source: previewName(view.preview), icon: Box }
      : { id: view.id, name: '孔位', typeName: '剖面', source: previewName(view.preview), icon: Layers2, color: 'var(--section-accent)' },
  ]))
  for (const view of Object.values(views)) {
    if (view.kind === 'model' && view.preview.cad_identity?.model_uid !== 'fan-seat-sample') {
      tabs[view.id].name = view.preview.cad_identity?.part_id ?? '历史模型'
    }
  }

  return <div className="workbench" data-theme={theme}>
    <header className="project-header">
      <h1><Box size={29} strokeWidth={1.45}/>{data.data?.project ?? 'AI-printed-3D-marker'}</h1>
      <div className="top-actions">
        <ThemeSwitch value={theme} change={setTheme}/>
        <div className="header-divider"/>
        <Menu label="布局" align="end" trigger={<><LayoutTemplate size={17}/>布局<ChevronDown size={14}/></>}>
          {close => <>
            <div className="menu-heading">布局预设</div>
            <button onClick={() => { setDock(defaultDock); close() }}><PanelLeft size={16}/>标准工作台</button>
            <button onClick={() => { setDock(reviewDock); close() }}><PanelRight size={16}/>模型审查</button>
            <button onClick={() => { setDock(bottomDock); close() }}><PanelBottom size={16}/>底部对话</button>
            <button onClick={() => { setDock(defaultDock); close() }}><RotateCcw size={16}/>恢复默认布局</button>
            <hr/>
            <div className="menu-heading">标签标识</div>
            {([['icon', '仅图标'], ['prefix', '仅前缀'], ['both', '两者都显示']] as const).map(([value, label]) =>
              <button key={value} data-current={labels === value || undefined}
                onClick={() => { setLabels(value); close() }}>{label}</button>)}
            <hr/>
            <button onClick={() => {
              setDock(dock => ({ ...dock, open: dock.open.includes('toolbar')
                ? dock.open.filter(id => id !== 'toolbar') : [...dock.open, 'toolbar'] }))
              close()
            }}>{dock.open.includes('toolbar') ? '隐藏公共工具栏' : '显示公共工具栏'}</button>
            {toolbarDocked && <button onClick={() => {
              setDock(dock => ({ ...dock, slots: {
                left: dock.slots.left.filter(id => id !== 'toolbar'),
                right: dock.slots.right.filter(id => id !== 'toolbar'),
                bottom: dock.slots.bottom.filter(id => id !== 'toolbar'),
              }, open: [...new Set([...dock.open, 'toolbar'])] }))
              close()
            }}>公共工具栏移至顶部</button>}
          </>}
        </Menu>
      </div>
    </header>
    <Dock windows={windows} layout={dock} change={setDock}>
      {(lift, end) => <>
        {dock.open.includes('toolbar') && !toolbarDocked && toolbar(event => lift(event, 'toolbar'), end)}
        {data.error ? <div className="workspace-error"><ViewportMessage title="无法打开工作台" detail={data.error} action={data.retry}/></div>
          : !data.data ? <div className="workspace-error"><ViewportMessage title="正在读取评审会话…"/></div>
          : <Editors tree={editors.tree} tabs={tabs} focused={active?.id ?? null} labels={labels}
            activate={focus}
            close={id => setEditors(layout => {
              const tree = closeTab(layout.tree, id)
              return { ...layout, tree, focused: layout.focused === id ? groups(tree)[0].active : layout.focused }
            })}
            move={(id, dest, placement, before) => setEditors(layout => ({
              ...layout, tree: placeTab(layout.tree, id, dest, placement, before), focused: id,
            }))}
            resize={(id, ratio) => setEditors(layout => ({ ...layout, tree: resizeSplit(layout.tree, id, ratio) }))}
            render={id => views[id] && <ReviewCanvas key={id} view={views[id]} state={viewState[id] ?? {}}
              theme={theme} showPlane={hasSection(views[id].preview)}
              onPick={selection => pick(views[id], selection)} onChange={patch => updateView(id, patch)}
              onViewport={aspect => setAspects(values => values[id] === aspect ? values : { ...values, [id]: aspect })}/>}/>}
        {message && <div className="workbench-notice" role="status">{message}</div>}
        {annotationEditor && <Modal title="文字标注" dismiss={dismissEditor}>
          <form onSubmit={submitAnnotation}>
            <div className="annotation-reference">
              <span>{elementName(annotationEditor.selection.reference)}</span>
              <small>{previewName(annotationEditor.view.preview)}</small>
            </div>
            <textarea autoFocus aria-label="标注文字" placeholder="写下对选中位置的说明…" rows={3}
              value={annotationEditor.text} disabled={saving}
              onChange={event => {
                const text = event.target.value
                setAnnotationEditor(editor => editor && { ...editor, text })
              }}/>
            {modalError && <div role="alert" className="error-text">{modalError}</div>}
            <div className="modal-actions">
              <button type="button" disabled={saving} onClick={dismissEditor}>取消</button>
              <button type="submit" className="primary" disabled={saving || !annotationEditor.text.trim()}>
                {saving ? '正在保存…' : '保存标注'}
              </button>
            </div>
          </form>
        </Modal>}
      </>}
    </Dock>
  </div>
}
