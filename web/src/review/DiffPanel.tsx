import { Layers2 } from 'lucide-react'
import type { Preview } from './api'
import { baseFor, diffSideName, readDiff } from './geometricDiff'
import type { DiffHighlight } from './geometricDiff'
import { previewName } from './names'
import { useResource } from './useResource'

const changeNames = { modified: '修改', added: '新增', removed: '删除' }

export function DiffPanel({ candidate, previews, selected, openRegion, openSections }: {
  candidate?: Preview; previews: Preview[]; selected?: DiffHighlight
  openRegion: (highlight: DiffHighlight) => void
  openSections: (highlight: DiffHighlight) => void
}) {
  const base = candidate && baseFor(candidate, previews)
  const result = useResource(base && candidate ? `${base.id}/${candidate.id}` : undefined,
    signal => readDiff({ base: base!, candidate: candidate! }, signal))
  if (!candidate) return <div className="panel-empty">打开模型以审查变更</div>
  if (!candidate.base_preview_id) return <div className="panel-empty">此版本没有基准预览</div>
  if (!base) return <div className="panel-empty">此版本的基准预览不可用</div>
  const rows = result.data
  const groups = new Map<string, DiffHighlight[]>()
  for (const row of rows ?? []) {
    const siblings = groups.get(row.change.change_id) ?? []
    groups.set(row.change.change_id, [...siblings, row])
  }
  const sectionRegion = rows?.find(row => row.key === selected?.key) ?? rows?.[0]
  return <div className="diff-panel">
    <dl>
      <dt>基准</dt><dd title={base.id}>{previewName(base)}</dd>
      <dt>候选</dt><dd title={candidate.id}>{previewName(candidate)}</dd>
    </dl>
    {result.error
      ? <div role="alert">无法读取归档差异 · {result.error} <button onClick={result.retry}>重试</button></div>
      : rows === undefined ? <div role="status">正在读取归档差异…</div>
        : rows === null ? <div>此版本没有可核对的归档差异</div>
          : rows.length === 0 ? <div>CAD 内核未检出实体变化</div>
            : <div className="diff-rows" aria-label="CAD 变更列表">
              {[...groups.values()].map(items => {
                const { change } = items[0]
                return <div key={change.change_id} className="diff-change">
                  <strong>{changeNames[change.type]} · {change.part_id === 'fan-seat' ? '风扇座' : change.part_id}</strong>
                  {items.map(row => <button type="button" key={row.key} aria-pressed={row.key === selected?.key}
                    onClick={() => openRegion(row)}>
                    <span className="diff-marker" data-side={row.side}>{diffSideName[row.side]}</span>
                    <span>{row.region.volume_mm3.toFixed(3)} mm³</span>
                    {candidate.cad_identity?.part_id !== change.part_id && <small>
                      {row.region.bbox_mm.min.map((min, axis) =>
                        `${'XYZ'[axis]} ${min.toFixed(2)}–${row.region.bbox_mm.max[axis].toFixed(2)}`).join(' · ')} mm
                    </small>}
                  </button>)}
                </div>
              })}
            </div>}
    {sectionRegion && <button type="button" className="sample-section-button" onClick={() => openSections(sectionRegion)}>
      <Layers2 size={14}/>并排精确剖面
    </button>}
  </div>
}
