import {
  AmbientLight, ArrowHelper, BufferGeometry, Color, DirectionalLight, DoubleSide, GridHelper, Group, HemisphereLight,
  LineBasicMaterial, LineLoop, Mesh, MeshBasicMaterial, MeshStandardMaterial,
  OrthographicCamera, Plane, PlaneGeometry, Raycaster, Scene, Vector2, Vector3, WebGLRenderer,
} from 'three'
import { LineSegments2 } from 'three/addons/lines/LineSegments2.js'
import { LineSegmentsGeometry } from 'three/addons/lines/LineSegmentsGeometry.js'
import { LineMaterial } from 'three/addons/lines/LineMaterial.js'
import { OrbitControls } from 'three/addons/controls/OrbitControls.js'
import type { EntityKind, Point } from './api'
import { cadToWorld, worldToCad } from './modelData'
import type { CameraPose, ModelData, Selection } from './modelData'
import type { PlaneBasis } from './cutPlanes'
import type { DiffSide } from './geometricDiff'

export type Motion = 'orbit' | 'pan' | 'zoom'
export type ModelTool = { mode: 'move'; motion: Motion } |
  { mode: 'pick' | 'mark'; kind: EntityKind } | { mode: 'loop'; kind: 'edge' }

export interface ScenePlane { id: string; plane: PlaneBasis; color: string; selected?: boolean }
export interface HandlePosition { anchor: [number, number]; move: [number, number]; mmPerPixel: number; direction: [number, number] }

