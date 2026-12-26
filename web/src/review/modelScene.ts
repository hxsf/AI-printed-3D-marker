import {
  AmbientLight, ArrowHelper, BufferGeometry, Color, DirectionalLight, DoubleSide, GridHelper, Group, HemisphereLight,
  LineBasicMaterial, LineLoop, Mesh, MeshBasicMaterial, MeshStandardMaterial,
  OrthographicCamera, Plane, PlaneGeometry, Scene, Vector2, Vector3, WebGLRenderer,
} from 'three'
import { LineSegments2 } from 'three/addons/lines/LineSegments2.js'
import { LineSegmentsGeometry } from 'three/addons/lines/LineSegmentsGeometry.js'
import { LineMaterial } from 'three/addons/lines/LineMaterial.js'
import { OrbitControls } from 'three/addons/controls/OrbitControls.js'
import type { Point } from './api'
import { cadToWorld, worldToCad } from './modelData'
import type { CameraPose, ModelData, Selection } from './modelData'
import type { PlaneBasis } from './cutPlanes'
import type { DiffSide } from './geometricDiff'

import { setOrbitMotion } from '../workbench/orbitMotion'
import { createModelPicker } from './modelPicking'
import { modelDefault, pickKind } from './picking'
import type { ModelTool, XY } from './picking'
import type { Measurement } from './measurement'

export interface SceneMarks { hover?: XY; selection?: XY; measurement: XY[] }


export interface ScenePlane { id: string; plane: PlaneBasis; color: string; selected?: boolean }
export interface HandlePosition { anchor: [number, number]; move: [number, number]; mmPerPixel: number; direction: [number, number] }

export interface SceneState {
  tool: ModelTool
  selection: Selection | null
  measurement?: Measurement
  planes?: ScenePlane[]
  normalLine?: { point: Point; normal: Point }
  dragPlane?: ScenePlane
  loopEdges?: string[]
  hiddenParts?: readonly string[]
  explosion?: number
  navigator?: { pose?: CameraPose; aspect: number; section?: boolean; frame?: Point[] }
}

const variables = {
  background: '--canvas',
  gridMajor: '--canvas-grid-major',
  grid: '--canvas-grid',
  model: '--model-surface',
  modelEdges: '--model-edges',
  picked: '--selection',
  pickedEdge: '--selection-edge',
  section: '--section-accent',
}

const modelFrameScale = 1.55

