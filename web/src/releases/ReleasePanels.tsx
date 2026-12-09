import { useRef, useState } from 'react'
import type { FormEvent } from 'react'
import { previewSourcePath } from '../review/api'
import { useResource } from '../review/useResource'
import type { ReadySlice, SliceReference } from '../slice/api'
import { downloadRelease, publishRelease, readReleases, releaseError } from './api'
import type { LocalRelease } from './api'

function ReleaseDownload({ release }: { release: LocalRelease }) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string>()
  const pending = useRef(false)

  async function download() {
    if (pending.current) return
    pending.current = true
    setBusy(true)
    setError(undefined)
    try {
      await downloadRelease(release)
    } catch (error) {
      setError(releaseError(error))
    } finally {
      setBusy(false)
      pending.current = false
    }
  }

  return <>
    <button type="button" className="slice-secondary" disabled={busy}
      onClick={() => { void download() }}>{busy ? '正在校验 3MF…' : '下载发布的 3MF'}</button>
    {error && <p role="alert" className="error-text">{error}</p>}
  </>
}

export function ReleasePublisher({ reference, slice, confirmation, verified, published, sourceCommitId }: {
  reference: SliceReference; slice: ReadySlice; confirmation: NonNullable<ReadySlice['confirmation']>
  verified: boolean; published: () => void; sourceCommitId?: string
}) {
  const [version, setVersion] = useState('')
  const [release, setRelease] = useState<LocalRelease>()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string>()
  const pending = useRef(false)

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!verified || !sourceCommitId || pending.current || !version.trim()) return
    pending.current = true
    setBusy(true)
    setError(undefined)
    try {
      setRelease(await publishRelease(reference, slice, confirmation, version.trim(), sourceCommitId))
      published()
    } catch (error) {
      setError(releaseError(error))
    } finally {
      setBusy(false)
      pending.current = false
    }
  }

  return <details className="slice-start">
    <summary>正式发布</summary>
    {sourceCommitId ? <form onSubmit={event => { void submit(event) }}>
      <small title={reference.previewId}>{reference.label} · {reference.previewId.slice(0, 8)}</small>
      <small title={sourceCommitId}>源 Commit ID {sourceCommitId.slice(0, 12)}</small>
      <label>语义版本
        <input value={version} placeholder="1.0.0" maxLength={128} required disabled={busy}
          onChange={event => setVersion(event.target.value)}/>
      </label>
      <button type="submit" className="slice-secondary" disabled={!verified || busy || !version.trim()}>
        {busy ? '正在发布…' : '发布本地 3MF'}
      </button>
      {error && <p role="alert" className="error-text">{error}</p>}
    </form> : <p>源 Commit ID 未记录。请重建候选并确认新切片后发布。</p>}
    {release && <div className="release-published">
      <p role="status">已发布 {release.semver} · 源 Commit ID <code>{release.binding.source_commit_id}</code></p>
      <ReleaseDownload key={release.id} release={release}/>
    </div>}
  </details>
}

export function ReleaseHistory({ revision, namePreview }: {
  revision: number; namePreview: (previewId: string) => string | undefined
}) {
  const [pages, setPages] = useState<(number | undefined)[]>([undefined])
  const before = pages.at(-1)
  const releases = useResource(`releases/${before ?? 'first'}`, signal => readReleases(before, signal), revision)

  return <section className="release-history" aria-label="正式发布">
    <strong>正式发布</strong>
    {releases.error ? <p role="alert" className="error-text">{releases.error}
      <button type="button" onClick={releases.retry}>重试</button></p>
      : !releases.data ? <p role="status">正在读取发布记录…</p>
      : !releases.data.items.length ? <p>暂无正式发布</p>
      : <ul className="queue-items">{releases.data.items.map(release => <li key={release.id} data-release-id={release.id}>
        <strong>{release.semver}</strong>
        <small title={release.preview_id}>
          {namePreview(release.preview_id) ?? release.binding.cad_identity.version} · 预览 {release.preview_id.slice(0, 8)}
        </small>
        <small title={release.binding.source_commit_id ?? undefined}>
          源 Commit ID {release.binding.source_commit_id?.slice(0, 12) ?? '未记录'}
        </small>
        <details>
          <summary>发布来源与摘要</summary>
          <dl>
            <dt>会话</dt><dd><a href={`/?session=${encodeURIComponent(release.binding.session_id)}`}>打开来源会话</a></dd>
            <dt>预览 ID</dt><dd>{release.preview_id}</dd>
            <dt>源 Commit ID</dt><dd>{release.binding.source_commit_id ?? '未记录'}</dd>
            <dt>切片确认</dt><dd>{release.confirmation_id}</dd>
            <dt>源码 SHA-256</dt><dd>{release.binding.source_bundle_sha256}</dd>
            <dt>BREP SHA-256</dt><dd>{release.binding.cad_identity.geometry_sha256}</dd>
            <dt>3MF SHA-256</dt><dd>{release.binding.model_3mf.sha256}</dd>
          </dl>
          {release.binding.source_commit_id && <a href={previewSourcePath(release.preview_id)}
            target="_blank" rel="noreferrer">查看源码清单</a>}
        </details>
        <ReleaseDownload release={release}/>
      </li>)}</ul>}
    <div className="queue-pages">
      {pages.length > 1 && <button type="button" onClick={() => setPages(value => value.slice(0, -1))}>上一页发布</button>}
      {releases.data?.next_before != null && <button type="button" onClick={() => {
        const next = releases.data?.next_before
        if (next != null) setPages(value => [...value, next])
      }}>下一页发布</button>}
    </div>
  </section>
}