export interface SceneState {
  tool: ModelTool
  selection: Selection | null
  planes?: ScenePlane[]
  dragPlane?: ScenePlane
  loopEdges?: string[]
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
  host, data, initialPose, readOnly, onPick, onPlanePick, onPose, onCursor, onViewport, onLost, onRendered, onHandles,
}: {
  host: HTMLDivElement
  data: ModelData
  initialPose?: CameraPose
  readOnly: boolean
  onPick: (selection: Selection | null) => void
  onPlanePick: (id: string) => void
  onPose: (pose: CameraPose) => void
  onCursor: (point: Selection['point']) => void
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
  const highlightedEdges = new Group()
  const surface = new Group()
  for (const face of data.faces) {
    face.material = material
    surface.add(face)
  }
  for (const edge of data.edges) {
    edge.material = edgeMaterial
    surface.add(edge)
  }
  const keyLight = new DirectionalLight(0xffffff, 2.5)
  keyLight.position.set(-0.5, 1, 0.8)
  const fillLight = new DirectionalLight(0xdce7ff, 0.8)
  fillLight.position.set(0.9, 0.4, -1)
  scene.add(surface, highlightedEdges, new HemisphereLight(0xffffff, 0x85869a, 1.5),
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
    host.dataset.planes = String(planes.length)
  }

  function clearHighlights() {
    for (const edge of highlightedEdges.children as LineSegments2[]) edge.geometry.dispose()
    highlightedEdges.clear()
  }

  const background = new Color()
  let width = 0
  let height = 0
  let animation = 0
  let state: SceneState = { tool: { mode: 'move', motion: 'orbit' }, selection: null }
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
    const plane = state.dragPlane?.plane
    if (plane) {
      const project = (point: Vector3): [number, number] => {
        point.project(camera)
        return [(point.x + 1) * width / 2, (1 - point.y) * height / 2]
      }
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
    const geometryChanged = next.selection !== state.selection || next.tool !== state.tool || next.loopEdges !== state.loopEdges
    const planesChanged = next.planes !== state.planes
    const navigatorChanged = next.navigator !== state.navigator
    state = next
    if (geometryChanged) {
      data.faces.forEach(face => { face.material = material })
      const selection = next.selection?.reference
      clearHighlights()
      const entities = next.loopEdges?.length ? next.loopEdges : selection ? [selection.entity_id] : []
      for (const entity of entities) {
        const geometry = data.lookup.get(entity)
        if (geometry instanceof Mesh) geometry.material = selectedFace
        else if (geometry) highlightedEdges.add(new LineSegments2(new LineSegmentsGeometry().fromLineSegments(geometry), selectedEdge))
      }
      host.dataset.highlightedEdges = String(highlightedEdges.children.length)
      if (selection?.kind === 'part') data.faces.forEach(face => { face.material = selectedFace })
      host.dataset.tool = next.tool.mode === 'move' ? next.tool.motion : 'pick'
      controls.mouseButtons.LEFT = next.tool.mode === 'move' && next.tool.motion === 'pan' ? 2 :
        next.tool.mode === 'move' && next.tool.motion === 'zoom' ? 1 : 0
    }
    if (planesChanged) setPlanes(next.planes ?? [])
    if (navigatorChanged) updateNavigator(next.navigator)
    draw()
  }

  const ray = new Raycaster()
  const ndc = new Vector2()
  function intersections(x: number, y: number) {
    const rect = renderer.domElement.getBoundingClientRect()
    ndc.set((x - rect.left) / rect.width * 2 - 1, -(y - rect.top) / rect.height * 2 + 1)
    ray.setFromCamera(ndc, camera)
    return ray.intersectObjects(data.faces, false)
  }

  function findEdge() {
    const worldPerPixel = (camera.top - camera.bottom) / (camera.zoom * height)
    ray.params.Line.threshold = worldPerPixel * 8
    const hits = ray.intersectObjects(data.edges, false)
    const cursor = ndc.clone()
    const ranked = hits.map(hit => {
      const p = hit.point.clone().project(camera)
      return { hit, p, offset: Math.hypot((p.x - cursor.x) * width / 2, (p.y - cursor.y) * height / 2) }
    }).filter(item => item.offset <= 8).sort((a, b) => a.offset - b.offset)
    for (const { hit, p } of ranked) {
      ray.setFromCamera(new Vector2(p.x, p.y), camera)
      const surface = ray.intersectObjects(data.faces, false)[0]
      const edgeDistance = ray.ray.origin.distanceTo(hit.point)
      if (!surface || edgeDistance <= surface.distance + worldPerPixel * 1.5) return hit
    }
    return undefined
  }

  let down: { x: number; y: number } | undefined
  function pointerDown(event: PointerEvent) {
    if (event.isPrimary && event.button === 0) down = { x: event.clientX, y: event.clientY }
  }

  function pointerUp(event: PointerEvent) {
    const start = down
    down = undefined
    if (!start || event.button !== 0 || state.tool.mode === 'move' ||
        Math.hypot(event.clientX - start.x, event.clientY - start.y) > 4) return
    const face = intersections(event.clientX, event.clientY)[0]
    if (state.dragPlane) {
      const hit = ray.intersectObjects(planeGroup.children, false)[0]
      if (hit && (!face || hit.distance <= face.distance) && hit.object.userData.planeId !== 'archive') {
        onPlanePick(hit.object.userData.planeId)
        return
      }
    }
    const hit = state.tool.kind === 'edge' ? findEdge() : face
    const cad = hit?.object.userData.cad_reference
    const kind = state.tool.kind
    const entity_id = kind === 'part' ? data.identity.part_id : `${cad?.part_id}/${cad?.element_id}`
    onPick(hit ? { reference: { preview_id: '', kind, entity_id }, point: worldToCad(hit.point) } : null)
  }

  function pointerMove(event: PointerEvent) {
    if (event.buttons || !width || !height) return
    const hit = intersections(event.clientX, event.clientY)[0]
    onCursor(hit ? worldToCad(hit.point) : undefined)
  }

  function pointerLeave() { onCursor(undefined) }

  if (!readOnly) {
    renderer.domElement.addEventListener('pointerdown', pointerDown)
    renderer.domElement.addEventListener('pointerup', pointerUp)
    renderer.domElement.addEventListener('pointermove', pointerMove)
    renderer.domElement.addEventListener('pointerleave', pointerLeave)
    renderer.domElement.addEventListener('pointercancel', pointerLeave)
  }

  const savePose = () => onPose(pose())
  controls.addEventListener('change', draw)
  controls.addEventListener('end', savePose)
  const size = new ResizeObserver(setSize)
  size.observe(host)
  setPose(initialPose)
  setSize()
  theme()

  return {
    theme, setState, setPose, setDifference,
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
      clearHighlights()
      planeNormal.dispose()
      planeGeometry.dispose()
      boundaryGeometry.dispose()
      frame.geometry.dispose()
      for (const item of [material, selectedFace, edgeMaterial, selectedEdge, frameMaterial]) item.dispose()
      difference.clear()
      differenceMaterial.dispose()
      renderer.dispose()
      renderer.forceContextLoss()
      renderer.domElement.remove()
    },
  }
}
