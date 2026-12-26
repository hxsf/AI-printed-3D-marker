#!/usr/bin/env node
// Synthetic message history. Exercise the actual production TS module graph.
const assert = require('node:assert/strict')
const { createHash, randomUUID: uid, webcrypto } = require('node:crypto')
const { readFileSync } = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const web = path.resolve(__dirname, '../web')
const ts = require(require.resolve('typescript', { paths: [web] }))
const modules = {}
const env = vm.createContext({
  crypto: webcrypto, isSecureContext: true, location: { protocol: 'http:', hostname: '127.0.0.1' },
  structuredClone, AbortController, AbortSignal, TextEncoder, require: name => modules[name] ?? {},
})
for (const name of ['api', 'providerAccess', 'messageFiles', 'selectedImport', 'nativeDownload', 'conversation']) {
  const file = path.join(web, 'src/review', name + '.ts')
  const extra = name === 'conversation' ? '\nexport { candidateAnswer, trialTarget, prepare, matchesPartDesignRetry, ' +
    'matchesCandidateRetry, checkedReceipt, checkedTrial, reviewedTrials, pocketSources }' : ''
  const code = ts.transpileModule(readFileSync(file, 'utf8') + extra, {
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS },
  }).outputText
  env.exports = modules['./' + name] = {}
  vm.runInContext('(function(exports){\n' + code + '\n})(exports)', env, { filename: file })
}
const chat = modules['./conversation'], imp = modules['./selectedImport'], native = modules['./nativeDownload']
const access = modules['./providerAccess']
const hash = s => createHash('sha256').update(s).digest('hex')
const plain = v => JSON.parse(JSON.stringify(v))
let checks = 0
function check(ok, label) { assert.ok(ok, label); checks++ }
function change(value, path, replacement) {
  const copy = structuredClone(value)
  const parts = path.split('.')
  const key = parts.pop()
  parts.reduce((o, k) => o[k], copy)[key] = replacement
  return copy
}

const sid = uid(), pid = uid(), project = uid(), model = uid(), aid = uid(), version = uid()
const scope = { sessionId: sid, projectId: project }
const context = { base_preview_id: pid, source_commit_id: 'c'.repeat(40), expected_input_revision: 1 }
const cad = { model_uid: 'local-pocket-' + uid(), part_id: 'Body', preview_id: 'preview-' + hash('R'),
  geometry_sha256: hash('R BREP'), version: 'rect-pocket-v1' }
const root = { kind: cad.version, cad_identity: cad, preview_id: pid, source_commit_id: context.source_commit_id,
  input_revision: 1, input_sha256: hash('source'), manifest_sha256: hash('R manifest'),
  depth_mm: 4, max_depth_mm: 11, floor_area_mm2: 400 }
const face = { kind: 'face', entity_id: 'Body/face-0011', preview_id: pid }
const preview = { id: pid, session_id: sid, model_uid: model, input_revision: 1, source_commit_id: root.source_commit_id,
  attempt_id: aid, binding_status: 'bound', base_preview_id: null, cad_identity: cad, geometry_refs: [face],
  parameters: { units: 'mm', pocket_depth_mm: 4 },
  snapshot: { manifest_sha256: root.manifest_sha256, artifacts: [{ name: 'model.brep', sha256: cad.geometry_sha256,
    download_url: '/v1/previews/' + pid + '/artifacts/model.brep' }] } }
const session = { id: sid, projectId: project, previews: [preview], status: { id: sid, model_uid: model,
  state: 'idle', current_attempt_id: aid, current_preview_id: pid, input_revision: 1, selected_root: root,
  pcb_trial_available: true, selected_agent_mode: 'responses-v1', selected_pocket_continuation: 'resume-v1',
  selected_native_available: true }, selectedSource: { preview_id: pid, source: { model_uid: model,
    source_commit_id: root.source_commit_id, parent_commit_id: null } },
  attempts: { [aid]: { id: aid, session_id: sid, base_preview_id: null, input_revision: 1, state: 'completed' } } }
const annotation = { id: uid(), reference: face }
const pick = { id: annotation.id, preview_id: pid, source: { kind: 'annotation', annotation, view: { point: [24, 16, -4] } } }
const common = { session_id: sid, project_id: project, source_context: context, root_message_id: 7,
  write_supported: false, manifest_sha256: root.manifest_sha256, missing: [] }

