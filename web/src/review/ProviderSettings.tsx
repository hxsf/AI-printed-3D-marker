import { useLayoutEffect, useRef, useState } from 'react'
import { Settings } from 'lucide-react'
import { activeProvider, managedFileToken, revokeProvider, unlock } from './providerAccess'
import { runtimeSummary, useRuntime } from './runtime'
import { ModelingContext } from './ModelingContext'
import type { Project } from './projectDirectory'

const official = 'https://api.openai.com/v1'

export function ProviderSettings({ project }: { project?: Project }) {
  const { status, refresh } = useRuntime()
  const disabled = status?.model === 'disabled'
  const dialog = useRef<HTMLDialogElement>(null)
  const access = useRef<HTMLInputElement>(null)
  const key = useRef<HTMLInputElement>(null)
  const [token, setToken] = useState('')
  const [base, setBase] = useState(official)
  const [model, setModel] = useState('')
  const [saved, setSaved] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const operation = useRef<AbortController | null>(null)
  useLayoutEffect(() => () => operation.current?.abort(), [])

  async function apply(action: 'read' | 'save' | 'clear', auth = token) {
    if (operation.current) return
    const controller = new AbortController()
    const grant = activeProvider()
    operation.current = controller
    setBusy(true)
    setError('')
    const body = action === 'save' ? { action, base: base.trim(), model: model.trim(), key: key.current!.value,
      share_source: true } : { action }
    if (key.current) key.current.value = ''
    if (access.current) access.current.value = ''
    try {
      const response = await fetch('/v1/provider', {
        method: 'POST', mode: 'same-origin', redirect: 'error', cache: 'no-store',
        signal: AbortSignal.any([controller.signal, AbortSignal.timeout(10000)]),
        headers: { 'Content-Type': 'application/json', 'x-workbench-access': auth },
        body: JSON.stringify(body),
      })
      if (controller.signal.aborted) return
      if (!response.ok) {
        if (response.status === 404 || response.status === 405) {
          revokeProvider(grant)
          setToken('')
          setError('当前服务未启用受管模型。普通发送仅保存消息和附件。')
        } else if (response.status === 403) {
          revokeProvider(grant)
          setToken('')
          setError('访问口令无效或模型设置未启用，请重新解锁。')
        } else if (response.status === 422) {
          setError('请检查 HTTPS 地址和模型 ID。首次设置或更换地址时必须输入 Key。')
        } else throw new Error()
        return
      }
      const data = await response.json()
      if (controller.signal.aborted) return
      if ('key' in data || 'token' in data || typeof data.configured !== 'boolean' || (data.configured &&
          (typeof data.base !== 'string' || !data.base.startsWith('https://') || typeof data.model !== 'string' ||
           typeof data.version !== 'string' || !/^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i.test(data.version)))) {
        throw new Error()
      }
      if (data.managed_source !== true) {
        revokeProvider(grant)
        setToken('')
        setError('当前工作台不支持受管模型。普通发送仅保存消息。')
        return
      }
      unlock(auth, data.configured ? data.version : undefined)
      setToken(auth)
      setBase(data.configured ? data.base : official)
      setSaved(data.configured ? data.base : '')
      setModel(data.configured ? data.model : '')
    } catch {
      if (controller.signal.aborted) return
      revokeProvider(grant)
      setToken('')
      setError('未能核实模型设置。请重新解锁并检查保存结果。')
    } finally {
      operation.current = null
      setBusy(false)
    }
  }

  return <>
    <button type="button" title="模型设置" aria-label="模型设置" onClick={() => {
      setError('')
      setToken('')
      dialog.current!.showModal()
      const current = managedFileToken()
      if (current && !disabled) void apply('read', current)
      else refresh()
    }}><Settings size={17}/>{activeProvider() && (!status || status.model === 'configured') && '已配置'}</button>
    <dialog ref={dialog} className="provider-settings" aria-label="模型设置" onCancel={event => {
      if (busy) event.preventDefault()
    }} onClose={() => {
      setToken('')
      if (key.current) key.current.value = ''
      if (access.current) access.current.value = ''
    }}>
      <strong>模型设置 · Responses</strong>
      <p role="status">{runtimeSummary(status)}</p>
      {disabled ? <p>在此服务中，普通发送只保存消息。对话建模请使用项目建模栈或宿主机受管工作台。</p> : <>
        <p>模型配置由工作台共享。解锁后可在空白会话导入 FCStd 或构建 FreeCAD model.py。对话建模需配置支持 Responses 工具调用的模型。刷新后需重新解锁。STEP 导入和切片由服务端单独启用。</p>
        <p>对话建模会发送消息、修订号和源码文件名。模型可按需查看版本与零件名称、包络、几何概要、特征尺寸、测量结果和源码片段。勾选的标注会提供几何引用、方向与已核实的吸附锚点，不发送原相机参数、图片或完整笔迹。备注仅在手动插入消息后随正文发送。补答或纠偏会附带原请求和相关工具结果。每条消息可能多次调用模型并计费，修改另存子版。</p>
        {token ? <>
          <label>API Base URL<input value={base} onChange={e => {
            setBase(e.target.value)
            key.current!.value = ''
          }} disabled={busy}/></label>
          <label>模型 ID<input value={model} onChange={e => setModel(e.target.value)} disabled={busy}/></label>
          <label>API Key · {saved ? '已配置' : '未配置'}<input ref={key} type="password" autoComplete="new-password"
            placeholder={saved && saved === base ? '留空保留，输入替换' : '请输入此地址的 Key'} disabled={busy}/></label>
        </> : <label>工作台访问口令<input type="password" autoComplete="new-password" ref={access} disabled={busy}/></label>}
        {token && project && <ModelingContext key={project.project_id} project={project} token={token}/>}
      </>}
      {error && <p role="alert">{error}</p>}
      <div>
        {!disabled && (token ? <>
          <button type="button" disabled={busy || !saved} onClick={() => void apply('clear')}>清除 Key</button>
          <button type="button" disabled={busy} onClick={() => void apply('save')}>保存并允许发送源码片段</button>
        </> : <button type="button" disabled={busy} onClick={() => void apply('read', access.current!.value)}>解锁</button>)}
        <button type="button" disabled={busy} onClick={() => dialog.current!.close()}>关闭</button>
      </div>
    </dialog>
  </>
}
