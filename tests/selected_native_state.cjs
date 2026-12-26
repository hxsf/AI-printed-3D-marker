#!/usr/bin/env node
// The real TypeScript review/transfer logic. HTTP, Blob sink and records are synthetic.
const assert = require('node:assert/strict')
const { createHash, randomUUID: uuid, webcrypto } = require('node:crypto')
const { readFileSync } = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const web = path.resolve(__dirname, '../web')
const ts = require(require.resolve('typescript', { paths: [web] }))

const loaded = {}, clicks = [], revoked = [], blobs = []
let transport, checks = 0
const env = vm.createContext({
  crypto: webcrypto, isSecureContext: true, AbortSignal, AbortController, structuredClone, performance, Blob,
  location: { protocol: 'http:', hostname: '127.0.0.1' },
  fetch: (...args) => transport(...args), require: name => loaded[name] ?? {},
  URL: {
    createObjectURL(blob) { blobs.push(blob); return 'blob:test-' + blobs.length },
    revokeObjectURL(url) { revoked.push(url) },
  },
  document: { createElement(name) {
    assert.equal(name, 'a')
    return { click() { clicks.push([this.href, this.download]) } }
  } },
  window: { setTimeout(callback, delay) { assert.ok(delay <= 1000); callback() } },
})
for (const [name, extra] of [
  ['api', 'loadSession'], ['providerAccess'], ['messageFiles'], ['selectedImport'], ['nativeDownload'],
  ['conversation', 'checkedTrial, reviewedTrials'],
]) {
  const file = path.join(web, 'src/review', name + '.ts')
  const code = readFileSync(file, 'utf8') + (extra ? '\nexport { ' + extra + ' }\n' : '')
  const compiled = ts.transpileModule(code, {
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS },
  }).outputText
  env.exports = loaded['./' + name] = {}
  vm.runInContext('(function(exports){\n' + compiled + '\n})(exports)', env, { filename: file })
}

const api = loaded['./api'], access = loaded['./providerAccess'], chat = loaded['./conversation']
const imp = loaded['./selectedImport'], native = loaded['./nativeDownload']
const hash = x => createHash('sha256').update(x).digest('hex')
const sid = uuid(), project = uuid(), pid = uuid(), aid = uuid(), model = uuid(), rid = uuid()
const scope = { projectId: project, sessionId: sid }, token = 'synthetic local retrieval'
const submission = uuid(), data = Buffer.from('test candidate bytes')
const parent = { model_uid: 'local-pocket-' + uuid(), part_id: 'Body', version: 'rect-pocket-v1',
  preview_id: 'preview-' + hash('root'), geometry_sha256: hash('root brep') }
const root = { kind: parent.version, input_sha256: hash('input'), preview_id: pid, source_commit_id: 'c'.repeat(40),
  input_revision: 1, manifest_sha256: hash('root manifest'), cad_identity: parent, depth_mm: 4,
  max_depth_mm: 11, floor_area_mm2: 400 }
const session = {
  id: sid, projectId: project, name: 'synthetic',
  status: { id: sid, model_uid: model, state: 'idle', input_revision: 1, current_preview_id: pid,
    current_attempt_id: aid, selected_root: root, pcb_trial_history_available: true, selected_native_available: true },
  events: [], attempts: { [aid]: { id: aid, session_id: sid, input_revision: 1, base_preview_id: null, state: 'completed' } },
  selectedSource: { preview_id: pid, source: { model_uid: model, source_commit_id: root.source_commit_id, parent_commit_id: null } },
  previews: [{ id: pid, session_id: sid, model_uid: model, attempt_id: aid, binding_status: 'bound', base_preview_id: null,
    input_revision: 1, source_commit_id: root.source_commit_id, cad_identity: parent,
    parameters: { units: 'mm', pocket_depth_mm: 4 }, geometry_refs: [{ kind: 'face', entity_id: 'Body/face-0021' }],
    snapshot: { manifest_sha256: root.manifest_sha256, artifacts: ['model.brep', 'model.FCStd'].map(name => ({
      name, byte_length: 20, sha256: name === 'model.brep' ? parent.geometry_sha256 : hash('root native'),
      download_url: '/v1/previews/' + pid + '/artifacts/' + name,
    })) } }],
}
const target = native.nativeTarget(session)
const child = { ...parent, preview_id: 'preview-' + hash('child'), version: 'rect-pocket-v2', geometry_sha256: hash('model.brep') }
const candidate = {
  request_id: rid, candidate_id: child.preview_id, manifest_sha256: hash('child manifest'), identity: child,
  parent: { identity: parent, manifest_sha256: root.manifest_sha256 },
  before_mm: 4, after_mm: 6, pocket_depth_mm: 6, floor_z_mm: -6, removed_mm3: 800,
  artifacts: ['model.glb', 'model.stl', 'model.brep', 'geometry-index.json'].map(name => ({
    name, byte_length: 15, sha256: hash(name), download_url: chat.trialPath(sid, rid) + '/artifacts/' + name,
  })),
  native_file: { name: 'model.FCStd', media_type: 'application/octet-stream', byte_length: data.length, sha256: hash(data) },
}
const context = { base_preview_id: pid, source_commit_id: root.source_commit_id, expected_input_revision: 1 }
const annotation = { id: uuid(), reference: { ...session.previews[0].geometry_refs[0], preview_id: pid } }
const message = { session_id: sid, id: 1, source_context: context, pcb_trial: { request_id: rid, root_message_id: 1 },
  attachments: [{ id: annotation.id, preview_id: pid, source: { kind: 'annotation', annotation, view: { point: [23.5, 16, -4] } } }] }
