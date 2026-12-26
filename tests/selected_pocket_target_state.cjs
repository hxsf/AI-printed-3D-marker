#!/usr/bin/env node
// Real TS composer and review code, synthetic snapshots and private receipts.
const assert = require('node:assert/strict')
const { createHash, randomUUID: uid, webcrypto } = require('node:crypto')
const { readFileSync } = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const web = path.resolve(__dirname, '../web')
const ts = require(require.resolve('typescript', { paths: [web] }))
const modules = {}
const env = vm.createContext({
  crypto: webcrypto, structuredClone, TextEncoder, AbortController, AbortSignal,
  isSecureContext: true, location: { protocol: 'http:', hostname: '127.0.0.1' },
  require: name => modules[name] ?? {},
})
for (const name of ['api', 'messageFiles', 'providerAccess', 'selectedImport', 'nativeDownload', 'conversation']) {
  const file = path.join(web, 'src/review', name + '.ts')
  const extra = name === 'conversation' ? '\nexport { candidateAnswer, trialTarget, prepare, matchesPartDesignRetry, ' +
    'matchesCandidateRetry, checkedReceipt, checkedTrial, reviewedTrials, pocketSources }' : ''
  const js = ts.transpileModule(readFileSync(file, 'utf8') + extra, {
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS },
  }).outputText
  env.exports = modules['./' + name] = {}
  vm.runInContext('(function(exports){\n' + js + '\n})(exports)', env, { filename: file })
}

const chat = modules['./conversation'], imp = modules['./selectedImport'], native = modules['./nativeDownload']
const provider = modules['./providerAccess']
const plain = x => JSON.parse(JSON.stringify(x))
const hash = text => createHash('sha256').update(text).digest('hex')
let checks = 0
function check(ok, description) { assert.ok(ok, description); ++checks }
function change(original, field, replacement) {
  const copy = plain(original)
  const keys = field.split('.'), last = keys.pop()
  keys.reduce((o, key) => o[key], copy)[last] = replacement
  return copy
}

const sid = uid(), pid = uid(), project = uid(), aid = uid(), version = uid(), model = uid()
const scope = { sessionId: sid, projectId: project }
const context = { base_preview_id: pid, source_commit_id: '6'.repeat(40), expected_input_revision: 1 }
const cad = { model_uid: 'local-pocket-' + uid(), version: 'rect-pocket-v1', part_id: 'Body',
  preview_id: 'preview-' + hash('root'), geometry_sha256: hash('root brep') }
const root = { kind: cad.version, preview_id: pid, input_revision: 1, source_commit_id: context.source_commit_id,
  cad_identity: cad, depth_mm: 4, max_depth_mm: 12, floor_area_mm2: 468,
  input_sha256: hash('root input'), manifest_sha256: hash('root manifest') }
const face = { kind: 'face', preview_id: pid, entity_id: 'Body/face-0042' }
const source = { kind: 'annotation', annotation: { id: uid(), reference: face }, view: { point: [42, 27, -4] } }
const preview = { id: pid, model_uid: model, session_id: sid, cad_identity: cad, attempt_id: aid,
  input_revision: 1, source_commit_id: root.source_commit_id, binding_status: 'bound', base_preview_id: null,
  geometry_refs: [face], parameters: { units: 'mm', pocket_depth_mm: 4 },
  snapshot: { manifest_sha256: root.manifest_sha256, artifacts: [{ name: 'model.brep', sha256: cad.geometry_sha256,
    download_url: '/v1/previews/' + pid + '/artifacts/model.brep' }] } }
const session = { id: sid, projectId: project, previews: [preview], status: { id: sid, state: 'idle', model_uid: model,
  current_preview_id: pid, current_attempt_id: aid, input_revision: 1, selected_root: root, pcb_trial_available: true,
  selected_native_available: true, selected_agent_mode: 'responses-v1', selected_pocket_continuation: 'live-v1' },
  attempts: { [aid]: { id: aid, session_id: sid, state: 'completed', base_preview_id: null, input_revision: 1 } },
  selectedSource: { preview_id: pid, source: { model_uid: model, source_commit_id: root.source_commit_id, parent_commit_id: null } } }
