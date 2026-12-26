import { useEffect, useRef, useState } from 'react'
import { Download } from 'lucide-react'
import { archiveContextAvailable, archiveContextMessage, assetUrl, loadVerifiedArtifact, sameIdentity } from './api'
import type { Preview, SessionReview } from './api'
import { saveStep } from './messageFiles'

// A finished Worker archive is distinct from an uploaded STEP attachment,
// a frozen import or a private trial candidate. Never derive a file from the
// active tab or from the session's newest version.
function stepTarget(session: SessionReview | undefined, preview: Preview, managedParent?: Preview | null) {
  const build = session?.attempts[preview.attempt_id]
  const identity = preview.cad_identity
  const snapshot = preview.snapshot
  if (!session || !snapshot || !identity || preview.binding_status !== 'bound' ||
      !preview.source_commit_id || preview.session_id !== session.id || !preview.model_uid ||
      preview.model_uid !== session.status.model_uid ||
      !build || build.id !== preview.attempt_id || build.session_id !== session.id ||
      build.state !== 'completed' ||
      build.input_revision !== preview.input_revision || build.base_preview_id !== preview.base_preview_id) return
  const parent = preview.base_preview_id === null ? null : session.previews.find(p =>
    p.id === preview.base_preview_id && p.session_id === session.id && p.binding_status === 'bound' &&
    p.cad_identity?.model_uid === identity.model_uid && p.input_revision < preview.input_revision)
  if (parent === undefined) return
  // Imported CAD has its own model ID. Bind it to the selected CAD parent
  // and compare workbench model IDs separately, within the same session.
  // Explicit null comes only from a message bound to an accepted managed root.
  if (managedParent === null) {
    if (parent !== null || identity.model_uid !== preview.model_uid || identity.part_id !== 'model') return
  } else if (managedParent) {
    if (!parent || parent.id !== managedParent.id || parent.model_uid !== preview.model_uid ||
        parent.source_commit_id !== managedParent.source_commit_id ||
        parent.cad_identity?.part_id !== identity.part_id) return
  } else if (build.worker_job?.phase !== 'completed' || identity.model_uid !== preview.model_uid) return
  const unique = (name: string) => {
    const found = snapshot.artifacts.filter(a => a.name === name)
    if (found.length === 1 && assetUrl(preview, name) && /^[0-9a-f]{64}$/.test(found[0].sha256) &&
        Number.isSafeInteger(found[0].byte_length) && found[0].byte_length > 0) return found[0]
  }
  const step = unique('model.step')
  const manifest = unique('manifest.json')
  if (!step || !manifest || manifest.sha256 !== snapshot.manifest_sha256 ||
      unique('model.brep')?.sha256 !== identity.geometry_sha256) return
  return { identity, step, parentId: parent?.cad_identity?.preview_id ?? null }
}

export function StepDownload({ session, preview, managedParent }: { session?: SessionReview; preview: Preview; managedParent?: Preview | null }) {
  const target = stepTarget(session, preview, managedParent)
  const active = useRef<AbortController | null>(null)
  const [state, setState] = useState<'ready' | 'checking' | 'saved' | 'error'>('ready')
  useEffect(() => () => { active.current?.abort() }, [preview.id, preview.snapshot?.manifest_sha256])
  if (!target) return null
  const { identity, step, parentId } = target

  async function download() {
    if (active.current) return
    const controller = new AbortController()
    active.current = controller
    const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(30_000)])
    setState('checking')
    try {
      const bytes = await loadVerifiedArtifact(preview, 'manifest.json', signal)
      const manifest = JSON.parse(new TextDecoder().decode(bytes))
      const listed = manifest.artifacts?.['model.step']
      // The manifest names its parent by CAD identity. The download endpoint
      // and filename use the immutable API archive ID instead.
      if (manifest.schema !== 'cad-sample-snapshot/v1' || !manifest.identity ||
          !sameIdentity(manifest.identity, identity) || manifest.base_preview_id !== parentId ||
          manifest.units?.CAD !== 'mm' || listed?.sha256 !== step.sha256 ||
          listed.bytes !== step.byte_length || manifest.artifacts['model.brep']?.sha256 !== identity.geometry_sha256) {
        throw new Error('STEP 与所选修订不匹配')
      }
      const model = await loadVerifiedArtifact(preview, 'model.step', signal)
      signal.throwIfAborted()
      saveStep(model, `CAD-r${preview.input_revision}-${preview.id}.step`)
      setState('saved')
    } catch {
      if (!controller.signal.aborted) setState('error')
    } finally {
      if (active.current === controller) active.current = null
    }
  }

  return <div className="step-download">
    <button type="button" className="sample-section-button" onClick={download} disabled={state === 'checking'}>
      <Download size={14}/>{state === 'checking' ? '正在核对归档…' : `下载修订 ${preview.input_revision} 的 STEP`}
    </button>
    {state === 'error'
      ? <small role="alert" className="error-text">{archiveContextAvailable()
        ? '无法核对该版 STEP，未下载。请刷新后重试。' : archiveContextMessage}</small>
      : <small>{state === 'saved' ? '在 FreeCAD 中选择「文件 → 打开」。STEP 只含实体，不含参数历史。' : '可用 FreeCAD 打开'}</small>}
  </div>
}