export function createModelScene({
  host, data, initialPose, readOnly, onPick, onPlanePick, onPose, onCursor, onViewport, onLost, onRendered, onHandles, onSnap, onMarks,
}: {
  host: HTMLDivElement
  data: ModelData
  initialPose?: CameraPose
  readOnly: boolean
  onPick: (selection: Selection | null) => void
  onPlanePick: (id: string) => void
  onPose: (pose: CameraPose) => void
  onCursor: (point: Selection['point']) => void
  onSnap: (snap: Selection | null) => void
  onMarks: (marks: SceneMarks) => void
  onViewport: (aspect: number) => void
  onLost: () => void
  onRendered: (axes: [number, number][]) => void
  onHandles: (handles: HandlePosition | undefined) => void
}) {
  const canvas = document.createElement('canvas')
  const context = canvas.getContext('webgl2', { antialias: true, alpha: false })
  if (!context) throw new Error('当前浏览器没有可用的 WebGL 2 图形上下文')
  const renderer = new WebGLRenderer({ canvas, context, antialias: true, alpha: false })
  renderer.setPixelRatio(Math.min(window.devicePixelRatio, readOnly ? 1.25 : 2))
  renderer.domElement.setAttribute('aria-label', readOnly ? '模型总览' : '3D 模型画布')
  if (!readOnly) renderer.domElement.tabIndex = 0
  host.append(renderer.domElement)
  renderer.domElement.addEventListener('webglcontextlost', onLost)

  const scene = new Scene()
  const camera = new OrthographicCamera(-1, 1, 1, -1, 0.0001, 5)
  const longest = Math.max(data.extent.x, data.extent.y, data.extent.z)
  const span = longest * (readOnly ? 1.75 : modelFrameScale)
  const controls = new OrbitControls(camera, renderer.domElement)
  controls.enabled = !readOnly
  controls.minZoom = 0.2
  controls.maxZoom = 14
  controls.zoomToCursor = true

  const material = new MeshStandardMaterial({ roughness: 0.48, metalness: 0.07, polygonOffset: true,
    polygonOffsetFactor: 1, polygonOffsetUnits: 1 })
  const selectedFace = material.clone()
  const edgeMaterial = new LineBasicMaterial({ transparent: true, opacity: 0.48 })
  const selectedEdge = new LineMaterial({ linewidth: 3, depthWrite: false })
  const hoverEdgeMaterial = new LineMaterial({ linewidth: 2, depthWrite: false })
  const hoverFaceMaterial = material.clone()
  const highlightedEdges = new Group()
  const hoverEdges = new Group()
  const surface = new Group()
  for (const face of data.faces) {
    face.material = material
    surface.add(face)
  }
  for (const edge of data.edges) {
    edge.material = edgeMaterial
    surface.add(edge)
  }
  const parts = [...new Set(data.faces.map(face => face.userData.cad_reference.part_id))].sort()
  host.dataset.visiblePartIds = JSON.stringify(parts)
  const keyLight = new DirectionalLight(0xffffff, 2.5)
  keyLight.position.set(-0.5, 1, 0.8)
  const fillLight = new DirectionalLight(0xdce7ff, 0.8)
  fillLight.position.set(0.9, 0.4, -1)
  scene.add(surface, highlightedEdges, hoverEdges, new HemisphereLight(0xffffff, 0x85869a, 1.5),
    new AmbientLight(0xffffff, 0.25), keyLight, fillLight)

  const grid = new GridHelper(longest * 5, 50)
  grid.position.set(data.center.x, data.bounds.min.y - longest * 0.003, data.center.z)
  grid.visible = !readOnly
  grid.material.transparent = true
  grid.material.opacity = 0.59
  grid.material.depthWrite = false
  const planeGroup = new Group()
  const planeSize = longest * 1.33
  const planeGeometry = new PlaneGeometry(planeSize, planeSize)
  const boundaryGeometry = new BufferGeometry().setFromPoints([
    new Vector3(-0.5, -0.5, 0), new Vector3(0.5, -0.5, 0),
    new Vector3(0.5, 0.5, 0), new Vector3(-0.5, 0.5, 0),
  ].map(point => point.multiplyScalar(planeSize)))
  const frameMaterial = new LineBasicMaterial({ transparent: true, opacity: 0.8 })
  const frame = new LineLoop(new BufferGeometry(), frameMaterial)
  const planeNormal = new ArrowHelper(new Vector3(0, 1, 0), new Vector3(), longest * 0.47)
  planeNormal.visible = false
  scene.add(grid, planeGroup, planeNormal, frame)

  function clearPlanes() {
    for (const mesh of planeGroup.children as Mesh<PlaneGeometry, MeshBasicMaterial>[]) {
      mesh.material.dispose()
      const boundary = mesh.children[0] as LineLoop<BufferGeometry, LineBasicMaterial>
      boundary.material.dispose()
    }
    planeGroup.clear()
  }

  function setPlanes(planes: ScenePlane[]) {
    clearPlanes()
    const style = getComputedStyle(host)
    planeNormal.visible = false
    frameMaterial.color.set(style.getPropertyValue(variables.section).trim())
    for (const item of planes) {
      const color = new Color(style.getPropertyValue(item.color).trim())
      const mesh = new Mesh(planeGeometry, new MeshBasicMaterial({
        color, side: DoubleSide, transparent: true, opacity: item.selected ? 0.23 : 0.12, depthWrite: false,
      }))
      const boundary = new LineLoop(boundaryGeometry, new LineBasicMaterial({
        color, transparent: true, opacity: item.selected ? 0.94 : 0.55, depthWrite: false,
      }))
      const normal = cadToWorld(item.plane.normal).normalize()
      const origin = cadToWorld(item.plane.origin)
      mesh.position.copy(data.center).addScaledVector(normal, -normal.dot(data.center.clone().sub(origin)))
      mesh.quaternion.setFromUnitVectors(new Vector3(0, 0, 1), normal)
      mesh.userData.planeId = item.id
      mesh.add(boundary)
      planeGroup.add(mesh)
      if (readOnly && item.selected) {
        planeNormal.visible = true
        planeNormal.position.copy(mesh.position)
        planeNormal.setDirection(normal)
        planeNormal.setColor(color)
        frameMaterial.color.copy(color)
      }
    }
    if (!readOnly && state.normalLine) {
      planeNormal.visible = true
      planeNormal.position.copy(cadToWorld(state.normalLine.point))
      planeNormal.setDirection(cadToWorld(state.normalLine.normal).normalize())
      planeNormal.setColor(frameMaterial.color)
    }
    host.dataset.planes = String(planes.length)
  }

  function clearEdges(group: Group) {
    for (const edge of group.children as LineSegments2[]) edge.geometry.dispose()
    group.clear()
  }

  function outline(group: Group, edge: Parameters<LineSegmentsGeometry['fromLineSegments']>[0], ink: LineMaterial) {
    const line = new LineSegments2(new LineSegmentsGeometry().fromLineSegments(edge), ink)
    line.matrixAutoUpdate = false
    line.matrix.copy(edge.matrixWorld)
    group.add(line)
  }

  const background = new Color()
  let width = 0
  let height = 0
  let animation = 0
  let state: SceneState = { tool: modelDefault, selection: null }
  let hovering: Selection | null = null
  function paintGeometry() {
    data.faces.forEach(face => { face.material = material })
    clearEdges(highlightedEdges)
    clearEdges(hoverEdges)
    const elements = state.measurement && 'elements' in state.measurement ? state.measurement.elements : undefined
    const selected = elements ? undefined : state.selection?.reference
    const measured = state.measurement?.phase === 'diameter' ? state.measurement.edge : undefined
    const entities = new Set([...(elements ?? (state.loopEdges?.length ? state.loopEdges : selected ? [selected.entity_id] : [])),
      ...(typeof measured === 'string' ? [measured] : [])])
    if (selected?.kind === 'part') {
      data.faces.filter(face => face.visible && face.userData.cad_reference.part_id === selected.entity_id)
        .forEach(face => { face.material = selectedFace })
    }
    for (const entity of entities) {
      const geometry = data.lookup.get(entity)
      if (!geometry?.visible) continue
      if (geometry instanceof Mesh) geometry.material = selectedFace
      else if (geometry) outline(highlightedEdges, geometry, selectedEdge)
    }
    const preview = hovering?.reference
    const hovered = preview && data.lookup.get(preview.entity_id)
    if (preview?.kind === 'part') {
      data.faces.filter(face => face.visible && face.userData.cad_reference.part_id === preview.entity_id &&
        face.material === material).forEach(face => { face.material = hoverFaceMaterial })
    } else if (hovered?.visible && hovered instanceof Mesh && hovered.material === material) hovered.material = hoverFaceMaterial
    else if (preview && hovered?.visible && !(hovered instanceof Mesh) && !entities.has(preview.entity_id)) {
      outline(hoverEdges, hovered, hoverEdgeMaterial)
    }
    host.dataset.highlightedEdges = String(highlightedEdges.children.length)
    host.dataset.selectedPart = selected?.kind === 'part' &&
      data.faces.some(face => face.material === selectedFace) ? selected.entity_id : ''
    host.dataset.selectedFaces = String(data.faces.filter(face => face.visible && face.material === selectedFace).length)
  }

  function showHover(next: Selection | null) {
    const changed = hovering?.reference.entity_id !== next?.reference.entity_id
    const hadHover = Boolean(hovering)
    hovering = next
    if (changed) paintGeometry()
    if (hadHover || next) onSnap(next)
    draw()
  }
  const defaultPosition = data.center.clone().addScaledVector(new Vector3(0.32, 0.86, 1.24), longest * 1.85)
  const pose = (): CameraPose => ({
    position: camera.position.toArray(), target: controls.target.toArray(), zoom: camera.zoom,
  })

  const difference = new Group()
  const differenceMaterial = new MeshBasicMaterial({ transparent: true, opacity: 0.82, depthTest: false, depthWrite: false })
  scene.add(difference)
  let differenceSide: DiffSide | undefined

  function setDifference(overlay?: Group, side?: DiffSide) {
    difference.clear()
    differenceSide = side
    delete host.dataset.diffSide
    delete host.dataset.diffMeshes
    if (overlay && side) {
      for (const face of overlay.children as Mesh[]) {
        face.material = differenceMaterial
        face.renderOrder = 10
      }
      differenceMaterial.color.set(getComputedStyle(host).getPropertyValue(`--diff-${side}`).trim())
      difference.add(overlay)
      host.dataset.diffSide = side
      host.dataset.diffMeshes = String(overlay.children.length)
    }
    draw()
  }

  function render() {
    animation = 0
    if (!width || !height || renderer.getContext().isContextLost()) return
    renderer.render(scene, camera)
    const project = (point: Vector3): XY => {
      point.project(camera)
      return [(point.x + 1) * width / 2, (1 - point.y) * height / 2]
    }
    const plane = state.dragPlane?.plane
    if (plane) {
      const normal = cadToWorld(plane.normal).normalize()
      const origin = cadToWorld(plane.origin)
      const center = data.center.clone().addScaledVector(normal, -normal.dot(data.center.clone().sub(origin)))
      const anchor = project(center.clone())
      const tick = project(center.clone().addScaledVector(normal, longest * 0.25))
      const dx = tick[0] - anchor[0]
      const dy = tick[1] - anchor[1]
      const length = Math.hypot(dx, dy)
      const direction: [number, number] = length > 3 ? [dx / length, dy / length] : [0, -1]
      const mmPerPixel = length > 3 ? longest * 250 / length : (camera.top - camera.bottom) * 1000 / (camera.zoom * height)
      onHandles({ anchor, direction, mmPerPixel, move: [anchor[0] + direction[0] * 50, anchor[1] + direction[1] * 50] })
    } else onHandles(undefined)
    if (!readOnly) {
      const point = (value?: Point) => value && project(cadToWorld(value))
      onMarks({
        hover: point(hovering?.point), selection: point(state.selection?.snap ? state.selection.point : undefined),
        measurement: state.measurement && state.measurement.phase !== 'error' ? state.measurement.points.map(p => project(cadToWorld(p))) : [],
      })
    }
    const inverse = camera.quaternion.clone().invert()
    onRendered([new Vector3(1, 0, 0), new Vector3(0, 0, -1), new Vector3(0, 1, 0)].map(axis => {
      axis.applyQuaternion(inverse)
      return [axis.x, -axis.y]
    }))
  }

  function draw() {
    if (!animation) animation = requestAnimationFrame(render)
  }

  function setPose(value: CameraPose | undefined) {
    camera.position.copy(value ? new Vector3(...value.position) : defaultPosition)
    controls.target.copy(value ? new Vector3(...value.target) : data.center)
    camera.zoom = value?.zoom ?? 1
    camera.updateProjectionMatrix()
    controls.update()
    camera.updateMatrixWorld()
    draw()
  }

  function setSize() {
    width = host.clientWidth
    height = host.clientHeight
    if (!width || !height) return
    const aspect = width / height
    // Keep the complete piece framed in narrow split groups.
    const half = span / (2 * Math.min(aspect, 1))
    camera.left = -half * aspect
    camera.right = half * aspect
    camera.top = half
    camera.bottom = -half
    camera.updateProjectionMatrix()
    renderer.setSize(width, height)
    onViewport(aspect)
    draw()
  }

  function theme() {
    const style = getComputedStyle(host)
    const color = (variable: string) => new Color(style.getPropertyValue(variable).trim())
    background.copy(color(variables.background))
    renderer.setClearColor(background)
    material.color.copy(color(variables.model))
    edgeMaterial.color.copy(color(variables.modelEdges))
    selectedFace.color.copy(color(variables.picked))
    selectedFace.emissive.copy(selectedFace.color).multiplyScalar(0.16)
    selectedEdge.color.copy(color(variables.pickedEdge))
    hoverEdgeMaterial.color.copy(selectedEdge.color)
    hoverFaceMaterial.color.copy(material.color).lerp(selectedFace.color, 0.45)
    if (differenceSide) differenceMaterial.color.copy(color(`--diff-${differenceSide}`))
    setPlanes(state.planes ?? [])
    const replacement = new GridHelper(longest * 5, 50, color(variables.gridMajor), color(variables.grid))
    grid.geometry.dispose()
    grid.geometry = replacement.geometry
    replacement.material.dispose()
    draw()
  }

  function updateNavigator(view: SceneState['navigator']) {
    frame.visible = Boolean(view)
    if (!view) return
    if (view.section) {
      if (!view.frame?.length) { frame.visible = false; return }
      frame.geometry.dispose()
      frame.geometry = new BufferGeometry().setFromPoints(view.frame.map(cadToWorld))
      return
    }
    const source = view.pose ?? { position: defaultPosition.toArray(), target: data.center.toArray(), zoom: 1 }
    const eye = new Vector3(...source.position)
    const target = new Vector3(...source.target)
    const orientation = eye.clone().sub(target).normalize()
    const right = new Vector3(0, 1, 0).cross(orientation).normalize()
    const up = orientation.clone().cross(right)
    const half = longest * modelFrameScale / (2 * Math.min(view.aspect, 1) * source.zoom)
    const points = [[-1, -1], [1, -1], [1, 1], [-1, 1]].map(([x, y]) =>
      target.clone().addScaledVector(right, x * half * view.aspect).addScaledVector(up, y * half))
    frame.geometry.dispose()
    frame.geometry = new BufferGeometry().setFromPoints(points)
  }

  function setState(next: SceneState) {
    const previous = state
    state = next
    const explosion = next.explosion ?? 0
    const changedExplosion = explosion !== (previous.explosion ?? 0)
    if (changedExplosion && data.explosion?.placements) {
      for (const { object, origin, offset } of data.explosion.placements) {
        object.position.copy(origin).addScaledVector(offset, explosion / 100)
        object.updateMatrixWorld(true)
      }
      showHover(null)
      onCursor(undefined)
      down = undefined
    }
    if (next.planes !== previous.planes || next.normalLine !== previous.normalLine) setPlanes(next.planes ?? [])
    if (next.navigator !== previous.navigator) updateNavigator(next.navigator)
    if (next.tool !== previous.tool) {
      // A shortcut between pointerdown and pointerup must not turn a pick into a mark.
      down = undefined
      showHover(null)
      const motion = next.tool.mode === 'move' ? next.tool.motion : undefined
      host.dataset.tool = motion ?? 'pick'
      setOrbitMotion(controls, motion)
    }
    const hidden = next.hiddenParts ?? []
    const previousHidden = previous.hiddenParts ?? []
    const changedVisibility = hidden.length !== previousHidden.length ||
      hidden.some((part, index) => part !== previousHidden[index])
    if (changedVisibility) {
      const hiddenSet = new Set(hidden)
      for (const object of surface.children) object.visible = !hiddenSet.has(object.userData.cad_reference.part_id)
      host.dataset.visiblePartIds = JSON.stringify(parts.filter(part => !hiddenSet.has(part)))
      if (hovering) onSnap(null)
      hovering = null
    }
    if (changedExplosion || changedVisibility || next.selection !== previous.selection || next.loopEdges !== previous.loopEdges ||
        next.measurement !== previous.measurement) paintGeometry()
    draw()
  }

  const picker = createModelPicker(data, camera)
  const ndc = new Vector2()
  function pickAt(x: number, y: number, kind = pickKind(state.tool)) {
    const rect = renderer.domElement.getBoundingClientRect()
    ndc.set((x - rect.left) / rect.width * 2 - 1, -(y - rect.top) / rect.height * 2 + 1)
    // In a narrow split an edge can enter Auto's snap radius when the
    // normal tool advances from face to point. A second click on the anchor
    // must still hit the face. Let CAD confirm the point and degeneracy.
    if (kind === 'auto' && state.normalLine) {
      const anchor = cadToWorld(state.normalLine.point).project(camera)
      if (Math.hypot((ndc.x - anchor.x) * rect.width / 2, (ndc.y - anchor.y) * rect.height / 2) <= 0.5) {
        kind = 'face'
      }
    }
    const element = kind === 'auto' && state.tool.mode === 'measure' && state.tool.method === 'gap'
    return picker.pick(ndc, width, height, element ? 'element' : kind, Boolean(state.explosion))
  }

  function snapAt([x, y]: XY) {
    if (state.explosion || !width || !height) return
    const { selection } = pickAt(x, y, 'auto')
    if (!selection?.point || selection.reference.kind === 'part') return
    const rect = renderer.domElement.getBoundingClientRect()
    const ndc = cadToWorld(selection.point).project(camera)
    const point: XY = [rect.left + (ndc.x + 1) * rect.width / 2, rect.top + (1 - ndc.y) * rect.height / 2]
    return { point, anchor: { kind: 'model' as const, reference: selection.reference } }
  }

  let down: { x: number; y: number; id: number } | undefined
  let gesture: { id: number; pose: CameraPose } | undefined
  function pointerDown(event: PointerEvent) {
    if (!event.isPrimary) return
    gesture = { id: event.pointerId, pose: pose() }
    showHover(null)
    if (event.button === 0) down = { x: event.clientX, y: event.clientY, id: event.pointerId }
  }

  function pointerUp(event: PointerEvent) {
    if (gesture?.id === event.pointerId) gesture = undefined
    const start = down
    down = undefined
    if (!start || start.id !== event.pointerId || event.button !== 0 || state.tool.mode === 'move' ||
        Math.hypot(event.clientX - start.x, event.clientY - start.y) > 4) return
    const { selection, face } = pickAt(event.clientX, event.clientY)
    if (state.dragPlane) {
      const hit = picker.ray.intersectObjects(planeGroup.children, false)[0]
      if (hit && (!face || hit.distance <= face.distance) && hit.object.userData.planeId !== 'archive') {
        onPlanePick(hit.object.userData.planeId)
        return
      }
    }
    showHover(previewSelection(selection))
    onPick(selection)
  }

  function previewSelection(selection: Selection | null) {
    if (state.tool.mode === 'measure' && state.tool.method === 'diameter' && selection) {
      const type = data.edgeTypes.get(selection.reference.entity_id)
      if (type && type !== 'CIRCLE') return null
    }
    return selection
  }

  function pointerMove(event: PointerEvent) {
    if (event.buttons || !width || !height) return
    const { selection, face } = pickAt(event.clientX, event.clientY)
    showHover(previewSelection(selection))
    onCursor(state.explosion ? undefined : selection?.point ?? (state.tool.mode === 'move' && face ? worldToCad(face.point) : undefined))
  }

  function pointerLeave() {
    showHover(null)
    onCursor(undefined)
  }

  function pointerCancel() {
    down = undefined
    gesture = undefined
    pointerLeave()
  }

  function cancel() {
    if (gesture && canvas.hasPointerCapture(gesture.id)) {
      const current = gesture
      canvas.dispatchEvent(new PointerEvent('pointercancel', { pointerId: current.id }))
      setPose(current.pose)
      savePose()
    }
    pointerCancel()
  }

  if (!readOnly) {
    renderer.domElement.addEventListener('pointerdown', pointerDown)
    renderer.domElement.addEventListener('pointerup', pointerUp)
    renderer.domElement.addEventListener('pointermove', pointerMove)
    renderer.domElement.addEventListener('pointerleave', pointerLeave)
    renderer.domElement.addEventListener('pointercancel', pointerCancel)
  }

  const savePose = () => onPose(pose())
  controls.addEventListener('change', draw)
  controls.addEventListener('end', savePose)
  const size = new ResizeObserver(setSize)
  size.observe(host)
  setState({ ...state, tool: { mode: 'move', motion: 'auto' } })
  setPose(initialPose)
  setSize()
  theme()

  return {
    theme, setState, setPose, setDifference, cancel, pose, snapAt,
    fit: () => { setPose(undefined); savePose() },
    top: () => {
      setPose({ position: data.center.clone().add(new Vector3(0, longest * 3, longest * 0.0001)).toArray(),
        target: data.center.toArray(), zoom: 1 })
      savePose()
    },
    dispose: () => {
      cancelAnimationFrame(animation)
      size.disconnect()
      controls.dispose()
      renderer.domElement.removeEventListener('webglcontextlost', onLost)
      grid.geometry.dispose()
      grid.material.dispose()
      clearPlanes()
      clearEdges(highlightedEdges)
      clearEdges(hoverEdges)
      planeNormal.dispose()
      planeGeometry.dispose()
      boundaryGeometry.dispose()
      frame.geometry.dispose()
      for (const item of [material, selectedFace, edgeMaterial, selectedEdge, hoverEdgeMaterial, hoverFaceMaterial, frameMaterial]) item.dispose()
      difference.clear()
      differenceMaterial.dispose()
      renderer.dispose()
      renderer.forceContextLoss()
      renderer.domElement.remove()
    },
  }
}
