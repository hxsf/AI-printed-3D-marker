import { parseToolpath, roles } from './gcode'

self.onmessage = ({ data }: MessageEvent<ArrayBuffer>) => {
  try {
    const path = parseToolpath(new TextDecoder('utf-8', { fatal: true }).decode(data))
    self.postMessage({ path }, { transfer: roles.map(role => path.positions[role].buffer) })
  } catch (error) {
    self.postMessage({ error: error instanceof Error ? error.message : '无法解析 G-code' })
  }
}