const common = { session_id: sid, project_id: project, source_context: context, root_message_id: 5,
  write_supported: false, manifest_sha256: root.manifest_sha256 }
const first = { id: 5, session_id: sid, submission_id: uid(), role: 'user', text: '这个槽再深一点',
  attachments: [{ id: source.annotation.id, source, preview_id: pid }], source_context: context,
  source_dispatch: { status: 'disabled' }, pcb_trial: { request_id: uid(), root_message_id: 5 } }

function result(message_id, hundredths, parent) {
  const id = uid(), before = parent?.after_mm ?? 4, after = hundredths / 100
  const step = (hundredths - Math.round(before * 100)) / 100
  const identity = { ...cad, version: 'rect-pocket-v2', preview_id: 'preview-' + hash(id), geometry_sha256: hash(id + 'model.brep') }
  const keys = { request_id: id, candidate_id: identity.preview_id, manifest_sha256: hash(id + 'manifest') }
  const candidate = { ...keys, identity, before_mm: before, after_mm: after, pocket_depth_mm: after, floor_z_mm: -after,
    removed_mm3: step * root.floor_area_mm2, parent: { identity: parent?.identity ?? cad,
      manifest_sha256: parent?.manifest_sha256 ?? root.manifest_sha256 },
    native_file: { name: 'model.FCStd', sha256: hash(id + 'FCStd'), media_type: 'application/octet-stream', byte_length: 123 },
    artifacts: ['model.glb', 'model.stl', 'model.brep', 'geometry-index.json'].map(name => ({
      name, byte_length: 64, sha256: hash(id + name), download_url: chat.trialPath(sid, id) + '/artifacts/' + name })) }
  return { ...common, message_id, request_id: id, status: 'preview_only', candidate, confirmation_required: false,
    ...(parent && { origin: chat.candidateOrigin(parent) }), reply_to: parent ? null : first.pcb_trial.request_id,
    decision: { kind: 'edit', driver_id: 'Pocket.Length', op: 'add', selection_id: hash(id + 'selection'), operand_mm: step },
    lineage: { root_id: pid, parent_id: parent?.candidate_id ?? pid, before_mm: before,
      step_mm: step, after_mm: after, total_mm: (hundredths - 400) / 100 },
    confirmation: { ...keys, confirmation_id: uid(), submission_id: uid(), status: 'confirmed',
      project_id: project, session_id: sid, write_supported: false } }
}
const row = (state, text) => ({ ...first, id: state.message_id, submission_id: uid(), text, attachments: [],
  pcb_trial: { request_id: state.request_id, root_message_id: 5, ...(state.origin && { origin: { ...state.origin } }) } })
const intent = '把槽深改到6毫米', spaced = '  槽深改为 6 mm。 '
const p = result(8, 550), newer = result(9, 650), q = result(12, 600, p.candidate)
const rows = [first, row(p, '1.5 毫米'), row(newer, '2.5 毫米')]
const all = [...rows, row(q, intent)]
const review = (items, records = all, owner = session) => chat.reviewedTrials(owner, project, records,
  Object.fromEntries(items.map(item => [item.request_id, item])))
const before = review([newer, p], rows)
const origin = chat.candidateOrigin(p.candidate)
provider.unlock('loopback-test', version, scope)
provider.unlockNative(scope, 'loopback-test')
const pin = (trials, id) => {
  const proof = Object.fromEntries(chat.pocketSources(session, rows, trials))[id]
  return proof && native.continuationChoice(scope, hash(proof))
}
const choice = pin(before, p.request_id)
check(choice && choice !== pin(before, newer.request_id))
const draft = { message: spaced, attachments: [], trialOrigin: origin, pocketChoice: choice }
const aim = (value, known = before, proof = choice) => chat.trialTarget(preview, project, value, rows, known, root, proof)

