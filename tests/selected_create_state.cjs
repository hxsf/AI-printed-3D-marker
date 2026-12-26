#!/usr/bin/env node
// Evaluate the actual TS submission, history, session loader and snapshot reader.
const assert = require('node:assert/strict')
const { createHash, randomUUID: uid, webcrypto } = require('node:crypto')
const { readFileSync } = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const web = path.resolve(__dirname, '../web')
const ts = require(require.resolve('typescript', { paths: [web] }))
const modules = {}
let fetchImpl, checks = 0
const ctx = vm.createContext({
  crypto: webcrypto, TextEncoder, isSecureContext: true, performance, AbortSignal, AbortController,
  fetch: (...args) => fetchImpl(...args), require: name => modules[name] ?? {},
})
for (const [name, extra] of [
  ['api', 'loadSession'], ['providerAccess'], ['selectedImport'], ['messageFiles'],
  ['nativeDownload'], ['pocketCreate'], ['conversation', 'checkedReceipt, readHistory'],
]) {
  const file = path.join(web, 'src/review', name + '.ts')
  const source = readFileSync(file, 'utf8') + (extra ? '\nexport { ' + extra + ' }\n' : '')
  const code = ts.transpileModule(source, {
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS },
  }).outputText
  ctx.exports = modules['./' + name] = {}
  vm.runInContext('(function(exports){\n' + code + '\n})(exports)', ctx, { filename: file })
}
const api = modules['./api'], access = modules['./providerAccess'], rootApi = modules['./selectedImport']
const create = modules['./pocketCreate'], chat = modules['./conversation'], native = modules['./nativeDownload']
const hash = data => createHash('sha256').update(data).digest('hex')
const plain = value => JSON.parse(JSON.stringify(value))
function check(value, hint) { assert.ok(value, hint); ++checks }
function change(original, key, value) {
  const copy = plain(original), keys = key.split('.'), last = keys.pop()
  keys.reduce((obj, name) => obj[name], copy)[last] = value
  return copy
}
const sid = uid(), pid = uid(), project = uid(), model = uid(), aid = uid(), version = uid()
const scope = { sessionId: sid, projectId: project }, token = 'local-only-test-credential'
const source = { id: sid, projectId: project, name: 'blank' }
const baseline = { base_preview_id: null, source_commit_id: null, expected_input_revision: 0 }
const blank = { ...source, previews: [], attempts: {}, events: [], status: { id: sid, state: 'idle', model_uid: model,
  current_preview_id: null, current_attempt_id: null, input_revision: 0, selected_create_available: true,
  selected_agent_mode: 'responses-v1', pcb_trial_available: true } }
const ask = uid(), ready = uid(), digest = hash('root file')
const cad = { model_uid: 'local-pocket-' + ready, preview_id: 'preview-' + hash('mesh'),
  version: 'rect-pocket-v1', part_id: 'Body', geometry_sha256: hash('brep') }
const root = { kind: cad.version, cad_identity: cad, input_sha256: hash('dimensions'), preview_id: pid,
  manifest_sha256: hash('root manifest'), source_commit_id: 'b'.repeat(40), input_revision: 1,
  depth_mm: 4, max_depth_mm: 12, floor_area_mm2: 468 }
const asset = '/v1/previews/' + pid + '/artifacts/'
const file = { name: 'model.FCStd', byte_length: 9, sha256: digest, download_url: asset + 'model.FCStd' }
const preview = { id: pid, session_id: sid, model_uid: model, attempt_id: aid, input_revision: 1,
  source_commit_id: root.source_commit_id, binding_status: 'bound', base_preview_id: null, cad_identity: cad,
  parameters: { units: 'mm', pocket_depth_mm: 4 }, snapshot: { manifest_sha256: root.manifest_sha256, artifacts: [
    { name: 'model.brep', sha256: cad.geometry_sha256, download_url: asset + 'model.brep' }, file,
  ] } }
const built = { ...blank, previews: [preview], status: { ...blank.status, input_revision: 1, current_preview_id: pid,
  current_attempt_id: aid, selected_create_available: undefined, selected_root: root, selected_native_available: true,
  selected_pocket_continuation: 'live-v1' }, selectedSource: { preview_id: pid, source: {
    source_commit_id: root.source_commit_id, model_uid: model, parent_commit_id: null } },
  attempts: { [aid]: { id: aid, session_id: sid, base_preview_id: null, input_revision: 1, state: 'completed' } } }
