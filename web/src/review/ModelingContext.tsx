import { useLayoutEffect, useRef, useState } from 'react'
import type { Project } from './projectDirectory'

interface Context {
  project_id: string
  revision: string
  project_note: string
  use_preferences: boolean
  preferences: string
}

type Action = 'read' | 'save_project' | 'save_preferences'

export function ModelingContext({ project, token }: { project: Project; token: string }) {
  const request = useRef<AbortController | null>(null)
  const [saved, setSaved] = useState<Context>()
  const [note, setNote] = useState('')
  const [share, setShare] = useState(false)
  const [preferences, setPreferences] = useState('')
  const [busy, setBusy] = useState(false)
  const [conflict, setConflict] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  useLayoutEffect(() => () => request.current?.abort(), [])

  const noteLength = [...note].length
  const preferenceLength = [...preferences].length
  const noteChanged = saved && note !== saved.project_note
  const shareChanged = saved && share !== saved.use_preferences
  const preferencesChanged = saved && preferences !== saved.preferences
  const pendingOptIn = shareChanged && share && preferencesChanged

  async function apply(action: Action) {
    if (request.current || (action !== 'read' && (!saved || conflict))) return
    const controller = new AbortController()
    request.current = controller
    setBusy(true)
    setError('')
    setNotice('')
    // Both writes share a revision, but never submit the other editor's text.
    const body = action === 'read' ? { action } : action === 'save_project'
      ? { action, revision: saved!.revision, project_note: note, use_preferences: share }
      : { action, revision: saved!.revision, preferences }
    try {
      const response = await fetch('/v1/projects/' + encodeURIComponent(project.project_id) + '/model-context', {
        method: 'POST', mode: 'same-origin', redirect: 'error', cache: 'no-store',
        signal: AbortSignal.any([controller.signal, AbortSignal.timeout(10000)]),
        headers: { 'Content-Type': 'application/json', 'x-workbench-access': token },
        body: JSON.stringify(body),
      })
      if (controller.signal.aborted) return
      if (response.status === 409) {
        setConflict(true)
        setError('约定或偏好已在别处更新。请刷新，核对草稿后再保存。')
        return
      }
      if (response.status === 403) {
        setError('访问口令已失效，请重新解锁模型设置。')
        return
      }
      if (!response.ok) throw new Error()
      const data: Context = await response.json()
      if (controller.signal.aborted) return
      if (data.project_id !== project.project_id || !data.revision || typeof data.revision !== 'string' ||
          typeof data.project_note !== 'string' || typeof data.use_preferences !== 'boolean' ||
          typeof data.preferences !== 'string') throw new Error()
      setSaved(data)
      setConflict(false)
      // Save one section without discarding the other draft, even on a conflict refresh.
      if (action === 'save_project' || !noteChanged) setNote(data.project_note)
      if (action === 'save_preferences' || !preferencesChanged) setPreferences(data.preferences)
      if (action === 'save_project' || !shareChanged || !data.preferences ||
          (action === 'read' && data.preferences !== saved?.preferences)) setShare(data.use_preferences)
      if (action === 'save_project') setNotice('已保存本项目约定。')
      else if (action === 'save_preferences') setNotice(data.preferences
        ? '已保存通用偏好。' : '通用偏好已清空，全部项目已停用。')
      else if (saved) setNotice('已刷新，未保存的文字已保留。请核对勾选状态。')
    } catch {
      if (!controller.signal.aborted) {
        setConflict(true)
        setError('未能核实约定和偏好，请刷新后查看。')
      }
    } finally {
      if (request.current === controller) {
        request.current = null
        setBusy(false)
      }
    }
  }

  return <details className="modeling-context" onToggle={event => {
    if (event.currentTarget.open) { void apply('read'); return }
    request.current?.abort()
    request.current = null
    setBusy(false)
    setSaved(undefined)
    setNote('')
    setPreferences('')
    setShare(false)
    setError('')
    setNotice('')
    setConflict(false)
  }}>
    <summary title={project.project_id}>建模约定与偏好 · {project.name}</summary>
    {saved && <>
      <p>保存在本机。本项目各会话的新请求会把约定发给所选模型，本次明确要求优先。通用偏好默认关闭。</p>
      <label>本项目约定 · {noteLength}/600
        <textarea aria-label="本项目约定" rows={3} placeholder="只用于本项目的材料、尺寸或装配要求" value={note} aria-invalid={noteLength > 600} disabled={busy}
          onChange={e => { setNote(e.target.value); setNotice('') }}/>
      </label>
      <label><input type="checkbox" checked={share} disabled={busy || !saved.preferences.trim()}
        onChange={e => { setShare(e.target.checked); setNotice('') }}/>本项目使用通用偏好</label>
      <button type="button" disabled={busy || conflict || noteLength > 600 || pendingOptIn || (!noteChanged && !shareChanged)}
        onClick={() => void apply('save_project')}>{saved.project_note && !note.trim() && !share ? '清空本项目约定' : '保存本项目约定'}</button>
      <label>通用偏好 · {preferenceLength}/300
        <textarea aria-label="通用偏好" rows={2} placeholder="可跨项目复用的打印偏好" value={preferences} aria-invalid={preferenceLength > 300} disabled={busy}
          onChange={e => { setPreferences(e.target.value); setNotice('') }}/>
      </label>
      <p>保存后影响所有已开启的项目，请勿填写项目私有内容。清空并保存会让所有项目停用。</p>
      <button type="button" disabled={busy || conflict || preferenceLength > 300 || !preferencesChanged}
        onClick={() => void apply('save_preferences')}>{saved.preferences && !preferences.trim() ? '清空通用偏好' : '保存通用偏好'}</button>
      {(noteLength > 600 || preferenceLength > 300) && <p role="alert">请将项目约定缩至 600 字以内，通用偏好缩至 300 字以内。</p>}
      {(pendingOptIn || (!saved.preferences && preferences.trim())) && <p>请先保存通用偏好，再为本项目启用。</p>}
    </>}
    {busy && <p role="status">{saved ? '正在更新…' : '正在读取…'}</p>}
    {notice && <p role="status">{notice}</p>}
    {error && <p role="alert">{error}</p>}
    {conflict && <button type="button" disabled={busy} onClick={() => void apply('read')}>刷新并保留草稿</button>}
  </details>
}