function grammar() {
  for (const [text, value] of [
    [intent, 600], [spaced, 600], ['槽深改为 6 mm', 600], ['把槽深改到5.51毫米', 551],
    ['槽深改为 6.10 mm', 610], ['把槽深改到12.00 毫米。', 1200],
  ]) {
    check(imp.pocketCommand(text) === 'edit' && imp.pocketTarget(text) === value, text)
    check(imp.pocketOperand(text) === undefined, text)
    const target = aim({ ...draft, message: text })
    check(target?.binding.root === first.id && !target.trial.reply_to && !target.binding.question, text)
    const payload = chat.prepare({ ...draft, message: text }, undefined, target, version).payload
    assert.deepEqual(plain(payload), { submission_id: payload.submission_id, text, attachments: [], source_context: context,
      pcb_trial: { project_id: project, manifest_sha256: root.manifest_sha256, origin: plain(origin) } })
    ++checks
  }
  const limit = intent + ' '.repeat(512 - Buffer.byteLength(intent))
  check(imp.pocketTarget(limit) === 600 && !imp.pocketTarget(limit + ' '))
  for (const bad of ['6 mm', '改到6毫米', '改成7mm', '把槽宽改到6毫米', '把板厚改为6mm', '槽深改为6厘米',
    '把槽深改到6', '槽深改为 -6mm', '槽深改为+6mm', '槽深改为.6mm', '槽深改为6.mm', '槽深改为6.000mm',
    '槽深改为6e0mm', '把槽深改到6或7毫米', '槽深改为 6 mm 2 mm', '槽深改为 6 mm，偏移1mm', '不要把槽深改到6毫米',
    '槽深改为六毫米', '槽深改为6mm。。', '槽深改为６mm', '槽深改为 6 0 mm', '槽深改为 6mm。取消', '槽深改为0mm']) {
    check(!imp.pocketTarget(bad) && !imp.pocketCommand(bad) && !aim({ ...draft, message: bad }), bad)
  }
  for (const bad of ['槽深改为5.5mm', '把槽深改到4毫米', '把槽深改到12.01毫米']) {
    check(!aim({ ...draft, message: bad }), bad)
  }
  for (const [old, target, step, total] of [[5.5, 600, .5, 2], [5.5, 551, .01, 1.51],
    [6.01, 602, .01, 2.02], [6.29, 630, .01, 2.3], [5.5, 1200, 6.5, 8]]) {
    assert.deepEqual(plain(imp.pocketTargetChange(root, old, target)),
      { step_mm: step, after_mm: target / 100, total_mm: total })
    ++checks
  }
  for (const relative of ['再深1mm', '再加深 0.5 毫米', '再深一点']) {
    check(aim({ ...draft, message: relative }) && !imp.pocketTarget(relative), relative)
  }
}


