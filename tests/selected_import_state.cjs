#!/usr/bin/env node
// Exercise the actual TypeScript validators and HTTP code with synthetic records.
const assert = require('node:assert/strict')
const { createHash, randomUUID: uuid, webcrypto } = require('node:crypto')
const { File } = require('node:buffer')
const { readFileSync } = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const web = path.resolve(__dirname, '../web')
const ts = require(require.resolve('typescript', { paths: [web] }))
const modules = {}
let fetchImpl
const environment = vm.createContext({
  crypto: webcrypto, isSecureContext: true, AbortSignal, structuredClone, performance,
  fetch: (...args) => fetchImpl(...args), require: name => modules[name] ?? {},
})
for (const [name, extra] of [
  ['api', 'loadSession'], ['providerAccess'], ['messageFiles'], ['selectedImport'],
  ['conversation', 'trialTarget, prepare, checkedTrial, reviewedTrials, matchesPartDesignRetry'],
]) {
  const file = path.join(web, 'src/review', name + '.ts')
  const code = readFileSync(file, 'utf8') + (extra ? '\nexport { ' + extra + ' }\n' : '')
  const compiled = ts.transpileModule(code, {
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS },
  }).outputText
  environment.exports = modules['./' + name] = {}
  vm.runInContext('(function(exports){\n' + compiled + '\n})(exports)', environment, { filename: file })
}
const api = modules['./api'], access = modules['./providerAccess']
const imp = modules['./selectedImport'], chat = modules['./conversation']
const hash = value => createHash('sha256').update(value).digest('hex')
const sid = uuid(), project = uuid(), pid = uuid(), aid = uuid(), model = uuid()
const scope = { sessionId: sid, projectId: project }, version = uuid(), submission = uuid()
const file = new File(['synthetic'], 'same.FCStd')
const source = { id: sid, projectId: project, name: 'local' }
const blank = { ...source, previews: [], attempts: {}, events: [], status: {
  id: sid, model_uid: model, state: 'idle', current_attempt_id: null, current_preview_id: null,
  input_revision: 0, selected_import_available: true, selected_agent_mode: 'responses-v1', pcb_trial_available: true,
} }
let checks = 0
function check(value, hint) {
  assert.ok(value, hint)
  ++checks
}
function changed(value, name, next) {
  const copy = structuredClone(value)
  const keys = name.split('.')
  const last = keys.pop()
  keys.reduce((obj, key) => obj[key], copy)[last] = next
  return copy
}

