import { useEffect, useRef, useState } from 'react'
import { GitCompare, X } from 'lucide-react'
import { IconButton, ViewportMessage } from '../workbench/controls'
import { Viewer } from '../workbench/Editors'
import type { Preview, SessionSource } from './api'
import { ModelViewport } from './ModelViewport'
import { readCopyPair } from './projectDirectory'
import { useResource } from './useResource'

interface Props { session: SessionSource; root: Preview; theme: string }

export function SourceCopyReview(props: Props) {
  const [open, setOpen] = useState(false)
  return <>
    <button className="review-action" type="button" onClick={() => setOpen(true)}>
      <GitCompare size={14}/>只读对照来源与副本
    </button>
    {open && <CopyDialog {...props} close={() => setOpen(false)}/>}
  </>
}

// Both views are local to this dialog. Neither enters the editable tab list,
// the session's model catalogue, the ordinary message target or the diff API.
function CopyDialog({ session, root, theme, close }: Props & { close: () => void }) {
  const dialog = useRef<HTMLDialogElement>(null)
  const pair = useResource(JSON.stringify([session.id, session.sourceCopy, root.id, root.snapshot?.manifest_sha256]),
    signal => readCopyPair(session, root, signal))
  useEffect(() => {
    const node = dialog.current!
    node.showModal()
    return () => node.close()
  }, [])

  return <dialog className="directory-dialog" ref={dialog} aria-label="只读对照来源与副本"
    style={{ width: 'min(94vw, 1440px)' }} onKeyDown={e => e.stopPropagation()}
    onCancel={e => { e.preventDefault(); close() }}>
    <section className="frozen-start" style={{ height: '80vh' }}>
      <header><strong>来源与副本 · 只读</strong>
        <IconButton label="关闭副本对照" onClick={close}><X size={16}/></IconButton>
      </header>
      <Viewer>
        {pair.data ? <div className="paired-sections">
          {pair.data.map(({ role, name, preview }) =>
            <section key={preview.id} aria-label={role} data-preview-id={preview.id}>
              <header><strong>{role} · {name}</strong>
                <span title={preview.id}>修订 {preview.input_revision} · {preview.id.slice(0, 8)}</span>
                <span title={preview.source_commit_id}>提交 {preview.source_commit_id?.slice(0, 10)}</span>
              </header>
              <ModelViewport preview={preview} theme={theme} selection={null} tool={{ mode: 'move', motion: 'auto' }}/>
            </section>)}
        </div> : <ViewportMessage title={pair.error ? '无法打开副本对照' : '正在核对来源与副本…'}
          detail={pair.error} action={pair.error ? pair.retry : undefined}/>}
      </Viewer>
    </section>
  </dialog>
}
