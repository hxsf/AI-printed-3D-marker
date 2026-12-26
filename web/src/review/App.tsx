import type { FileAction } from './messageFiles'
import { ProviderSettings } from './ProviderSettings'
import { activeProvider, nativeAccess, revokeNative, revokeProvider } from './providerAccess'
import { nativeTarget } from './nativeDownload'
import { boundRoot, canCreate, canImport, livePocket, rootKey } from './selectedImport'
import type { SelectedRoot } from './selectedImport'
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import {
  Box, Boxes, ChevronDown, GitCompare, History as HistoryIcon, Layers2, LayoutTemplate, ListOrdered, LockKeyhole, Maximize2, MessageSquare,
  PanelBottom, PanelLeft, PanelRight, RotateCcw, SlidersHorizontal, Tags, Wrench,
} from 'lucide-react'
import { ThemeSwitch } from '../theme/ThemeSwitch'
import type { Theme } from '../theme/ThemeSwitch'
import { Dock } from '../workbench/Dock'
import type { DockLayout, ToolWindow } from '../workbench/Dock'
import { Editors, Modal } from '../workbench/Editors'
import type { TabDescriptor, TabLabels } from '../workbench/Editors'
import { activateTab, closeTab, group, groups, placeTab, resizeSplit } from '../workbench/editorTree'
import type { EditorTree, Placement } from '../workbench/editorTree'
import { IconButton, Menu, ViewportMessage } from '../workbench/controls'
import { usePreference } from '../workbench/preferences'
import { assetUrl, checkReference, errorMessage, loadSection, readAnnotations, matchesCadReference, sameIdentity, saveAnnotation } from './api'
import type { Annotation, Point, Preview } from './api'
import { recordViewerAction } from './feedbackActions'
import { elementName, previewName } from './names'
import { ModelViewport } from './ModelViewport'
import type { CameraPose, Selection } from './modelData'
import type { ScenePlane } from './modelScene'
import { ArchivedSectionViewport, ExactSectionViewport, SectionReplayViewport, SectionViewport, SupplementSectionViewport } from './SectionViewport'
import { sectionHome } from './sectionDrawing'
import type { SectionViewState } from './sectionDrawing'
import { AnnotationList, Conversation, ConversationDensity, History, SnapshotDetails } from './ReviewPanels'
import type { Density } from './ConversationCards'
import { ReviewToolbar } from './ReviewToolbar'
import type { ToolbarLayout } from './ReviewToolbar'
import { modelDefault, sectionDefault, snapLabel } from './picking'
import type { ModelTool } from './picking'
import { useModelMeasurements } from './measurement'
import type { Measurement } from './measurement'
import type { SectionInteraction } from './sectionPicking'
import { useResource } from './useResource'
import { useReviewProject } from './useReviewProject'
import { readFrozen, useProjectDirectory } from './projectDirectory'
import { ProjectSidebar, useSidebar } from './ProjectSidebar'
import { adjustCut, alignedNormal, createCut, cutNormal, normalThroughLine, planeBasis, presets } from './cutPlanes'
import type { CutMode, CutPlane } from './cutPlanes'
import type { CutPatch } from './CutControls'
import type { ModelCutTools } from './ModelCutTools'
import { edgeLoops, pickDirection } from './cadReview'
import type { EdgeLoop } from './cadReview'
import type { InkCapture, InkInput, InkSource, ShowInk } from './ReviewInk'
import { inkLabel, useConversation, workerPocket } from './conversation'
import type { Attachment, AttachmentSource, ModelAttachmentView, SectionCapture, SourceContext } from './conversation'
import { comparisonCut, diffFocus, diffSideName } from './geometricDiff'
import type { DiffHighlight, DiffPair } from './geometricDiff'
import { DiffPanel } from './DiffPanel'
import { PairedSections } from './PairedSections'
import { materialTabId, previewMaterials } from './previewMaterials'
import type { SectionMaterial } from './previewMaterials'
import { useQueuePage, useSliceWorkspace } from '../slice/useSliceWorkspace'
import { SliceViewer } from '../slice/SliceViewer'
import { PrintQueue, SliceConversation, SliceResult, useSlicePreparation } from '../slice/SlicePanels'
import { ReleaseHistory } from '../releases/ReleasePanels'
import { canSlice } from '../slice/api'
import type { QueueItem, SliceReference } from '../slice/api'
import { ParameterPanel } from '../parameters/ParameterPanel'
import { draftId, useParameterWorkspace } from '../parameters/useParameterWorkspace'
import { archivedDraftCut, cloneDraftCut, cutForRevision, placeDraftViews } from '../parameters/draftViews'
import type { Declaration } from '../parameters/api'
import { hiddenPartIds, partOf, PartTree } from './PartTree'

type ContourSource = Extract<AttachmentSource, { kind: 'section_contour' }>

type ViewKind = 'model' | 'section'
interface View {
  id: string
  preview: Preview
  kind: ViewKind
  draftId?: string
  cut?: CutPlane
  replay?: ContourSource
  inkReplay?: InkSource
  supplement?: SectionMaterial
  comparison?: { kind: 'region' | 'sections'; highlight: DiffHighlight }
}
interface ViewState {
  previewId?: string
  pose?: CameraPose
  sectionView?: SectionViewState
  tool?: ModelTool
  selection?: Selection | null
  annotationId?: string
  cutId?: string
  loop?: EdgeLoop
  hiddenParts?: string[]
  soloPart?: string
}
interface EditorLayout { tree: EditorTree; focused: string | null; initialized: boolean }
interface AnnotationEditor { view: View; selection: Selection; text: string }
interface InkTextEditor { view: View; ink: InkCapture; show: ShowInk; text: string }
const inkTextLimit = 2048
interface CutOperation {
  previewId?: string
  mode: CutMode
  pending?: { normal: Point; selection: Selection; point: Point }
  relation?: 'parallel' | 'perpendicular'
  kind?: 'face' | 'edge'
}
interface SectionFrame { previewId: string; points: Point[] | null; revision?: number }
interface SourceTarget { base_preview_id: string; source_commit_id: string | null }
interface LoopChoice { view: View; candidates: EdgeLoop[]; hovered?: EdgeLoop }
interface ExplosionView { binding: string; reason: string | null; amount: number; tool?: ModelTool }

function explosionBinding(view: View) {
  return `${view.preview.id}/${view.preview.cad_identity?.geometry_sha256 ?? ''}`
}

function plainModel(view?: View): view is View {
  return view?.kind === 'model' && !view.inkReplay && !view.comparison
}

const inspectionTool = (tool: ModelTool) => tool.mode === 'move' || (tool.mode === 'pick' && tool.kind === 'part')
const explosionNotice = '复位后可测量、剖切和标注'

const defaultTool = (kind?: ViewKind) => kind === 'section' ? sectionDefault : modelDefault
const viewId = (previewId: string, kind: ViewKind) => `${kind}-${previewId}`
function canMeasureGap(view?: View) {
  if (!plainModel(view) || view.draftId || view.id !== viewId(view.preview.id, 'model')) return false
  const { preview } = view
  // The API UUID and the producer's CAD preview ID are different namespaces.
  // cadQuery checks both identities and the returned native references.
  return preview.binding_status === 'bound' && !!preview.cad_identity &&
    !!assetUrl(preview, 'model.glb') && !!assetUrl(preview, 'geometry-index.json') &&
    !!preview.snapshot?.artifacts.some(item => item.name === 'model.brep' && item.sha256 === preview.cad_identity?.geometry_sha256)
}
const canInk = (view?: View) => Boolean(view && view.preview.binding_status === 'bound' &&
  !view.inkReplay && !view.replay && !view.comparison &&
  (view.kind === 'section' || view.preview.snapshot?.artifacts.some(item => item.name === 'model.glb')))
const measurementKey = (view: View) => view.draftId ? `${view.id}/${view.preview.id}` : view.id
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

function validLoop(preview: Preview, loop: EdgeLoop) {
  return Boolean(loop.edge_references.length && loop.edge_references.every(ref =>
    ref.kind === 'edge' && matchesCadReference(preview, ref)))
}

const loopEntities = (loop?: EdgeLoop) => loop?.edge_references.map(ref => `${ref.part_id}/${ref.element_id}`)

function scenePlanes(cuts: CutPlane[], activeId?: string, archive?: ScenePlane): ScenePlane[] {
  const planes = cuts.filter(cut => cut.visible || cut.id === activeId).map(cut => ({
    id: cut.id, color: cut.color, selected: cut.id === activeId, plane: planeBasis(cut),
  }))
  return archive ? [archive, ...planes] : planes
}

function ReviewCanvas({ view, state, theme, showArchive, cutTools, operation, loop, measurement, measurementPick, sectionInteraction, cancelToken, onChange, onPick, onContour, onSectionInteraction, onViewport, onFrame, ink, explosion, reportExplosion, onGesture }: {
  view: View; state: ViewState; theme: Theme; showArchive: boolean; ink?: InkInput
  cutTools: ModelCutTools; operation?: CutOperation; loop?: EdgeLoop
  onChange: (change: Partial<ViewState>) => void; onPick: (selection: Selection | null) => void
  onContour: (capture: SectionCapture) => void
  measurement?: Measurement; measurementPick?: Selection; sectionInteraction?: SectionInteraction; cancelToken?: number
  onSectionInteraction: (value: SectionInteraction) => void
  onViewport: (ratio: number) => void
  onFrame: (points: Point[] | null, revision?: number) => void
  explosion: number; reportExplosion?: (reason: string | null) => void; onGesture?: (held: boolean) => void
}) {
  const section = useResource(!view.cut && !view.replay && !view.inkReplay && !view.supplement && (view.kind === 'section' || showArchive) ? view.preview.id : undefined,
    signal => loadSection(view.preview, signal))
  const tool = state.tool ?? defaultTool(view.kind)
  if (view.kind === 'section') {
    const props = { id: view.id, view: state.sectionView ?? view.replay?.view ?? sectionHome,
      change: (sectionView: SectionViewState) => onChange({ sectionView }), onViewport, onFrame,
      tool, motion: tool.mode === 'move' ? tool.motion : 'pan' as const, source: previewName(view.preview),
      interaction: sectionInteraction, onInteraction: onSectionInteraction, cancelToken,
      selectContour: tool.mode === 'mark' && !view.replay && !view.supplement ? onContour : undefined }
    if (view.inkReplay?.frame.kind === 'section') {
      const { frame, section } = view.inkReplay
      return <SectionReplayViewport {...props} view={frame.view} tool={sectionDefault}
        capture={{ ...frame, section }} preview={view.preview} inkReplay={view.inkReplay}/>
    }
    if (view.supplement) return <SupplementSectionViewport {...props} ink={ink} material={view.supplement} preview={view.preview}/>
    if (view.replay) return <SectionReplayViewport {...props} capture={view.replay} preview={view.preview}/>
    if (view.cut) return <ExactSectionViewport {...props} ink={ink} cut={view.cut} preview={view.preview} adjust={cutTools.adjust}
      dragging={cutTools.dragging} beginDrag={cutTools.beginDrag}/>
    return section.data ? <ArchivedSectionViewport {...props} ink={ink} archive={section.data} preview={view.preview} retry={section.retry}/>
      : <SectionViewport {...props} error={section.error} retry={section.retry}/>
  }
  if (view.inkReplay?.frame.kind === 'model') {
    return <ModelViewport key={view.id} preview={view.preview} theme={theme} selection={null} tool={modelDefault}
      pose={view.inkReplay.frame.pose} hiddenParts={view.inkReplay.frame.hidden_parts} inkReplay={view.inkReplay} onViewport={onViewport}/>
  }
  const archive = section.data && { id: 'archive', plane: section.data.plane, color: '--section-accent' }
  const visible = cutTools.cuts.filter(cut => cut.visible)
  const planes = scenePlanes(visible, cutTools.selected?.id, archive)
  const dragPlane = operation?.mode === 'drag' ? planes.find(plane => plane.id === cutTools.selected?.id) : undefined
  return <ModelViewport key={view.preview.id} preview={view.preview} theme={theme} tool={tool} pose={state.pose}
    cutTools={explosion ? undefined : cutTools} selection={!explosion || state.selection?.reference.kind === 'part' ? state.selection ?? null : null}
    measurement={explosion ? undefined : measurement} measurementPick={explosion ? undefined : measurementPick} cancelToken={cancelToken}
    planes={explosion ? undefined : planes} dragPlane={explosion ? undefined : dragPlane} loopEdges={explosion ? undefined : loopEntities(loop)}
    hiddenParts={hiddenPartIds(view.preview, state.hiddenParts, state.soloPart)} explosion={explosion} reportExplosion={reportExplosion} onGesture={onGesture}
    onPick={onPick} onPose={pose => onChange({ pose })} onViewport={onViewport} ink={ink}/>
}

