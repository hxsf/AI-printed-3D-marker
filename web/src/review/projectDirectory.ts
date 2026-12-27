import { managedFileToken } from './providerAccess'
import { validFile } from './messageFiles'
import { useCallback, useEffect, useState } from 'react'
import { assetUrl, errorMessage, json, previewSourcePath, RequestError, sameIdentity } from './api'
import type { Preview, SessionSource } from './api'

export interface FrozenStart {
  kind: 'archive'
  source_project_id: string | null
  source_session_id: string
  preview_id: string
  source_commit_id: string
  manifest_sha256: string
}
export interface Project {
  project_id: string
  name: string
  default_session_id: string
  start: { kind: 'blank' } | FrozenStart
}
export interface Member {
  session_id: string
  project_id?: string
  name: string
  last_active_at: string | null
  origin?: { kind: string }
  source_copy?: SessionSource['sourceCopy']
  step_import?: { read_only: boolean }
}
export interface Selection {
  project?: Project
  member: Member
  source: SessionSource
}
interface Page<T> {
  items: T[]
  next_before: string | number | null
}
export interface Members extends Page<Member> {
  project_id: string
  active_session_id: string | null
}
interface Directory {
  projects: Project[]
  unassigned: Member[]
  selected?: Selection
}
const projects = '/v1/projects'
const lastKey = 'marker-workbench/project-selection-v1'
export const membersPath = (id: string) => `${projects}/${encodeURIComponent(id)}/sessions`

// Only identifiers, names and timestamps are paged. Session contents stay lazy.
async function directoryRows<T>(path: string, signal: AbortSignal) {
  const items: T[] = []
  let cursor = ''
  do {
    const page: Page<T> = await json(`${path}?limit=50${cursor}`, signal)
    items.push(...page.items)
    const next = page.next_before == null ? '' : `&before=${encodeURIComponent(page.next_before)}`
    if (next && cursor === next) throw new Error('目录游标没有前进')
    cursor = next
  } while (cursor)
  return items
}

export async function readMembers(id: string, count: number, signal: AbortSignal): Promise<Members> {
  let before = ''
  let result: Members
  const items: Member[] = []
  do {
    result = await json<Members>(`${membersPath(id)}?limit=50${before}`, signal)
    if (result.project_id !== id || result.items.some(row => row.project_id !== id)) throw new Error('会话归属不符')
    items.push(...result.items)
    const previous = before
    before = result.next_before == null ? '' : `&before=${encodeURIComponent(result.next_before)}`
    if (before && previous === before) throw new Error('会话游标没有前进')
  } while (before && items.length < count && result.items.length)
  return { ...result, items }
}

async function memberOf(project: Pick<Project, 'project_id'>, sid: string, signal?: AbortSignal) {
  const row = await json<Member>(`${membersPath(project.project_id)}/${encodeURIComponent(sid)}`, signal)
  if (row.project_id !== project.project_id || row.session_id !== sid) throw new Error('会话归属不符')
  return row
}

function selection(member: Member, project?: Project): Selection {
  if (project?.project_id !== member.project_id) throw new Error('会话归属不符')
  const copy = member.source_copy
  if (copy && (!project || copy.binding.source_project_id !== project.project_id ||
      copy.binding.source_session_id === member.session_id || copy.file.media_type !== 'text/x-python' ||
      !validFile(copy.file, member.session_id))) throw new Error('无法核对新会话的源码起点')
  return { project, member, source: { id: member.session_id, name: member.name, sourceCopy: copy,
    archiveStart: project?.start.kind === 'archive',
    projectId: project?.project_id, readOnlyStep: member.origin?.kind === 'frozen_step' || member.step_import?.read_only === true } }
}

function remembered(): { project?: string; session?: string } {
  try {
    const saved = JSON.parse(localStorage.getItem(lastKey) ?? 'null')
    if (typeof saved?.session === 'string') return saved
  } catch { /* local storage can be unavailable */ }
  return {}
}

