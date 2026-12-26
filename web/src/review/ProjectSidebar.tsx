import { useEffect, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import { ChevronDown, ChevronRight, FileText, Folder, FolderOpen, Plus, X } from 'lucide-react'
import { IconButton, ResizeHandle } from '../workbench/controls'
import { usePreference } from '../workbench/preferences'
import { managedFilesEnabled } from './providerAccess'
import { errorMessage, RequestError } from './api'
import type { Preview } from './api'
import { previewName } from './names'
import { useResource } from './useResource'
import { createEntry, freezePreview, readMembers } from './projectDirectory'
import type { Member, Project, ProjectDirectory, Selection } from './projectDirectory'

const narrowQuery = '(max-width: 1080px)'
const time = new Intl.DateTimeFormat(undefined, { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' })
const date = new Intl.DateTimeFormat(undefined, { month: 'numeric', day: 'numeric' })
const full = new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'medium' })

function LastActive({ timestamp }: { timestamp: string | null }) {
  const instant = timestamp && new Date(timestamp)
  if (!instant || !Number.isFinite(instant.getTime())) return <small>时间未知</small>
  const today = new Date()
  const label = instant.toDateString() === today.toDateString() ? time.format(instant)
    : instant.getFullYear() === today.getFullYear() ? date.format(instant) : instant.toLocaleDateString()
  return <time dateTime={timestamp} title={full.format(instant)}>{label}</time>
}

export function useSidebar() {
  const [narrow, setNarrow] = useState(() => matchMedia(narrowQuery).matches)
  const [wideOpen, setWideOpen] = usePreference('projects-open', true)
  const [overlay, setOverlay] = useState(false)
  useEffect(() => {
    const media = matchMedia(narrowQuery)
    const resized = () => { setNarrow(media.matches); setOverlay(false) }
    media.addEventListener('change', resized)
    return () => media.removeEventListener('change', resized)
  }, [])
  return { open: narrow ? overlay : wideOpen, setOpen: narrow ? setOverlay : setWideOpen,
    afterSelection: () => {
      if (narrow) document.getElementById('project-toggle')?.focus()
      setOverlay(false)
    } }
}

function SessionRow({ row, active, current, select }: {
  row: Member; active?: boolean; current: boolean; select: () => void
}) {
  const ref = useRef<HTMLButtonElement>(null)
  useEffect(() => {
    if (current) ref.current?.scrollIntoView({ block: 'nearest' })
  }, [current])
  return <button ref={ref} className="directory-session" type="button" data-session={row.session_id}
    title={row.name} aria-current={current ? 'page' : undefined} onClick={select}>
    <FileText size={14} aria-hidden="true"/>
    <span className="directory-name">{row.name}</span>
    {active && <span className="directory-busy" role="status" aria-label="正在运行或清理" title="正在运行或清理"/>}
    <LastActive timestamp={row.last_active_at}/>
  </button>
}

function ProjectRows({ project, selected, select, activity }: {
  project: Project; selected?: Selection; select: ProjectDirectory['select']; activity: number
}) {
  const [count, setCount] = useState(50)
  const [tick, setTick] = useState(0)
  const pid = project.project_id
  const current = selected?.project?.project_id === pid ? selected.member : undefined
  const rows = useResource(pid, signal => readMembers(pid, count, signal),
    [tick, count, current?.session_id, current && activity].join('/'))
  useEffect(() => {
    const timer = window.setInterval(() => {
      if (!document.hidden) setTick(tick => tick + 1)
    }, 4500)
    return () => window.clearInterval(timer)
  }, [])

  if (rows.error) return <button className="directory-more" onClick={rows.retry} title={rows.error}>读取失败，重试</button>
  const items = rows.data?.items ?? []
  const visible = current && !items.some(row => row.session_id === current.session_id) ? [current, ...items] : items
  return <>
    {visible.map(row => <SessionRow key={row.session_id} row={row}
      current={row.session_id === current?.session_id} active={row.session_id === rows.data?.active_session_id}
      select={() => select(row, project)}/>)}
    {!rows.data && !current && <small className="directory-more">正在读取…</small>}
    {rows.data?.next_before != null &&
      <button className="directory-more" onClick={() => setCount(count => count + 50)}>更多会话</button>}
  </>
}

function creationError(error: unknown) {
  if (error instanceof RequestError) {
    if (error.code === 'invalid_reference' || error.code === 'archive_unavailable') return '无法核对选定的归档，请重新打开来源会话。'
    if (error.code === 'submission_conflict') return '这次提交已用于另一项创建，请核对项目和会话。'
    if (error.status === 404) return '找不到对应的项目或会话，请刷新目录。'
  }
  return errorMessage(error)
}

function CreateDialog({ parent, selected, previews, dismiss, created }: {
  parent?: Project; selected?: Selection; previews: Preview[]; dismiss: () => void
  created: ProjectDirectory['select']
}) {
  const dialog = useRef<HTMLDialogElement>(null)
  const [name, setName] = useState('')
  const [first, setFirst] = useState('')
  const [start, setStart] = useState('')
  const [pending, setPending] = useState(false)
  const [error, setError] = useState('')
  const receipt = useRef<{ key: string; id: string }>(undefined)
  const busy = useRef(false)
  const sameProject = parent && parent.project_id === selected?.project?.project_id && parent.start.kind === 'blank'
  const choices = selected && (!parent || sameProject) ? previews.flatMap(preview => {
    if (parent && (preview.cad_identity?.version !== 'managed-freecad-v1' ||
        !preview.snapshot?.artifacts.some(a => a.name === 'model.FCStd') ||
        !preview.snapshot.artifacts.some(a => a.name === 'source/model.py'))) return []
    const binding = freezePreview(preview, selected)
    return binding ? [{ binding, label: previewName(preview) }] : []
  }).reverse() : []
  const archive = choices.find(item => item.binding.preview_id === start)?.binding
  const title = parent ? '新建会话' : '新建项目'

  useEffect(() => {
    const node = dialog.current!
    node.showModal()
    return () => node.close()
  }, [])

  async function submit(event: FormEvent) {
    event.preventDefault()
    if (busy.current) return
    if (start && !archive) return setError('原选择已不可用，请重新选择会话起点。')
    if ([name, first].some(value => new TextEncoder().encode(value.trim()).length > 128)) {
      setError('名称过长，请缩短到 128 字节以内。')
      return
    }
    if (start && !archive) { setError('请选择明确的归档版本。'); return }
    busy.current = true
    setPending(true)
    setError('')
    const key = JSON.stringify([parent?.project_id, name.trim(), first.trim(), archive])
    if (receipt.current?.key !== key) receipt.current = { key, id: crypto.randomUUID() }
    try {
      const result = await createEntry(receipt.current.id, name, parent, archive, first)
      created(result.member, result.project)
    } catch (error) {
      setError(creationError(error))
    } finally {
      busy.current = false
      setPending(false)
    }
  }

  return <dialog className="directory-dialog" ref={dialog} aria-label={title}
    onCancel={event => { event.preventDefault(); if (!busy.current) dismiss() }}
    onKeyDown={event => event.stopPropagation()}>
    <form onSubmit={submit}>
      <header><strong>{title}</strong><IconButton label="关闭新建窗口" disabled={pending} onClick={dismiss}><X size={16}/></IconButton></header>
      {parent && <small>所属项目 · {parent.name}</small>}
      <label>{parent ? '会话名称' : '项目名称'}
        <input autoFocus autoComplete="off" value={name} onChange={event => setName(event.target.value)}
          placeholder={parent ? '留空按顺序命名' : '新项目'} disabled={pending}/>
      </label>
      {!parent && <>
        <label>首个会话名称
          <input autoComplete="off" value={first} placeholder="会话 1" disabled={pending}
            onChange={event => setFirst(event.target.value)}/>
        </label>
      </>}
      {choices.length > 0 && <>
        <label>{parent ? '会话起点' : '项目起点'}
          <select value={start} onChange={event => setStart(event.target.value)} disabled={pending}>
            <option value="">{parent ? '空白会话' : '空白项目'}</option>
            <optgroup disabled={Boolean(parent && !managedFilesEnabled())} label={`当前会话 · ${selected!.member.name}`}>
              {choices.map(({ label, binding }) => <option key={binding.preview_id} value={binding.preview_id}>
                {label} · {binding.preview_id.slice(0, 8)}
              </option>)}
            </optgroup>
          </select>
        </label>
        {parent && <small>{!managedFilesEnabled() ? '解锁模型设置后，可选本项目的 FreeCAD 源码版本。'
          : archive ? '固定源提交 ' + archive.source_commit_id.slice(0, 10) + '。进入新会话后再确认构建，不带入聊天、标注或审批。'
          : '可从当前会话的受管 FreeCAD 版本建立独立副本。'}</small>}
      </>}
      {!parent && <small>{archive ? `只读引用选定版本 · 源提交 ${archive.source_commit_id.slice(0, 10)}。不会修改原项目。`
          : choices.length ? '新建空白项目后，从对话开始。' : '从空白开始。若要引用已有版本，请先打开有归档的会话。'}</small>}
      {error && <p role="alert" className="error-text">{error}</p>}
      <footer><button type="button" onClick={dismiss} disabled={pending}>取消</button>
        <button type="submit" disabled={pending}>{pending ? '正在创建…' : parent ? '创建会话' : '创建项目'}</button></footer>
    </form>
  </dialog>
}

export function ProjectSidebar({ controller, previews, afterSelection, close }: {
  controller: ProjectDirectory; previews: Preview[]; afterSelection: () => void; close: () => void
}) {
  const { directory, error, retry } = controller
  const [size, setSize] = usePreference('projects-width', 226)
  const [expanded, setExpanded] = usePreference<Record<string, boolean>>('projects-expanded', {})
  const [dialog, setDialog] = useState<{ parent?: Project }>()
  const selected = directory?.selected
  const active = selected?.project?.project_id
  const resize = (change: number) => setSize(Math.min(380, Math.max(184, size + change)))

  function select(member: Member, project?: Project) {
    setDialog(undefined)
    setExpanded(state => ({ ...state, [project?.project_id ?? 'unassigned']: true }))
    controller.select(member, project)
    afterSelection()
  }
  function group(key: string, name: string, project?: Project) {
    const current = project ? active === key : Boolean(selected && !active)
    const open = expanded[key] ?? current
    return <div key={key} className="directory-group" data-project={key}>
      <div className="directory-project">
        <button type="button" aria-expanded={open} title={name} onClick={() => setExpanded(state => ({ ...state, [key]: !open }))}>
          {open ? <ChevronDown size={14}/> : <ChevronRight size={14}/>}
          {open ? <FolderOpen size={17}/> : <Folder size={17}/>}
          <span className="directory-name">{name}</span>
        </button>
        {project && <IconButton label={`在「${name}」中新建会话`} onClick={() => setDialog({ parent: project })}>
          <Plus size={16}/>
        </IconButton>}
      </div>
      {open && (project ? <ProjectRows project={project} selected={selected} select={select} activity={controller.activity}/>
        : directory?.unassigned.map(row => <SessionRow key={row.session_id} row={row}
          current={row.session_id === selected?.member.session_id} select={() => select(row)}/>))}
    </div>
  }

  return <div className="project-dock" id="project-directory"
    onKeyDown={event => {
      if (event.key === 'Escape' && !dialog) {
        event.stopPropagation()
        close()
        document.getElementById('project-toggle')?.focus()
      }
    }}>
    <aside aria-label="项目与会话" style={{ width: size }}>
      <header><strong>项目与会话</strong>
        {directory && <button aria-label="新建项目" onClick={() => setDialog({})}><Plus size={14}/>项目</button>}
      </header>
      <div className="directory-list">
        {error && <button className="directory-more" title={error} onClick={retry}>读取失败，重试</button>}
        {directory?.projects.map(project => group(project.project_id, project.name, project))}
        {!!directory?.unassigned.length && group('unassigned', '未归属会话')}
        {directory && !directory.unassigned.length && !directory.projects.length && <small className="directory-more">尚无项目</small>}
      </div>
    </aside>
    <ResizeHandle direction="horizontal" label="调整项目栏宽度" grip value={size}
      onStep={step => resize(step * 16)} onDrag={resize}/>
    {dialog && <CreateDialog parent={dialog.parent} selected={selected} previews={previews}
      dismiss={() => setDialog(undefined)} created={select}/>}
  </div>
}