const draft = { message: '  做一块顶面居中带矩形盲槽的板。 ', textVersion: uid(), attachments: [], create: scope }
const plan = (value = draft, messages = [], session = blank) => create.prepareCreation(session, project, true, messages, value)
const row = (body, id, dispatch) => ({ id, session_id: sid, submission_id: body.submission_id, role: 'user', text: body.text,
  attachments: [], source_context: baseline, source_dispatch: { status: 'pocket_create', project_id: project, ...dispatch } })
const inspect = (messages, session = blank) => create.creationHistory(session, messages)
const authorize = (v = version) => { access.unlock(token, v, scope); access.unlockNative(scope, token) }

function gates() {
  check(rootApi.canCreate(blank) && !rootApi.canImport(blank))
  const importing = change(blank, 'status.selected_create_available', undefined)
  importing.status.selected_import_available = true
  check(!rootApi.canCreate(importing) && rootApi.canImport(importing))
  check(!rootApi.canImport(change(blank, 'status.selected_import_available', true)))
  check(plan().error)
  access.unlock(token, version)
  access.unlockNative(scope, token)
  check(plan().error)
  access.unlock(token, version, scope)
  for (const key of ['sessionId', 'projectId']) {
    access.unlockNative(change(scope, key, uid()), token)
    check(plan().error)
  }
  access.unlockNative(scope, 'different')
  check(plan().error)
  authorize()
  check(!access.activeProvider())
  check(create.prepareCreation(blank, project, false, [], draft).error)
  check(create.prepareCreation(blank, uid(), true, [], draft).error)
  for (const [key, value] of [
    ['status.selected_create_available', undefined], ['status.selected_create_available', 'true'],
    ['status.selected_import_available', true], ['status.selected_agent_mode', undefined],
    ['status.pcb_trial_available', false], ['status.selected_pocket_continuation', 'resume-v1'],
    ['status.state', 'running'], ['status.worker_job', {}], ['status.id', uid()], ['id', 'x'], ['projectId', 'x'],
    ['status.input_revision', 1], ['status.current_preview_id', pid], ['status.current_attempt_id', aid],
    ['status.selected_root', root], ['previews', [preview]], ['attempts', built.attempts],
  ]) {
    const mutated = change(blank, key, value)
    check(!rootApi.canCreate(mutated) && plan(draft, [], mutated).error, key)
  }
  for (const [key, value] of [
    ['message', ' '], ['message', '4 毫米'], ['message', '1mm'], ['message', '5'], ['message', '长'.repeat(171)],
    ['file', { checked: false }], ['attachments', [{ checked: true }]], ['pocketChoice', 'candidate'],
    ['trialOrigin', {}], ['trialReply', uid()], ['selectedQuestion', {}], ['importRoot', 'x'], ['createdBy', uid()],
    ['create.sessionId', uid()], ['create.projectId', uid()],
  ]) check(plan(change(draft, key, value)).error, key)
  check(plan(change(draft, 'message', '长'.repeat(170) + 'mm')).payload)
}

function verifyReceipt(message, body, changes) {
  chat.checkedReceipt(message, sid, body)
  check(create.matchesCreateReceipt(message, sid, body))
  for (const [key, value] of [
    ['session_id', uid()], ['submission_id', uid()], ['role', 'agent'], ['id', '1'], ['id', 0],
    ['id', Number.MAX_SAFE_INTEGER + 1], ['text', message.text + ' '], ['attachments', [{}]], ['files', [{}]],
    ['pcb_trial', {}], ['source_context', undefined], ['source_context.expected_input_revision', 1],
    ['source_context.clarification_of', uid()], ['source_context.base_preview_id', pid],
    ['source_context.source_commit_id', root.source_commit_id], ['source_context.extra', null],
    ['source_dispatch', undefined], ['source_dispatch.status', 'accepted'], ['source_dispatch.request_id', 'bad'],
    ['source_dispatch.project_id', uid()], ['source_dispatch.reply_to', uid()], ['source_dispatch.reply_to', undefined],
    ['source_dispatch.action', 'unknown'], ['source_dispatch.files', []], ...changes,
  ]) {
    const wrong = change(message, key, value)
    check(!create.matchesCreateReceipt(wrong, sid, body), key)
    assert.throws(() => chat.checkedReceipt(wrong, sid, body), /不匹配/, key)
  }
  assert.throws(() => chat.checkedReceipt(message, sid, body, {}), /不匹配/)
  assert.throws(() => chat.checkedReceipt(message, sid, change(body, 'pocket_create', undefined)), /不匹配/)
}