function edit(message_id, depth, parent) {
  const rid = uid(), before = parent?.after_mm ?? 4
  const identity = { ...cad, version: 'rect-pocket-v2', preview_id: 'preview-' + hash(rid), geometry_sha256: hash(rid + 'model.brep') }
  const candidate = { request_id: rid, candidate_id: identity.preview_id, identity, manifest_sha256: hash(rid + 'manifest'),
    parent: { identity: parent?.identity ?? cad, manifest_sha256: parent?.manifest_sha256 ?? root.manifest_sha256 },
    before_mm: before, after_mm: depth, pocket_depth_mm: depth, floor_z_mm: -depth, removed_mm3: (depth - before) * 400,
    native_file: { name: 'model.FCStd', sha256: hash(rid + 'native'), byte_length: 1234, media_type: 'application/octet-stream' },
    artifacts: ['model.glb', 'model.brep', 'model.stl', 'geometry-index.json'].map(name => ({ name,
      download_url: chat.trialPath(sid, rid) + '/artifacts/' + name, sha256: hash(rid + name), byte_length: 64 })) }
  return { ...common, request_id: rid, message_id, candidate, status: 'preview_only', confirmation_required: false,
    ...(parent && { origin: chat.candidateOrigin(parent) }), lineage: { root_id: pid, parent_id: parent?.candidate_id ?? pid,
      before_mm: before, step_mm: depth-before, after_mm: depth, total_mm: depth-4 },
    confirmation: { session_id: sid, project_id: project, request_id: rid, candidate_id: candidate.candidate_id,
      manifest_sha256: candidate.manifest_sha256, status: 'confirmed', write_supported: false, confirmation_id: uid(), submission_id: uid() } }
}
function message(state, text, attachments = []) {
  return { id: state.message_id, role: 'user', session_id: sid, submission_id: uid(), text, source_context: context,
    source_dispatch: { status: 'disabled' }, attachments, pcb_trial: { request_id: state.request_id, root_message_id: 7,
      ...(state.origin && { origin: { ...state.origin } }), ...(state.reply_to && { reply_to: state.reply_to }) } }
}
const p = edit(7, 6), s = edit(15, 5.5), origin = chat.candidateOrigin(p.candidate)
const h = { ...common, request_id: uid(), message_id: 23, status: 'awaiting_input', origin, reply_to: null,
  missing: ['operand_mm'], decision: { kind: 'ask', missing: ['operand_mm'] }, question: '请补充槽的加深量（毫米）。',
  lineage: { root_id: pid, parent_id: origin.candidate_id, before_mm: 6, step_mm: null, after_mm: null, total_mm: null } }
const consumed = { ...h, status: 'rejected', reason: 'stale_selection', missing: [], question: undefined }
const q = { ...edit(31, 7, p.candidate), reply_to: h.request_id,
  decision: { kind: 'edit', driver_id: 'Pocket.Length', op: 'add', operand_mm: 1 } }
const rows = [message(p, '这个槽再深一点', [pick]), message(s, '1.5 mm'), message(h, '再深一点'), message(q, '1 mm')]
const open = rows.slice(0, 3)
function review(states, records = rows) {
  return chat.reviewedTrials(session, project, records, Object.fromEntries(states.map(s => [s.request_id, s])))
}
const states = review([h, p, s], open)
const proof = Object.fromEntries(chat.pocketSources(session, open, states))[p.request_id]
check(!!proof)
access.unlockNative(scope, 'local-test')
access.unlock('local-test', version, scope)
const choice = native.continuationChoice(scope, hash(proof))
const draft = { message: '1 mm', attachments: [], selectedQuestion: { requestId: h.request_id,
  version, importKey: imp.rootKey(root), pocket: { origin, choice, messageId: h.message_id, submissionId: rows[2].submission_id } } }