function Navigator({ active, state, theme, aspect, cuts, frame, showArchive, exploded }: {
  active?: View; state: ViewState; theme: Theme; aspect: number; cuts: CutPlane[]; frame?: SectionFrame; showArchive: boolean; exploded: boolean
}) {
  const section = useResource(active && !active.cut && !active.replay && !active.supplement && showArchive ? active.preview.id : undefined,
    signal => loadSection(active!.preview, signal))
  if (!active) return <div className="panel-empty">打开一个视图以查看总览</div>
  const archive = section.data && { id: 'archive', plane: section.data.plane, color: '--section-accent' }
  const selected = active.cut ?? cuts.find(cut => cut.id === state.cutId)
  const inkSection = active.inkReplay?.frame.kind === 'section' ? active.inkReplay.frame : undefined
  const replayPlane = active.replay?.plane ?? active.supplement?.plane ?? inkSection?.plane
  const activeBasis = replayPlane ?? (selected && planeBasis(selected))
  const availableCuts = active.cut && !cuts.some(cut => cut.id === active.cut?.id) ? [...cuts, active.cut] : cuts
  const planes = replayPlane
    ? [{ id: active.id, color: '--section-accent', plane: replayPlane, selected: true }]
    : scenePlanes(availableCuts.filter(cut => cut.visible || cut === active.cut), selected?.id, archive)
  const navigator = {
    pose: active.inkReplay?.frame.kind === 'model' ? active.inkReplay.frame.pose : state.pose, aspect, section: active.kind === 'section',
    frame: frame?.previewId === active.preview.id && frame.revision === (active.cut?.revision ?? active.replay?.revision ??
      inkSection?.revision ?? (active.supplement ? 0 : undefined)) ? frame?.points ?? undefined : undefined,
  }
  return <div className="navigator-content">
    <ModelViewport key={active.preview.id} mini preview={active.preview} theme={theme}
      tool={modelDefault} selection={state.selection ?? null} planes={planes}
      loopEdges={loopEntities(state.loop)} navigator={navigator}
      hiddenParts={active.inkReplay?.frame.kind === 'model' ? active.inkReplay.frame.hidden_parts :
        active.kind === 'model' ? hiddenPartIds(active.preview, state.hiddenParts, state.soloPart) : undefined}/>
    <div className="navigator-caption">
      {active.kind === 'section' ? active.replay?.name ?? inkSection?.name ?? active.supplement?.title ?? active.cut?.name ?? section.data?.plane.equation ?? '归档剖面' : exploded ? '原始总览' : '模型总览'}
      {activeBasis && <small>{active.kind === 'model' ? `${selected?.name} · ` : ''}
        {activeBasis.origin.map((value, i) => `${'XYZ'[i]} ${value.toFixed(2)}`).join(' · ')} mm</small>}
      <small>{previewName(active.preview)}</small>
    </div>
  </div>
}

const emptyLayout: EditorLayout = { tree: group('primary'), focused: null, initialized: false }

// A different session has a different set of valid Viewer tabs. Do not let
// cleanup of one layout erase another session's split or live cut references.
function useSessionEditors(sessionId?: string) {
  const [previous] = usePreference<EditorLayout>('editors-v1', emptyLayout)
  const [layouts, save] = usePreference<Record<string, EditorLayout>>('session-editors-v1', {})
  const first = useRef<string>(undefined)
  if (sessionId && !first.current) first.current = sessionId
  const fallback = first.current === sessionId ? previous : emptyLayout
  const update = useCallback((change: (layout: EditorLayout) => EditorLayout) => {
    if (!sessionId) return
    save(all => {
      const layout = all[sessionId] ?? fallback
      const next = change(layout)
      return next === all[sessionId] ? all : { ...all, [sessionId]: next }
    })
  }, [sessionId, fallback, save])
  return [sessionId ? layouts[sessionId] ?? fallback : emptyLayout, update] as const
}

function nativeTrial(row?: Preview, imported?: SelectedRoot) {
  const id = row?.cad_identity
  if (imported) return row?.id === imported.preview_id && id?.model_uid === imported.cad_identity.model_uid &&
    id.part_id === 'Body' && id.version === imported.kind && id.preview_id === imported.cad_identity.preview_id
  return id?.model_uid === 'public-freecad-pcb' ||
    (id?.model_uid === 'public-freecad-partdesign' && id.part_id === 'Body' && id.version === 'partdesign-v1') ||
    (id?.model_uid === 'public-review-fixture-r1' && id.part_id === 'fixture-assembly' && id.version === 'r1-native-v1')
}

