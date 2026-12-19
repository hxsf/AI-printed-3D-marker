import { useRef, useState } from 'react'
import { Settings } from 'lucide-react'
import { activeProvider, unlock } from './providerAccess'

const official = 'https://api.openai.com/v1'

export function ProviderSettings() {
  const dialog = useRef<HTMLDialogElement>(null)
  const access = useRef<HTMLInputElement>(null)
  const key = useRef<HTMLInputElement>(null)
  const [token, setToken] = useState('')
  const [base, setBase] = useState(official)
  const [model, setModel] = useState('')
  const [saved, setSaved] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  async function apply(action: 'read' | 'save' | 'clear', auth = token) {
    setBusy(true)
    setError('')
    const body = action === 'save' ? { action, base: base.trim(), model: model.trim(), key: key.current!.value } : { action }
    if (key.current) key.current.value = ''
    if (access.current) access.current.value = ''
    try {
      const response = await fetch('/v1/provider', {
        method: 'POST', redirect: 'error', cache: 'no-store', signal: AbortSignal.timeout(10000),
        headers: { 'Content-Type': 'application/json', 'x-workbench-access': auth },
        body: JSON.stringify(body),
      })
      const data = await response.json()
      if (!response.ok) {
        setError(data.error?.message ?? '设置失败，请检查访问口令和配置')
        return
      }
      unlock(auth, data.version)
      setToken(auth)
      setBase(data.base ?? official)
      setSaved(data.base ?? '')
      setModel(data.model ?? '')
    } catch {
      setError('无法读取设置，请确认单 Worker 服务已启用设置并重新打开')
    } finally { setBusy(false) }
  }

  return <>
    <button type="button" title="模型设置" aria-label="模型设置" onClick={() => {
      setError('')
      setToken('')
      dialog.current!.showModal()
      const current = activeProvider()
      if (current) void apply('read', current.token)
    }}><Settings size={17}/>{activeProvider() && '已配置'}</button>
    <dialog ref={dialog} className="provider-settings" aria-label="模型设置" onCancel={event => {
      if (busy) event.preventDefault()
    }} onClose={() => {
      setToken('')
      if (key.current) key.current.value = ''
      if (access.current) access.current.value = ''
    }}>
      <strong>模型设置 · Responses</strong>
      <p>解锁并配置后，在空白会话或选定方垫片时发送的纯文本可能连同可改参数发给模型并计费。无 Key 时可在「参数」手动改一项。刷新需重新解锁，服务重启需重新配置。</p>
      {token ? <>
        <label>API Base URL<input value={base} onChange={e => {
          setBase(e.target.value)
          key.current!.value = ''
        }} disabled={busy}/></label>
        <label>模型 ID<input value={model} onChange={e => setModel(e.target.value)} disabled={busy}/></label>
        <label>API Key · {saved ? '已配置' : '未配置'}<input ref={key} type="password" autoComplete="new-password"
          placeholder={saved === base ? '留空保留，输入替换' : '请输入此地址的 Key'} disabled={busy}/></label>
      </> : <label>工作台访问口令<input type="password" autoComplete="new-password" ref={access} disabled={busy}/></label>}
      {error && <p role="alert">{error}</p>}
      <div>
        {token ? <>
          <button type="button" disabled={busy || !saved} onClick={() => void apply('clear')}>清除 Key</button>
          <button type="button" disabled={busy} onClick={() => void apply('save')}>保存设置</button>
        </> : <button type="button" disabled={busy} onClick={() => void apply('read', access.current!.value)}>解锁</button>}
        <button type="button" disabled={busy} onClick={() => dialog.current!.close()}>关闭</button>
      </div>
    </dialog>
  </>
}
