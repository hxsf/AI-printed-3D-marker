import { useCallback, useEffect, useRef, useState } from 'react'
import { usePreference } from '../workbench/preferences'
import type { Motion } from '../review/picking'
import type { Preview } from '../review/api'
import { recordViewerAction } from '../review/feedbackActions'
import { useResource } from '../review/useResource'
import { pathKey, readQueue } from './api'
import type { Plate, ReadySlice, SliceReference } from './api'
import type { SliceViewInfo, SliceViewState } from './SliceViewer'

export interface SliceOpenIntent { reference: SliceReference; plate: number }

export function useQueuePage(open: boolean, revision: number, scope: string) {
  const [after, setAfter] = useState<number[]>([0])
  const page = after.at(-1)!
  // Returning to A before B finishes must not reuse A's last page. The two
  // consumers need a fresh key even for the same cursor and slice.
  const source = JSON.stringify([scope, revision, open, page])
  const [request, setRequest] = useState({ source, sequence: 0 })
  if (source !== request.source) setRequest({ source, sequence: request.sequence + 1 })
  const key = `queue/${request.sequence}`
  const result = useResource(open ? key : undefined, signal => readQueue(page, signal))
  return { ...result, key, open, after, setAfter }
}

const sameReference = (a: SliceReference, b: SliceReference) =>
  a.sliceId === b.sliceId && a.previewId === b.previewId && a.sessionId === b.sessionId

export function useSliceWorkspace(previews: readonly Preview[], visibleTabs: readonly string[]) {
  const [jobs, setJobs] = usePreference<SliceReference[]>('slice-jobs-v1', [])
  const [tabs, setTabs] = usePreference<Record<string, SliceReference>>('slice-tabs-v1', {})
  const [states, setStates] = usePreference<Record<string, SliceViewState>>('slice-view-state-v1', {})
  const [infos, setInfos] = useState<Record<string, SliceViewInfo>>({})
  const [queue, setQueue] = useState<{ revision: number; selected?: string }>({ revision: 0 })
  const [reviews, setReviews] = useState<Record<string, number>>({})
  // In-memory intents originate only in explicit open/select handlers. Never
  // persist them with tab preferences: restoration is not a user operation.
  const pending = useRef<Record<string, SliceOpenIntent>>({})
  const [openIntents, setOpenIntents] = useState(pending.current)
  const current = useRef({ tabs, previews, visibleTabs })
  current.current = { tabs, previews, visibleTabs }
  const visibleKey = JSON.stringify(visibleTabs)
  useEffect(() => {
    const visible = new Set<string>(JSON.parse(visibleKey))
    const remaining = Object.fromEntries(Object.entries(pending.current).filter(([id]) => visible.has(id)))
    if (Object.keys(remaining).length === Object.keys(pending.current).length) return
    pending.current = remaining
    setOpenIntents(remaining)
  }, [visibleKey])
  const viewed = useCallback((id: string, intent: SliceOpenIntent, reference: SliceReference,
    archive: ReadySlice, plate: Plate, verifiedKey: string) => {
    if (pending.current[id] !== intent || !current.current.tabs[id] || !current.current.visibleTabs.includes(id) ||
        !sameReference(current.current.tabs[id], reference) || !sameReference(intent.reference, reference) ||
        plate.plate !== intent.plate || archive.receipt.job.slice_id !== reference.sliceId ||
        archive.receipt.job.approval.preview_id !== reference.previewId || pathKey(archive, plate) !== verifiedKey) return
    const preview = current.current.previews.find(item => item.id === reference.previewId && item.session_id === reference.sessionId)
    // Consume before sending. Late responses cannot touch Viewer state or cause
    // a retry after a different plate/session has been selected.
    const { [id]: consumed, ...remaining } = pending.current
    void consumed
    pending.current = remaining
    setOpenIntents(remaining)
    if (preview) void recordViewerAction(current.current.previews, preview,
      { kind: 'slice_plate_opened', preview_id: preview.id, slice_id: reference.sliceId, plate: plate.plate })
  }, [])
  const report = useCallback((id: string, info: SliceViewInfo) => {
    setInfos(infos => ({ ...infos, [id]: info }))
  }, [])

  function requestOpen(id: string, reference: SliceReference, plate: number) {
    pending.current = { ...pending.current, [id]: { reference: { ...reference }, plate } }
    setOpenIntents(pending.current)
  }

  function remember(job: SliceReference) {
    setJobs(jobs => jobs.some(item => item.sliceId === job.sliceId) ? jobs : [...jobs, job])
  }

  function registerTab(id: string, job: SliceReference, plate?: number) {
    if (job.queue) {
      // A review is a fresh read of this exact row, even when its tab is
      // already open. It never creates a conversation job or feedback POST.
      setTabs(tabs => ({ ...tabs, [id]: job }))
      setStates(states => ({ ...states, [id]: { ...states[id], plate: plate ?? 1, source: false } }))
      setReviews(all => ({ ...all, [id]: (all[id] ?? 0) + 1 }))
      return
    }
    if (tabs[id]) queueChanged()
    setTabs(tabs => tabs[id] ? tabs : { ...tabs, [id]: job })
    if (plate !== undefined) setStates(states => states[id] ? states : { ...states, [id]: { plate } })
    if (!tabs[id] || sameReference(tabs[id], job)) requestOpen(id, job, states[id]?.plate ?? plate ?? 1)
  }

  function forget(id: string) {
    const { [id]: forgotten, ...remaining } = pending.current
    void forgotten
    pending.current = remaining
    setOpenIntents(remaining)
    setTabs(tabs => Object.fromEntries(Object.entries(tabs).filter(([key]) => key !== id)))
    setInfos(infos => Object.fromEntries(Object.entries(infos).filter(([key]) => key !== id)))
    setStates(states => Object.fromEntries(Object.entries(states).filter(([key]) => key !== id)))
    setReviews(all => Object.fromEntries(Object.entries(all).filter(([key]) => key !== id)))
  }

  function selectPlate(id: string, plate: number | 'source') {
    if (tabs[id] && !tabs[id].queue && plate !== 'source') requestOpen(id, tabs[id], plate)
    setStates(states => ({ ...states, [id]: { ...states[id], source: plate === 'source',
      plate: plate === 'source' ? states[id]?.plate : plate } }))
  }

  function viewerKey(id: string) {
    if (!tabs[id]?.queue) return id
    return [id, queue.revision, reviews[id]].join('/')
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

  return { jobs, tabs, states, infos, queue, viewerKey, openIntents, viewed, report, remember, registerTab, forget, selectPlate, setMotion, changePlate, queueChanged }
}