function binding() {
  check(!aim(draft, before, 'stale'))
  check(!aim(draft, review([newer], rows)))
  check(!aim(draft, review([{ ...p, confirmation: undefined, confirmation_required: true }, newer], rows)))
  const other = pin(before, newer.request_id)
  check(!aim({ ...draft, trialOrigin: chat.candidateOrigin(newer.candidate), pocketChoice: other }, before, other))
  const rootPick = { message: intent, attachments: [{ ...source, checked: true }] }
  const rootDraft = { ...rootPick, message: first.text }
  const old = aim(rootDraft)
  check(old?.binding.face === face.entity_id, 'old root flow')
  const pending = chat.prepare(rootDraft, undefined, old, version)
  check(chat.matchesPartDesignRetry(pending, preview, root))
  for (const message of [intent, '把槽深改到6.001毫米', '把槽宽改到6毫米', '把槽深改到6毫米，偏移1毫米', '槽深改为0mm']) {
    check(!aim({ ...rootPick, message }), message)
    check(!chat.matchesPartDesignRetry(change(pending, 'payload.text', message), preview, root), message)
  }
  for (const [key, value] of [
    ['trialReply', first.pcb_trial.request_id], ['trialOrigin', undefined], ['trialOrigin.request_id', newer.request_id],
    ['trialOrigin.candidate_id', newer.candidate.candidate_id], ['trialOrigin.extra', true],
    ['pocketChoice', undefined], ['pocketChoice', other], ['attachments', rootPick.attachments], ['file', { checked: true }],
  ]) check(!aim(change(draft, key, value)), key)
  const frozen = plain(chat.prepare(draft, undefined, aim(draft), version))
  const retry = (pending, trials = before, current = choice) =>
    chat.matchesPartDesignRetry(pending, preview, root, current) &&
    chat.matchesCandidateRetry(pending, preview, trials, current, rows)
  check(retry(frozen) && !retry(frozen, before, other))
  const rotated = review([change(p, 'confirmation.confirmation_id', uid()), newer], rows)
  check(!retry(frozen, rotated, pin(rotated, p.request_id)))
  check(!retry(frozen, review([newer], rows)))
  for (const [key, value] of [
    ['payload.text', intent], ['payload.text', '槽深改为7mm'], ['payload.text', '再深0.5mm'],
    ['payload.submission_id', uid()], ['trial.target', undefined], ['trial.target.text', intent],
    ['trial.target.submissionId', uid()], ['trial.pocketChoice', other], ['trial.importKey', 'other'],
    ['trial.origin', chat.candidateOrigin(newer.candidate)], ['trial.root', 1], ['trial.replyTo', uid()],
    ['payload.source_context.expected_input_revision', 2], ['payload.source_context.clarification_of', uid()],
    ['payload.pcb_trial.reply_to', uid()], ['payload.pcb_trial.origin', undefined], ['payload.pcb_trial.origin.extra', 6],
    ['payload.pcb_trial.origin.request_id', newer.request_id], ['payload.pcb_trial.operand_mm', .5],
    ['payload.pcb_trial.project_id', uid()], ['payload.files', []], ['payload.attachments', first.attachments],
    ['providerVersion', uid()], ['selectedAgentMode', undefined],
  ]) check(!retry(change(frozen, key, value)), key)
  const ack = { ...row(q, spaced), submission_id: frozen.payload.submission_id }
  chat.checkedReceipt(ack, sid, frozen.payload, frozen.trial)
  for (const [key, value] of [
    ['text', intent], ['text', '再深0.5mm'], ['session_id', uid()], ['submission_id', uid()],
    ['pcb_trial.reply_to', uid()], ['pcb_trial.request_id', p.request_id], ['pcb_trial.root_message_id', 8],
    ['pcb_trial.origin', undefined], ['pcb_trial.origin.request_id', newer.request_id], ['pcb_trial.origin.extra', true],
    ['source_context.base_preview_id', uid()], ['source_context.source_commit_id', 'f'.repeat(40)],
    ['attachments', first.attachments],
  ]) {
    assert.throws(() => chat.checkedReceipt(change(ack, key, value), sid, frozen.payload, frozen.trial), key)
    ++checks
  }
}

function question() {
  const h = { ...common, request_id: uid(), message_id: 11, origin, status: 'awaiting_input',
    decision: { kind: 'ask', missing: ['operand_mm'] }, missing: ['operand_mm'], question: '请补充槽的加深量（毫米）。',
    lineage: { root_id: pid, parent_id: origin.candidate_id, before_mm: 5.5, step_mm: null, after_mm: null, total_mm: null } }
  const history = [...rows, row(h, '再深一点')]
  const trials = review([p, h, newer], history)
  const value = { message: intent, attachments: [], selectedQuestion: { requestId: h.request_id,
    version, importKey: imp.rootKey(root), pocket: { origin, choice, messageId: h.message_id,
      submissionId: history.at(-1).submission_id } } }
  const answer = chat.candidateAnswer({ ...value, message: '0.5 mm' }, history, trials, root)
  check(answer?.trialReply === h.request_id)
  check(!chat.candidateAnswer(value, history, trials, root))
  check(!chat.trialTarget(preview, project, { ...value, ...answer }, history, trials, root, choice))
  const fresh = chat.trialTarget(preview, project, { ...value, ...draft }, history, trials, root, choice)
  check(fresh?.trial.origin.request_id === p.request_id && fresh.trial.reply_to === undefined)
}