const state = { ...message.pcb_trial, project_id: project, session_id: sid, message_id: 1,
  manifest_sha256: root.manifest_sha256, source_context: context, status: 'preview_only',
  confirmation_required: true, write_supported: false, candidate }
const receipt = { status: 'confirmed', confirmation_id: uuid(), submission_id: submission, session_id: sid, project_id: project,
  request_id: rid, candidate_id: child.preview_id, manifest_sha256: candidate.manifest_sha256, write_supported: false }
const headers = {
  'Content-Type': 'application/octet-stream', 'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
  'Content-Disposition': 'attachment; filename="candidate-' + rid + '.FCStd"', ETag: '"' + hash(data) + '"',
}
function ok(value, label) {
  assert.ok(value, label)
  ++checks
}
async function denied(operation, label) {
  const before = blobs.length
  await assert.rejects(async () => operation(), undefined, label)
  ok(blobs.length === before && clicks.length === before, label)
}
function change(value, key, next) {
  const copy = structuredClone(value)
  const fields = key.split('.')
  const last = fields.pop()
  fields.reduce((object, field) => object[field], copy)[last] = next
  return copy
}

async function verifyBindings() {
  ok(target && target.root === root && target.rootSha === hash('root native'))
  ok(!imp.livePocket(session) && !imp.canImport(session))
  ok(!native.nativeTarget(session, 'wrong root pin'))
  const duplicate = structuredClone(session)
  duplicate.previews[0].snapshot.artifacts.push(duplicate.previews[0].snapshot.artifacts[1])
  ok(!native.nativeTarget(duplicate), 'ambiguous root archive')
  for (const [field, value] of [
    ['status.selected_native_available', undefined], ['status.selected_native_available', 'true'],
    ['status.pcb_trial_history_available', false], ['status.current_preview_id', uuid()], ['status.state', 'running'],
    ['status.input_revision', 2], ['status.worker_job', {}], ['selectedSource.source.model_uid', parent.model_uid],
    ['previews.0.source_commit_id', 'a'.repeat(40)], ['previews.0.snapshot.manifest_sha256', hash('wrong')],
    ['previews.0.snapshot.artifacts.1.sha256', 'bad'], ['previews.0.session_id', uuid()],
  ]) ok(!native.nativeTarget(change(session, field, value)), field)
  env.location.hostname = 'not-local.invalid'
  ok(!native.nativeTarget(session))
  env.location.hostname = 'localhost'

  const review = s => chat.reviewedTrials(session, project, [message], { [rid]: chat.checkedTrial(s, project, message, root) })[rid]
  ok(review(state) === state)
  const noFile = change(state, 'candidate.native_file', undefined)
  ok(review(noFile) === noFile && !native.nativeFile(target, noFile.candidate))
  ok(native.nativeFile(target, candidate) === candidate.native_file)
  for (const [field, value] of [
    ['native_file', null], ['native_file', []],
    ['native_file.name', 'other.FCStd'], ['native_file.name', '../model.FCStd'], ['native_file.media_type', 'text/html'],
    ['native_file.sha256', root.input_sha256], ['native_file.sha256', target.rootSha], ['native_file.sha256', 'A'.repeat(64)],
    ['native_file.sha256', [hash(data)]], ['native_file.byte_length', 0], ['native_file.byte_length', 32769],
    ['native_file.byte_length', 1.5], ['native_file.byte_length', '20'], ['native_file.download_url', '/root'],
    ['native_file.path', 'arbitrary'], ['native_file.token', token], ['request_id', '../other'],
    ['candidate_id', parent.preview_id], ['parent.identity.preview_id', child.preview_id],
    ['identity.version', 'partdesign-v2'], ['parent.manifest_sha256', hash('other')], ['manifest_sha256', root.manifest_sha256],
    ['before_mm', 3.25], ['removed_mm3', 801],
  ]) {
    const bad = change(candidate, field, value)
    ok(!native.nativeFile(target, bad), field)
    if (field.startsWith('native_file.')) ok(review({ ...state, candidate: bad })?.candidate === bad, 'four assets remain')
  }
  const extra = structuredClone(state)
  extra.candidate.artifacts.push(candidate.native_file)
  assert.throws(() => review(extra))
  const saved = { ...state, confirmation_required: false, confirmation: receipt }
  ok(review(saved)?.confirmation === receipt)
  for (const field of ['session_id', 'request_id', 'candidate_id', 'project_id', 'manifest_sha256']) {
    assert.throws(() => review(change(saved, 'confirmation.' + field, uuid())))
  }
  let current = change(session, 'status.selected_native_available', false)
  transport = async route => {
    if (route.endsWith('/events?after=0')) return Response.json([])
    if (route.endsWith('/source-version')) return Response.json(session.selectedSource)
    if (route.endsWith('/attempts/' + aid)) return Response.json(session.attempts[aid])
    assert.equal(route, '/v1/sessions/' + sid)
    return Response.json(current.status)
  }
  const off = await api.loadSession({ id: sid, projectId: project }, AbortSignal.timeout(2000), session)
  ok(off !== session && !native.nativeTarget(off))
  current = session
  const on = await api.loadSession({ id: sid, projectId: project }, AbortSignal.timeout(2000), off)
  ok(on !== off && native.nativeTarget(on))
}