function verifyHistory() {
  check(chat.checkedTrial(h, project, rows[2], root) === h)
  check(chat.checkedTrial(q, project, rows[3], root) === q)
  for (const ask of [h, consumed]) {
    const result = review([q, ask, s, p])
    check(result[q.request_id] === q && result[h.request_id] === ask)
    const sources = Object.fromEntries(chat.pocketSources(session, rows, result))
    check(sources[q.request_id] && !sources[h.request_id] && sources[p.request_id] === proof)
  }
  check(!review([p, q])[q.request_id])
  check(!review([p, h, s, q], [rows[0], rows[2], rows[1], rows[3]])[q.request_id])
  check(!review([p, h, q], [rows[0], rows[2], { ...rows[1], id: 26 }, rows[3]])[q.request_id])
  for (const [key, value] of [
    ['origin', undefined], ['origin.request_id', s.request_id], ['origin.extra', 'path'], ['reply_to', p.request_id],
    ['decision', undefined], ['decision.kind', 'edit'], ['decision.missing', []], ['decision.path', '/untrusted'],
    ['missing', ['operand_mm', 'direction']], ['question', 'other'], ['write_supported', true],
    ['candidate', q.candidate], ['candidate', null], ['confirmation', p.confirmation], ['confirmation_required', true],
    ['lineage', undefined], ['lineage.root_id', cad.preview_id], ['lineage.parent_id', s.candidate.candidate_id],
    ['lineage.before_mm', 5.5], ['lineage.step_mm', 1], ['lineage.after_mm', 7], ['lineage.total_mm', 0],
    ['session_id', uid()], ['project_id', uid()], ['root_message_id', 15], ['message_id', 15],
    ['source_context.source_commit_id', 'f'.repeat(40)], ['manifest_sha256', origin.manifest_sha256],
  ]) {
    const result = review([p, s, change(h, key, value), q])
    check(!result[h.request_id] && !result[q.request_id], key)
  }
  for (const [key, value] of [
    ['reply_to', undefined], ['reply_to', s.request_id], ['reply_to', q.request_id], ['origin', undefined],
    ['origin.request_id', s.request_id], ['decision.operand_mm', 3], ['decision.op', 'set'], ['decision.driver_id', 'other'],
    ['candidate.before_mm', 4], ['candidate.parent.identity', s.candidate.identity],
    ['lineage.step_mm', 3], ['lineage.total_mm', 1], ['candidate.native_file.sha256', p.candidate.native_file.sha256],
  ]) check(!review([p, s, consumed, change(q, key, value)])[q.request_id], key)
  for (const [key, value] of [
    ['0.attachments.0.source.view.point.2', -6], ['2.attachments', [pick]], ['2.pcb_trial.reply_to', p.request_id],
    ['2.pcb_trial.origin', undefined], ['2.text', '1mm'], ['2.submission_id', undefined],
    ['3.submission_id', 'wrong'], ['3.pcb_trial.reply_to', undefined],
    ['3.pcb_trial.reply_to', s.request_id], ['3.text', '3mm'], ['3.submission_id', rows[2].submission_id],
  ]) check(!review([p, s, consumed, q], change(rows, key, value))[q.request_id], key)
  check(!review([p, s, consumed, change(q, 'reply_to', undefined)], change(rows, '3.pcb_trial.reply_to', undefined))[q.request_id])
  check(!review([p, s, change(consumed, 'reason', 'unrelated'), q])[q.request_id])
  for (const status of ['queued', 'running']) {
    const job = { ...q, status, candidate: undefined, confirmation: undefined, confirmation_required: undefined }
    check(review([p, s, consumed, job])[q.request_id] === job)
    for (const [key, value] of [
      ['before_mm', 5.5], ['step_mm', null], ['after_mm', 8], ['total_mm', 1], ['root_id', uid()],
      ['parent_id', s.candidate.candidate_id],
    ]) check(!review([p, s, consumed, change(job, 'lineage.' + key, value)])[q.request_id], key)
  }
}

