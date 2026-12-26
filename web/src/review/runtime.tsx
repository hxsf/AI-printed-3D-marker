import { createContext, useCallback, useContext, useEffect, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import { activeProvider, managedFileToken, subscribeAccess } from './providerAccess'

const modes = {
  projects: '项目建模', managed: '宿主机受管建模', queue: 'STEP 导入与复核', review: '仅复核', api: '基础 API',
}
const managers = {
  not_applicable: '', reachable: '调度器可连接', unreachable: '项目调度器无法连接', unknown: '调度器连接状态未知',
}
const models = {
  disabled: '未启用对话建模', locked: '工作台未解锁', unconfigured: '尚未配置模型',
  configured: '模型已配置，连通性未验证', stale: '模型授权需更新', unknown: '模型配置未知',
}
const slicers = {
  disabled: '未启用切片', local: '已配置本机切片', worker: '已配置切片 Worker',
}

interface Runtime {
  mode: keyof typeof modes
  manager: keyof typeof managers
  model: keyof typeof models
  slicing: keyof typeof slicers
  cad_review: boolean
  step_import: boolean
}

interface Snapshot {
  status?: Runtime | null
  refresh: () => void
}

const Context = createContext<Snapshot>({ refresh: () => {} })
export const useRuntime = () => useContext(Context)

function hasLabel(labels: object, key: unknown) {
  return typeof key === 'string' && Object.hasOwn(labels, key)
}

async function read(signal: AbortSignal): Promise<Runtime> {
  const token = managedFileToken()
  const grant = activeProvider()
  const headers = new Headers()
  if (token) headers.set('X-Workbench-Access', token)
  if (grant) headers.set('X-Provider-Version', grant.version)
  const response = await fetch('/v1/runtime', {
    mode: 'same-origin', redirect: 'error', cache: 'no-store', headers,
    signal: AbortSignal.any([signal, AbortSignal.timeout(3000)]),
  })
  if (!response.ok) throw new Error()
  const value = await response.json()
  if (!value || !hasLabel(modes, value.mode) || !hasLabel(models, value.model) ||
      !hasLabel(managers, value.manager) || !hasLabel(slicers, value.slicing) ||
      typeof value.cad_review !== 'boolean' || typeof value.step_import !== 'boolean') throw new Error()
  return value
}

// One advisory snapshot for all docks. Never refresh a grant, clear a draft,
// replay a POST or start a worker on the strength of this observation.
export function RuntimeProvider({ children }: { children: ReactNode }) {
  const [status, setStatus] = useState<Runtime | null>()
  const current = useRef<AbortController | undefined>(undefined)
  const refresh = useCallback(() => {
    current.current?.abort()
    const controller = new AbortController()
    current.current = controller
    void read(controller.signal).catch(() => null).then(result => {
      if (!controller.signal.aborted) setStatus(result)
    })
  }, [])
  useEffect(() => {
    refresh()
    const unsubscribe = subscribeAccess(() => {
      setStatus(undefined)
      refresh()
    })
    window.addEventListener('focus', refresh)
    return () => {
      unsubscribe()
      window.removeEventListener('focus', refresh)
      current.current?.abort()
    }
  }, [refresh])
  return <Context.Provider value={{ status, refresh }}>{children}</Context.Provider>
}

export function runtimeSummary(status: Snapshot['status']) {
  if (!status) return status === null ? '运行状态未知，请检查 API 连接。' : '正在读取运行状态…'
  return [modes[status.mode], managers[status.manager], models[status.model], slicers[status.slicing],
    !status.cad_review && '未启用 CAD 查询', !status.step_import && '未启用 STEP 导入'].filter(Boolean).join(' · ')
}

export function modelingHint(status: Snapshot['status'], fileBuild: boolean) {
  if (!status) return status === null ? '运行状态未知，请检查 API 连接' : ''
  const notices = []
  if (status.manager === 'unreachable' || status.manager === 'unknown') notices.push(managers[status.manager])
  if (status.model === 'disabled') {
    notices.push(modes[status.mode] + ' · 未启用对话建模')
  } else if (status.model === 'locked') {
    notices.push('请在「模型设置」解锁工作台')
  } else if (!fileBuild && status.model === 'unconfigured') {
    notices.push('请在「模型设置」配置模型')
  } else if (!fileBuild && status.model === 'stale') {
    notices.push('模型授权已变更，请重新打开「模型设置」')
  } else if (!fileBuild && status.model === 'unknown') {
    notices.push(models.unknown)
  }
  return notices.join(' · ')
}