function fixture(depth, limit, area, step) {
  const cad = { model_uid: 'local-pocket-' + uuid(), part_id: 'Body', preview_id: 'preview-' + hash('native'),
    geometry_sha256: hash('root-brep'), version: 'rect-pocket-v1' }
  const root = { kind: 'rect-pocket-v1', input_sha256: hash('synthetic'), preview_id: pid, source_commit_id: 'c'.repeat(40),
    input_revision: 1, manifest_sha256: hash('manifest'), cad_identity: cad, depth_mm: depth,
    max_depth_mm: limit, floor_area_mm2: area }
  const status = { ...blank.status, selected_import_available: false, selected_root: root, input_revision: 1,
    current_preview_id: pid, current_attempt_id: aid }
  const preview = { id: pid, session_id: sid, model_uid: model, attempt_id: aid, input_revision: 1,
    binding_status: 'bound', base_preview_id: null, source_commit_id: root.source_commit_id, cad_identity: { ...cad },
    parameters: { units: 'mm', pocket_depth_mm: depth }, geometry_refs: [{ kind: 'face', entity_id: 'Body/face-0042' }],
    snapshot: { manifest_sha256: root.manifest_sha256, artifacts: [
      { name: 'model.brep', sha256: cad.geometry_sha256, byte_length: 30, download_url: '/v1/previews/' + pid + '/artifacts/model.brep' },
    ] } }
  const selectedSource = { preview_id: pid, source: { source_commit_id: root.source_commit_id, model_uid: model, parent_commit_id: null } }
  const session = { ...blank, status, selectedSource, previews: [preview], attempts: {
    [aid]: { id: aid, state: 'completed', session_id: sid, input_revision: 1, base_preview_id: null },
  } }
  const attachment = { checked: true, annotation: { id: uuid(), reference: { ...preview.geometry_refs[0], preview_id: pid } },
    view: { point: [36.5, 23, -depth] } }
  const draft = { message: '想把选中的凹槽做得更深些', attachments: [attachment] }
  const first = chat.trialTarget(preview, project, draft, [], {}, root)
  const rid = uuid(), rid2 = uuid()
  const question = { id: 1, session_id: sid, text: draft.message, attachments: [chat.draftAttachment(attachment)],
    source_context: first.context, pcb_trial: { request_id: rid, root_message_id: 1 } }
  const state = { session_id: sid, project_id: project, message_id: 1, request_id: rid, root_message_id: 1,
    source_context: first.context, manifest_sha256: root.manifest_sha256, write_supported: false,
    status: 'awaiting_input', missing: ['operand_mm'] }
  const reply = { ...question, id: 2, text: step + ' 毫米', attachments: [], pcb_trial: { request_id: rid2, root_message_id: 1 } }
  const after = (depth * 100 + step * 100) / 100
  const child = { ...cad, preview_id: 'preview-' + hash('child'), geometry_sha256: hash('model.brep'), version: 'rect-pocket-v2' }
  const candidate = { identity: child, request_id: rid2, candidate_id: child.preview_id, manifest_sha256: hash('child-manifest'),
    parent: { identity: { ...cad }, manifest_sha256: root.manifest_sha256 }, before_mm: depth,
    after_mm: after, pocket_depth_mm: after, floor_z_mm: -after, removed_mm3: area * step,
    artifacts: ['model.glb', 'model.stl', 'model.brep', 'geometry-index.json'].map(name => ({
      name, download_url: chat.trialPath(sid, rid2) + '/artifacts/' + name, sha256: hash(name), byte_length: 80,
    })) }
  const result = { ...state, message_id: 2, request_id: rid2, status: 'preview_only', missing: [],
    confirmation_required: true, candidate }
  return { session, preview, root, draft, first, question, state, reply, result, rid, rid2 }
}

