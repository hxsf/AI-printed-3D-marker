import { request, sameIdentity } from './api'
import type { Preview } from './api'

type ViewerAction =
  | { kind: 'preview_opened'; preview_id: string }
  | { kind: 'annotation_selected'; annotation_id: string }
  | { kind: 'slice_plate_opened'; preview_id: string; slice_id: string; plate: number }

// Only explicit user operations reach this. Polling, restoration and focus must not
// report actions. Freeze the originating archive/session before the request;
// there is no retry queue that could retarget an action after a session switch.
export async function recordViewerAction(known: readonly Preview[], preview: Preview, action: ViewerAction): Promise<void> {
  try {
    const identity = preview.cad_identity
    if (!preview.id || !preview.session_id || preview.binding_status !== 'bound' ||
        !preview.snapshot || !identity ||
        !known.some(item => item.id === preview.id && item.session_id === preview.session_id &&
          item.binding_status === 'bound' && item.snapshot && item.cad_identity &&
          sameIdentity(item.cad_identity, identity))) return
    if (action.kind === 'annotation_selected' ? !action.annotation_id : action.preview_id !== preview.id) return
    if (action.kind === 'slice_plate_opened' &&
        (!action.slice_id || !Number.isInteger(action.plate) || action.plate < 1)) return
    const path = `/v1/sessions/${encodeURIComponent(preview.session_id)}/feedback-actions`
    const body = { submission_id: crypto.randomUUID(), action: { ...action } }
    await request(path, AbortSignal.timeout(5_000), body)
  } catch {
    // Best effort: quota, transport and identity failures never block the user
    // operation. A timed-out request may already be stored; do not retry it.
  }
}