function messages() {
  const request = plan()
  const body = request.payload
  assert.deepEqual(plain(body), { text: draft.message, submission_id: body.submission_id,
    source_context: baseline, attachments: [], pocket_create: { project_id: project } })
  check(!JSON.stringify(request).includes(token) && !JSON.stringify(body).includes(version))
  const h = row(body, 5, { action: 'ask', request_id: ask, reply_to: null,
    missing: ['pocket_depth_mm'], question: '请补充槽深（毫米）。' })
  verifyReceipt(h, body, [
    ['source_dispatch.missing', []], ['source_dispatch.missing', ['pocket_depth_mm', 'pocket_depth_mm']],
    ['source_dispatch.missing', ['constructor']], ['source_dispatch.missing', ['offset_mm']],
    ['source_dispatch.question', '请补充板长（毫米）。'], ['source_dispatch.attempt_id', aid],
    ['source_dispatch.selected_root', root], ['source_dispatch.request_id', null],
  ])
  const fields = ['stock_length_mm', 'stock_width_mm', 'stock_thickness_mm', 'pocket_length_mm', 'pocket_width_mm', 'pocket_depth_mm']
  for (const key of [...fields.map(f => [f]), fields]) {
    const test = change(change(h, 'source_dispatch.missing', key), 'source_dispatch.question', create.creationQuestion(key))
    check(inspect([test]).question)
  }
  const pin = inspect([h]).question.pin
  const answer = { ...draft, message: '4 毫米', create: { ...scope, question: { pin, version } } }
  check(plan(answer).error)
  check(plan(draft, [h]).error)
  const restart = { ...draft, create: { ...answer.create, restart: true } }
  check(!('reply_to' in plan(restart, [h]).payload.pocket_create))
  check(plan({ ...restart, message: '4 毫米' }, [h]).error)
  const frozen = plan(answer, [h])
  check(frozen.payload.submission_id !== body.submission_id)
  assert.deepEqual(plain(frozen.payload), { ...plain(body), text: answer.message, submission_id: frozen.payload.submission_id,
    pocket_create: { project_id: project, reply_to: ask } })
  const r = row(frozen.payload, 9, { action: 'ready', request_id: ready, reply_to: ask, attempt_id: aid, selected_root: root })
  verifyReceipt(r, frozen.payload, [
    ['source_dispatch.reply_to', null], ['source_dispatch.request_id', uid()], ['source_dispatch.request_id', ask],
    ['source_dispatch.attempt_id', 'not-uuid'], ['source_dispatch.selected_root', null],
    ['source_dispatch.selected_root.cad_identity.model_uid', 'local-pocket-' + uid()],
    ['source_dispatch.selected_root.cad_identity.host', '/tmp/file'], ['source_dispatch.selected_root.dims100', [4]],
    ['source_dispatch.selected_root.kind', 'rect-pocket-v2'], ['source_dispatch.selected_root.input_revision', 0],
    ['source_dispatch.selected_root.input_sha256', 'bad'], ['source_dispatch.selected_root.depth_mm', 0],
    ['source_dispatch.selected_root.manifest_sha256', 'wrong'], ['source_dispatch.missing', ['stock_width_mm']],
  ])
  const next = row(frozen.payload, 8, { action: 'ask', request_id: uid(), reply_to: ask, question: '请补充板厚（毫米）。',
    missing: ['stock_thickness_mm'] })
  check(inspect([h, next]).question.requestId === next.source_dispatch.request_id)
  check(plan(answer, [h, next]).error)
  check(!inspect([h, next, r]).valid)
  check(!inspect([h, change(r, 'id', h.id)]).valid)
  check(!inspect([h, change(next, 'source_dispatch.request_id', ask)]).valid)
  check(!inspect([h, change(r, 'submission_id', h.submission_id)]).valid)
  check(!inspect([r]).valid)
  check(!inspect([h, r, change(r, 'id', 10)]).valid)
  check(!inspect([change(h, 'source_dispatch.status', 'disabled'), r]).valid)
  return { h, r, answer, frozen }
}

