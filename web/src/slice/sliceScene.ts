import {
  BufferAttribute, BufferGeometry, Color, GridHelper, LineBasicMaterial, LineSegments,
  OrthographicCamera, Scene, Vector3, WebGLRenderer,
} from 'three'
import { OrbitControls } from 'three/addons/controls/OrbitControls.js'
import { setOrbitMotion } from '../workbench/orbitMotion'
import type { Motion } from '../review/picking'
import { roles } from './gcode'
import type { Toolpath } from './gcode'
import type { CameraPose } from '../review/modelData'
import type { Point } from '../review/api'

export function createSliceScene(host: HTMLDivElement, path: Toolpath, center: [number, number],
  pose: CameraPose | undefined, onPose: (pose: CameraPose) => void, onLost: () => void) {
  const canvas = document.createElement('canvas')
  const context = canvas.getContext('webgl2', { antialias: true, alpha: false })
  if (!context) throw new Error('当前浏览器无法创建 WebGL 2 上下文')
  canvas.tabIndex = 0
  canvas.setAttribute('aria-label', '归档 G-code 三维刀路')
  const renderer = new WebGLRenderer({ canvas, context, antialias: true, alpha: false })
  renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2))
  host.appendChild(canvas)
  const scene = new Scene()
  let extent = 1
  const meshes = roles.map(role => {
    const source = path.positions[role]
    const positions = new Float32Array(source.length)
    for (let i = 0; i < source.length; i += 3) {
      const x = source[i] - center[0], y = center[1] - source[i + 1], z = source[i + 2]
      positions[i] = x
      positions[i + 1] = z
      positions[i + 2] = y
      extent = Math.max(extent, Math.abs(x), Math.abs(y), z)
    }
    const geometry = new BufferGeometry()
    geometry.setAttribute('position', new BufferAttribute(positions, 3))
    const material = new LineBasicMaterial()
    const mesh = new LineSegments(geometry, material)
    mesh.frustumCulled = false
    scene.add(mesh)
    return { role, geometry, material }
  })
  const span = extent * 2
  const camera = new OrthographicCamera(-span, span, span, -span, 0.01, span * 80)
  const maxZ = path.layers.at(-1)!.z
  camera.position.fromArray(pose?.position ?? [span * 0.8, span * 1.1, span * 1.7])
  camera.zoom = pose?.zoom ?? 1
  const controls = new OrbitControls(camera, canvas)
  controls.target.fromArray(pose?.target ?? [0, maxZ / 2, 0])
  setOrbitMotion(controls, 'auto')
  controls.minZoom = 0.15
  controls.maxZoom = 18
  controls.update()

  const grid = new GridHelper(span * 4, 40)
  grid.position.y = -0.08
  scene.add(grid)
  const render = () => renderer.render(scene, camera)
  function resize() {
    const { clientWidth: width, clientHeight: height } = host
    if (!width || !height) return
    const aspect = width / height
    const reserved = width > 380 ? 62 : 35
    const frustumWidth = width - reserved
    const half = span * 0.68 / Math.min(frustumWidth / height, 1)
    camera.left = -half * aspect
    camera.right = half * aspect
    camera.top = half
    camera.bottom = -half
    // Leave room for the readout and slider even in a narrow split.
    camera.setViewOffset(width, height, reserved / 2, 0, width, height)
    camera.updateProjectionMatrix()
    renderer.setSize(width, height)
    render()
  }
  function theme() {
    const style = getComputedStyle(host)
    const color = (name: string) => new Color(style.getPropertyValue(name).trim())
    renderer.setClearColor(color('--canvas'))
    for (const { role, material } of meshes) material.color.copy(color(`--slice-${role}`))
    const replacement = new GridHelper(span * 4, 40, color('--canvas-grid-major'), color('--canvas-grid'))
    grid.geometry.dispose()
    grid.geometry = replacement.geometry
    replacement.material.dispose()
    render()
  }
  function setLayer(layer: number) {
    const end = path.layers[layer - 1].end
    for (const { role, geometry } of meshes) geometry.setDrawRange(0, end[role])
    render()
  }
  function readPose(): CameraPose {
    return {
      position: camera.position.toArray() as Point, target: controls.target.toArray() as Point, zoom: camera.zoom,
    }
  }
  function savePose() { onPose(readPose()) }

  let gesture: { id: number; pose: CameraPose } | undefined
  function beginGesture(event: PointerEvent) {
    if (event.isPrimary) gesture = { id: event.pointerId, pose: readPose() }
  }
  function endGesture(event: PointerEvent) {
    if (gesture?.id === event.pointerId) gesture = undefined
  }
  function cancelGesture() {
    const active = gesture
    if (!active || !canvas.hasPointerCapture(active.id)) return
    canvas.dispatchEvent(new PointerEvent('pointercancel', { pointerId: active.id }))
    camera.position.fromArray(active.pose.position)
    controls.target.fromArray(active.pose.target)
    camera.zoom = active.pose.zoom
    camera.updateProjectionMatrix()
    controls.update()
    onPose(active.pose)
    render()
  }
  function lost(event: Event) {
    event.preventDefault()
    onLost()
  }

  canvas.addEventListener('webglcontextlost', lost)
  canvas.addEventListener('pointerdown', beginGesture)
  canvas.addEventListener('pointerup', endGesture)
  canvas.addEventListener('pointercancel', endGesture)
  controls.addEventListener('change', render)
  controls.addEventListener('end', savePose)
  const observer = new ResizeObserver(resize)
  observer.observe(host)
  theme()
  resize()

  return { setLayer, theme, cancelGesture, setMotion: (motion: Motion) => setOrbitMotion(controls, motion), dispose: () => {
    observer.disconnect()
    controls.dispose()
    canvas.removeEventListener('webglcontextlost', lost)
    canvas.removeEventListener('pointerdown', beginGesture)
    canvas.removeEventListener('pointerup', endGesture)
    canvas.removeEventListener('pointercancel', endGesture)
    for (const { geometry, material } of meshes) { geometry.dispose(); material.dispose() }
    grid.dispose()
    renderer.dispose()
    renderer.forceContextLoss()
    canvas.remove()
  } }
}