function verifyRoot({ root, session, preview, draft, first, question, state, reply, result, rid, rid2 }) {
  check(imp.boundRoot(session) === root)
  check(imp.boundRoot(session, project + '/' + imp.rootKey(root)) === root)
  check(!imp.boundRoot(session, uuid() + '/' + imp.rootKey(root)), 'foreign persisted target')
  check(!imp.boundRoot(session, project + '/' + imp.rootKey({ ...root, floor_area_mm2: 7 })), 'stale persisted target')
  check(!imp.canImport(session) && imp.livePocket(session))
  const history = changed(session, 'status.pcb_trial_available', false)
  check(imp.boundRoot(history) && !imp.livePocket(history))
  for (const [field, value] of [
    ['kind', 'unknown'], ['input_revision', 2], ['input_sha256', 'bad'], ['preview_id', root.cad_identity.preview_id],
    ['source_commit_id', 'bad'], ['manifest_sha256', 'A'.repeat(64)], ['cad_identity.part_id', 'Board'],
    ['cad_identity.model_uid', 'local-pocket-fake'], ['cad_identity.version', 'partdesign-v1'],
    ['cad_identity.preview_id', pid], ['cad_identity.geometry_sha256', 0], ['floor_area_mm2', 0],
    ['depth_mm', 1.005], ['depth_mm', true], ['depth_mm', root.max_depth_mm], ['max_depth_mm', 50],
    ['floor_area_mm2', 1.00001], ['floor_area_mm2', Infinity], ['preview_id', [pid]], ['input_sha256', [root.input_sha256]],
  ]) check(!imp.validRoot(changed(root, field, value)), field)
  for (const [field, value] of [
    ['status.selected_root', undefined], ['status.current_preview_id', uuid()], ['status.current_attempt_id', uuid()],
    ['status.input_revision', 0], ['status.selected_import_available', true], ['status.id', uuid()],
    ['selectedSource.source.model_uid', root.cad_identity.model_uid], ['selectedSource.preview_id', uuid()],
    ['selectedSource.source.source_commit_id', 'a'.repeat(40)], ['selectedSource.source.parent_commit_id', 'a'.repeat(40)],
    ['previews.0.session_id', uuid()], ['previews.0.base_preview_id', uuid()], ['previews.0.binding_status', 'legacy_unverified'],
    ['previews.0.source_commit_id', 'f'.repeat(40)], ['previews.0.input_revision', 2], ['previews.0.cad_identity.model_uid', model],
    ['previews.0.snapshot.manifest_sha256', hash('other')], ['previews.0.snapshot.artifacts.0.sha256', hash('other')],
    ['previews.0.parameters.units', 'inch'], ['previews.0.parameters.pocket_depth_mm', 15],
    ['previews.0.model_uid', root.cad_identity.model_uid], ['previews.0.snapshot.artifacts', null],
    ['previews.0.snapshot.artifacts.0.download_url', '/other'], ['attempts.' + aid + '.state', 'running'],
  ]) check(!imp.boundRoot(changed(session, field, value)), field)
  check(first.binding.face === 'Body/face-0042' && first.binding.partDesign)
  check(!chat.trialTarget(preview, project, draft, [], {}), 'UID alone')
  check(!chat.trialTarget(preview, project, { ...draft, attachments: [] }, [], {}, root), 'missing selection')
  check(!chat.trialTarget(preview, project, { ...draft, file: { checked: true } }, [], {}, root), 'mixed file')
  for (const [field, value] of [
    ['annotation.id', 'invalid'], ['annotation.reference.kind', 'edge'], ['annotation.reference.preview_id', uuid()],
    ['annotation.reference.entity_id', 'Board/face-0042'], ['view.point', [0, NaN, 0]], ['checked', false],
  ]) check(!chat.trialTarget(preview, project, changed(draft, 'attachments.0.' + field, value), [], {}, root), field)
  const pending = chat.prepare(draft, undefined, first, version)
  check(chat.matchesPartDesignRetry(pending, preview, root))
  check(!chat.matchesPartDesignRetry(pending, preview))
  check(!chat.matchesPartDesignRetry(pending, preview, changed(root, 'floor_area_mm2', 123)))
  check(!JSON.stringify(pending.payload).includes('local-pocket-') && !JSON.stringify(pending.payload).includes(root.input_sha256))
  const answer = { message: reply.text, attachments: [] }
  const trials = chat.reviewedTrials(session, project, [question], { [rid]: state })
  const next = chat.trialTarget(preview, project, answer, [question], trials, root)
  check(next && next.trial.reply_to === rid && !next.trial.origin && next.binding.root === question.id)
  check(chat.matchesPartDesignRetry(chat.prepare(answer, undefined, next, version), preview, root))
  check(!chat.trialTarget(preview, project, { ...answer, trialReply: rid }, [question, reply], trials, root))
  check(!chat.trialTarget(preview, project, answer, [question], { [rid]: { ...state, missing: ['direction'] } }, root))
  check(!chat.trialTarget(preview, uuid(), answer, [question], trials, root))
  check(chat.checkedTrial(result, project, reply, root) === result)
  const verified = (candidate, owner = session, rows = [question, reply]) =>
    chat.reviewedTrials(owner, project, rows, { [rid]: state, [rid2]: candidate })[rid2]
  check(verified(result, history) === result)
  check(!verified(result, session, [reply]))
  check(!verified(result, changed(session, 'status.input_revision', 3)))
  check(!verified(result, changed(session, 'projectId', uuid())))
  for (const [field, value] of [
    ['project_id', uuid()], ['session_id', uuid()], ['message_id', 3], ['root_message_id', 2],
    ['request_id', uuid()], ['source_context.source_commit_id', 'a'.repeat(40)],
    ['manifest_sha256', hash('other')], ['write_supported', true], ['candidate.request_id', uuid()],
    ['candidate.before_mm', 15], ['candidate.pocket_depth_mm', -1], ['candidate.floor_z_mm', 0],
    ['candidate.removed_mm3', result.candidate.removed_mm3 + 0.001], ['candidate.removed_mm3', Infinity],
    ['candidate.identity.version', 'partdesign-v2'], ['candidate.identity.model_uid', model],
    ['candidate.parent.identity.preview_id', 'preview-' + hash('wrong')], ['candidate.parent.identity.geometry_sha256', hash('other')],
    ['candidate.parent.manifest_sha256', hash('wrong')], ['candidate.identity.part_id', 'Board'],
    ['candidate.artifacts.0.download_url', '/v1/sessions/' + uuid() + '/pcb-trials/' + rid2 + '/artifacts/model.glb'],
    ['candidate.artifacts.1.download_url', chat.trialPath(sid, rid) + '/artifacts/model.stl'],
    ['candidate.artifacts.2.sha256', hash('other')], ['candidate.artifacts.3.byte_length', 0],
    ['candidate.artifacts.3.name', 'model.glb'], ['candidate.artifacts', []],
  ]) {
    const malformed = changed(result, field, value)
    assert.throws(() => chat.checkedTrial(malformed, project, reply, root), /试算回执/, field)
    check(!verified(malformed), field)
  }
  for (const after of [root.depth_mm, root.depth_mm + 1e-12, root.depth_mm + 0.001, root.max_depth_mm + 0.01, root.max_depth_mm]) {
    const candidate = { ...result.candidate, after_mm: after, pocket_depth_mm: after, floor_z_mm: -after,
      removed_mm3: root.floor_area_mm2 * (after - root.depth_mm) }
    check(Boolean(verified({ ...result, candidate })) === (after === root.max_depth_mm), 'strict depth boundary')
  }
}