function receipts() {
  const trials = review([q, newer, p])
  check(chat.checkedTrial(q, project, all.at(-1), root) === q)
  check(trials[q.request_id] === q && trials[newer.request_id] === newer)
  const checked = chat.reviewedNative(native.nativeTarget(session), trials, q)
  check(checked?.chain.length === 2 && checked.chain[0].trial === p && checked.chain[1].trial === q)
  check(native.nativeFile(checked, q.candidate) === q.candidate.native_file && !native.nativeFile(checked, p.candidate))
  check(q.lineage.step_mm === .5 && q.lineage.total_mm === 2 && q.candidate.removed_mm3 === 234)
  const visible = (state, records = all) => review([p, state, newer], records)[state.request_id]
  for (const [field, value] of [
    ['origin', undefined], ['origin.request_id', newer.request_id], ['origin.manifest_sha256', root.manifest_sha256],
    ['origin.extra', true], ['reply_to', uid()], ['project_id', uid()], ['session_id', uid()], ['message_id', 9],
    ['source_context.expected_input_revision', 2], ['lineage', undefined], ['lineage.root_id', uid()],
    ['lineage.parent_id', newer.candidate.candidate_id], ['lineage.step_mm', 6], ['lineage.total_mm', .5],
    ['lineage.after_mm', 6.5], ['lineage.before_mm', 4], ['decision', undefined], ['decision.kind', 'ask'],
    ['decision.operand_mm', 6], ['decision.operand_mm', 2], ['decision.op', 'set'], ['decision.driver_id', 'Pocket.Width'],
    ['candidate.before_mm', 4], ['candidate.after_mm', 6.5], ['candidate.floor_z_mm', -5.5],
    ['candidate.parent.identity', newer.candidate.identity], ['candidate.parent.manifest_sha256', root.manifest_sha256],
    ['candidate.removed_mm3', 936], ['candidate.native_file.sha256', p.candidate.native_file.sha256],
  ]) check(!visible(change(q, field, value)), field)
  for (const [field, value] of [
    ['0.attachments.0.source.view.point.2', -5.5], ['3.text', '把槽深改到7毫米'], ['3.text', '槽宽改为6mm'],
    ['3.text', '6 mm'], ['3.text', '再深6mm'], ['3.pcb_trial.reply_to', uid()], ['3.pcb_trial.origin', undefined],
    ['3.pcb_trial.origin.request_id', newer.request_id], ['3.pcb_trial.origin.extra', 'wrong'],
  ]) check(!visible(q, change(all, field, value)), field)
  // Perfectly consistent geometry, but it applied +6 to the chosen 5.5.
  const wrong = result(12, 1150, p.candidate)
  check(!visible(wrong, [...rows, row(wrong, intent)]))
  check(visible(wrong, [...rows, row(wrong, '再深6mm')]) === wrong)
  check(visible(q, [...rows, row(q, '再深0.5mm')]) === q)
  const old = { ...q, decision: undefined }
  check(visible(old, [...rows, row(old, '再深0.5mm')]) === old)
  check(!review([p, newer], change(rows, '1.text', intent))[p.request_id], 'root fallback in history')
  for (const status of ['queued', 'running']) {
    const job = { ...q, status, candidate: undefined, confirmation: undefined, confirmation_required: undefined }
    check(visible(job) === job)
    check(!visible(change(job, 'decision.operand_mm', 6)))
    check(!visible(change(job, 'lineage.total_mm', .5)))
    // Self-consistent step but the selected parent is actually 5.5.
    const swapped = { ...job, lineage: { ...job.lineage, before_mm: 5, step_mm: 1 },
      decision: { ...job.decision, operand_mm: 1 } }
    check(!visible(swapped))
  }
  const next = result(13, 651, q.candidate)
  const records = [...all, row(next, '槽深改为6.51mm')]
  const accepted = review([next, newer, q, p], records)
  check(accepted[next.request_id] === next && next.lineage.step_mm === .51 && next.lineage.total_mm === 2.51)
  const bad = review([next, newer, change(q, 'decision.operand_mm', 2), p], records)
  check(!bad[next.request_id] && !bad[q.request_id] && bad[p.request_id] === p && bad[newer.request_id] === newer)
}

grammar()
binding()
question()
receipts()
console.log(JSON.stringify({ checks, fixture: 'synthetic absolute depth and candidate lineage' }))
