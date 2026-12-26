import { useLayoutEffect, useRef, useState } from 'react'
import { Settings } from 'lucide-react'
import { activeProvider, nativeAccess, revokeNative, revokeProvider, unlock, unlockNative, type ProviderScope } from './providerAccess'

const official = 'https://api.openai.com/v1'

export function ProviderSettings({ scope, native, historyOnly }: {
  scope?: ProviderScope; native: boolean; historyOnly: boolean
}) {
  const dialog = useRef<HTMLDialogElement>(null)
  const access = useRef<HTMLInputElement>(null)
  const key = useRef<HTMLInputElement>(null)
  const [token, setToken] = useState('')
  const initialBase = scope ? '' : official
  const [base, setBase] = useState(initialBase)
  const [model, setModel] = useState('')
  const [saved, setSaved] = useState('')
  const [busy, setBusy] = useState(false)
  const [managed, setManaged] = useState(false)
  const [error, setError] = useState('')
  const operation = useRef<AbortController | null>(null)
  // Abort a settings read before the dialog is rebound to a different root.
  useLayoutEffect(() => () => operation.current?.abort(), [])

  async function apply(action: 'read' | 'save' | 'clear', auth = token) {
    if (operation.current || (historyOnly && action !== 'read')) return
    const controller = new AbortController()
    const grant = historyOnly ? undefined : activeProvider(scope)
    revokeNative(nativeAccess())
    operation.current = controller
    setBusy(true)
    setError('')
    const body = action === 'save' ? { action, base: base.trim(), model: model.trim(), key: key.current!.value,
      ...(managed && { share_source: true }) } : { action }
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
        if (response.status === 403) {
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
      if ((data.selected_only === true) !== Boolean(scope) ||
          (data.selected_only !== undefined && typeof data.selected_only !== 'boolean')) {
        revokeProvider(grant)
        setError('模型设置与当前会话不匹配，请返回启动时指定的选区会话。')
        setToken('')
        return
      }
      if ('key' in data || 'token' in data || typeof data.configured !== 'boolean' || (data.configured &&
          (typeof data.base !== 'string' || !data.base.startsWith('https://') || typeof data.model !== 'string' ||
           typeof data.version !== 'string' || !/^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i.test(data.version)))) {
        throw new Error()
      }
      setManaged(data.managed_source === true)
      if (!historyOnly) unlock(auth, data.configured ? data.version : undefined, scope, data.managed_source === true)
      if (scope && native && auth && action !== 'clear') unlockNative(scope, auth)
      setToken(auth)
      setBase(data.configured ? data.base : initialBase)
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
      const current = !historyOnly && activeProvider(scope)
      if (current && (!native || nativeAccess())) void apply('read', current.token)
    }}><Settings size={17}/>{!historyOnly && activeProvider(scope) && '已配置'}</button>
    <dialog ref={dialog} className="provider-settings" aria-label="模型设置" onCancel={event => {
      if (busy) event.preventDefault()
    }} onClose={() => {
      setToken('')
      if (key.current) key.current.value = ''
      if (access.current) access.current.value = ''
    }}>
      <strong>{historyOnly ? '模型设置 · 本机取件' : '模型设置 · Responses'}</strong>
      <p>{historyOnly ? '仅解锁本会话的私有选定和 FCStd 下载。无需模型 Key，无法启动试算或导入。' : scope
        ? '本会话发送时会将本轮文字和待补项发给模型服务，可能计费。对话新建还会发送已知尺寸，选区试算还会发送选区编号、可调参数和范围。模型文件和标注坐标留在本机。刷新后只需解锁。再次保存会使原追问和重试失效。'
        : managed ? '解锁后可从附件导入 FCStd 或构建 FreeCAD model.py，无需模型 Key。配置模型后，发送时会分享本次文字。补答会沿用原请求、追问和相关工具结果。对受管源码版本，还会分享修订号、Python 文件名及勾选标注的零件名、几何编号和位置。模型可按需读取源码片段、特征尺寸和选区几何。检查两件时，交集体积和最小间隙也会返回模型。相机和标注备注留在本机。修改另存子版，原版保留。每条消息最多 5 次请求，可能计费。'
        : '模型需支持 Responses 工具调用。可新建方垫片或居中矩形盲槽板，也可打开已有版本改方垫片参数、按坐标新增通孔或加深盲槽。文字、已知尺寸和选定版本的可改参数及孔位会发给模型，可能计费。刷新需重新解锁，服务重启需重新配置。受管服务解锁后可按需发送所选源码片段。纠偏时会附上原请求、标注引用和改动摘要。'}</p>
      {token && historyOnly ? <p role="status">已解锁本会话的本机取件。</p> : token ? <>
        <label>API Base URL<input value={base} onChange={e => {
          setBase(e.target.value)
          key.current!.value = ''
        }} disabled={busy}/></label>
        <label>模型 ID<input value={model} onChange={e => setModel(e.target.value)} disabled={busy}/></label>
        <label>API Key · {saved ? '已配置' : '未配置'}<input ref={key} type="password" autoComplete="new-password"
          placeholder={saved && saved === base ? '留空保留，输入替换' : '请输入此地址的 Key'} disabled={busy}/></label>
      </> : <label>工作台访问口令<input type="password" autoComplete="new-password" ref={access} disabled={busy}/></label>}
      {error && <p role="alert">{error}</p>}
      <div>
        {token ? !historyOnly && <>
          <button type="button" disabled={busy || !saved} onClick={() => void apply('clear')}>清除 Key</button>
          <button type="button" disabled={busy} onClick={() => void apply('save')}>{managed ? '保存并允许发送源码片段' : '保存设置'}</button>
        </> : <button type="button" disabled={busy} onClick={() => void apply('read', access.current!.value)}>解锁</button>}
        <button type="button" disabled={busy} onClick={() => dialog.current!.close()}>关闭</button>
      </div>
    </dialog>
  </>
}