function verifyComposer() {
  const bind = (source, history = open, known = states) => chat.candidateAnswer(source, history, known, root)
  const answer = bind(draft)
  check(answer?.trialReply === h.request_id && answer.pocketChoice === choice && chat.sameOrigin(answer.trialOrigin, origin))
  const target = (value, proof = choice, history = open, known = states) =>
    chat.trialTarget(preview, project, value, history, known, root, proof)
  const effective = { ...draft, ...answer }
  const selected = target(effective)
  check(selected && selected.binding.root === 7 && selected.binding.question.messageId === h.message_id)
  const expected = { project_id: project, manifest_sha256: root.manifest_sha256, origin: plain(origin), reply_to: h.request_id }
  assert.deepEqual(plain(selected.trial), expected)
  check(!bind(draft, rows))
  check(!bind(draft, open, review([p, consumed], open)))
  check(!target(effective, choice, rows))
  check(!target(effective, 'stale'))
  for (const [key, value] of [
    ['selectedQuestion', undefined], ['selectedQuestion.requestId', uid()], ['selectedQuestion.version', uid()],
    ['selectedQuestion.importKey', 'different root'], ['selectedQuestion.pocket.origin', chat.candidateOrigin(s.candidate)],
    ['selectedQuestion.pocket.paused', true], ['selectedQuestion.pocket.choice', 'new generation'],
    ['selectedQuestion.pocket.messageId', 22], ['selectedQuestion.pocket.submissionId', uid()],
  ]) {
    check(!bind(change(draft, key, value)), key)
    check(!target(change(effective, key, value)), key)
  }
  for (const [key, value] of [
    ['trialOrigin', undefined], ['trialOrigin.request_id', s.request_id], ['trialOrigin.source', 'path'],
    ['trialReply', p.request_id], ['trialReply', undefined], ['pocketChoice', undefined],
    ['attachments', [{ ...pick.source, checked: true }]], ['file', { checked: true }],
  ]) check(!target(change(effective, key, value)), key)
  for (const value of ['1', ' 1 mm ', '0.01 毫米。', '1.25', '5.00mm', '05.0 毫米']) {
    check(target({ ...effective, message: value }), value)
  }
  for (const value of ['0', '-1', '+1', '1e0', '1.001', '0.00mm', '.3', '1.', '1 2', '1,2', '5.01 mm',
    '6', '1和2', '再深1mm', '改成7mm', '1mm，取消', '取消', '1 cm', '1 in', '1 毫米吗', '谢谢']) {
    check(!target({ ...effective, message: value }), value)
  }
  const alternate = { ...draft, trialOrigin: chat.candidateOrigin(s.candidate), pocketChoice: 'sibling/' + version }
  check(!target(alternate, alternate.pocketChoice))
  const branch = target({ ...alternate, message: '再深1mm' }, alternate.pocketChoice)
  check(branch && !branch.trial.reply_to && branch.trial.origin.request_id === s.request_id)
  for (const message of ['再深 0.01mm 。', '再加深 1.5 毫米', '再深一点']) {
    const next = target({ ...alternate, message }, alternate.pocketChoice)
    check(next && !next.trial.reply_to && next.trial.origin.request_id === s.request_id, message)
  }
  for (const message of ['再深0mm', '再深0.00毫米', '再深1e0mm', '改成7mm', '取消', '再深1mm或2mm']) {
    check(!target({ ...alternate, message }, alternate.pocketChoice), message)
  }
  const first = target({ ...draft, message: '再深一点', trialOrigin: origin, pocketChoice: choice })
  check(first && !first.trial.reply_to && first.trial.origin.request_id === p.request_id)
  const frozen = chat.prepare(effective, undefined, selected, version)
  const payload = frozen.payload
  assert.deepEqual(plain(payload), { submission_id: payload.submission_id, text: '1 mm', attachments: [],
    source_context: context, pcb_trial: expected })
  check(!JSON.stringify(frozen).includes(p.confirmation.confirmation_id) && !JSON.stringify(frozen).includes('local-test'))
  check(!JSON.stringify(payload).includes(version) && !JSON.stringify(payload).includes(root.input_sha256))
  return frozen
}