function retries({ h, r, answer, frozen }) {
  const retry = { ...answer, message: '待发送的新草稿', textVersion: uid(), pending: plain(frozen) }
  for (const [rows, session] of [[[h], blank], [[h], built], [[h, r], built]]) {
    assert.deepEqual(plain(plan(retry, rows, session)), plain(frozen))
  }
  for (const [key, value] of [
    ['submission_id', uid()], ['id', 3], ['text', 'changed'], ['source_dispatch.request_id', uid()],
    ['source_dispatch.missing', ['stock_thickness_mm']], ['source_dispatch.project_id', uid()],
  ]) check(plan(retry, [change(h, key, value)]).error, key)
  for (const [key, value] of [
    ['create.sessionId', uid()], ['create.projectId', uid()], ['create.preceding', 'bad'], ['create.replyTo', uid()],
    ['create.text', '4 mm'], ['create.submissionId', uid()],
    ['providerVersion', uid()], ['selectedAgentMode', undefined], ['trial', {}],
    ['payload.text', '4.0 毫米'], ['payload.submission_id', uid()], ['payload.files', []],
    ['payload.pocket_create.reply_to', undefined], ['payload.pocket_create.reply_to', uid()],
    ['payload.pocket_create.project_id', uid()], ['payload.pocket_create.dims100', [1]],
    ['payload.source_context.clarification_of', uid()], ['payload.source_context.base_preview_id', pid],
    ['payload.source_context.expected_input_revision', 1], ['payload.pcb_trial', {}], ['payload.attachments', [{}]],
  ]) check(plan({ ...retry, pending: change(frozen, key, value) }, [h]).error, key)
  check(plan(retry, [h], change(built, 'status.input_revision', 2)).error)
  check(plan(retry, [h], change(built, 'status.selected_agent_mode', undefined)).error)
  check(plan(retry, [h], change(built, 'status.selected_pocket_continuation', 'resume-v1')).error)
  access.revokeNative(access.nativeAccess())
  check(plan(retry, [h]).error)
  authorize(uid())
  check(plan(answer, [h]).error)
  check(plan(retry, [h]).error)
  check(plan(retry, [h, r], built).providerVersion === version)
  check(plan(retry, [h, change(r, 'text', '5 毫米')], built).error)
  authorize()
}

function registration({ h, r, answer, frozen }) {
  const rows = [h, r]
  const read = session => inspect(rows, session).ready?.preview
  check(!read(blank))
  check(read(built) === preview)
  check(!create.creationHistory(built, rows, 'wrong').ready?.preview)
  check(!create.creationHistory(built, rows, undefined, uid()).ready?.preview)
  const cold = { ...built, status: { ...built.status, pcb_trial_available: undefined, selected_agent_mode: undefined,
    selected_pocket_continuation: undefined, pcb_trial_history_available: true } }
  const held = { ...answer, pending: frozen }
  check(!create.reviewedCreation(built, inspect(rows, built), held))
  check(create.reviewedCreation(cold, inspect(rows, cold), held)?.preview === preview)
  check(!create.reviewedCreation(cold, inspect([h, change(r, 'text', '4.5 毫米')], cold), held))
  check(!create.reviewedCreation(cold, inspect([change(h, 'submission_id', uid()), r], cold), held))
  check(!create.reviewedCreation(cold, inspect(rows, cold), change(held, 'pending.create.projectId', uid())))
  const other = { ...preview, id: uid() }
  check(read({ ...built, previews: [other, preview, { ...other, id: uid() }] }) === preview)
  for (const [key, value] of [
    ['id', uid()], ['projectId', uid()], ['status.id', uid()], ['status.current_attempt_id', uid()],
    ['status.current_preview_id', uid()], ['status.selected_create_available', true], ['status.input_revision', 0],
    ['status.selected_root.preview_id', uid()], ['status.selected_root.source_commit_id', 'a'.repeat(40)],
    ['status.selected_root.cad_identity.model_uid', 'local-pocket-' + uid()],
    ['status.selected_root.max_depth_mm', 13], ['status.selected_root.floor_area_mm2', 467],
    ['status.selected_root.input_sha256', hash('other')], ['selectedSource.source.model_uid', uid()],
    ['selectedSource.source.parent_commit_id', root.source_commit_id], ['previews.0.input_revision', 2],
    ['previews.0.binding_status', 'unbound'], ['previews.0.snapshot.manifest_sha256', hash('wrong')],
    ['previews.0.session_id', uid()], ['previews.0.cad_identity.geometry_sha256', hash('other')],
    ['attempts.' + aid + '.state', 'running'], ['attempts.' + aid + '.session_id', uid()],
  ]) check(!read(change(built, key, value)), key)
  for (const [key, value] of [
    ['source_dispatch.attempt_id', uid()], ['source_dispatch.selected_root.input_sha256', hash('wrong')],
    ['source_dispatch.selected_root.manifest_sha256', hash('wrong')], ['source_dispatch.selected_root.preview_id', uid()],
  ]) check(!inspect([h, change(r, key, value)], built).ready?.preview, key)
}