async function verifyCache({ session }) {
  const requests = []
  let current = blank
  fetchImpl = async (path, options) => {
    requests.push(path)
    assert.ok(!options.method || options.method === 'GET')
    const prefix = '/v1/sessions/' + sid
    if (path === prefix + '/events?after=0') return Response.json([])
    if (path === prefix) return Response.json(current.status)
    if (path === prefix + '/previews') return Response.json(current.previews)
    if (path === '/v1/attempts/' + aid) return Response.json(current.attempts[aid])
    if (path === api.previewSourcePath(pid)) return Response.json(current.selectedSource)
    assert.fail(path)
  }
  const load = previous => api.loadSession(source, AbortSignal.timeout(5000), previous)
  const one = await load()
  check(imp.canImport(one))
  check(await load(one) === one)
  current = changed(blank, 'status.selected_import_available', false)
  const two = await load(one)
  check(two !== one && !imp.canImport(two))
  current = session
  const three = await load(two)
  check(imp.boundRoot(three))
  check(requests.filter(p => p.endsWith('/previews')).length === 2)
  check(requests.filter(p => p.endsWith('/source-version')).length === 1)
  check(await load(three) === three)
  current = changed(session, 'status.selected_root.manifest_sha256', hash('bad'))
  const four = await load(three)
  check(four !== three && !imp.boundRoot(four))
  current = changed(session, 'status.selected_root.max_depth_mm', 7)
  const five = await load(four)
  check(five !== four && imp.boundRoot(five).max_depth_mm === 7)
  current = changed(current, 'status.selected_agent_mode', undefined)
  const six = await load(five)
  check(!imp.livePocket(six) && six !== five)
  current = changed(session, 'selectedSource.source.model_uid', uuid())
  const seven = await load(six)
  check(!imp.boundRoot(seven))
  current = session
  const eight = await load(seven)
  check(eight !== seven && imp.boundRoot(eight), 'a bad source response must not be cached as verified')
}