function verifyRetries(frozen) {
  const retry = (pending, history = open, known = states, proof = choice) =>
    chat.matchesPartDesignRetry(pending, preview, root, proof) &&
    chat.matchesCandidateRetry(pending, preview, known, proof, history)
  const restored = plain(frozen)
  check(retry(restored))
  check(!retry(restored, open, states, 'other'))
  check(!retry(restored, open, review([p], open)))
  check(!retry(restored, open, review([p, consumed], open)))
  const receipt = { ...rows[3], submission_id: frozen.payload.submission_id }
  const complete = [...open, receipt]
  check(retry(restored, complete, review([p, s, consumed, q], complete)))
  check(!retry(restored, rows, review([p, s, consumed, q])))
  for (const [key, value] of [
    ['2.pcb_trial.origin', undefined], ['2.pcb_trial.reply_to', p.request_id], ['3.text', '1.0 mm'],
    ['3.pcb_trial.root_message_id', h.message_id], ['3.pcb_trial.origin', undefined], ['3.session_id', uid()],
  ]) check(!retry(restored, change(complete, key, value), review([p, s, consumed, q], complete)), key)
  for (const [key, value] of [
    ['trial.root', 15], ['trial.sessionId', uid()], ['trial.pocketChoice', 'foreign'],
    ['trial.question.messageId', 15], ['trial.question.submissionId', uid()], ['trial.question', undefined],
    ['trial.replyTo', p.request_id], ['payload.pcb_trial.reply_to', undefined],
    ['payload.pcb_trial.reply_to', s.request_id], ['payload.pcb_trial.origin.request_id', s.request_id],
    ['payload.pcb_trial.origin.confirmation_id', uid()], ['payload.pcb_trial.parent_id', origin.candidate_id],
    ['payload.source_context.clarification_of', uid()], ['payload.attachments', [pick]], ['payload.files', []],
    ['payload.text', '改成7mm'], ['payload.text', '再深1mm'], ['selectedAgentMode', undefined],
    ['payload.text', '6 mm'], ['payload.text', '1.0 mm'], ['trial.question.answer', '2'], ['providerVersion', uid()],
  ]) check(!retry(change(restored, key, value)), key)
  const forged = change(change(restored, 'payload.pcb_trial.reply_to', s.request_id), 'trial.replyTo', s.request_id)
  check(!retry(forged))
  chat.checkedReceipt(receipt, sid, frozen.payload, frozen.trial)
  for (const [key, value] of [
    ['pcb_trial.reply_to', undefined], ['pcb_trial.reply_to', p.request_id], ['pcb_trial.reply_to', null],
    ['pcb_trial.request_id', h.request_id], ['pcb_trial.origin', undefined],
    ['pcb_trial.origin', chat.candidateOrigin(s.candidate)], ['pcb_trial.root_message_id', h.message_id],
    ['submission_id', uid()], ['id', h.message_id],
  ]) {
    assert.throws(() => chat.checkedReceipt(change(receipt, key, value), sid, frozen.payload, frozen.trial), key)
    checks++
  }
}

