import { useCallback, useState } from 'react'
import { usePreference } from '../workbench/preferences'
import type { Motion } from '../review/picking'
import type { SliceReference } from './api'
import type { SliceViewInfo, SliceViewState } from './SliceViewer'

export function useSliceWorkspace() {
  const [jobs, setJobs] = usePreference<SliceReference[]>('slice-jobs-v1', [])
  const [tabs, setTabs] = usePreference<Record<string, SliceReference>>('slice-tabs-v1', {})
  const [states, setStates] = usePreference<Record<string, SliceViewState>>('slice-view-state-v1', {})
  const [infos, setInfos] = useState<Record<string, SliceViewInfo>>({})
  const [queue, setQueue] = useState<{ revision: number; selected?: string }>({ revision: 0 })
  const report = useCallback((id: string, info: SliceViewInfo) => {
    setInfos(infos => ({ ...infos, [id]: info }))
  }, [])

  function remember(job: SliceReference) {
    setJobs(jobs => jobs.some(item => item.sliceId === job.sliceId) ? jobs : [...jobs, job])
  }

  function registerTab(id: string, job: SliceReference, plate?: number) {
    setTabs(tabs => tabs[id] ? tabs : { ...tabs, [id]: job })
    if (plate !== undefined) setStates(states => states[id] ? states : { ...states, [id]: { plate } })
  }

  function forget(id: string) {
    setTabs(tabs => Object.fromEntries(Object.entries(tabs).filter(([key]) => key !== id)))
    setInfos(infos => Object.fromEntries(Object.entries(infos).filter(([key]) => key !== id)))
    setStates(states => Object.fromEntries(Object.entries(states).filter(([key]) => key !== id)))
  }

  function selectPlate(id: string, plate: number) {
    setStates(states => ({ ...states, [id]: { ...states[id], plate } }))
  }

  function setMotion(id: string, motion: Motion) {
    setStates(states => ({ ...states, [id]: { ...states[id], motion } }))
  }

  function changePlate(id: string, plate: number, patch: NonNullable<SliceViewState['views']>[number]) {
    setStates(states => {
      const state = states[id]
      return { ...states, [id]: { ...state, views: {
        ...state?.views, [plate]: { ...state?.views?.[plate], ...patch },
      } } }
    })
  }

  function queueChanged(selected?: string) {
    setQueue(queue => ({ revision: queue.revision + 1, selected: selected ?? queue.selected }))
  }

  return { jobs, tabs, states, infos, queue, report, remember, registerTab, forget, selectPlate, setMotion, changePlate, queueChanged }
}
