import { useId } from 'react'
import type { FormEvent } from 'react'
import { useResource } from '../review/useResource'
import type { Preview, SessionEvent } from '../review/api'
import { previewName } from '../review/names'
import { readDeclaration } from './api'
import type { Declaration, Parameter } from './api'
import type { DraftChoice, ParameterDraft, ParameterInput } from './useParameterWorkspace'

const labels: Record<string, string> = { recess_depth_mm: '孔深', side_mm: '边长' }
const name = (parameter: Parameter) => labels[parameter.id] ?? parameter.id

function choiceLabel({ draft, preview, input }: DraftChoice) {
  if (!preview) return '已应用版本不可用'
  const values = preview.parameters
  const thickness = values?.units === 'mm' && 'thickness_mm' in values && typeof values.thickness_mm === 'number'
    ? values.thickness_mm : undefined
  const status = input?.phase === 'invalid' || input?.phase === 'error' ? '有未应用输入'
    : draft.build || input?.phase === 'sending' ? '重建中' : ''
  return <>{thickness !== undefined && <>
    {values?.side_mm !== undefined && <>边长 {values.side_mm} mm · </>}厚 {thickness} mm<br/></>}
    {previewName(preview)}{status && <><br/>{status}</>}</>
}

function ParameterField({ parameter, original, input, buildingValue, change }: {
  parameter: Parameter; original?: number; input?: ParameterInput; buildingValue?: number
  change: (text: string, immediate?: boolean) => void
}) {
  const id = useId()
  const text = input?.text ?? String(buildingValue ?? parameter.value)
  const status = input?.error
  function submit(event: FormEvent) {
    event.preventDefault()
    if (input?.phase === 'waiting' || input?.phase === 'error') change(text, true)
  }
  return <form className="parameter-field" onSubmit={submit}>
    <label htmlFor={id}>{name(parameter)}</label>
    <div className="parameter-number">
      <input id={id} type="text" inputMode="decimal" autoComplete="off" value={text}
        aria-invalid={input?.phase === 'invalid' || undefined}
        aria-describedby={`${id}-range${status ? ` ${id}-issue` : ''}`}
        onChange={event => change(event.target.value)}/>
      <span>{parameter.unit}</span>
    </div>
    <small id={`${id}-range`}>{parameter.minimum.toFixed(2)}–{parameter.maximum.toFixed(2)} {parameter.unit}
      {' · 步进 '}{parameter.step} {parameter.unit}</small>
    <span className="parameter-applied">已应用 {parameter.value.toFixed(2)} {parameter.unit}</span>
    {status && <p id={`${id}-issue`} className="error-text" role="alert">{status}</p>}
    <div className="parameter-field-actions">
      {original !== undefined && (Number(text) !== original || input?.phase === 'invalid') &&
        <button type="button" onClick={() => change(String(original), true)}>还原 {name(parameter)}</button>}
      {input?.phase === 'error' && <button type="submit">重试重建</button>}
    </div>
  </form>
}

export function ParameterPanel({ preview, draft, origin, draftNumber, choices, input, buildEvents, open, change, prepareSlice }: {
  preview?: Preview; draft?: ParameterDraft; input?: ParameterInput
  origin?: Preview; draftNumber?: number; choices: DraftChoice[]
  buildEvents: SessionEvent[]
  open: (preview: Preview, declaration: Declaration, id?: string) => Promise<void>
  change: (parameter: Parameter, text: string, immediate?: boolean) => void
  prepareSlice?: () => void
}) {
  const source = useResource(preview?.id, signal => readDeclaration(preview!.id, signal))
  if (!preview) return <div className="panel-empty">打开模型或剖面以查看参数</div>
  if (source.error) return <div className="panel-empty" role="alert">无法读取参数声明 · {source.error}
    <button type="button" onClick={source.retry}>重试</button></div>
  const declaration = source.data
  if (!declaration) return <div className="panel-empty" role="status">正在读取参数声明…</div>
  if (!declaration.parameters.length) return <div className="panel-empty">此版本没有可编辑参数</div>

  const progress = buildEvents.find(event => event.payload.stage === 'cad_build')
  const acceptance = buildEvents.find(event => (event.kind === 'attempt_started' || event.kind === 'attempt_corrected' ||
    event.kind === 'attempt_resumed') && event.payload.input_revision === draft?.build?.revision)
  const tracking = !draft?.held && input?.phase !== 'sending' && input?.phase !== 'waiting' ? draft?.build : undefined
  const status = input?.phase === 'waiting' ? '停止输入后重建'
    : input?.phase === 'sending' ? '正在提交 CAD 重建…'
      : tracking ? (progress ? '正在重建 CAD · 保留上次成功图形' : '已接收 · 启动中') : undefined

  return <div className="parameter-panel" data-parameter-preview={preview.id} data-draft-id={draft?.id}>
    <header className="parameter-source">
      <strong>{draft ? `参数草稿 ${draftNumber}` : '版本参数'}
        {origin && origin.id !== preview.id && ` · 源自修订 ${origin.input_revision}`}</strong>
      <small>{previewName(preview)}</small>
    </header>
    {status && <p className="parameter-progress" role="status"
      data-acceptance-event-id={tracking ? acceptance?.id ?? tracking.acceptanceEventId : undefined}
      data-agent-progress-event-id={tracking ? progress?.id : undefined}>{status}</p>}
    {prepareSlice && <button type="button" className="parameter-open" onClick={prepareSlice}
      disabled={Boolean(status)}>准备已应用版本切片</button>}
    {draft && declaration.manual_rebuild_available ? declaration.parameters.map(parameter =>
      <ParameterField key={`${draft.id}/${parameter.id}`} parameter={parameter} original={draft.originalValues[parameter.id]}
        input={input?.parameterId === parameter.id ? input : undefined}
        buildingValue={draft.build?.parameter.parameter_id === parameter.id && !draft.held ? draft.build.parameter.value : undefined}
        change={(text, immediate) => change(parameter, text, immediate)}/>)
      : <>
        <dl className="parameter-summary">
          {declaration.parameters.map(parameter => <div key={parameter.id}>
            <dt>{name(parameter)}</dt><dd>{parameter.value.toFixed(2)} {parameter.unit}</dd>
          </div>)}
        </dl>
        {declaration.manual_rebuild_available ? <>
          <button type="button" className="parameter-open"
            onClick={() => { void open(preview, declaration) }}>
            {choices.length ? `从修订 ${preview.input_revision} 另开草稿` : '打开参数草稿'}
          </button>
          {choices.map((choice, index) => <button type="button" className="parameter-open"
            key={choice.draft.id} disabled={!choice.preview}
            onClick={() => { void open(preview, declaration, choice.draft.id) }}>
            继续草稿 {index + 1} · {choiceLabel(choice)}
          </button>)}
        </> : <p className="parameter-progress">此工作台未启用 CAD 重建</p>}
      </>}
  </div>
}