async function readDirectory(signal: AbortSignal): Promise<Directory | undefined> {
  let list: Project[]
  try {
    list = await directoryRows<Project>(projects, signal)
  } catch (error) {
    // Older API and review-only installations still use their original catalog.
    if (error instanceof RequestError && [404, 405].includes(error.status ?? 0)) return undefined
    throw error
  }
  const result: Directory = { projects: list, unassigned: await directoryRows<Member>('/v1/unassigned-sessions', signal) }
  const { unassigned } = result
  const query = new URLSearchParams(location.search)
  const explicit = query.has('session') || query.has('project')
  const saved = remembered()
  const pid = explicit ? query.get('project') : saved.project
  const sid = explicit ? query.get('session') : saved.session
  const project = list.find(item => item.project_id === pid)
  const legacy = unassigned.find(item => item.session_id === sid)
  if (project) {
    try {
      result.selected = selection(await memberOf(project, sid ?? project.default_session_id, signal), project)
      return result
    } catch (error) {
      if (!(error instanceof RequestError && error.status === 404)) throw error
    }
  } else if (!pid && legacy) {
    result.selected = selection(legacy)
    return result
  } else if (!pid && sid) {
    // A pre-directory link may identify a non-default member. Never guess its owner.
    const first = list.find(p => p.default_session_id === sid)
    for (const candidate of first ? [first] : list) {
      try {
        result.selected = selection(await memberOf(candidate, sid, signal), candidate)
        return result
      } catch (error) {
        if (!(error instanceof RequestError && error.status === 404)) throw error
      }
    }
  }
  if (explicit) return result
  const initial = list[0]
  if (initial) result.selected = selection(await memberOf(initial, initial.default_session_id, signal), initial)
  else if (unassigned.length) {
    result.selected = selection(unassigned[0])
  }
  return result
}

export function useProjectDirectory() {
  const [directory, setDirectory] = useState<Directory>()
  const [legacy, setLegacy] = useState(false)
  const [error, setError] = useState<string>()
  const [revision, refresh] = useState(0)
  const retry = useCallback(() => refresh(value => value + 1), [])
  useEffect(() => {
    const controller = new AbortController()
    readDirectory(controller.signal).then(result => {
      if (controller.signal.aborted) return
      setDirectory(result)
      setLegacy(!result)
      setError(undefined)
    }).catch(error => { if (!controller.signal.aborted) setError(errorMessage(error)) })
    return () => controller.abort()
  }, [revision])

  // Directory refreshes must not replace a later choice or reload its Viewer.
  const [activity, markActivity] = useState(0)
  const unassigned = directory?.selected && !directory.selected.project
  useEffect(() => {
    if (!unassigned || !activity) return
    const controller = new AbortController()
    directoryRows<Member>('/v1/unassigned-sessions', controller.signal).then(rows => {
      if (!controller.signal.aborted) setDirectory(old => old && { ...old, unassigned: rows })
    }).catch(() => { /* Keep the last verified timestamps until the next refresh. */ })
    return () => controller.abort()
  }, [unassigned, activity])
  function select(member: Member, project?: Project) {
    if (!directory) return
    const selected = selection(member, project)
    const known = directory.projects.some(row => row.project_id === project?.project_id)
    setDirectory({ ...directory, selected, projects: !project || known ? directory.projects : [project, ...directory.projects] })
    const url = new URL(location.href)
    url.searchParams.set('session', member.session_id)
    if (project) url.searchParams.set('project', project.project_id)
    else url.searchParams.delete('project')
    history.replaceState(history.state, '', url)
    try {
      localStorage.setItem(lastKey, JSON.stringify({ project: project?.project_id, session: member.session_id }))
    } catch { /* the URL remains sufficient to restore this session */ }
  }
  return { directory, legacy, error, retry, select, activity, changed: () => markActivity(n => n + 1) }
}

export type ProjectDirectory = ReturnType<typeof useProjectDirectory>