function verifySecondQuestion() {
  const source = chat.candidateOrigin(q.candidate)
  const prior = [q, consumed, s, p]
  const verified = review(prior)
  const sourceProof = Object.fromEntries(chat.pocketSources(session, rows, verified))[q.request_id]
  const pin = native.continuationChoice(scope, hash(sourceProof))
  const request = { project_id: project, manifest_sha256: root.manifest_sha256, origin: plain(source) }
  const aim = text => chat.trialTarget(preview, project, {
    message: text, trialOrigin: source, pocketChoice: pin, attachments: [],
  }, rows, verified, root, pin)
  for (const [text, intent] of [
    ['再深一些', 'ask'], ['再深一点', 'ask'], ['请把这个槽再加深一些。', 'ask'],
    ['再加深 0.5 毫米', 'edit'], ['再深4.01mm', 'edit'], ['再深5mm', 'edit'],
  ]) {
    // Complete commands, including range checks, go to the authoritative API.
    check(imp.pocketCommand(text) === intent, text)
    const target = aim(text)
    assert.deepEqual(plain(target.trial), request)
    check(target.binding.root === 7 && !target.binding.replyTo)
    const limit = text + ' '.repeat(512 - Buffer.byteLength(text))
    check(imp.pocketCommand(limit) === intent && !imp.pocketCommand(limit + ' '))
  }
  for (const text of ['0.5 mm', '取消', '改成7mm', '再深1mm或2mm', '再深一些，改为减浅']) {
    check(!aim(text) && !imp.pocketCommand(text), text)
  }
  const ask = { ...h, message_id: 39, request_id: uid(), origin: source,
    lineage: { ...h.lineage, parent_id: source.candidate_id, before_mm: 7 } }
  const question = message(ask, '再深一些')
  const history = [...rows, question]
  const waiting = review([ask, ...prior], history)
  const saved = { message: '0.5 mm', attachments: [], selectedQuestion: { requestId: ask.request_id,
    version, importKey: imp.rootKey(root), pocket: { origin: source, choice: pin,
      messageId: ask.message_id, submissionId: question.submission_id } } }
  const binding = chat.candidateAnswer(saved, history, waiting, root)
  check(binding?.trialReply === ask.request_id && binding.trialOrigin.request_id === q.request_id)
  const active = { ...saved, ...binding }
  const bound = (value, known = waiting, picked = root) =>
    chat.trialTarget(preview, project, value, history, known, picked, pin)
  const target = bound(active)
  assert.deepEqual(plain(target.trial), { ...request, reply_to: ask.request_id })
  check(bound({ ...active, message: '4 mm' }))
  check(bound({ ...active, message: '0.5 毫米'.padStart(508) }))
  for (const text of ['4.01 mm', '5 mm', '0.5 毫米'.padStart(509), '取消', '改成7mm', '再深1mm或2mm']) {
    check(!bound({ ...active, message: text }), text)
  }
  check(!bound(active, waiting, { ...root, input_sha256: hash('other file') }))
  check(!bound(active, review([ask, q, p], history)), 'missing first H')
  check(!bound(active, review([ask, ...prior.slice(0, -1)], history)), 'missing P')
  check(!bound({ ...active, trialReply: h.request_id }))
  check(!bound({ ...active, trialOrigin: chat.candidateOrigin(s.candidate) }))
  check(!bound(change(active, 'selectedQuestion.pocket.paused', true)))
  const frozen = chat.prepare(active, undefined, target, version)
  assert.deepEqual(plain(frozen.payload), { submission_id: frozen.payload.submission_id, text: '0.5 mm',
    attachments: [], source_context: context, pcb_trial: { ...request, reply_to: ask.request_id } })
  for (const secret of [p.request_id, h.request_id, p.confirmation.confirmation_id, q.confirmation.confirmation_id,
    p.candidate.native_file.sha256, q.candidate.native_file.sha256, 'source_base_preview_id']) {
    check(!JSON.stringify(frozen).includes(secret))
  }
  const retry = (known, records, proof = pin) => chat.matchesPartDesignRetry(frozen, preview, root, proof)
    && chat.matchesCandidateRetry(frozen, preview, known, proof, records)
  check(retry(waiting, history))
  const rotated = review([ask, q, consumed, s, change(p, 'confirmation.confirmation_id', uid())], history)
  const changed = Object.fromEntries(chat.pocketSources(session, history, rotated))[q.request_id]
  check(changed && !retry(rotated, history, native.continuationChoice(scope, hash(changed))))
  const used = { ...ask, status: 'rejected', reason: 'stale_selection', missing: [], question: undefined }
  const t = { ...edit(47, 7.5, q.candidate), reply_to: ask.request_id,
    decision: { ...q.decision, operand_mm: 0.5 } }
  const receipt = { ...message(t, '0.5 mm'), submission_id: frozen.payload.submission_id }
  const complete = [...history, receipt]
  const finished = review([t, used, ...prior], complete)
  check(retry(finished, complete))
  check(!chat.candidateAnswer(saved, complete, finished, root))
  check(!retry(review([used, ...prior], history), history))
  check(finished[t.request_id] === t && t.lineage.total_mm === 3.5 && t.candidate.removed_mm3 === 200)
  const selected = chat.reviewedNative(native.nativeTarget(session), finished, t)
  check(selected?.chain.length === 3 && native.nativeFile(selected, t.candidate) === t.candidate.native_file)
  assert.deepEqual(plain(selected.chain.map(link => link.trial.request_id)), [p.request_id, q.request_id, t.request_id])
  const evidence = Object.fromEntries(chat.pocketSources(session, complete, finished))
  check(evidence[t.request_id] && !evidence[ask.request_id] && !evidence[h.request_id])
  for (const [key, value] of [
    ['lineage.total_mm', 0.5], ['lineage.step_mm', 3.5], ['decision.operand_mm', 7.5], ['reply_to', h.request_id],
    ['origin', origin], ['candidate.parent.identity', p.candidate.identity], ['candidate.removed_mm3', 1400],
  ]) check(!review([change(t, key, value), used, ...prior], complete)[t.request_id], key)
  for (const [key, value] of [
    ['2.text', '0.5 mm'], ['4.text', '再深一些，改为减浅'], ['4.pcb_trial.origin', origin],
    ['5.pcb_trial.reply_to', h.request_id], ['5.text', '3.5 mm'], ['5.submission_id', rows[2].submission_id],
  ]) check(!review([t, used, ...prior], change(complete, key, value))[t.request_id], key)
}

verifyHistory()
verifyRetries(verifyComposer())
verifySecondQuestion()
console.log(JSON.stringify({ checks, fixture: 'synthetic pocket questions and archived answers' }))
