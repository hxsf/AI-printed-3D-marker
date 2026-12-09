import { MOUSE } from 'three'
import type { OrbitControls } from 'three/addons/controls/OrbitControls.js'
import type { Motion } from '../review/picking'

export function setOrbitMotion(controls: OrbitControls, motion?: Motion) {
  controls.mouseButtons.LEFT = motion === 'auto' || motion === 'pan' ? MOUSE.PAN
    : motion === 'zoom' ? MOUSE.DOLLY : MOUSE.ROTATE
  controls.mouseButtons.RIGHT = motion === 'auto' ? MOUSE.ROTATE : MOUSE.PAN
}