export function App() {
  const [theme, setTheme] = usePreference<Theme>('theme', 'light')
  const [dock, setDock] = usePreference('dock-v1', defaultDock)
  const [labels, setLabels] = usePreference<TabLabels>('tab-labels', 'icon')
  const [versionMarks, setVersionMarks] = usePreference<'auto' | 'off'>('version-marks', 'auto')
  const [toolbarPlacement, setToolbarPlacement] = usePreference<'top' | 'bottom'>('toolbar-placement', 'top')
  const [toolbarDensity, setToolbarDensity] = usePreference<ToolbarLayout>('toolbar-layout', 'single')
  const [density, setDensity] = usePreference<Density>('density', 'summary')
  const directory = useProjectDirectory()
  const sidebar = useSidebar()
  const selectedSession = directory.directory?.selected
  const data = useReviewProject(directory.legacy ? undefined : selectedSession ?? null)
  const [editors, setEditors] = useSessionEditors(directory.legacy ? 'catalog' : selectedSession?.source.id)
  const [viewState, setViewState] = usePreference<Record<string, ViewState>>('views-v1', {})
  const [explosions, setExplosions] = useState<Record<string, ExplosionView>>({})
  const [heldView, setHeldView] = useState<string>()
  const [cutDrag, setCutDrag] = useState<{ id: string; revision: number; pointer: number }>()
  useLayoutEffect(() => {
    if (!cutDrag) return
    // A handle can be in another pane. Resume only its live section, including
    // when the gesture leaves the window or loses pointer capture.
    const stop = (event?: PointerEvent) => {
      if (!event || event.pointerId === cutDrag.pointer) setCutDrag(undefined)
    }
    const blur = () => stop()
    window.addEventListener('pointerup', stop, true)
    window.addEventListener('pointercancel', stop, true)
    window.addEventListener('lostpointercapture', stop, true)
    window.addEventListener('blur', blur)
    return () => {
      window.removeEventListener('pointerup', stop, true)
      window.removeEventListener('pointercancel', stop, true)
      window.removeEventListener('lostpointercapture', stop, true)
      window.removeEventListener('blur', blur)
    }
  }, [cutDrag])
  const explosionOpen = dock.open.includes('explosion')
  const [cuts, setCuts] = usePreference<Record<string, CutPlane>>('cut-planes-v1', {})
  const measurements = useModelMeasurements()
  const [sectionInteractions, setSectionInteractions] = useState<Record<string, SectionInteraction | undefined>>({})
  const [cancelTokens, setCancelTokens] = useState<Record<string, number>>({})
  const [operations, setOperations] = useState<Record<string, CutOperation | undefined>>({})
  const [frames, setFrames] = useState<Record<string, SectionFrame>>({})
  const [loopChoice, setLoopChoice] = useState<LoopChoice | null>(null)
  const cadRequests = useRef(new Map<string, AbortController>())
  const [sessionId, setSessionId] = usePreference<string | null>('session', null)
  const [diffViews, setDiffViews] = useState<Record<string, View>>({})
  const [pinnedDiff, setPinnedDiff] = useState<DiffPair>()
  const [replays, setReplays] = useState<Record<string, { previewId: string; source: ContourSource }>>({})
  const [inkReplays, setInkReplays] = useState<Record<string, { previewId: string; source: InkSource }>>({})
  const [annotationViews, setAnnotationViews] = usePreference<Record<string, ModelAttachmentView>>('annotation-views', {})
  const [annotationRevision, setAnnotationRevision] = useState(0)
  const [inkTextEditor, setInkTextEditor] = useState<InkTextEditor | null>(null)
  const [annotationEditor, setAnnotationEditor] = useState<AnnotationEditor | null>(null)
  const [message, setMessage] = useState('')
  const [modalError, setModalError] = useState('')
  const [saving, setSaving] = useState(false)
  const pendingSave = useRef(false)
  const [aspects, setAspects] = useState<Record<string, number>>({})
  const revealRequest = useRef(0)
  // Remember an explicit Viewer selection, not the archive it displayed then.
  // A parameter Viewer keeps its ID when a verified result replaces its preview.
  const sourceTargets = useRef<Record<string, string | null>>({})
  const evidenceViews = useRef(new Set<string>())

  const sessions = data.data?.sessions ?? []
  const session = sessions.find(session => session.id === sessionId) ?? sessions[0]
  const available = sessions.flatMap(session => session.previews)
  const materials = previewMaterials(sessions.flatMap(session => session.events))
  const memberScope = session && session.status.id === session.id && session.projectId &&
    selectedSession?.project?.project_id === session.projectId && selectedSession.source.id === session.id &&
    selectedSession.source.projectId === session.projectId && selectedSession.member.session_id === session.id &&
    selectedSession.member.project_id === session.projectId
    ? { sessionId: session.id, projectId: session.projectId } : undefined
  const selectedScope = session?.status.selected_agent_mode === 'responses-v1' &&
    session.status.pcb_trial_available === true ? memberScope : undefined
  const origin = selectedSession?.project?.start
  const blankProject = Boolean(memberScope && origin?.kind === 'blank' && !directory.error && !data.error)
  const localSession = blankProject && selectedSession?.project?.default_session_id === session?.id
  const importScope = Boolean(selectedScope && localSession)
  const conversation = useConversation(session, selectedSession?.project?.project_id, importScope, blankProject)
  const retrieval = localSession ? nativeTarget(session, conversation.draft.importRoot) : undefined
  const settingsScope = selectedScope ?? (retrieval && memberScope)
  const historyOnly = !!retrieval && !selectedScope
  const registering = session?.status.selected_create_available === true && !session.status.selected_import_available &&
    !session.status.selected_root && !!conversation.draft.pending?.create
  const native = !!retrieval || (importScope && (canImport(session) || canCreate(session) || registering))
  const settingsKey = settingsScope
    ? [settingsScope.projectId, settingsScope.sessionId, historyOnly, native].join('/') : 'ordinary'
  const nativeKey = retrieval && [rootKey(retrieval.root), retrieval.rootSha,
    session?.status.selected_pocket_continuation].join('/')
  // The initial unlock follows the blank session through H and R (or import).
  // Leaving a verified root or an authorization scope always ends its grant.
  useLayoutEffect(() => () => revokeNative(nativeAccess()), [settingsKey])
  const createScope = importScope && (session?.status.selected_create_available || conversation.draft.create ||
    conversation.draft.createdBy || conversation.creation) ? settingsKey : undefined
  useLayoutEffect(() => {
    if (createScope && selectedScope) return () => revokeProvider(activeProvider(selectedScope))
  }, [createScope])
  useLayoutEffect(() => {
    if (nativeKey) return () => revokeNative(nativeAccess())
  }, [nativeKey])
  const frozen = origin?.kind === 'archive' && session && !session.previews.length ? origin : undefined
  const frozenId = frozen && session ? 'archive-start-' + session.id : undefined
  const archive = useResource(frozenId, signal => readFrozen(frozen!, signal))
  // The navigator can follow an archive without adding the source session's
  // model to the current editable tabs, selection or message targets.
  const overview: View | undefined = frozenId && archive.data
    ? { id: frozenId, kind: 'model', preview: archive.data } : undefined
  const projectName = selectedSession?.project?.name ?? data.data?.project ?? 'AI-printed-3D-marker'
  useLayoutEffect(() => {
    revealRequest.current += 1
    for (const controller of cadRequests.current.values()) controller.abort()
    cadRequests.current.clear()
    setOperations({})
    setLoopChoice(null)
    setAnnotationEditor(null)
    setInkTextEditor(null)
    setMessage('')
  }, [selectedSession?.source.id])
  const { updateDraft } = conversation
  const panes = groups(editors.tree)
  const slice = useSliceWorkspace(available, panes.flatMap(pane => pane.active ? [pane.active] : []))
  // The queue is global. Read-only reviews belong to the workspace where
  // they were opened, independent of the model's source session.
  const queuePrefix = `queue-${directory.legacy ? 'catalog' : selectedSession?.source.id}-`
  const sliceTabs = Object.fromEntries(Object.entries(slice.tabs).filter(([id, tab]) =>
    id.startsWith('queue-') ? tab?.queue?.id && typeof tab.sliceId === 'string' && tab.sliceId &&
      id.replace(/-compare$/, '') === queuePrefix + tab.queue.id
      : tab?.sliceId && id.replace(/-compare$/, '') === `slice-${tab.sliceId}` &&
        available.some(item => item.session_id === tab.sessionId && item.id === tab.previewId)))
  // The saved layout and the frozen references are separate preferences.
  // If only the layout survived, never replace an open review with the latest model.
  const missingReviews = new Set(panes.flatMap(pane => pane.tabs)
    .filter(id => id.startsWith(queuePrefix) && !sliceTabs[id]))
  const [releaseRevision, setReleaseRevision] = useState(0)
  const slicePreparation = useSlicePreparation(session?.id)
  const parameterOwner = editors.focused && (cuts[editors.focused]?.previewId ?? editors.focused)
  const parameters = useParameterWorkspace(sessions, data.retry, parameterOwner)
  function availableViews(previews: Preview[]): [string, View][] {
    const archived = previews.flatMap(preview => {
      const model = viewId(preview.id, 'model')
      const archive = viewId(preview.id, 'section')
      const items: [string, View][] = [[model, { id: model, preview, kind: 'model' }]]
      if (assetUrl(preview, 'section.json')) items.push([archive, { id: archive, preview, kind: 'section' }])
      for (const cut of Object.values(cuts).filter(cut => cut.previewId === preview.id)) {
        items.push([cut.id, { id: cut.id, preview, kind: 'section', cut }])
      }
      for (const item of Object.values(diffViews)) {
        if (item.preview.id === preview.id) items.push([item.id, item])
      }
      for (const supplement of materials.get(preview.id) ?? []) {
        if (supplement.kind !== 'section') continue
        const id = materialTabId(preview, supplement)
        items.push([id, { id, preview, kind: 'section', supplement }])
      }
      for (const [id, replay] of Object.entries(replays)) {
        if (replay.previewId === preview.id) items.push([id, { id, preview, kind: 'section', replay: replay.source }])
      }
      for (const [id, replay] of Object.entries(inkReplays)) {
        if (replay.previewId === preview.id) items.push([id, { id, preview, kind: replay.source.frame.kind, inkReplay: replay.source }])
      }
      return items
    })
    for (const draft of Object.values(parameters.drafts)) {
      const preview = previews.find(item => item.id === draft.previewId && item.session_id === draft.sessionId)
      if (!preview) continue
      archived.push([draft.id, { id: draft.id, preview, kind: 'model', draftId: draft.id }])
      for (const cut of Object.values(cuts).filter(cut => cut.previewId === draft.id)) {
        archived.push([cut.id, { id: cut.id, preview, kind: 'section', draftId: draft.id, cut: cutForRevision(cut, preview.id) }])
      }
    }
    return archived
  }

  const views = Object.fromEntries(availableViews(available))
  useLayoutEffect(() => {
    // Restoring a project's editor layout is not a fresh choice of a fixture.
    if (!session?.status.pcb_trial_available) return
    const id = sourceTargets.current[session.id]
    const root = boundRoot(session)
    if (id && nativeTrial(views[id]?.preview, root)) {
      // Like a reload, returning to the same pinned model can restore an
      // outstanding reply or retry, but never select a new face.
      if (root) delete sourceTargets.current[session.id]
      else sourceTargets.current[session.id] = null
    }
  }, [session?.id, session?.projectId])
  const visibleBindings = useRef(views)
  visibleBindings.current = views
  const measurementBindings = useRef(views)
  useEffect(() => {
    const previous = measurementBindings.current
    measurementBindings.current = views
    for (const [id, prior] of Object.entries(previous)) {
      if (prior.draftId && prior.preview.id !== views[id]?.preview.id) measurements.clear(measurementKey(prior))
    }
  })
  const hasView = (id: string | null) => Boolean(id && (views[id] || sliceTabs[id] || missingReviews.has(id)))
  const first = panes.find(pane => hasView(pane.active))?.active
  const focusedId = hasView(editors.focused) ? editors.focused! : first ?? ''
  const active = views[focusedId]
  const activeSlice = sliceTabs[focusedId]
  const queueReady = Boolean(session || data.error || directory.error || (directory.directory && !selectedSession))
  const queuePage = useQueuePage(dock.open.includes('print-queue') && queueReady, slice.queue.revision,
    `${queuePrefix}/${dock.open.includes('slice-result') && activeSlice ? focusedId : ''}`)
  const selectedQueueId = activeSlice?.queue?.id ?? queuePage.data?.items.find(item =>
    item.id === slice.queue.selected && item.binding.selection.slice_id === activeSlice?.sliceId &&
    item.binding.session_id === activeSlice.sessionId && item.binding.approval?.preview_id === activeSlice.previewId)?.id
  const reviewing = focusedId.startsWith(queuePrefix)
  // A model can remain mounted in another pane or rebind to a new draft snapshot.
  // Invalidate its pick before a late CAD response can commit to that model.
  useLayoutEffect(() => {
    if (active?.cut && !active.comparison) {
      const model = active.draftId ?? viewId(active.preview.id, 'model')
      if (viewState[model]?.cutId !== active.cut.id) updateView(model, { cutId: active.cut.id })
    }
    return () => {
      cadRequests.current.get(focusedId)?.abort()
      cadRequests.current.delete(focusedId)
      setOperations(current => {
        const old = current[focusedId]
        if (!old || old.mode === 'drag' || old.mode === 'coordinates') return current
        return { ...current, [focusedId]: undefined }
      })
    }
  }, [focusedId, active?.preview.id])
  const nameArchivedPreview = (id: string) => {
    const preview = available.find(item => item.id === id)
    return preview && previewName(preview)
  }
  const sliceSource = activeSlice && available.find(preview => preview.id === activeSlice.previewId &&
    preview.session_id === activeSlice.sessionId)
  const activeState = stateFor(active)
  const activeExplosion = explosionFor(active)
  const activeTool = viewTool(active, activeState)
  const gapKey = active && activeTool.mode === 'measure' && activeTool.method === 'gap' ? measurementKey(active) : undefined
  useLayoutEffect(() => {
    if (gapKey) return () => measurements.clear(gapKey)
  }, [gapKey])
  const annotations = useResource(active?.preview.id, signal => readAnnotations(active.preview.id, signal), annotationRevision)
  const toolbarDocked = Object.values(dock.slots).some(list => list.includes('toolbar'))

  useEffect(() => {
    const project = data.data
    if (!project) return
    // A cold start can see a root before its original creation receipt.
    // Do not focus it as a generic import while history is still loading.
    if (session?.status.selected_root && !conversation.historyLoaded && !conversation.historyError) return
    setEditors(layout => {
      const validIds = new Set(availableViews(project.sessions.flatMap(session => session.previews)).map(([id]) => id))
      const open = groups(layout.tree).flatMap(pane => pane.tabs)
      const invalid = open.filter(id => !validIds.has(id) && !sliceTabs[id] && !missingReviews.has(id))
      if (layout.initialized && open.length !== invalid.length) {
        if (!invalid.length) return layout
        const tree = invalid.reduce(closeTab, layout.tree)
        return { ...layout, tree, focused: groups(tree)[0].active }
      }
      if (layout.initialized && !open.length) return layout
      const first = project.sessions[0]
      const root = boundRoot(first, conversation.draft.importRoot)
      const unverified = conversation.draft.pending?.create || conversation.draft.create ||
        ((conversation.draft.createdBy || conversation.creation) && !conversation.creation?.ready?.preview)
      const preview = unverified ? undefined
        : first?.status.selected_root || conversation.draft.importRoot || conversation.draft.file?.ticket ||
          first?.previews.some(p => p.cad_identity?.version === 'rect-pocket-v1' && !workerPocket(p))
        ? !conversation.draft.file?.native && first.previews.find(p => p.id === root?.preview_id)
        : first?.previews.find(preview => preview.binding_status === 'bound') ?? first?.previews[0]
      if (!preview) return { ...emptyLayout, initialized: true }
      const model = viewId(preview.id, 'model')
      const left = group('primary', [model])
      const tree = !root && assetUrl(preview, 'section.json')
        ? placeTab(left, viewId(preview.id, 'section'), left.id, 'right')
        : left
      return { tree, focused: model, initialized: true }
    })
  }, [data.data, setEditors, conversation.historyLoaded, conversation.historyError])

  useEffect(() => {
    function escape(event: KeyboardEvent) {
      if (event.key !== 'Escape' || event.defaultPrevented || annotationEditor || inkTextEditor || loopChoice ||
          (event.target instanceof Element && event.target.closest('input, textarea, select, [contenteditable]:not([contenteditable="false"])'))) return
      if (activeSlice) {
        setCancellation(focusedId)
        return
      }
      if (!active) return
      const id = active.id
      if (activeExplosion?.amount) { setCancellation(id); return }
      measurements.clear(measurementKey(active))
      setCancellation(id)
      setSectionInteractions(current => {
        const section = current[id]
        return section ? { ...current, [id]: {
          key: section.key,
          selection: activeTool.mode === 'pick' || activeTool.mode === 'mark' ? undefined : section.selection,
        } } : current
      })
      if (!operations[id] && activeTool.mode === 'pick') updateView(id, { selection: null, annotationId: undefined, loop: undefined })
      chooseOperation(id)
      setMessage('')
    }
    document.addEventListener('keydown', escape)
    return () => document.removeEventListener('keydown', escape)
  })

  useEffect(() => {
    setExplosions(current => {
      let next = current
      for (const [id, entry] of Object.entries(current)) {
        const view = views[id]
        if (!view || entry.binding !== explosionBinding(view) || !panes.some(pane => pane.tabs.includes(id))) {
          if (next === current) next = { ...current }
          delete next[id]
        } else if (!explosionOpen && entry.amount) {
          if (next === current) next = { ...current }
          next[id] = { ...entry, amount: 0, tool: undefined }
        }
      }
      return next
    })
  })

  function explosionFor(view?: View) {
    if (!explosionOpen || !plainModel(view)) return undefined
    const entry = explosions[view.id]
    return entry?.binding === explosionBinding(view) ? entry : undefined
  }

  function viewTool(view: View | undefined, state: ViewState): ModelTool {
    const current = state.tool ?? defaultTool(view?.kind)
    if (current.mode === 'measure' && current.method === 'gap' && !canMeasureGap(view)) return defaultTool(view?.kind)
    const exploded = explosionFor(view)
    if (!exploded?.amount) return current
    return exploded.tool ?? (inspectionTool(current) ? current : { mode: 'move', motion: 'auto' })
  }

  function reportExplosion(view: View, reason: string | null) {
    const binding = explosionBinding(view)
    const currentView = visibleBindings.current[view.id]
    if (!currentView || binding !== explosionBinding(currentView)) return
    setExplosions(current => {
      const entry = current[view.id]
      if (entry?.binding === binding && entry.reason === reason) return current
      return { ...current, [view.id]: { binding, reason, amount: 0 } }
    })
  }

  function resetExplosion(id: string) {
    setExplosions(current => current[id]?.amount ? { ...current, [id]: { ...current[id], amount: 0, tool: undefined } } : current)
  }

  function changeDock(update: (layout: DockLayout) => DockLayout) {
    setDock(layout => {
      const next = update(layout)
      return next.open.includes('explosion') && next.slots.right.includes('navigator') && next.floating.includes('navigator')
        ? { ...next, floating: next.floating.filter(id => id !== 'navigator') } : next
    })
  }

  function setCancellation(id: string) {
    setCancelTokens(tokens => ({ ...tokens, [id]: (tokens[id] ?? 0) + 1 }))
  }

  function stateFor(view?: View, stored = view ? viewState[view.id] : undefined): ViewState {
    if (view?.draftId && stored && stored.previewId !== view.preview.id) {
      return { pose: stored.pose, sectionView: stored.sectionView, cutId: stored.cutId, tool: stored.tool }
    }
    return stored ?? {}
  }

  function updateView(id: string, patch: Partial<ViewState>) {
    const view = views[id]
    setViewState(state => ({ ...state, [id]: { ...stateFor(view, state[id]), ...patch, previewId: view?.preview.id } }))
  }

  function selectSourceTarget(view?: View) {
    const owner = view?.preview.session_id ?? session?.id
    if (owner) sourceTargets.current[owner] = view?.id ?? null
  }

  function resolvedSourceTarget(view?: View): SourceTarget | null {
    if (!view || view.comparison || view.replay || view.inkReplay || view.supplement) return null
    const preview = view.preview
    if (preview.binding_status !== 'bound') return null
    if (view.kind === 'model' && !view.draftId && preview.cad_identity?.version === 'fcstd-frozen-v1' &&
        !preview.source_commit_id && preview.parameters?.boxes) {
      return { base_preview_id: preview.id, source_commit_id: null }
    }
    if (!preview.source_commit_id) return null
    if (view.draftId) {
      const draft = parameters.drafts[view.draftId]
      const input = parameters.inputs[view.draftId]
      // Pending/failed edits still display the previous successful model. Only
      // a settled archive (or an unchanged-value input) is an editing target.
      if (!draft || draft.previewId !== preview.id || draft.sessionId !== preview.session_id ||
          draft.build || draft.held || (input && input.phase !== 'held')) return null
    }
    return { base_preview_id: preview.id, source_commit_id: preview.source_commit_id }
  }

  function messageSourceContext(): SourceContext | undefined {
    if (!session) return undefined
    const latest = session.status.current_attempt_id ? session.attempts[session.status.current_attempt_id] : undefined
    const question = latest?.state === 'awaiting_input' && latest.input_revision === session.status.input_revision &&
      latest.source_dialogue?.clarification ? latest : undefined
    const original = question && conversation.messages.find(message => message.id === question.source_dialogue?.message_id)
    const reply = conversation.sourceAsk?.binding
    const previous = reply?.context ?? (question?.source_dialogue?.clarification?.need !== 'source_question' &&
      original?.source_dispatch?.status === 'accepted' && original.source_context &&
      original.source_context.base_preview_id === question?.base_preview_id ? original.source_context : undefined)
    const explicit = Object.hasOwn(sourceTargets.current, session.id)
    const selected = sourceTargets.current[session.id]
    const focused = editors.focused
    // Do not promote initialization/close-tab fallback focus into a selection.
    const current = focused && panes.some(pane => pane.active === focused && pane.tabs.includes(focused))
      ? views[focused] : undefined
    const selectedView = selected && panes.some(pane => pane.tabs.includes(selected)) ? views[selected] : undefined
    let target = current?.preview.session_id === session.id && selectedView?.preview.session_id === session.id &&
      (current.id === selected || evidenceViews.current.has(current.id)) ? resolvedSourceTarget(selectedView) : null
    // After reload, only the visible, already frozen clarification pair may
    // restore a target. An explicit null or unfinished draft must not fall back.
    if (!explicit && previous && current?.preview.session_id === session.id && !evidenceViews.current.has(current.id)) {
      const restored = resolvedSourceTarget(current)
      if (restored?.base_preview_id === previous.base_preview_id && restored.source_commit_id === previous.source_commit_id) target = restored
    }
    if (conversation.sourceAsk) {
      if (!reply || data.error || directory.error ||
          (!directory.legacy && (session.projectId ? !memberScope : selectedSession?.source.id !== session.id))) return
      if (!reply.base) return !current || current.preview.session_id === session.id ? reply.context : undefined
      if (current?.preview.id !== reply.base.id || target?.base_preview_id !== reply.base.id ||
          target.source_commit_id !== reply.context.source_commit_id) return
      return reply.context
    }
    // A comparison/section is only evidence. Redo must start on the visible original model.
    if (conversation.draft.correction && (current?.id !== selected || current?.kind !== 'model' ||
        current.preview.id !== conversation.draft.correction.parent)) return undefined
    if (session.previews.some(p => p.cad_identity?.version === 'fcstd-frozen-v1') &&
        (!target || target.source_commit_id !== null || !activeProvider()?.managed ||
          current?.preview.id !== target.base_preview_id)) return undefined
    // A deliberately opened washer can use the local diameter shortcut even
    // without an unlocked model. Initialization and fallback focus never opt in.
    if (!session.status.scripted_replay && !activeProvider() &&
        (!target || current?.preview.cad_identity?.part_id !== 'square-washer')) return undefined
    const context: SourceContext = {
      base_preview_id: target?.base_preview_id ?? null,
      source_commit_id: target?.source_commit_id ?? null,
      expected_input_revision: session.status.input_revision,
    }
    if (!conversation.draft.correction && question && target && previous?.base_preview_id === target.base_preview_id && previous.source_commit_id === target.source_commit_id) {
      context.clarification_of = question.id
    }
    return context
  }

  // The composer checks selected PartDesign drafts separately: losing their
  // live host or visible target must never turn them into a provider edit.
  function messagePcbPreview(choosing = false): Preview | null | undefined {
    // An explicitly chosen receipt owns its frozen face across session
    // changes. A restored editor alone still cannot select a new face.
    const bound = conversation.draft.pending?.trial?.partDesign || conversation.draft.pending?.payload.pcb_trial?.origin ||
      conversation.draft.trialOrigin || conversation.draft.trialReply || conversation.answeringCandidate
    if (session?.status.pcb_trial_available !== true) return bound ? null : undefined
    const imported = session.status.selected_root ? boundRoot(session, conversation.draft.importRoot) : undefined
    if (session.status.selected_root && (!imported || !livePocket(session))) return null
    const selected = sourceTargets.current[session.id]
    const focused = editors.focused
    const view = focused ? views[focused] : undefined
    const preview = bound ? session.previews.find(p => p.id === session.status.current_preview_id) : view?.preview
    const partDesign = !!imported || preview?.cad_identity?.model_uid === 'public-freecad-partdesign'
    // Reload can restore a frozen submission or an adjacent answer only on
    // its visible original. An explicit change of focus always wins.
    const restored = partDesign && selected === undefined && ((imported && (choosing || conversation.draft.pocketChoice)) ||
      conversation.draft.pending?.trial?.partDesign ||
      (conversation.messages.at(-1)?.pcb_trial && !conversation.draft.attachments.some(item => item.checked)))
    const part = partDesign ? 'Body' : preview?.cad_identity?.model_uid === 'public-freecad-pcb' ? 'Board' : 'left'
    const marked = conversation.draft.attachments.some(item => item.checked && 'annotation' in item &&
      session.previews.some(row => row.id === item.annotation.reference.preview_id &&
        nativeTrial(row, imported)))
    if (!bound && !marked && !nativeTrial(preview, imported) &&
        !(selected && nativeTrial(views[selected]?.preview, imported))) return
    const project = selectedSession?.project?.project_id
    if (!project || session.projectId !== project || selectedSession.member.project_id !== project ||
        selectedSession.member.session_id !== session.id || selectedSession.source.id !== session.id ||
        selectedSession.source.projectId !== project || directory.error || data.error || frozen ||
        session.status.id !== session.id || conversation.historyError ||
        session.status.state !== 'idle' || session.status.worker_job ||
        (!bound || partDesign) && (!view || !focused || (!restored && focused !== selected) || view.id !== focused ||
          (partDesign && (view.preview !== preview || view.draftId)) ||
          !panes.some(pane => pane.active === focused && pane.tabs.includes(focused)) ||
          evidenceViews.current.has(focused) || view.kind !== 'model' || !resolvedSourceTarget(view) ||
          activeExplosion?.amount || visiblePartMask?.includes(part)) ||
        !preview || preview.binding_status !== 'bound' || !preview.source_commit_id ||
        preview.session_id !== session.id || !session.previews.includes(preview) || preview.id !== session.status.current_preview_id ||
        preview.input_revision !== session.status.input_revision || preview.base_preview_id !== null ||
        !nativeTrial(preview, imported) || (preview.cad_identity?.model_uid === 'public-freecad-pcb' &&
          (preview.cad_identity.part_id !== 'pcb-assembly' || preview.cad_identity.version !== 'pcb-v1'))) return null
    return preview
  }

  async function sendMessage(fileAction?: FileAction) {
    const pending = conversation.draft.pending
    const pcb = conversation.sourceAsk ? undefined
      : pending && !pending.payload.pcb_trial?.origin && !pending.trial?.partDesign ? null : messagePcbPreview()
    const receipt = await conversation.send(pcb === undefined ? messageSourceContext() : undefined, pcb ?? undefined, fileAction)
    if (receipt) directory.changed()
    if (receipt?.source_dispatch?.status === 'accepted') data.retry()
    return receipt
  }

  function focus(id: string, selectTarget = false) {
    if (selectTarget) evidenceViews.current.delete(id)
    if (!evidenceViews.current.has(id)) selectSourceTarget(views[id])
    revealRequest.current += 1
    setMessage('')
    setEditors(layout => layout.focused === id ? layout : ({
      ...layout, focused: id, tree: activateTab(layout.tree, id),
    }))
  }

  function openView(preview: Preview, kind: ViewKind, cut?: CutPlane, specificId?: string, evidenceOnly = false) {
    revealRequest.current += 1
    const id = specificId ?? cut?.id ?? viewId(preview.id, kind)
    if (evidenceOnly) evidenceViews.current.add(id)
    else {
      evidenceViews.current.delete(id)
      selectSourceTarget({ id, preview, kind })
    }
    setMessage('')
    setEditors(layout => {
      const panes = groups(layout.tree)
      if (panes.some(pane => pane.tabs.includes(id))) {
        return { ...layout, focused: id, tree: activateTab(layout.tree, id) }
      }
      const sibling = kind === 'section' ? views[id]?.draftId ?? viewId(preview.id, 'model') : layout.focused
      const target = panes.find(pane => sibling && pane.tabs.includes(sibling)) ?? panes[0]
      const placement: Placement = kind === 'section' && panes.length === 1 ? 'right' : 'tabs'
      const sectionGroup = kind === 'section' && panes.find(pane => pane.active && views[pane.active]?.kind === 'section')
      const destination = sectionGroup || target
      return { ...layout, focused: id, tree: placeTab(layout.tree, id, destination.id, placement) }
    })
    return id
  }

  function openMaterial(preview: Preview, material: SectionMaterial) {
    openView(preview, 'section', undefined, materialTabId(preview, material))
  }

  // A late PUT belongs to its original session. Only open the attested
  // preview once the active session has independently read its source.
  const receipt = conversation.status?.imported
  useEffect(() => {
    if (!receipt) return
    data.retry()
    directory.changed()
  }, [receipt])
  useEffect(() => {
    if (!receipt || data.error || directory.error) return
    const preview = session?.previews.find(row => row.id === receipt.preview_id)
    if (preview && conversation.finishImport()) openView(preview, 'model')
  }, [receipt, session, data.error, directory.error])

  const created = conversation.status?.created
  useEffect(() => {
    if (created) data.retry()
  }, [created])
  useEffect(() => {
    if (!created || data.error || directory.error || !conversation.creation?.ready?.preview) return
    const preview = conversation.finishCreate()
    if (preview) openView(preview, 'model')
  }, [created, session, data.error, directory.error, importScope, conversation.creation?.ready?.preview])

  function openUserPreview(preview: Preview) {
    openView(preview, 'model')
    void recordViewerAction(available, preview, { kind: 'preview_opened', preview_id: preview.id })
  }

  async function openParameterDraft(preview: Preview, declaration: Declaration, revealPanel = false, id = draftId(preview.id)) {
    const sourceModel = viewId(preview.id, 'model')
    const originalState = viewState[sourceModel] ?? {}
    const originalSections = Object.values(cuts).filter(cut => cut.previewId === preview.id)
    const visibleTabs = new Set(panes.flatMap(pane => pane.tabs))
    const copies = originalSections.map(cut => ({ cut: cloneDraftCut(cut, id), from: cut.id, visible: visibleTabs.has(cut.id) }))
    const archiveId = viewId(preview.id, 'section')
    const initial = !parameters.drafts[id]
    const request = ++revealRequest.current
    if (initial && assetUrl(preview, 'section.json') && (visibleTabs.has(archiveId) || !copies.some(item => item.visible))) {
      try {
        const section = await loadSection(preview, AbortSignal.timeout(10_000))
        if (request !== revealRequest.current) return
        const cut = archivedDraftCut(id, section)
        if (declaration.profile === 'fan-seat-b-counterbore/v1') {
          cut.name = '孔位 · Y = 18 mm'
          cut.verticalMeasure = { xMm: 21.5, topMm: 6, label: '实测孔深' }
        }
        copies.push({ cut, from: archiveId, visible: true })
      } catch (error) {
        if (request === revealRequest.current) setMessage(`无法为草稿打开精确剖面 · ${errorMessage(error)}`)
        return
      }
    }
    if (!parameters.open(id, preview, declaration.parameters)) return
    sourceTargets.current[preview.session_id] = id
    evidenceViews.current.delete(id)
    if (initial) {
      setCuts(previous => ({ ...previous, ...Object.fromEntries(copies.map(({ cut }) => [cut.id, cut])) }))
      setViewState(states => ({
        ...states,
        [id]: { pose: originalState.pose, tool: originalState.tool, previewId: preview.id,
          cutId: copies.find(copy => copy.from === originalState.cutId)?.cut.id ?? copies[0]?.cut.id },
        ...Object.fromEntries(copies.map(({ cut, from }) => [cut.id, { sectionView: states[from]?.sectionView, previewId: preview.id }])),
      }))
    }
    const selected = cuts[viewState[id]?.cutId ?? '']
    const sections = initial ? copies.map(({ cut, from, visible }) => ({ id: cut.id, from, visible }))
      : selected?.previewId === id ? [{ id: selected.id, from: '', visible: visibleTabs.has(selected.id) }] : []
    setMessage('')
    setEditors(layout => ({
      ...layout, focused: id,
      tree: placeDraftViews(layout.tree, id, sourceModel, layout.focused, sections,
        tab => views[tab]?.kind === 'section' || sections.some(section => section.id === tab)),
    }))
    if (revealPanel) setDock(layout => ({
      ...layout,
      slots: Object.values(layout.slots).some(tools => tools.includes('parameters')) ? layout.slots
        : { ...layout.slots, right: [...layout.slots.right, 'parameters'] },
      open: [...new Set([...layout.open, 'parameters'])],
    }))
  }

  function prepareSlice(preview: Preview) {
    if (!canSlice(preview) || preview.session_id !== session?.id) return
    if (!plainModel(active) || active.preview !== preview) openView(preview, 'model')
    slicePreparation.prepare(preview)
  }

  function openSliceDock(tool: 'slice-result' | 'print-queue') {
    setDock(layout => ({
      ...layout,
      slots: Object.values(layout.slots).some(slot => slot.includes(tool)) ? layout.slots
        : { ...layout.slots, right: [...layout.slots.right, tool] },
      open: layout.open.includes(tool) ? layout.open : [...layout.open, tool],
    }))
  }

  function openSlice(reference: SliceReference, compare = false, plate?: number) {
    const prefix = reference.queue ? queuePrefix + reference.queue.id : `slice-${reference.sliceId}`
    const id = prefix + (compare ? '-compare' : '')
    const info = slice.infos[focusedId]?.archive
    const otherPlate = compare && info?.state === 'ready'
      ? info.receipt.slicer_observations.plates.find(plate => plate.plate !== (slice.states[focusedId]?.plate ?? 1))?.plate
      : undefined
    slice.registerTab(id, reference, plate ?? otherPlate)
    revealRequest.current += 1
    setMessage('')
    setEditors(layout => {
      const panes = groups(layout.tree)
      if (panes.some(pane => pane.tabs.includes(id))) {
        return { ...layout, focused: id, tree: activateTab(layout.tree, id) }
      }
      const target = panes.find(pane => pane.tabs.includes(layout.focused ?? '')) ?? panes[0]
      const neighbor = compare ? panes.find(pane => pane !== target) : undefined
      return { ...layout, focused: id, tree: placeTab(layout.tree, id, (neighbor ?? target).id,
        compare && !neighbor ? 'right' : 'tabs') }
    })
    openSliceDock('slice-result')
  }

  function showPrintQueue(item?: QueueItem) {
    slice.queueChanged(item?.id)
    openSliceDock('print-queue')
  }

  // A chat comparison belongs to the open dock, not to the editor selection.
  useLayoutEffect(() => {
    if (!dock.open.includes('diff') || pinnedDiff?.candidate.session_id !== session?.id) setPinnedDiff(undefined)
  }, [dock.open, pinnedDiff, session?.id])

  function openDiff(preview: Preview, pinnedBase?: Preview) {
    setPinnedDiff(pinnedBase ? { base: pinnedBase, candidate: preview } : undefined)
    if (!pinnedBase) openView(preview, 'model')
    setDock(layout => {
      const slots = Object.values(layout.slots).some(tools => tools.includes('diff')) ? layout.slots
        : { ...layout.slots, right: [...layout.slots.right, 'diff'] }
      return { ...layout, slots, open: [...new Set([...layout.open, 'diff'])] }
    })
  }

  function renderDiff() {
    const highlight = active?.comparison?.highlight
    if (!pinnedDiff) return <DiffPanel candidate={highlight?.pair.candidate ?? active?.preview} previews={available}
      selected={highlight} openRegion={openDiffRegion} openSections={openPairedSections}/>
    const { base, candidate } = pinnedDiff
    const present = (p: Preview) => session?.id === p.session_id && session.previews.some(current =>
      current.id === p.id && current.session_id === p.session_id && current.binding_status === 'bound' &&
      current.base_preview_id === p.base_preview_id && current.source_commit_id === p.source_commit_id &&
      current.snapshot?.manifest_sha256 === p.snapshot?.manifest_sha256 &&
      current.cad_identity && p.cad_identity && sameIdentity(current.cad_identity, p.cad_identity))
    if (data.error || directory.error || !present(base) || !present(candidate)) {
      return <div className="panel-empty">无法核对这两个修订，请从原消息重新打开。</div>
    }
    return <DiffPanel candidate={candidate} previews={[base, candidate]}
      selected={highlight?.pair.candidate.id === candidate.id ? highlight : undefined}
      openRegion={openDiffRegion} openSections={openPairedSections}/>
  }

  function openDiffRegion(highlight: DiffHighlight) {
    const { pair, side, key } = highlight
    const preview = side === 'removed' ? pair.base : pair.candidate
    const id = `diff-model-${pair.candidate.id}-${encodeURIComponent(key)}`
    setDiffViews(views => ({
      ...views, [id]: { id, preview, kind: 'model', comparison: { kind: 'region', highlight } },
    }))
    updateView(id, { pose: diffFocus(highlight) })
    openView(preview, 'model', undefined, id, Boolean(pinnedDiff))
  }

  function openPairedSections(highlight: DiffHighlight) {
    const preview = highlight.pair.candidate
    const id = `diff-section-${preview.id}-${encodeURIComponent(highlight.key)}`
    const cut = comparisonCut(highlight.pair, id, highlight)
    setDiffViews(views => ({
      ...views, [id]: { id, preview, kind: 'section', cut, comparison: { kind: 'sections', highlight } },
    }))
    openView(preview, 'section', cut, undefined, Boolean(pinnedDiff))
  }

  function editAnnotation(view: View, selection: Selection | null | undefined) {
    if (!selection) {
      setMessage('请先在当前模型上选择表面、边或零件')
      return
    }
    setModalError('')
    setAnnotationEditor({ view, selection, text: '' })
  }

  function chooseOperation(id: string, operation?: CutOperation) {
    cadRequests.current.get(id)?.abort()
    cadRequests.current.delete(id)
    setOperations(operations => ({ ...operations, [id]: operation && { ...operation, previewId: views[id]?.preview.id } }))
  }

  function newCut(view: View, anchor: Point = [0, 0, 0], normal: Point = presets.XY, source?: CutPlane['source']) {
    const owner = view.draftId ?? view.preview.id
    const names = new Set(cutsFor(view).map(cut => cut.name))
    let serial = 0
    while (names.has(`切面 ${serial + 1}`)) serial++
    const cut = { ...createCut(owner, serial, anchor, normal), source }
    setCuts(cuts => ({ ...cuts, [cut.id]: cut }))
    updateView(view.id, { cutId: cut.id })
    return cut
  }

  function openSampleSection(preview: Preview) {
    if (active?.preview.id === preview.id && activeExplosion?.amount) { setMessage(explosionNotice); return }
    const id = `sample-recess-${preview.id}`
    const cut = cuts[id] ?? {
      ...createCut(preview.id, 0, [0, 18, 0], presets.XZ),
      id, name: '孔位 · Y = 18 mm',
      verticalMeasure: { xMm: 21.5, topMm: 6, label: '实测孔深' },
    }
    setCuts(planes => planes[id] ? planes : { ...planes, [id]: cut })
    const model = viewId(preview.id, 'model')
    updateView(model, { cutId: id })
    openView(preview, 'model')
    openView(preview, 'section', cut)
  }

  function selectedCut(view: View) {
    const cut = view.cut ?? cuts[stateFor(view).cutId ?? '']
    if (cut?.previewId !== (view.draftId ?? view.preview.id)) return undefined
    return view.draftId ? cutForRevision(cut, view.preview.id) : cut
  }

  function closeView(id: string) {
    if (sliceTabs[id] || missingReviews.has(id)) slice.forget(id)
    const view = views[id]
    if (view) {
      const owner = sessions.find(session => session.id === view.preview.session_id)
      const previous = owner?.attempts[owner.status.current_attempt_id ?? '']
      const restored = !Object.hasOwn(sourceTargets.current, view.preview.session_id) &&
        previous?.state === 'awaiting_input' && previous.source_dialogue?.message_id &&
        previous.source_dialogue.clarification && previous.base_preview_id === view.preview.id
      if (restored || sourceTargets.current[view.preview.session_id] === id) {
        sourceTargets.current[view.preview.session_id] = null
      }
    }
    evidenceViews.current.delete(id)
    setEditors(layout => {
      const tree = closeTab(layout.tree, id)
      return { ...layout, tree, focused: layout.focused === id ? groups(tree)[0].active : layout.focused }
    })
  }

  function deleteCut(view: View, id: string) {
    if (view.kind !== 'model' || selectedCut(view)?.id !== id) return
    const remaining = cutsFor(view).find(cut => cut.id !== id)
    chooseOperation(view.id)
    if (panes.some(pane => pane.tabs.includes(id))) closeView(id)
    const omit = <T,>(items: Record<string, T>) => {
      const next = { ...items }
      delete next[id]
      return next
    }
    setCuts(omit)
    setViewState(states => {
      const next = omit(states)
      for (const [key, value] of Object.entries(next)) {
        if (value.cutId === id) next[key] = { ...value, cutId: remaining?.id }
      }
      return next
    })
    setSectionInteractions(omit)
    setFrames(omit)
    setAspects(omit)
    setCancelTokens(omit)
    setOperations(omit)
  }

  function changeCut(id: string, patch: CutPatch) {
    setCuts(cuts => cuts[id] ? { ...cuts, [id]: adjustCut(cuts[id], patch) } : cuts)
  }

  function setCutMode(view: View, operation: CutOperation, target = selectedCut(view)?.id) {
    const { mode, kind } = operation
    setMessage('')
    measurements.stop(measurementKey(view))
    if (mode === 'drag' && target && cuts[target]?.visible === false) {
      setCuts(current => ({ ...current, [target]: { ...current[target], visible: true } }))
    }
    chooseOperation(view.id, operation)
    const kindForMode = mode === 'auto' ? 'auto' : kind ?? (mode === 'normal-edge' ? 'edge' : 'face')
    updateView(view.id, { tool: { mode: 'pick', kind: kindForMode }, loop: undefined })
  }

  function attachLoop(view: View, loop: EdgeLoop) {
    const version = crypto.randomUUID()
    const camera = { pose: viewState[view.id]?.pose }
    updateView(view.id, { loop, selection: null, annotationId: undefined })
    updateDraft(view.preview.session_id, draft => {
      if (draft.attachments.some(item => 'ring' in item && item.previewId === view.preview.id &&
          item.ring.loop_id === loop.loop_id)) return draft
      return { ...draft, attachments: [...draft.attachments,
        { ring: loop, previewId: view.preview.id, checked: true, view: camera, version }] }
    })
    setLoopChoice(null)
    setMessage('已将完整 CAD 边环添加到对话草稿')
  }

  function attachContour(view: View, contour: SectionCapture) {
    const id = crypto.randomUUID()
    updateDraft(view.preview.session_id, draft => ({ ...draft,
      attachments: [...draft.attachments, { contour, previewId: view.preview.id, id, checked: true, version: id }],
    }))
    setMessage('已将剖面轮廓添加到对话草稿')
  }

  function attachInk(view: View, ink: InkCapture) {
    if (visibleBindings.current[view.id]?.preview.id !== view.preview.id || !canInk(view)) return
    const id = crypto.randomUUID()
    updateDraft(view.preview.session_id, draft => ({ ...draft,
      attachments: [...draft.attachments, { ink, previewId: view.preview.id, id, checked: true, version: id }],
    }))
    setMessage(`已将${inkLabel(ink.drawing)}添加到对话草稿`)
    return id
  }

  function completeInk(view: View, ink: InkCapture, show: ShowInk) {
    if (ink.drawing === 'text') {
      setModalError('')
      setInkTextEditor({ view, ink, show, text: '' })
    } else {
      const id = attachInk(view, ink)
      if (id) show(ink, id)
    }
  }

  function submitInkText(event: React.FormEvent) {
    event.preventDefault()
    if (!inkTextEditor) return
    const { view, ink, show } = inkTextEditor
    const text = inkTextEditor.text.trim()
    if (!text || new TextEncoder().encode(text).length > inkTextLimit) return
    const saved = { ...ink, text }
    const id = attachInk(view, saved)
    if (!id) {
      setModalError('原视图已切换，请重新定位文字')
      return
    }
    show(saved, id)
    setInkTextEditor(null)
  }

  function visibilityForReference(preview: Preview, viewId: string, parts: string[]): Partial<ViewState> {
    const state = viewState[viewId]
    const hidden = hiddenPartIds(preview, state?.hiddenParts, state?.soloPart)
    if (!hidden?.some(part => parts.includes(part))) return {}
    return { hiddenParts: hidden.filter(part => !parts.includes(part)), soloPart: undefined }
  }

  function revealAttachment(item: Attachment) {
    const preview = available.find(preview => preview.id === item.preview_id)
    if (!preview) { setMessage('原标注的预览不可用'); return }
    const source = item.source
    if (source.kind === 'annotation') {
      if (source.annotation.reference.preview_id !== preview.id) { setMessage('标注引用与原预览不匹配'); return }
      void reveal(source.annotation, source.view)
    } else if (source.kind === 'edge_loop') {
      if (!validLoop(preview, source.ring)) { setMessage('原边环的几何引用不可用'); return }
      const id = openView(preview, 'model', undefined, undefined, true)
      resetExplosion(id)
      chooseOperation(id)
      updateView(id, { loop: source.ring, selection: null, annotationId: undefined,
        ...visibilityForReference(preview, id, source.ring.edge_references.map(ref => ref.part_id)),
        ...(source.view?.pose ? { pose: source.view.pose } : {}) })
    } else if (source.kind === 'view_ink') {
      const frame = source.frame
      const glb = preview.snapshot?.artifacts.find(item => item.name === 'model.glb')
      if ((frame.kind === 'model' && glb?.sha256 !== frame.glb_sha256) ||
          (frame.kind === 'section' && source.section && (!preview.cad_identity ||
            !sameIdentity(preview.cad_identity, source.section.identity) ||
            source.section.section_id !== frame.section_id || source.section.revision !== frame.revision ||
            source.section.brep?.sha256 !== frame.brep_sha256))) {
        setMessage('笔迹与原视图不匹配')
        return
      }
      const id = `ink-${item.id}`
      setInkReplays(views => ({ ...views, [id]: { previewId: preview.id, source } }))
      openView(preview, frame.kind, undefined, id, true)
    } else {
      if (source.section && (!preview.cad_identity || !source.section.identity ||
          !sameIdentity(preview.cad_identity, source.section.identity) ||
          source.section.section_id !== source.section_id || source.section.revision !== source.revision ||
          source.section.brep?.sha256 !== source.brep_sha256)) {
        setMessage('历史剖面与原预览或切面修订不匹配')
        return
      }
      const id = `contour-${item.id}`
      setReplays(views => ({ ...views, [id]: { previewId: preview.id, source } }))
      openView(preview, 'section', undefined, id, true)
    }
  }

  async function persistAnnotation(view: View, selection: Selection, text: string) {
    const root = boundRoot(session)
    const saved = { pose: viewState[view.id]?.pose, point: selection.point }
    await checkReference(view.preview, selection.reference)
    const annotation = await saveAnnotation(selection.reference, text)
    setAnnotationViews(state => ({ ...state, [annotation.id]: saved }))
    updateDraft(view.preview.session_id, draft => ({ ...draft,
      ...(root && session?.projectId && root.preview_id === view.preview.id && !draft.importRoot &&
        { importRoot: session.projectId + '/' + rootKey(root) }),
      attachments: [...draft.attachments, { annotation, checked: true, view: saved, version: annotation.id }],
    }))
    setAnnotationRevision(value => value + 1)
    if (annotation.reference.preview_id === selection.reference.preview_id &&
        annotation.reference.preview_id === view.preview.id &&
        annotation.reference.kind === selection.reference.kind &&
        annotation.reference.entity_id === selection.reference.entity_id) {
      void recordViewerAction(available, view.preview, { kind: 'annotation_selected', annotation_id: annotation.id })
    }
    return annotation
  }

  async function pick(view: View, selection: Selection | null) {
    if (explosionFor(view)?.amount) {
      const ref = selection?.reference
      if (!selection || (ref?.preview_id === view.preview.id && ref.kind === 'part' && !selection.point &&
          view.preview.geometry_refs.some(part => part.kind === 'part' && part.entity_id === ref.entity_id))) {
        updateView(view.id, { selection, annotationId: undefined, loop: undefined })
      }
      return
    }
    const tool = viewTool(view, stateFor(view))
    if (tool.mode === 'ink') return
    const operation = operations[view.id]?.previewId === view.preview.id ? operations[view.id] : undefined
    setMessage('')
    if (tool.mode === 'measure') {
      await measurements.pick(measurementKey(view), view.preview, tool, selection)
      return
    }
    updateView(view.id, { selection, annotationId: undefined, loop: undefined })
    const needsDirection = operation && ['auto', 'surface', 'normal-face', 'normal-edge', 'align'].includes(operation.mode)
    if (!needsDirection && tool.mode !== 'loop') {
      if (tool.mode === 'mark' && selection) {
        if (tool.kind === 'auto' || tool.kind === 'point') {
          try {
            const text = `${snapLabel[selection.snap ?? 'face']} · ${elementName(selection.reference)}`
            await persistAnnotation(view, selection, text)
          } catch (error) { setMessage(errorMessage(error)) }
        } else editAnnotation(view, selection)
      }
      return
    }
    cadRequests.current.get(view.id)?.abort()
    if (!selection?.point) { setMessage('请点选可见的 CAD 表面或边'); return }
    const controller = new AbortController()
    cadRequests.current.set(view.id, controller)
    const current = () => !controller.signal.aborted && visibleBindings.current[view.id]?.preview.id === view.preview.id
    try {
      if (tool.mode === 'loop') {
        setMessage('正在查找 CAD 边环…')
        const result = await edgeLoops(view.preview, selection.reference, controller.signal)
        if (!current()) return
        if (!result.candidates.every(loop => validLoop(view.preview, loop))) throw new Error('边环引用与当前快照不匹配')
        if (result.status === 'not_found') setMessage('此 CAD 边没有可用的闭环')
        else if (result.status === 'resolved' && result.candidates.length === 1) attachLoop(view, result.candidates[0])
        else if (result.status === 'ambiguous' && result.candidates.length > 1) {
          setMessage('')
          setLoopChoice({ view, candidates: result.candidates })
        } else throw new Error('CAD 边环候选响应不完整')
        return
      }
      if (!operation) return
      setMessage('正在解析 CAD 拾取点…')
      const result = await pickDirection(view.preview, selection.reference, selection.point, controller.signal)
      if (!current()) return
      setMessage('')
      const source = { reference: selection.reference, point: result.point_mm }
      if (operation.mode === 'normal-face' && !operation.pending) {
        if (result.direction_kind !== 'face_normal') { setMessage('请先点选 CAD 表面'); return }
        setOperations(operations => ({ ...operations, [view.id]: { ...operation,
          pending: { normal: result.direction, selection, point: result.point_mm } } }))
        updateView(view.id, { tool: { mode: 'pick', kind: 'auto' } })
        return
      }
      if (operation.mode === 'align' && operation.relation && operation.kind) {
        const cut = selectedCut(view)
        if (!cut) return
        const direction = alignedNormal(cutNormal(cut), result.direction, operation.kind, operation.relation)
        if (!direction) { setMessage('无法确定唯一的就近方向，请换一个对齐参照'); return }
        changeCut(cut.id, { anchor: planeBasis(cut).origin, offset: 0, baseNormal: direction, angles: [0, 0, 0],
          aligned: true, alignment: { reference: selection.reference, relation: operation.relation } })
      } else {
        const pending = operation.pending
        if (pending) {
          const through = normalThroughLine(pending.point, pending.normal, result.point_mm)
          if (!through) { setMessage('第二点太靠近法线，请重选法线外一点'); return }
          newCut(view, pending.point, through, { reference: pending.selection.reference, point: pending.point })
        } else {
          const existing = selectedCut(view)
          const normal = operation.mode === 'auto' && selection.snap === 'vertex'
            ? (existing ? cutNormal(existing) : presets.XY) : result.direction
          newCut(view, result.point_mm, normal, source)
        }
      }
      if (operation.mode !== 'auto') chooseOperation(view.id)
    } catch (error) {
      if (current()) setMessage(errorMessage(error))
    } finally {
      if (cadRequests.current.get(view.id) === controller) cadRequests.current.delete(view.id)
    }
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
      const annotation = await persistAnnotation(view, selection, text)
      updateView(view.id, { annotationId: annotation.id })
      setAnnotationEditor(null)
      setMessage('标注已保存，并附加到所属会话的草稿')
    } catch (error) {
      setModalError(errorMessage(error))
    } finally {
      setSaving(false)
      pendingSave.current = false
    }
  }

  async function reveal(annotation: Annotation, original?: ModelAttachmentView) {
    const sequence = ++revealRequest.current
    const preview = available.find(preview => preview.id === annotation.reference.preview_id)
    try {
      if (!preview) throw new Error('原标注引用的预览不可用')
      await checkReference(preview, annotation.reference)
      if (sequence !== revealRequest.current) return
      const id = openView(preview, 'model', undefined, undefined, true)
      resetExplosion(id)
      const saved = original ?? annotationViews[annotation.id]
      chooseOperation(id)
      updateView(id, { loop: undefined, selection: { reference: annotation.reference, point: saved?.point },
        annotationId: annotation.id, ...visibilityForReference(preview, id, [partOf(annotation.reference)]),
        ...(saved?.pose ? { pose: saved.pose } : {}) })
      void recordViewerAction(available, preview, { kind: 'annotation_selected', annotation_id: annotation.id })
    } catch (error) {
      if (sequence === revealRequest.current) setMessage(errorMessage(error))
    }
  }

  function dismissEditor() {
    if (!pendingSave.current) setAnnotationEditor(null)
  }

  function toolbar(lift?: Parameters<typeof ReviewToolbar>[0]['onLift'], end?: () => void) {
    if (active?.comparison || active?.inkReplay) return null
    const exploded = Boolean(activeExplosion?.amount)
    const cut = !exploded && active ? selectedCut(active) : undefined
    return <ReviewToolbar active={active ? { kind: active.kind, tool: activeTool,
      cad: !exploded && active.preview.binding_status === 'bound', writable: !active.replay, ink: !exploded && canInk(active), exploded,
      gap: !exploded && canMeasureGap(active),
      sectionMark: active.kind === 'section' && !active.replay && !active.supplement && active.preview.binding_status === 'bound',
    } : activeSlice ? { kind: 'slice', tool: { mode: 'move', motion: slice.states[focusedId]?.motion ?? 'auto' },
      cad: false, writable: false, sectionMark: false, ink: false,
    } : undefined} density={toolbarDensity} shortcutEnabled={!annotationEditor && !inkTextEditor && !loopChoice}
      setTool={tool => {
        if (activeSlice && tool.mode === 'move') {
          slice.setMotion(focusedId, tool.motion)
          return
        }
        if (!active) return
        const id = active.id
        if (exploded) {
          if (inspectionTool(tool)) setExplosions(current => ({ ...current, [id]: { ...current[id], tool } }))
          return
        }
        chooseOperation(id)
        if (tool.mode === 'measure' && (activeTool.mode !== 'measure' || activeTool.method !== tool.method)) {
          measurements.clear(measurementKey(active))
          setSectionInteractions(current => current[id] ? {
            ...current, [id]: { ...current[id]!, measurement: undefined, measurementPick: undefined },
          } : current)
        }
        updateView(id, { tool })
        setMessage('')
      }}
      cut={!exploded && active && operations[active.id]?.previewId === active.preview.id ? operations[active.id] : undefined}
      setCutMode={(mode, relation, kind) => { if (active && !exploded) setCutMode(active, { mode, relation, kind }) }}
      newCut={() => {
        if (!active || exploded) return
        newCut(active)
        chooseOperation(active.id, { mode: 'coordinates' })
        updateView(active.id, { tool: modelDefault })
      }}
      sectionReady={Boolean(active?.kind === 'model' && cut && !operations[active.id]?.pending)}
      openSection={() => {
        if (!active || !cut) return
        chooseOperation(active.id)
        openView(active.preview, 'section', cut)
      }}
      archiveReady={Boolean(!exploded && active?.kind === 'model' && assetUrl(active.preview, 'section.json'))}
      openArchive={() => { if (!exploded && active?.kind === 'model') openView(active.preview, 'section') }} onLift={lift} onEnd={end} placement={lift ? toolbarPlacement : undefined}/>
  }

  function hasArchive(preview: Preview) {
    return panes.some(pane => pane.tabs.includes(viewId(preview.id, 'section')))
  }

  function cutsFor(view: View) {
    const owned = Object.values(cuts).filter(cut => cut.previewId === (view.draftId ?? view.preview.id))
    return view.draftId ? owned.map(cut => cutForRevision(cut, view.preview.id)) : owned
  }

  function renderView(id: string) {
    if (missingReviews.has(id)) return <ViewportMessage title="无法恢复队列复核" detail="冻结记录缺失或不一致，请从本机待打印队列重新选盘。"/>
    if (sliceTabs[id]) return <SliceViewer key={slice.viewerKey(id)} id={id} reference={sliceTabs[id]} state={slice.states[id]}
      theme={theme} cancelToken={cancelTokens[id]}
      change={(plate, patch) => slice.changePlate(id, plate, patch)} report={slice.report}
      openIntent={slice.openIntents[id]} viewed={slice.viewed}
      openResult={() => openSliceDock('slice-result')}/>
    const view = views[id]
    if (!view) return null
    const state = stateFor(view)
    const comparison = view.comparison
    if (comparison?.kind === 'sections' && view.cut) {
      return <PairedSections key={id} highlight={comparison.highlight} cut={view.cut}/>
    }
    if (comparison?.kind === 'region') {
      return <ModelViewport key={id} preview={view.preview} theme={theme} tool={{ mode: 'move', motion: 'orbit' }}
        selection={null} pose={state.pose} highlight={comparison.highlight} onPose={pose => updateView(id, { pose })}/>
    }
    const explosion = explosionFor(view)?.amount ?? 0
    const cut = selectedCut(view)
    const operation = !explosion && operations[id]?.previewId === view.preview.id ? operations[id] : undefined
    const prompt = operation?.mode === 'auto' ? '点定锚 · 边定方向 · 面定切平面'
      : operation?.mode === 'surface' ? '点选表面，贴合该点的切平面'
      : operation?.mode === 'normal-face' ? operation.pending ? '吸附法线外一点定面 · Esc 取消' : '点选表面取法线，再选一点定面'
      : operation?.mode === 'normal-edge' ? '点选 CAD 边，使用拾取点的边切线定面'
      : operation?.mode === 'align' ? '点选参照以对齐当前切面' : undefined
    const cutTools: ModelCutTools = {
      cuts: cutsFor(view), selected: cut, mode: operation?.mode, prompt,
      normalLine: operation?.pending,
      select: cutId => {
        setCutMode(view, { mode: 'drag' }, cutId)
        updateView(id, { cutId })
      },
      remove: cutId => deleteCut(view, cutId),
      toggle: cutId => setCuts(cuts => ({ ...cuts, [cutId]: { ...cuts[cutId], visible: !cuts[cutId].visible } })),
      adjust: patch => { if (cut) changeCut(cut.id, patch) },
      beginDrag: pointer => { if (cut) setCutDrag({ id: cut.id, revision: cut.revision, pointer }) },
      dragging: Boolean(cut && cutDrag?.id === cut.id && cutDrag.revision !== cut.revision),
      dismiss: () => chooseOperation(id),
    }
    const tool = viewTool(view, state)
    const ink = !explosion && focusedId === id && canInk(view) && tool.mode === 'ink'
      ? { drawing: tool.drawing, cancelToken: cancelTokens[id], complete: (capture: InkCapture, show: ShowInk) => completeInk(view, capture, show),
          hasDraft: (attachmentId: string) => conversation.hasDraftAttachment(view.preview.session_id, attachmentId) }
      : undefined
    return <ReviewCanvas key={id} ink={ink} view={view} state={{ ...state, tool }} theme={theme} showArchive={!explosion && !view.draftId && hasArchive(view.preview)}
      explosion={explosion} reportExplosion={plainModel(view) ? reason => reportExplosion(view, reason) : undefined}
      onGesture={plainModel(view) && explosionOpen ? held => setHeldView(current => held ? id : current === id ? undefined : current) : undefined}
      cutTools={cutTools} operation={operation}
      loop={loopChoice?.view.id === id && loopChoice.view.preview.id === view.preview.id ? loopChoice.hovered : state.loop}
      measurement={measurements.results[measurementKey(view)]} measurementPick={measurements.picks[measurementKey(view)]} sectionInteraction={sectionInteractions[id]} cancelToken={cancelTokens[id]}
      onSectionInteraction={value => setSectionInteractions(current => ({ ...current, [id]: value }))}
      onPick={selection => { void pick(view, selection) }}
      onContour={capture => attachContour(view, capture)} onChange={patch => updateView(id, patch)}
      onViewport={aspect => setAspects(values => values[id] === aspect ? values : { ...values, [id]: aspect })}
      onFrame={(points, revision) => setFrames(frames => ({ ...frames, [id]: { previewId: view.preview.id, points, revision } }))}/>
  }

  const partView = plainModel(active) ? active : undefined
  const visiblePartMask = partView && hiddenPartIds(partView.preview, activeState.hiddenParts, activeState.soloPart)
  const explosionBusy = heldView === active?.id || Boolean(inkTextEditor || annotationEditor || loopChoice ||
    (active && operations[active.id]?.previewId === active.preview.id && operations[active.id]?.pending))

  function changeExplosion(amount: number) {
    if (!active || !activeExplosion || activeExplosion.reason !== null || explosionBusy) return
    if (!Number.isInteger(amount) || amount < 0 || amount > 100) return
    if (!amount) { resetExplosion(active.id); return }
    if (!activeExplosion.amount) {
      cadRequests.current.get(active.id)?.abort()
      setMessage('')
    }
    setExplosions(current => {
      const entry = current[active.id]
      return entry?.binding === activeExplosion.binding && entry.reason === null
        ? { ...current, [active.id]: { ...entry, amount } } : current
    })
  }

  function changePartVisibility(view: View, hidden?: string[], solo?: string) {
    chooseOperation(view.id)
    setCancellation(view.id)
    measurements.clear(measurementKey(view))
    const state = stateFor(view)
    const selected = state.selection && partOf(state.selection.reference)
    const next = hiddenPartIds(view.preview, hidden, solo)
    const clear = selected && next?.includes(selected)
    updateView(view.id, { hiddenParts: hidden, soloPart: solo, loop: undefined,
      ...(clear ? { selection: null, annotationId: undefined } : {}) })
  }

  const parameterDraft = active?.draftId ? parameters.drafts[active.draftId] : undefined
  const parameterBuildEvents = parameterDraft?.build
    ? sessions.find(item => item.id === parameterDraft.sessionId)?.events.filter(event => event.attempt_id === parameterDraft.build?.id) ?? []
    : []
  function draftForMessage(preview: Preview) {
    if (data.error || frozen || session?.id !== preview.session_id || session.status.state !== 'idle') return
    const id = draftId(preview.id)
    const draft = parameters.drafts[id]
    // A draft tab can now show a different archive from the one in its ID.
    if (draft && (draft.id !== id || draft.sessionId !== session.id || draft.sourcePreviewId !== preview.id ||
        resolvedSourceTarget(views[id])?.base_preview_id !== preview.id)) return
    return (declaration: Declaration) => {
      if (declaration.preview_id === preview.id) void openParameterDraft(preview, declaration, true)
    }
  }
  const continuationView = !!retrieval && !!conversation.pins && messagePcbPreview(true)?.id === retrieval.root.preview_id
  useLayoutEffect(() => conversation.guardContinuation(continuationView))
  const windows: ToolWindow[] = [
    { id: 'chat', railLabel: '对话', title: '对话', icon: MessageSquare, initialSide: 'left', framed: true,
      headerActions: <ConversationDensity density={density} setDensity={setDensity}/>, render: () =>
      <Conversation session={session} sessions={sessions} materials={materials} openMaterial={openMaterial} switchSession={setSessionId} previewId={active?.preview.id}
        density={density} open={openUserPreview} reveal={revealAttachment} proposalContext={messageSourceContext}
        openSection={openSampleSection} openDiff={openDiff}
        prepareSlice={prepareSlice} refreshProject={data.retry} readError={data.error}
        file={conversation.file} fileError={conversation.problem} selectFile={conversation.selectFile}
        allowImport={conversation.allowImport} importScope={importScope} creation={localSession ? conversation.creation : undefined}
        retrieval={retrieval} rememberConfirmation={conversation.rememberConfirmation}
        continuationView={continuationView} pins={conversation.pins}
        draft={conversation.draft} messages={conversation.messages} status={conversation.status} trials={conversation.trials}
        localInitial={conversation.localInitial} sourceAsk={conversation.sourceAsk} modelLive={data.modelLive}
        send={sendMessage} draftFor={draftForMessage} namePreview={id => nameArchivedPreview(id) ?? '原预览不可用'}
        historyError={conversation.historyError} retryHistory={conversation.retryHistory}
        changeDraft={update => { if (session) updateDraft(session.id, update) }}
        sliceControls={session && <SliceConversation key={session.id} session={session} created={slice.remember}
          preparation={slicePreparation} select={prepareSlice}
          model={plainModel(active) && active.preview.session_id === session.id ? active : undefined}
          open={openSlice} jobs={slice.jobs.filter(job => job.sessionId === session.id)}/>}/> },
    { id: 'history', railLabel: '版本', title: '项目版本历史', icon: HistoryIcon, initialSide: 'left', framed: true, render: () =>
      <>{frozen && <div className="panel-empty">只读起点 · 源提交 {frozen.source_commit_id.slice(0, 10)}</div>}
        <ReleaseHistory revision={releaseRevision} namePreview={nameArchivedPreview}/>
        <History sessions={sessions} materials={materials} openMaterial={openMaterial}
          current={active?.preview.id} open={openUserPreview}/></> },
    { id: 'diff', railLabel: '变更', title: pinnedDiff
      ? `变更审查 · 锁定修订 ${pinnedDiff.base.input_revision} → ${pinnedDiff.candidate.input_revision}`
      : '变更审查', icon: GitCompare, initialSide: 'right', render: renderDiff },
    { id: 'navigator', railLabel: '导航', title: '导航器', icon: Box, initialSide: 'right', collapsible: true, render: () =>
      <Navigator active={overview ?? active} state={overview ? stateFor(overview) : activeState} theme={theme}
        aspect={aspects[overview?.id ?? active?.id] ?? 1} exploded={Boolean(activeExplosion?.amount)}
        cuts={active ? cutsFor(active) : []} frame={frames[active?.id ?? '']}
        showArchive={Boolean(active && !active.comparison && !active.draftId && hasArchive(active.preview))}/> },
    { id: 'parts', railLabel: '零件', title: '零件树', icon: Boxes, initialSide: 'right', collapsible: true, render: () =>
      <PartTree preview={partView?.preview} hidden={visiblePartMask} solo={partView && activeState.soloPart}
        selected={partView && activeState.selection ? partOf(activeState.selection.reference) : undefined}
        select={part => {
          if (!partView) return
          chooseOperation(partView.id)
          updateView(partView.id, { selection: { reference: { preview_id: partView.preview.id,
            kind: 'part', entity_id: part }, snap: 'part' }, loop: undefined, annotationId: undefined })
        }}
        toggle={part => {
          if (!partView) return
          const current = visiblePartMask ?? []
          const hidden = current.includes(part) ? current.filter(item => item !== part) : [...current, part]
          changePartVisibility(partView, hidden)
        }}
        isolate={part => {
          if (partView) changePartVisibility(partView, activeState.hiddenParts,
            part === activeState.soloPart ? undefined : part)
        }}/> },
    { id: 'explosion', railLabel: '爆炸', title: '爆炸预览', icon: Maximize2, initialSide: 'right', collapsible: true, render: () => {
      const amount = activeExplosion?.amount ?? 0
      const reason = !partView ? '在当前窗格打开普通 3D 模型' : !activeExplosion ? '正在验证当前模型的展开数据' : activeExplosion.reason
      return <div className="explosion-panel">
        {partView && <small title={previewName(partView.preview)}>{previewName(partView.preview)}</small>}
        <div className="explosion-range"><label htmlFor="explosion-amount">展开量</label><output htmlFor="explosion-amount">{amount}%</output>
          <input id="explosion-amount" type="range" aria-valuetext={`${amount}%`} min={0} max={100} step={1}
            value={amount} disabled={Boolean(reason) || explosionBusy} onChange={event => changeExplosion(event.target.valueAsNumber)}/>
        </div>
        <div className="explosion-actions">
          <span role="status">{reason ?? (explosionBusy ? '结束当前操作后可调整展开量' : amount ? explosionNotice : '原始位置')}</span>
          <button type="button" onClick={() => changeExplosion(0)} disabled={!amount || explosionBusy}>复位</button>
        </div>
      </div>
    } },
    { id: 'annotations', railLabel: '标注', title: '已保存标注', icon: Tags, initialSide: 'right', render: () =>
      <><SnapshotDetails preview={active?.preview}/>
        <AnnotationList annotations={active ? annotations.data : []} error={annotations.error}
          retry={annotations.retry} selected={activeState.annotationId} open={reveal}/></> },
    { id: 'parameters', railLabel: '参数', title: '参数', icon: SlidersHorizontal, initialSide: 'right', render: () =>
      frozen ? <div className="panel-empty">归档起点只读。编辑参数请切回来源会话。</div> :
      <ParameterPanel preview={active?.preview} draft={parameterDraft} buildEvents={parameterBuildEvents}
        input={active?.draftId ? parameters.inputs[active.draftId] : undefined}
        origin={parameterDraft && available.find(item => item.id === parameterDraft.sourcePreviewId &&
          item.session_id === parameterDraft.sessionId)}
        draftNumber={parameterDraft && parameters.numbers[parameterDraft.id]}
        choices={parameterDraft ? [] : parameters.choices(active?.preview)}
        open={(preview, declaration, id) => openParameterDraft(preview, declaration, false, id ?? parameters.newId(preview))}
        prepareSlice={active?.draftId && canSlice(active.preview) ? () => prepareSlice(active.preview) : undefined}
        change={(parameter, text, immediate) => {
          if (active?.draftId) parameters.change(active.draftId, parameter, text, immediate)
        }}/> },
    { id: 'slice-result', railLabel: '切片', title: '切片结果', icon: Layers2, initialSide: 'right', render: () =>
      <SliceResult reference={activeSlice} info={slice.infos[focusedId]} state={slice.states[focusedId]}
        queue={queuePage} refresh={() => slice.queueChanged()}
        select={plate => slice.selectPlate(focusedId, plate)}
        compare={() => { if (activeSlice) openSlice(activeSlice, true) }} queued={showPrintQueue}
        openSource={sliceSource ? () => openView(sliceSource, 'model') : undefined}
        sourceCommitId={sliceSource?.source_commit_id}
        published={() => setReleaseRevision(value => value + 1)}/> },
    { id: 'print-queue', railLabel: '待打印', title: '本机待打印队列', icon: ListOrdered, initialSide: 'right', render: () =>
      <PrintQueue queue={queuePage} selected={selectedQueueId}
        namePreview={nameArchivedPreview} refresh={() => slice.queueChanged()}
        open={session ? (reference, plate) => openSlice(reference, false, plate) : undefined}/> },
    { id: 'toolbar', railLabel: '工具栏', title: '公共工具栏', icon: Wrench, initialSide: 'bottom', render: () => toolbar() },
  ]

  const tabs: Record<string, TabDescriptor> = Object.fromEntries(Object.values(views).map(view => [
    view.id,
    view.kind === 'model'
      ? { id: view.id, name: '风扇座', typeName: '模型', source: previewName(view.preview), icon: Box }
      : { id: view.id, name: view.replay ? `${view.replay.name} · 回放` : view.supplement?.title ?? view.cut?.name ?? '孔位', typeName: '剖面', source: previewName(view.preview), icon: Layers2, color: `var(${view.cut?.color ?? '--section-accent'})` },
  ]))
  for (const view of Object.values(views)) {
    if (!view.draftId && view.preview.binding_status === 'bound' && view.preview.snapshot) {
      tabs[view.id].archiveId = view.preview.id
    }
    if (view.inkReplay) {
      tabs[view.id].name = `${inkLabel(view.inkReplay.drawing)} · 回放`
    } else if (view.draftId) {
      const name = `草稿 ${parameters.numbers[view.draftId]}`
      tabs[view.id].name = view.kind === 'model' ? `参数${name}` : `${name} · ${view.cut?.name ?? '剖面'}`
    } else if (view.comparison?.kind === 'region') {
      tabs[view.id].name = `变更 · ${diffSideName[view.comparison.highlight.side]}`
      tabs[view.id].icon = GitCompare
      tabs[view.id].color = `var(--diff-${view.comparison.highlight.side})`
    } else if (view.comparison?.kind === 'sections') {
      tabs[view.id].name = `同位剖面 · ${view.cut?.name}`
    } else if (view.kind === 'model' && view.preview.cad_identity?.model_uid !== 'fan-seat-sample') {
      tabs[view.id].name = view.preview.cad_identity?.part_id ?? '历史模型'
    }
  }

  for (const id of missingReviews) {
    tabs[id] = { id, name: '队列复核', typeName: '切片', source: '冻结记录缺失', icon: Layers2 }
  }
  for (const [id, reference] of Object.entries(sliceTabs)) {
    const name = reference.queue ? `队列 #${reference.queue.sequence} · 复核` : `切片 ${reference.sliceId.slice(0, 8)}`
    tabs[id] = { id, name: name + (id.endsWith('-compare') ? ' · 对照' : ''),
      typeName: '切片', source: reference.label, icon: Layers2 }
  }

  return <div className="workbench" data-theme={theme} data-slice-active={Boolean(activeSlice) || undefined} data-paired-section={active?.comparison?.kind === 'sections' || undefined}>
    <header className="project-header">
      <div className="project-heading">
        {!directory.legacy && <IconButton id="project-toggle" label={sidebar.open ? '收起项目与会话' : '展开项目与会话'}
          aria-expanded={sidebar.open} aria-controls={sidebar.open ? 'project-directory' : undefined}
          onClick={event => {
            sidebar.setOpen(!sidebar.open)
            if (!sidebar.open && !event.detail) requestAnimationFrame(() =>
              document.querySelector<HTMLButtonElement>('#project-directory button')?.focus())
          }}>
          <PanelLeft size={20} strokeWidth={1.7}/>
        </IconButton>}
        <h1><Box size={27} strokeWidth={1.45}/><span title={projectName}>{projectName}</span></h1>
      </div>
      <div className="top-actions">
        <ProviderSettings key={settingsKey + '/' + (nativeKey ?? '')}
          scope={settingsScope} historyOnly={historyOnly} native={native}/>
        <ThemeSwitch value={theme} change={setTheme}/>
        <div className="header-divider"/>
        <Menu label="布局" align="end" trigger={<><LayoutTemplate size={17}/>布局<ChevronDown size={14}/></>}>
          {close => <>
            <div className="menu-heading">布局预设</div>
            <button onClick={() => { setDock(defaultDock); close() }}><PanelLeft size={16}/>标准工作台</button>
            <button onClick={() => { setDock(reviewDock); close() }}><PanelRight size={16}/>模型审查</button>
            <button onClick={() => { setDock(bottomDock); close() }}><PanelBottom size={16}/>底部对话</button>
            <button onClick={() => { setDock(defaultDock); setToolbarDensity('single'); setToolbarPlacement('top'); setVersionMarks('auto'); close() }}><RotateCcw size={16}/>恢复默认布局</button>
            <hr/>
            <div className="menu-heading">标签标识</div>
            {([['icon', '仅图标'], ['prefix', '仅前缀'], ['both', '两者都显示']] as const).map(([value, label]) =>
              <button key={value} data-current={labels === value || undefined}
                onClick={() => { setLabels(value); close() }}>{label}</button>)}
            <hr/>
            <div className="menu-heading">归档版本标记</div>
            {([['auto', '版本标记 Auto'], ['off', '关闭版本标记']] as const).map(([value, label]) =>
              <button key={value} data-current={versionMarks === value || undefined}
                onClick={() => { setVersionMarks(value); close() }}>{label}</button>)}
            <hr/>
            <div className="menu-heading">工具栏</div>
            {([['top', '中央区上方'], ['bottom', '中央区下方']] as const).map(([value, label]) =>
              <button key={value} data-current={(!toolbarDocked && toolbarPlacement === value) || undefined} onClick={() => {
                setToolbarPlacement(value)
                setDock(dock => ({ ...dock, slots: {
                  left: dock.slots.left.filter(id => id !== 'toolbar'),
                  right: dock.slots.right.filter(id => id !== 'toolbar'),
                  bottom: dock.slots.bottom.filter(id => id !== 'toolbar'),
                }, floating: dock.floating.filter(id => id !== 'toolbar'), open: [...new Set([...dock.open, 'toolbar'])] }))
                close()
              }}>{label}</button>)}
            {([['single', '单行'], ['double', '双行']] as const).map(([value, label]) =>
              <button key={value} data-current={toolbarDensity === value || undefined}
                onClick={() => { setToolbarDensity(value); close() }}>{label}</button>)}
            <button onClick={() => {
              setDock(dock => ({ ...dock, open: dock.open.includes('toolbar')
                ? dock.open.filter(id => id !== 'toolbar') : [...dock.open, 'toolbar'] }))
              close()
            }}>{dock.open.includes('toolbar') ? '隐藏公共工具栏' : '显示公共工具栏'}</button>
          </>}
        </Menu>
      </div>
    </header>
    <Dock windows={windows} layout={dock} change={changeDock}
      leading={!directory.legacy && sidebar.open && <ProjectSidebar controller={directory}
        previews={session?.previews ?? []} afterSelection={sidebar.afterSelection} close={() => sidebar.setOpen(false)}/>}>
      {(lift, end) => <>
        {toolbarPlacement === 'top' && dock.open.includes('toolbar') && !toolbarDocked && toolbar(event => lift(event, 'toolbar'), end)}
        {directory.error ? <div className="workspace-error"><ViewportMessage title="无法读取项目" detail={directory.error} action={directory.retry}/></div>
          : directory.directory && !selectedSession ? <div className="workspace-error"><ViewportMessage
            title={directory.directory.projects.length || directory.directory.unassigned.length ? '找不到指定会话' : '尚无项目'}
            detail="从左上角展开项目与会话，选择已有会话或新建项目。"/></div>
          : data.error && !data.data ? <div className="workspace-error"><ViewportMessage title="无法打开工作台" detail={data.error} action={data.retry}/></div>
          : !data.data ? <div className="workspace-error"><ViewportMessage title="正在读取评审会话…"/></div>
          : frozen && !reviewing ? <section className="frozen-start" aria-label="只读归档起点">
            <header><LockKeyhole size={14}/>只读起点 · {overview && previewName(overview.preview)}
              <small title={frozen.source_commit_id}>源提交 {frozen.source_commit_id.slice(0, 10)}</small></header>
            <div>{overview ? <ModelViewport key={overview.id} preview={overview.preview} theme={theme}
              tool={{ mode: 'move', motion: 'auto' }} selection={null} pose={stateFor(overview).pose}
              onPose={pose => updateView(overview.id, { pose })}
              onViewport={aspect => setAspects(values => values[overview.id] === aspect ? values : { ...values, [overview.id]: aspect })}/>
              : <ViewportMessage title={archive.error ? '无法打开冻结版本' : '正在核对归档…'} detail={archive.error}
                  action={archive.error ? archive.retry : undefined}/>}</div>
          </section>
          : !available.length && !session?.events.length && !reviewing ? <div className="workspace-error"><ViewportMessage
            title="此会话暂无模型" detail="可以在对话中记录想法。要查看已有模型，请在左上角切回对应会话。"/></div>
          : <Editors tree={editors.tree} tabs={tabs} focused={focusedId || null} labels={labels} versionMarks={versionMarks}
            activate={focus}
            close={closeView}
            move={(id, dest, placement, before) => {
              evidenceViews.current.delete(id)
              selectSourceTarget(views[id])
              setEditors(layout => ({ ...layout, tree: placeTab(layout.tree, id, dest, placement, before), focused: id }))
            }}
            resize={(id, ratio) => setEditors(layout => ({ ...layout, tree: resizeSplit(layout.tree, id, ratio) }))}
            render={renderView}/>}
        {toolbarPlacement === 'bottom' && dock.open.includes('toolbar') && !toolbarDocked && toolbar(event => lift(event, 'toolbar'), end)}
        {loopChoice && views[loopChoice.view.id]?.preview.id === loopChoice.view.preview.id && <Modal title="选择 CAD 边环" closeLabel="关闭边环候选" dismiss={() => setLoopChoice(null)}>
          <div className="loop-options">
            {loopChoice.candidates.map(loop => <button type="button" key={loop.loop_id}
              aria-pressed={loopChoice.hovered?.loop_id === loop.loop_id}
              onFocus={() => setLoopChoice(choice => choice && { ...choice, hovered: loop })}
              onPointerEnter={() => setLoopChoice(choice => choice && { ...choice, hovered: loop })}
              onClick={() => attachLoop(loopChoice.view, loop)}>
              {loop.face_boundaries.map(boundary => boundary.face_reference.element_id).join(' / ')}
              {' · '}{loop.edge_references.length} 条边
            </button>)}
          </div>
        </Modal>}
        {message && <div className="workbench-notice" role="status">{message}</div>}
        {inkTextEditor && <Modal title="文字标注" trapFocus dismiss={() => setInkTextEditor(null)}>
          <form onSubmit={submitInkText}>
            <div className="annotation-reference">
              <span>{inkTextEditor.ink.anchors?.[0] ? '吸附位置' : '原视图位置'}</span>
              <small>{previewName(inkTextEditor.view.preview)}</small>
            </div>
            <textarea autoFocus aria-label="标注文字" placeholder="写下对这个位置的说明…" rows={3}
              value={inkTextEditor.text} onChange={event => {
                const text = event.target.value
                setInkTextEditor(editor => editor && { ...editor, text })
                setModalError(new TextEncoder().encode(text.trim()).length > inkTextLimit ? '文字最多 2048 字节' : '')
              }}/>
            {modalError && <div role="alert" className="error-text">{modalError}</div>}
            <div className="modal-actions">
              <button type="button" onClick={() => setInkTextEditor(null)}>取消</button>
              <button type="submit" className="primary" disabled={!inkTextEditor.text.trim() ||
                new TextEncoder().encode(inkTextEditor.text.trim()).length > inkTextLimit}>保存标注</button>
            </div>
          </form>
        </Modal>}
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
