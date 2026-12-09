type Point = [number, number, number]
type Parameters = Partial<Record<string, number>>

export const roles = ['wall', 'fill', 'support', 'other'] as const
export type PathRole = typeof roles[number]
type RoleCounts = Record<PathRole, number>

interface Layer {
  z: number
  end: RoleCounts
}

export interface Toolpath {
  layers: Layer[]
  positions: Record<PathRole, Float32Array>
  arcMoves: number
}

const number = '[+-]?(?:[0-9]+(?:\\.[0-9]*)?|\\.[0-9]+)'
const heightTag = new RegExp(`^(?:Z_HEIGHT:|Z:)\\s*(${number})$`)
const token = new RegExp(`([A-Z])\\s*(${number})\\s*`, 'gy')
const tau = Math.PI * 2
const maxSegments = 2_000_000
const zeroCounts = (): RoleCounts => ({ wall: 0, fill: 0, support: 0, other: 0 })

function parameters(input: string): Parameters {
  const words: Parameters = {}
  for (let offset = 0; offset < input.length;) {
    token.lastIndex = offset
    const word = token.exec(input)
    if (!word || words[word[1]] !== undefined) throw new Error('运动指令参数无效')
    const value = Number(word[2])
    if (!Number.isFinite(value)) throw new Error('运动坐标无效')
    words[word[1]] = value
    offset = token.lastIndex
  }
  return words
}

function sweep(start: number, end: number, clockwise: boolean) {
  const positiveAngle = ((clockwise ? start - end : end - start) + tau) % tau
  return (positiveAngle || tau) * (clockwise ? -1 : 1)
}

function traceArc(from: Point, to: Point, words: Parameters, clockwise: boolean,
  absoluteCenter: boolean, append: (from: Point, to: Point) => void) {
  const [x, y] = from
  let cx = absoluteCenter ? (words.I ?? x) : x + (words.I ?? 0)
  let cy = absoluteCenter ? (words.J ?? y) : y + (words.J ?? 0)
  if (words.R !== undefined) {
    const dx = to[0] - x, dy = to[1] - y
    const chord = Math.hypot(dx, dy)
    const radius = Math.abs(words.R)
    if (words.I !== undefined || words.J !== undefined || !chord || chord > 2 * radius + 0.002) {
      throw new Error('圆弧半径无效')
    }
    const offset = Math.sqrt(Math.max(0, radius ** 2 - (chord / 2) ** 2))
      * (clockwise === (words.R < 0) ? 1 : -1)
    cx = x + dx / 2 - dy * offset / chord
    cy = y + dy / 2 + dx * offset / chord
  }
  const r = Math.hypot(x - cx, y - cy)
  const endRadius = Math.hypot(to[0] - cx, to[1] - cy)
  if (!r || Math.abs(r - endRadius) > Math.max(0.02, r * 0.001) || words.K !== undefined) {
    throw new Error('圆弧端点与圆心不匹配')
  }
  const start = Math.atan2(y - cy, x - cx)
  const end = Math.atan2(to[1] - cy, to[0] - cx)
  const turns = words.P ?? 1
  if (!Number.isInteger(turns) || turns < 1 || turns > 32) throw new Error('圆弧圈数不受支持')
  const span = sweep(start, end, clockwise) + (turns - 1) * tau * (clockwise ? -1 : 1)
  // Bound chord error to 0.01 mm, and keep small circles visibly round.
  const step = Math.min(Math.PI / 12, 2 * Math.acos(Math.max(-1, 1 - 0.01 / r)))
  const count = Math.ceil(Math.abs(span) / step)
  if (count > 100_000) throw new Error('圆弧过大')
  let previous = from
  for (let i = 1; i <= count; i++) {
    const fraction = i / count
    const angle = start + span * fraction
    const next: Point = i === count ? to : [
      cx + r * Math.cos(angle), cy + r * Math.sin(angle), from[2] + (to[2] - from[2]) * fraction,
    ]
    append(previous, next)
    previous = next
  }
}

function feature(name: string): PathRole | undefined {
  if (name === 'custom') return undefined
  if (name.includes('support')) return 'support'
  if (/wall|shell/.test(name)) return 'wall'
  if (/infill|surface|bridge/.test(name)) return 'fill'
  return 'other'
}