async function transport({ h, r, frozen }) {
  let status = blank.status
  fetchImpl = async path => Response.json(path.endsWith('/' + sid) ? status : [])
  const signal = new AbortController().signal
  const previous = await api.loadSession(source, signal, blank)
  check(previous === blank)
  status = { ...status, selected_create_available: undefined }
  const inactive = await api.loadSession(source, signal, previous)
  check(inactive !== blank && !rootApi.canCreate(inactive))
  status = blank.status
  check(rootApi.canCreate(await api.loadSession(source, signal, inactive)))
  const messagesPath = '/v1/sessions/' + sid + '/messages'
  for (const bad of [[h, h], [r, h], [change(h, 'session_id', uid())], [change(r, 'id', 0)], {}]) {
    fetchImpl = async path => Response.json(path === messagesPath + '?after=0' ? bad : [])
    await assert.rejects(chat.readHistory(sid, signal), /历史消息/)
    ++checks
  }
  fetchImpl = async path => Response.json(path.endsWith('=0') ? [h] : path.endsWith('=' + h.id) ? [r] : [])
  assert.deepEqual(plain(await chat.readHistory(sid, signal)), [h, r])
  const later = { ...r, id: 12, submission_id: uid(), source_dispatch: { status: 'disabled' },
    pcb_trial: { request_id: uid(), root_message_id: 12 } }
  const mixed = [h, r, { ...later, text: 'conflicting copy' }, later]
  fetchImpl = async path => Response.json(path.endsWith('=0') ? mixed : [])
  assert.deepEqual(plain(await chat.readHistory(sid, signal)), mixed)
  check(inspect([h, r, later], built).ready?.preview === preview)
  const headers = { 'x-selected-agent': 'responses-v1', 'x-provider-version': version, 'x-workbench-access': token }
  for (const status of [200, 201, 202, 206]) {
    fetchImpl = async (path, options) => {
      check(path === messagesPath && options.method === 'POST' && options.redirect === 'error' &&
        options.body === JSON.stringify(frozen.payload) && options.headers['x-provider-version'] === version)
      return Response.json(r, { status })
    }
    const post = create.postCreation(messagesPath, signal, frozen.payload, headers)
    if (status < 202) assert.deepEqual(plain(await post), r)
    else await assert.rejects(post)
  }
  check(native.createdRootFile(preview, root) === file)
  const base = 'snapshot.artifacts.1.'
  for (const [key, value] of [
    ['id', uid()], ['snapshot.manifest_sha256', hash('bad')], ['snapshot.artifacts', [file, file]],
    [base + 'name', 'file.FCStd'], [base + 'download_url', '/wrong-target'], [base + 'download_url', asset + 'model.FCStd?x'],
    [base + 'byte_length', 0], [base + 'byte_length', 1.5], [base + 'byte_length', 32769],
    [base + 'sha256', root.input_sha256], [base + 'sha256', 'invalid'],
  ]) check(!native.createdRootFile(change(preview, key, value), root), key)
  for (const bytes of ['root fil', 'root file!', 'bad value']) {
    fetchImpl = async (path, options) => {
      check(path === file.download_url && options.mode === 'same-origin' && options.redirect === 'error' &&
        options.cache === 'no-store' && !options.headers && !options.body)
      return new Response(bytes)
    }
    await assert.rejects(native.saveCreatedRoot(preview, root, signal), /无法核对/)
  }
}

async function main() {
  gates()
  const rows = messages()
  retries(rows)
  registration(rows)
  await transport(rows)
  console.log(JSON.stringify({ checks, fixture: 'synthetic blank project and pocket creation receipts' }))
}
main().catch(error => { console.error(error); process.exitCode = 1 })