export async function createEntry(submission_id: string, name: string, parent?: Project,
  archive?: FrozenStart, sessionName?: string) {
  const body = { submission_id, name: name.trim() || undefined }
  if (parent) {
    const token = managedFileToken()
    if (archive && (!token || archive.source_project_id !== parent.project_id)) throw new Error('请先解锁工作台并选择本项目内的源码版本')
    const member = await json<Member>(membersPath(parent.project_id), undefined, { ...body, source_start: archive },
      archive && token ? { 'x-workbench-access': token } : undefined)
    const saved = member.source_copy?.binding
    if (member.project_id !== parent.project_id || !member.session_id || Boolean(archive) !== Boolean(saved) ||
        (archive && (saved?.source_session_id !== archive.source_session_id ||
          saved.preview_id !== archive.preview_id || saved.source_commit_id !== archive.source_commit_id ||
          saved.manifest_sha256 !== archive.manifest_sha256))) throw new Error('新会话回执与项目或选定的版本不符')
    return { member, project: parent }
  }
  const project = await json<Project>(projects, undefined, {
    ...body, session_name: sessionName?.trim() || undefined, start: archive ?? { kind: 'blank' },
  })
  const member = await memberOf(project, project.default_session_id)
  return { member, project }
}

export function freezePreview(preview: Preview, selected: Selection): FrozenStart | undefined {
  if (preview.binding_status !== 'bound' || !preview.cad_identity || !preview.source_commit_id || !preview.snapshot?.manifest_sha256 ||
    preview.session_id !== selected.member.session_id || !preview.snapshot.artifacts.some(item => item.name === 'model.glb')) return
  return { kind: 'archive', source_project_id: selected.project?.project_id ?? null,
    source_session_id: preview.session_id, preview_id: preview.id,
    source_commit_id: preview.source_commit_id, manifest_sha256: preview.snapshot.manifest_sha256 }
}

export async function readFrozen(start: FrozenStart, signal: AbortSignal) {
  const [preview, version] = await Promise.all([
    json<Preview>(`/v1/previews/${encodeURIComponent(start.preview_id)}`, signal),
    json<{ preview_id: string; source: { source_commit_id: string } | null }>(previewSourcePath(start.preview_id), signal),
  ])
  if (preview.id !== start.preview_id || preview.session_id !== start.source_session_id ||
      preview.binding_status !== 'bound' || preview.source_commit_id !== start.source_commit_id ||
      preview.snapshot?.manifest_sha256 !== start.manifest_sha256 || version.preview_id !== preview.id ||
      version.source?.source_commit_id !== start.source_commit_id) throw new Error('冻结版本与项目记录不一致')
  return preview
}

// A copy is an independent root. Look up just these two attachments to the
// project, never the current preview of the source or its conversation.
export async function readCopyPair(session: SessionSource, root: Preview, signal: AbortSignal) {
  const copy = session.sourceCopy
  const pid = session.projectId
  const mismatch = () => new Error('无法核对来源版本和独立副本，请从原消息重新打开。')
  if (!pid || !copy || copy.binding.kind !== 'archive' || copy.binding.source_project_id !== pid ||
      copy.binding.source_session_id === session.id || copy.binding.preview_id === root.id ||
      root.session_id !== session.id || root.base_preview_id !== null || !root.source_commit_id ||
      !root.cad_identity || !root.snapshot?.manifest_sha256 || !validFile(copy.file, session.id)) throw mismatch()

  const member = await memberOf({ project_id: pid }, copy.binding.source_session_id, signal)
  const [source, rebuilt] = await Promise.all([
    readFrozen(copy.binding, signal),
    readFrozen({ kind: 'archive', source_project_id: pid, source_session_id: session.id,
      preview_id: root.id, source_commit_id: root.source_commit_id, manifest_sha256: root.snapshot.manifest_sha256 }, signal),
  ])
  if (rebuilt.base_preview_id !== null || rebuilt.attempt_id !== root.attempt_id ||
      rebuilt.input_revision !== root.input_revision || !rebuilt.cad_identity ||
      !sameIdentity(rebuilt.cad_identity, root.cad_identity)) throw mismatch()
  for (const preview of [source, rebuilt]) {
    const script = preview.snapshot?.artifacts.find(a => a.name === 'source/model.py')
    if (preview.cad_identity?.version !== 'managed-freecad-v1' || !assetUrl(preview, 'model.glb') ||
        !assetUrl(preview, 'model.FCStd') || script?.sha256 !== copy.file.sha256 ||
        script.byte_length !== copy.file.byte_length) throw mismatch()
  }
  return [
    { role: '来源', name: member.name, preview: source },
    { role: '独立副本', name: session.name, preview: rebuilt },
  ]
}