async function verifyActions() {
  const requests = []
  const make = (controller = new AbortController(), dest = target) =>
    native.nativeAction(dest, access.nativeAccess(), controller.signal)
  const confirm = (action, body = candidate) => chat.confirmTrial(sid, project, body, submission, action)
  const save = (saved = receipt, action = make(), body = candidate) => chat.downloadNative(action, body, saved)
  const answer = () => new Response(data, { headers })
  let respond = () => Response.json(receipt, { status: 201 })
  transport = async (url, options) => {
    assert.equal(options.method, 'POST')
    assert.equal(options.mode, 'same-origin')
    assert.equal(options.cache, 'no-store')
    assert.equal(options.redirect, 'error')
    assert.equal(options.signal.aborted, false)
    assert.ok(options.body.length <= 2048)
    assert.deepEqual({ ...options.headers }, { 'Content-Type': 'application/json', 'X-Workbench-Access': token })
    requests.push([url, JSON.parse(options.body)])
    return respond()
  }
  await denied(() => confirm(), 'no fallback to the ordinary route')
  for (const wrong of [{ ...scope, sessionId: uuid() }, { ...scope, projectId: uuid() }]) {
    access.unlockNative(wrong, token)
    await denied(() => confirm(make()), 'foreign local grant')
    await denied(() => save(), 'foreign local grant')
  }
  access.unlockNative(scope, token)
  ok(!access.activeProvider() && !access.activeProvider(scope), 'history does not enable an agent')
  env.location.hostname = 'other.invalid'
  await denied(() => save(), 'origin changed')
  env.location.hostname = '127.0.0.1'
  await denied(() => confirm(make(), { ...candidate, native_file: undefined }), 'four-asset confirmation')
  await denied(() => save(receipt, make(), { ...candidate, native_file: undefined }), 'no archive')
  await denied(() => chat.confirmTrial(uuid(), project, candidate, submission, make()), 'wrong session')
  await denied(() => save(null), 'not confirmed')
  const mismatches = [
    ['status', 'queued'], ['write_supported', true], ['selected', false], ['confirmation_id', submission],
    ['confirmation_id', [uuid()]], ['confirmation_id', 'invalid'], ['submission_id', 'invalid'],
    ['request_id', uuid()], ['project_id', uuid()], ['session_id', uuid()], ['candidate_id', parent.preview_id],
    ['manifest_sha256', root.manifest_sha256],
  ]
  for (const [key, value] of mismatches) await denied(() => save(change(receipt, key, value)), key)
  ok(requests.length === 0, 'rejected before network')
  const confirmed = await confirm(make())
  assert.deepEqual(confirmed, receipt)
  respond = () => Response.json(receipt, { status: 200 })
  assert.deepEqual(await confirm(make()), confirmed)
  const prefix = chat.trialPath(sid, rid)
  const common = { project_id: project, candidate_id: child.preview_id, manifest_sha256: candidate.manifest_sha256 }
  assert.deepEqual(requests, Array(2).fill([prefix + '/confirm', { ...common, submission_id: submission }]))
  ok(!clicks.length && !blobs.length, 'confirmation never saves a file')
  for (const [key, value] of [...mismatches, ['submission_id', uuid()]]) {
    respond = () => Response.json(change(receipt, key, value))
    await denied(() => confirm(make()), key)
  }
  respond = () => new Response(JSON.stringify(receipt), { headers: { 'Content-Type': 'text/html' } })
  await denied(() => confirm(make()), 'wrong confirmation media type')

  respond = answer
  await save(confirmed)
  assert.deepEqual(requests.at(-1), [prefix + '/native-download', {
    ...common, confirmation_id: receipt.confirmation_id, native_sha256: hash(data),
  }])
  assert.deepEqual(clicks, [['blob:test-1', 'candidate-' + rid + '.FCStd']])
  assert.deepEqual(revoked, ['blob:test-1'])
  assert.deepEqual(Buffer.from(await blobs[0].arrayBuffer()), data)
  ok(blobs[0].type === headers['Content-Type'])

  for (const [key, value] of [
    ['Content-Type', 'text/html'], ['Cache-Control', 'public'], ['X-Content-Type-Options', ''],
    ['Content-Disposition', 'attachment; filename="model.FCStd"'], ['Content-Length', '0'],
    ['ETag', hash(data)], ['ETag', 'W/' + headers.ETag], ['ETag', '"' + hash('foreign') + '"'],
  ]) {
    respond = () => new Response(data, { headers: { ...headers, [key]: value } })
    await denied(() => save(), key)
  }
  for (const payload of [null, Buffer.alloc(data.length), data.slice(1), Buffer.concat([data, data])]) {
    respond = () => new Response(payload, { headers })
    await denied(() => save(), 'missing, replaced, short or oversized body')
  }
  let cancelled = false
  respond = () => new Response(new ReadableStream({
    start(stream) { stream.enqueue(data); stream.enqueue(data) },
    cancel() { cancelled = true },
  }), { headers })
  await denied(() => save(), 'overrun without Content-Length')
  ok(cancelled, 'stop reading an oversized stream')
  for (const status of [201, 206, 302, 404, 409, 500]) {
    respond = () => new Response(data, { status, headers })
    await denied(() => save(), String(status))
  }
  respond = () => Object.defineProperty(answer(), 'redirected', { value: true })
  await denied(() => save(), 'unexpected redirect')

  let release
  respond = () => new Promise(resolve => { release = resolve })
  const controller = new AbortController()
  const old = save(confirmed, make(controller))
  controller.abort()
  release(answer())
  await denied(() => old, 'different row')
  const mutated = structuredClone(candidate)
  const changed = save(confirmed, make(), mutated)
  const stray = Buffer.alloc(data.length)
  mutated.native_file.sha256 = hash(stray)
  release(new Response(stray, { headers: { ...headers, ETag: '"' + hash(stray) + '"' } }))
  await denied(() => changed, 'the original register digest is frozen before fetch')
  const grant = access.nativeAccess()
  const previous = save()
  access.unlockNative(scope, token)
  release(new Response(null, { status: 403 }))
  await denied(() => previous, 'expired access')
  access.revokeNative(grant)
  ok(grant.signal.aborted && !!access.nativeAccess(), 'no stale revocation')
  respond = () => new Response(null, { status: 403 })
  await denied(() => save(), 'wrong local access')
  ok(!access.nativeAccess() && !access.activeProvider(scope))
}

async function main() {
  await verifyBindings()
  await verifyActions()
  console.log(JSON.stringify({ checks, verified_saves: clicks.length, revoked: revoked.length }))
}
main().catch(error => {
  console.error(error)
  process.exitCode = 1
})