async function verifyImport({ root }) {
  for (const [key, value] of [
    ['id', 'bad'], ['projectId', undefined], ['previews', [{}]], ['attempts', { old: {} }],
    ['status.selected_agent_mode', undefined], ['status.worker_job', {}], ['status.state', 'running'],
    ['status.pcb_trial_available', false], ['status.current_attempt_id', uuid()], ['status.input_revision', 1],
    ['status.current_preview_id', uuid()], ['status.selected_root', root],
  ]) check(!imp.canImport(changed(blank, key, value)), key)
  const single = { message: '', attachments: [], file: { native: true, id: submission, checked: true } }
  check(chat.canSend(single))
  for (const invalid of [{ message: 'edit' }, { message: ' ' }, { pending: {} }, { file: { native: true, checked: false } },
    { selectedQuestion: {} }, { importRoot: 'prior' },
    { attachments: [{}] }, { trialReply: uuid() }, { trialOrigin: {} }]) check(!chat.canSend({ ...single, ...invalid }))
  check(!chat.canSend(single, 'unavailable'))
  for (const size of [0, 1, 32768, 32769]) {
    check(!imp.importProblem(new File([new Uint8Array(size)], 'local.fCSTD')) === (size >= 1 && size <= 32768))
  }
  check(imp.importProblem(new File(['x'], 'file.FCStd.step')))
  const receipt = { submission_id: submission, session_id: sid, project_id: project, selected_root: root }
  const auth = () => access.unlock('test-only', version, scope)
  let frozen, request, reply, count = 0
  fetchImpl = async (path, options) => {
    ++count
    request = { path, ...options }
    return reply()
  }
  const submit = (ticket, args = {}) => imp.importPocket(args.scope ?? scope, args.id ?? submission,
    args.file ?? file, ticket, args.freeze ?? (value => { frozen = value; return true }))
  const rejected = async (operation, expected) => {
    await assert.rejects(operation, error => error instanceof imp.ImportError && expected.test(error.message) &&
      !error.message.includes('DO_NOT_ECHO'))
    ++checks
  }
  await rejected(submit(), /解锁/)
  access.unlock('test-only', version)
  await rejected(submit(), /解锁/)
  auth()
  await rejected(submit(undefined, { id: 'bad' }), /目标/)
  await rejected(submit(undefined, { freeze: () => false }), /变化/)
  await rejected(submit(undefined, { file: { name: 'same.FCStd', size: file.size,
    arrayBuffer: () => { auth(); return file.arrayBuffer() } } }), /变化/)
  check(count === 0)
  reply = () => { throw new Error('DO_NOT_ECHO') }
  await rejected(submit(), /未知/)
  check(count === 1 && frozen.sha256 === root.input_sha256 && frozen.submissionId === submission)
  check(JSON.stringify(Object.keys(frozen).sort()) === JSON.stringify(['projectId', 'sessionId', 'sha256', 'submissionId', 'version']))
  check(request.method === 'PUT' && request.mode === 'same-origin' && request.redirect === 'error')
  check(request.path === '/v1/sessions/' + sid + '/selected-imports/' + submission)
  check(hash(Buffer.from(request.body)) === root.input_sha256 && request.headers['X-Content-SHA256'] === root.input_sha256)
  check(request.headers['Content-Type'] === 'application/x-extension-fcstd')
  check(request.headers['x-provider-version'] === version && request.headers['x-selected-agent'] === 'responses-v1')
  check(!Object.values(request.headers).includes(file.name))
  await rejected(submit(frozen, { scope: { ...scope, projectId: uuid() } }), /目标/)
  await rejected(submit(frozen, { scope: { ...scope, sessionId: uuid() } }), /目标/)
  await rejected(submit(frozen, { id: uuid() }), /目标/)
  await rejected(submit(frozen, { file: new File(['other'], file.name) }), /摘要/)
  access.unlock('test-only', uuid(), scope)
  await rejected(submit(frozen), /已更改/)
  check(count === 1)
  auth()
  for (const [name, value] of [
    ['submission_id', uuid()], ['session_id', uuid()], ['project_id', uuid()],
    ['selected_root.input_sha256', hash('other')], ['selected_root.kind', 'unknown'],
  ]) {
    reply = () => Response.json(changed(receipt, name, value), { status: 201 })
    await rejected(submit(frozen), /不符/)
  }
  for (const [status, code, expected] of [
    [409, 'project_busy', /正忙/], [409, 'conflict', /未知/], [413, '', /大小/], [415, '', /类型/],
    [422, 'unsupported_fcstd', /不支持/], [500, '', /未知/], [400, '', /拒绝/], [403, '', /解锁/],
  ]) {
    reply = () => Response.json({ error: { code, message: 'DO_NOT_ECHO' } }, { status })
    await rejected(submit(frozen), expected)
  }
  check(!access.activeProvider(scope))
  auth()
  for (const status of [200, 201]) {
    reply = () => Response.json(receipt, { status })
    check(imp.rootKey(await submit(frozen)) === imp.rootKey(root))
  }
}

async function main() {
  const alpha = fixture(4, 11, 400, 2)
  const beta = fixture(3.25, 8, 228, 1.5)
  for (const f of [alpha, beta, fixture(0.1, 2, 1.0101, 0.01)]) verifyRoot(f)
  await verifyCache(beta)
  await verifyImport(beta)
  console.log(JSON.stringify({ passed: checks, failed: 0, kind: 'synthetic selected import state' }))
}
main().catch(error => { console.error(error); process.exitCode = 1 })