export function parseToolpath(source: string): Toolpath {
  if (!/^; BambuStudio /m.test(source.slice(0, 256))) throw new Error('仅支持 Bambu Studio 归档 G-code')
  const layers: Layer[] = []
  const positions: Record<PathRole, number[]> = { wall: [], fill: [], support: [], other: [] }
  const counts = zeroCounts()
  let arcMoves = 0, segmentCount = 0
  let position: Point = [0, 0, 0], extrusion = 0
  let absolute = true, extrusionAbsolute = true, absoluteCenter = false, plane = 'G17'
  let layerStarted = false, declared = false, ended = false
  let role: PathRole | undefined
  let lineNumber = 0
  try {
    for (const raw of source.split('\n')) {
      lineNumber++
      const delimiter = raw.indexOf(';')
      const code = (delimiter < 0 ? raw : raw.slice(0, delimiter)).trim()
      const comment = delimiter < 0 ? '' : raw.slice(delimiter + 1).trim()
      if (!code && /^(CHANGE_LAYER|LAYER_CHANGE)$/.test(comment)) {
        if (layerStarted && !declared) throw new Error('层缺少 Z 高度')
        role = undefined
        layerStarted = true
        declared = false
      }
      const height = !code && heightTag.exec(comment)
      if (layerStarted && height) {
        const z = Number(height[1])
        if (declared || !Number.isFinite(z) || z < 0 || z <= (layers.at(-1)?.z ?? -1)) {
          throw new Error('层的 Z 高度无效')
        }
        layers.push({ z, end: { ...counts } })
        declared = true
      }
      if (!code && comment.startsWith('FEATURE:')) role = feature(comment.slice(8).trim().toLowerCase())
      if (!code && comment === 'EXECUTABLE_BLOCK_END') {
        ended = true
        break
      }
      if (!/^G\d|^M8[23]\b/.test(code)) continue
      const command = /^[GM]\d+(?:\.\d+)?/.exec(code)![0]
      const args = code.slice(command.length).trim()
      switch (command) {
        case 'G20': throw new Error('不支持英寸坐标')
        case 'G21': break
        case 'G90': absolute = true; break
        case 'G91': absolute = false; break
        case 'M82': extrusionAbsolute = true; break
        case 'M83': extrusionAbsolute = false; break
        case 'G90.1': absoluteCenter = true; break
        case 'G91.1': absoluteCenter = false; break
        case 'G17':
        case 'G18':
        case 'G19': plane = command; break
        case 'G92': {
          const { X, Y, Z, E } = parameters(args)
          if (layerStarted && (X !== undefined || Y !== undefined || Z !== undefined)) {
            throw new Error('不支持分层内修改坐标原点')
          }
          position = [X ?? position[0], Y ?? position[1], Z ?? position[2]]
          extrusion = E ?? extrusion
          break
        }
        case 'G0':
        case 'G1':
        case 'G2':
        case 'G3': {
          const words = parameters(args)
          const next = (['X', 'Y', 'Z'] as const).map((axis, index) => {
            const value = words[axis]
            return value === undefined ? position[index] : absolute ? value : position[index] + value
          }) as Point
          const relativeExtrusion = !absolute || !extrusionAbsolute
          const nextExtrusion = words.E === undefined ? extrusion
            : relativeExtrusion ? extrusion + words.E : words.E
          const delta = nextExtrusion - extrusion
          extrusion = nextExtrusion
          const arc = command === 'G2' || command === 'G3'
          const movesXY = next[0] !== position[0] || next[1] !== position[1]
          if (role && layerStarted && delta > 0.000001 && (movesXY || arc)) {
            const layer = declared && layers.at(-1)
            if (!layer) throw new Error('发现没有层高度的挤出路径')
            const vertices = positions[role]
            const append = (from: Point, to: Point) => {
              if (++segmentCount > maxSegments) throw new Error('刀路超出预览容量')
              vertices.push(...from, ...to)
            }
            if (arc) {
              if (plane !== 'G17') throw new Error('仅支持 XY 平面的挤出圆弧')
              traceArc(position, next, words, command === 'G2', absoluteCenter, append)
              arcMoves++
            } else {
              append(position, next)
            }
            counts[role] = vertices.length / 3
            layer.end[role] = counts[role]
          }
          position = next
          break
        }
        default:
          if (layerStarted && role) throw new Error(`不支持刀路内的 ${command}`)
      }
    }
    if (!ended || !layers.length || !declared || !segmentCount) {
      throw new Error('缺少完整的分层或挤出记录')
    }
  } catch (error) {
    throw new Error(`G-code 第 ${lineNumber} 行 · ${error instanceof Error ? error.message : '无法解析'}`)
  }

  return {
    layers, arcMoves, positions: {
      wall: Float32Array.from(positions.wall),
      fill: Float32Array.from(positions.fill),
      support: Float32Array.from(positions.support),
      other: Float32Array.from(positions.other),
    },
  }
}
