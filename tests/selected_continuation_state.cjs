#!/usr/bin/env node
// Actual TypeScript validators and request freezer. The history is synthetic.
const assert = require('node:assert/strict')
const { createHash, randomUUID: uid, webcrypto } = require('node:crypto')
const { readFileSync } = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const web = path.resolve(__dirname, '../web')
const ts = require(require.resolve('typescript', { paths: [web] }))
const modules = {}
let serve, checks = 0
const env = vm.createContext({
  crypto: webcrypto, isSecureContext: true, location: { protocol: 'http:', hostname: '127.0.0.1' },
  performance, structuredClone, AbortController, AbortSignal, TextEncoder,
  require: id => modules[id] ?? {}, fetch: (...args) => serve(...args),
})
for (const [name, extra] of [
  ['api', 'loadSession'], ['providerAccess'], ['messageFiles'], ['selectedImport'], ['nativeDownload'],
  ['conversation', 'checkedTrial, reviewedTrials, trialTarget, prepare, matchesPartDesignRetry, matchesCandidateRetry, ' +
    'checkedReceipt, pocketSources, candidateAnswer'],
]) {
  const file = path.join(web, 'src/review', name + '.ts')
  const source = readFileSync(file, 'utf8') + (extra ? '\nexport { ' + extra + ' }\n' : '')
  const output = ts.transpileModule(source, {
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS },
  }).outputText
  env.exports = modules['./' + name] = {}
  vm.runInContext('(function(exports){\n' + output + '\n})(exports)', env, { filename: file })
}
const api = modules['./api'], chat = modules['./conversation'], access = modules['./providerAccess']
const imp = modules['./selectedImport'], native = modules['./nativeDownload']
const hash = name => createHash('sha256').update(name).digest('hex')
const plain = v => JSON.parse(JSON.stringify(v))
const check = (value, label) => { assert.ok(value, label); checks++ }
function change(row, key, value) {
  const result = structuredClone(row)
  const steps = key.split('.')
  const last = steps.pop()
  steps.reduce((row, part) => row[part], result)[last] = value
  return result
}
const sid = uid(), project = uid(), pid = uid(), aid = uid(), model = uid(), version = uid()
const scope = { sessionId: sid, projectId: project }
const token = 'loopback-fixture'
const context = { base_preview_id: pid, source_commit_id: 'a'.repeat(40), expected_input_revision: 1 }
const rootIdentity = {
  model_uid: 'local-pocket-' + uid(), preview_id: 'preview-' + hash('R'), part_id: 'Body',
  version: 'rect-pocket-v1', geometry_sha256: hash('R/brep'),
}
const root = {
  kind: rootIdentity.version, preview_id: pid, input_revision: 1, source_commit_id: context.source_commit_id,
  manifest_sha256: hash('R/manifest'), input_sha256: hash('upload'), cad_identity: rootIdentity,
  depth_mm: 4, max_depth_mm: 11, floor_area_mm2: 400,
}
const face = { kind: 'face', entity_id: 'Body/face-0011' }
const preview = {
  id: pid, model_uid: model, session_id: sid, attempt_id: aid, base_preview_id: null, binding_status: 'bound',
  input_revision: 1, source_commit_id: root.source_commit_id, cad_identity: rootIdentity,
  geometry_refs: [face], parameters: { units: 'mm', pocket_depth_mm: 4 },
  snapshot: { manifest_sha256: root.manifest_sha256, artifacts: ['model.brep', 'model.FCStd'].map(name => ({
    name, download_url: '/v1/previews/' + pid + '/artifacts/' + name,
    sha256: name === 'model.brep' ? rootIdentity.geometry_sha256 : hash('R/native'), byte_length: 100,
  })) },
}
const session = {
  id: sid, projectId: project, status: { id: sid, state: 'idle', model_uid: model, input_revision: 1,
    current_preview_id: pid, current_attempt_id: aid, selected_root: root, selected_native_available: true,
    selected_agent_mode: 'responses-v1', pcb_trial_available: true, pcb_trial_history_available: true,
    selected_pocket_continuation: 'resume-v1' },
  attempts: { [aid]: { id: aid, session_id: sid, state: 'completed', base_preview_id: null, input_revision: 1 } },
  events: [], previews: [preview], selectedSource: { preview_id: pid, source: {
    model_uid: model, source_commit_id: root.source_commit_id, parent_commit_id: null } },
}
const attachment = { id: uid(), preview_id: pid, source: { kind: 'annotation', view: { point: [23.5, 16, -4] },
  annotation: { reference: { ...face, preview_id: pid } } } }
attachment.source.annotation.id = attachment.id
const first = { id: 1, role: 'user', text: '这个槽再深一点', session_id: sid, submission_id: uid(), attachments: [attachment],
  source_context: context, pcb_trial: { request_id: uid(), root_message_id: 1 }, source_dispatch: { status: 'disabled' } }

function result(id, after, prior, confirmed = true) {
  const request = uid()
  const origin = prior && chat.candidateOrigin(prior.candidate)
  const before = prior?.candidate.after_mm ?? 4
  const identity = { ...rootIdentity, version: 'rect-pocket-v2', geometry_sha256: hash(request + 'brep'),
    preview_id: 'preview-' + hash(request + 'candidate') }
  const candidate = {
    request_id: request, candidate_id: identity.preview_id, identity, manifest_sha256: hash(request + 'manifest'),
    parent: { identity: prior?.candidate.identity ?? rootIdentity,
      manifest_sha256: prior?.candidate.manifest_sha256 ?? root.manifest_sha256 },
    before_mm: before, after_mm: after, pocket_depth_mm: after, floor_z_mm: -after,
    removed_mm3: 400 * (after - before), native_file: {
      name: 'model.FCStd', media_type: 'application/octet-stream', sha256: hash(request + 'native'), byte_length: 1000,
    },
    artifacts: ['model.glb', 'model.stl', 'model.brep', 'geometry-index.json'].map(name => ({
      name, byte_length: 100, download_url: chat.trialPath(sid, request) + '/artifacts/' + name,
      sha256: name === 'model.brep' ? identity.geometry_sha256 : hash(request + name),
    })),
  }
  const state = {
    request_id: request, root_message_id: 1, message_id: id, project_id: project, session_id: sid,
    source_context: context, manifest_sha256: root.manifest_sha256, status: 'preview_only', write_supported: false,
    reply_to: prior ? null : first.pcb_trial.request_id, ...(origin && { origin }), candidate,
    lineage: { root_id: pid, parent_id: prior?.candidate.candidate_id ?? pid, before_mm: before, after_mm: after,
      step_mm: (Math.round(after * 100) - Math.round(before * 100)) / 100, total_mm: (Math.round(after * 100) - 400) / 100 },
    confirmation_required: !confirmed,
  }
  if (confirmed) state.confirmation = {
    status: 'confirmed', confirmation_id: uid(), submission_id: uid(), session_id: sid, project_id: project,
    request_id: request, candidate_id: candidate.candidate_id, manifest_sha256: candidate.manifest_sha256, write_supported: false,
  }
  return state
}
const row = s => ({ ...first, id: s.message_id, text: s.origin ? '再深1mm' : '2 毫米', submission_id: uid(), attachments: [],
  pcb_trial: { request_id: s.request_id, root_message_id: s.root_message_id, ...(s.origin && { origin: { ...s.origin } }) } })
const p = result(2, 6), sibling = result(3, 5.5), q = result(4, 7, p)
const records = [first, row(p), row(sibling), row(q)]
const origin = chat.candidateOrigin(p.candidate)
function review(states, rows = records, owner = session) {
  return chat.reviewedTrials(owner, project, rows, Object.fromEntries(states.map(s => [s.request_id, s])))
}
function sources(owner = session, rows = records, states = [p, sibling, q]) {
  return Object.fromEntries(chat.pocketSources(owner, rows, review(states, rows, owner)))
}

function verifyEdges() {
  check(imp.boundRoot(session) === root)
  const parent = chat.checkedTrial(p, project, records[1], root)
  const child = chat.checkedTrial(q, project, records[3], root)
  check(parent === p && child === q)
  const resolved = review([q, sibling, p])
  check(resolved[q.request_id] === q && resolved[p.request_id] === p)
  // The child may arrive before its parent. Arrival order cannot replace a missing edge.
  check(!review([q, sibling])[q.request_id])
  check(!review([p, q], records.slice(1))[q.request_id])
  check(!review([p, q], [first, records[3], records[1]])[q.request_id])
  check(!review([p, q], records, change(session, 'status.input_revision', 2))[q.request_id])
  const earlier = { ...q, message_id: 1 }
  check(!review([p, earlier], [first, records[1], row(earlier)])[q.request_id])
  const second = result(5, 7.5, q)
  const chainRows = [...records, { ...row(second), text: '再加深 0.5 毫米' }]
  const complete = review([second, q, p], chainRows)
  check(complete[second.request_id] === second, 'the third generation uses the confirmed second')
  check(!review([p, second], chainRows)[second.request_id], 'missing immediate parent')
  check(!review([q, second], chainRows)[second.request_id], 'missing first ancestor')
  for (const [after, valid] of [[6, false], [6.001, false], [6.01, true], [11, true], [11.01, false], [12, false]]) {
    const c = result(4, after, p)
    check(!!review([p, c], [first, records[1], row(c)])[c.request_id] === valid, String(after))
  }
  const unconfirmed = { ...p, confirmation_required: true, confirmation: undefined }
  const old = change(p, 'candidate.native_file', undefined)
  for (const bad of [unconfirmed, old, change(p, 'candidate.native_file.sha256', root.input_sha256),
    change(p, 'candidate.native_file.sha256', hash('R/native')), change(p, 'candidate.native_file.download_url', '/replace'),
    change(p, 'confirmation.request_id', sibling.request_id), change(p, 'confirmation.write_supported', true)]) {
    check(!review([bad, q])[q.request_id], 'unverified parent')
    check(!sources(session, records, [bad])[p.request_id])
  }
  check(review([old])[p.request_id] === old, 'keep four-asset history')
  const unselected = { ...q, confirmation_required: true, confirmation: undefined }
  check(review([p, unselected])[q.request_id] === unselected)
  for (const [key, value] of [
    ['origin', undefined], ['origin.request_id', sibling.request_id], ['origin.request_id', q.request_id],
    ['origin.candidate_id', rootIdentity.preview_id], ['origin.manifest_sha256', root.manifest_sha256],
    ['origin.extra', 'unknown'], ['origin.confirmation_id', p.confirmation.confirmation_id], ['reply_to', p.request_id],
    ['project_id', uid()], ['session_id', uid()], ['root_message_id', 2], ['message_id', 3],
    ['source_context.base_preview_id', rootIdentity.preview_id], ['source_context.source_commit_id', 'f'.repeat(40)],
    ['manifest_sha256', p.candidate.manifest_sha256], ['write_supported', true],
    ['candidate.parent.identity', rootIdentity], ['candidate.parent.identity', sibling.candidate.identity],
    ['candidate.parent.identity.geometry_sha256', sibling.candidate.identity.geometry_sha256],
    ['candidate.parent.manifest_sha256', sibling.candidate.manifest_sha256],
    ['candidate.identity.geometry_sha256', p.candidate.identity.geometry_sha256], ['candidate.identity.version', 'rect-pocket-v1'],
    ['candidate.candidate_id', p.candidate.candidate_id], ['candidate.manifest_sha256', p.candidate.manifest_sha256],
    ['candidate.native_file', undefined], ['candidate.native_file.sha256', p.candidate.native_file.sha256],
    ['candidate.native_file.sha256', hash('R/native')], ['candidate.native_file.sha256', root.input_sha256],
    ['candidate.native_file.path', '/arbitrary'], ['candidate.native_file.byte_length', 32769],
    ['candidate.before_mm', 4], ['candidate.before_mm', 5.5], ['candidate.after_mm', 6.5],
    ['candidate.removed_mm3', 1200], ['candidate.removed_mm3', 600], ['candidate.floor_z_mm', -6],
    ['candidate.pocket_depth_mm', 6], ['candidate.artifacts.2.sha256', p.candidate.identity.geometry_sha256],
    ['candidate.artifacts.0.download_url', p.candidate.artifacts[0].download_url],
    ['lineage', undefined], ['lineage.root_id', rootIdentity.preview_id], ['lineage.parent_id', pid],
    ['lineage.before_mm', 4], ['lineage.after_mm', 5], ['lineage.step_mm', 3], ['lineage.total_mm', 1],
    ['confirmation.confirmation_id', p.confirmation.confirmation_id], ['confirmation.request_id', p.request_id],
    ['confirmation.submission_id', p.confirmation.submission_id], ['confirmation.project_id', uid()],
  ]) {
    const broken = change(q, key, value)
    check(!review([p, sibling, broken])[q.request_id], key)
  }
  for (const [key, value] of [
    ['0.submission_id', undefined], ['1.submission_id', undefined], ['0.role', 'assistant'], ['1.role', 'assistant'],
    ['3.pcb_trial.origin', undefined], ['3.pcb_trial.origin.path', 'bad'], ['3.pcb_trial.reply_to', p.request_id],
    ['3.attachments', [attachment]], ['3.files', [{}]], ['3.session_id', uid()], ['0.attachments', []],
    ['0.attachments.0.source.annotation.reference.entity_id', 'Body/face-0022'], ['0.pcb_trial.origin', origin],
    ['0.attachments.0.source.view.point.2', -6], ['0.attachments.0.source.annotation.id', uid()],
    ['0.source_context.source_commit_id', 'f'.repeat(40)], ['1.attachments', [attachment]],
  ]) check(!review([p, q], change(records, key, value))[q.request_id], key)
  for (const bad of [change(q, 'origin', undefined), change(q, 'lineage', undefined), change(q, 'reply_to', p.request_id)]) {
    assert.throws(() => chat.checkedTrial(bad, project, records[3], root))
  }
  const swapped = change(q, 'origin', chat.candidateOrigin(sibling.candidate))
  check(!review([p, sibling, swapped], [...records.slice(0, 3), row(swapped)])[q.request_id])
  const target = native.nativeTarget(session)
  check(native.nativeFile(target, p.candidate) === p.candidate.native_file)
  check(!native.nativeFile(target, q.candidate))
  check(native.nativeFile(chat.reviewedNative(target, complete, q), q.candidate) === q.candidate.native_file)
  check(native.nativeFile(chat.reviewedNative(target, complete, second), second.candidate) === second.candidate.native_file)
  check(!native.nativeFile(chat.reviewedNative(target, complete, q), second.candidate))
  check(!native.nativeFile(chat.reviewedNative(target, complete, second), q.candidate))
  check(!native.nativeFile({ ...target, parent: sibling.candidate }, q.candidate))
  check(!native.nativeFile({ ...target, parent: q.candidate }, second.candidate))
}

function verifyChoice() {
  const evidence = sources()
  check(Object.keys(evidence).length === 3 && evidence[p.request_id] && evidence[sibling.request_id])
  check(evidence[q.request_id] && evidence[p.request_id] !== evidence[q.request_id])
  for (const [key, value] of [
    ['selected_pocket_continuation', undefined], ['selected_pocket_continuation', 'unknown'],
    ['selected_agent_mode', undefined], ['selected_native_available', false], ['pcb_trial_available', false],
    ['state', 'running'], ['current_preview_id', uid()], ['selected_import_available', true],
  ]) check(!Object.keys(sources(change(session, 'status.' + key, value))).length, key)
  check(!sources(session, change(records, '0.attachments.0.source.view.point.2', -6))[p.request_id])
  check(sources(session, change(records, '0.attachments.0.source.view.point.0', 22))[p.request_id] !== evidence[p.request_id])
  check(sources(session, records, [p])[p.request_id] === evidence[p.request_id])
  check(sources(session, records, [change(p, 'confirmation.confirmation_id', uid())])[p.request_id] !== evidence[p.request_id])
  check(sources(session, records, [change(p, 'candidate.native_file.sha256', hash('replacement'))])[p.request_id] !== evidence[p.request_id])
  check(sources(session, records, [change(p, 'candidate.artifacts.0.sha256', hash('other'))])[p.request_id] !== evidence[p.request_id])
  check(sources(session, records, [change(p, 'candidate.artifacts', [...p.candidate.artifacts].reverse())])[p.request_id] === evidence[p.request_id])
  const pin = hash(evidence[p.request_id])
  check(!native.continuationChoice(scope, pin))
  access.unlockNative(scope, token)
  check(!native.continuationChoice(scope, pin))
  access.unlock(token, version, { ...scope, projectId: uid() })
  check(!native.continuationChoice(scope, pin))
  access.unlock('foreign', version, scope)
  check(!native.continuationChoice(scope, pin))
  access.unlock(token, version, scope)
  const choice = native.continuationChoice(scope, pin)
  check(choice && !choice.includes(token) && !choice.includes(p.confirmation.confirmation_id))
  access.unlock(token, uid(), scope)
  check(native.continuationChoice(scope, pin) !== choice)
  access.unlock(token, version, scope)
  const draft = { message: '再深1mm', attachments: [], trialOrigin: origin, pocketChoice: choice }
  const trials = review([p, sibling, q])
  const build = (input, proof = choice, rows = records, states = trials) =>
    chat.trialTarget(preview, project, input, rows, states, root, proof)
  const target = build(draft)
  check(target && target.binding.root === first.id && target.binding.partDesign)
  assert.deepEqual(plain(target.trial), { project_id: project, manifest_sha256: root.manifest_sha256, origin: plain(origin) })
  for (const [key, value] of [
    ['trialOrigin', undefined], ['trialOrigin.request_id', sibling.request_id], ['trialOrigin.manifest_sha256', root.manifest_sha256],
    ['trialOrigin.extra', 'bad'], ['trialReply', first.pcb_trial.request_id], ['file', { checked: true }],
    ['attachments', [{ ...attachment.source, checked: true }]], ['pocketChoice', undefined], ['pocketChoice', 'foreign'],
  ]) check(!build(change(draft, key, value)), key)
  check(!build(draft, 'revoked'))
  check(!build(draft, choice, records.slice(1)))
  check(!build(draft, choice, change(records, '0.attachments.0.source.view.point.2', -6)))
  check(!build(draft, choice, records, { [p.request_id]: change(p, 'confirmation', undefined) }))
  const pending = chat.prepare(draft, undefined, target, version)
  const body = pending.payload
  const submission = body.submission_id
  assert.deepEqual(plain(body), { submission_id: submission, text: draft.message, attachments: [], source_context: context,
    pcb_trial: { project_id: project, manifest_sha256: root.manifest_sha256, origin: plain(origin) } })
  const retry = (x, proof = choice, states = trials) =>
    chat.matchesPartDesignRetry(x, preview, root, proof) && chat.matchesCandidateRetry(x, preview, states, proof)
  check(retry(pending))
  check(!retry(pending, 'changed'))
  check(!retry(pending, choice, review([sibling])))
  for (const [key, value] of [
    ['trial.origin.request_id', sibling.request_id], ['trial.pocketChoice', 'stale'], ['trial.root', 2],
    ['trial.importKey', 'wrong'], ['trial.sessionId', uid()], ['payload.attachments', [attachment]],
    ['payload.pcb_trial.reply_to', first.pcb_trial.request_id], ['payload.pcb_trial.origin.extra', 'filename'],
    ['payload.pcb_trial.origin', undefined], ['payload.pcb_trial.origin.candidate_id', sibling.candidate.candidate_id],
    ['payload.pcb_trial.manifest_sha256', p.candidate.manifest_sha256], ['payload.source_context.source_commit_id', '9'.repeat(40)],
    ['payload.pcb_trial.confirmation_id', p.confirmation.confirmation_id], ['payload.files', [{}]], ['selectedAgentMode', undefined],
  ]) check(!retry(change(pending, key, value)), key)
  const receipt = { ...records[3], submission_id: submission }
  chat.checkedReceipt(receipt, sid, body, pending.trial)
  for (const [field, value] of [
    ['pcb_trial.origin', undefined], ['pcb_trial.origin', chat.candidateOrigin(sibling.candidate)],
    ['pcb_trial.origin.key', 'bad'], ['pcb_trial.root_message_id', 2], ['pcb_trial.reply_to', p.request_id],
    ['pcb_trial.request_id', p.request_id], ['source_context.base_preview_id', rootIdentity.preview_id],
  ]) assert.throws(() => chat.checkedReceipt(change(receipt, field, value), sid, body, pending.trial))
  access.revokeNative(access.nativeAccess())
  check(!native.continuationChoice(scope, pin))
}

function verifyChain() {
  const chain = [p, q]
  const rows = [...records]
  for (let depth = 3; depth <= 9; depth++) {
    const next = result(2 + depth, 6 + depth / 2, chain.at(-1))
    rows.push({ ...row(next), text: '再加深 0.5 毫米' })
    chain.push(next)
  }
  const all = [sibling, ...chain].reverse()
  const trials = review(all, rows)
  const evidence = sources(session, rows, all)
  const target = native.nativeTarget(session)
  const third = chain[2], last = chain[7], over = chain[8]
  check(imp.pocketGenerationLimit === 8)
  check(last.candidate.after_mm === 10 && last.candidate.after_mm < root.max_depth_mm)
  for (const [i, item] of chain.slice(0, 8).entries()) {
    check(trials[item.request_id] === item, 'admit generation ' + (i + 1))
    const selected = chat.reviewedNative(target, trials, item)
    check(selected?.chain.length === i + 1)
    assert.deepEqual(plain(selected.chain.map(link => link.candidate.request_id)),
      chain.slice(0, i + 1).map(x => x.request_id))
    check(native.nativeFile(selected, item.candidate) === item.candidate.native_file)
    check(!native.nativeFile(selected, sibling.candidate))
    check(Boolean(evidence[item.request_id]) === (i < 7), 'source below limit')
    check(!evidence[item.request_id]?.includes(sibling.request_id))
    if (item === last) continue
    const missing = review(all.filter(x => x !== item), rows)
    check(!missing[last.request_id] && !chat.reviewedNative(target, missing, last))
    check(missing[sibling.request_id] === sibling)
    const unconfirmed = { ...item, confirmation_required: true, confirmation: undefined }
    const waiting = review(all.map(x => x === item ? unconfirmed : x), rows)
    check(waiting[item.request_id] === unconfirmed && !waiting[last.request_id])
    check(!sources(session, rows, all.map(x => x === item ? unconfirmed : x))[last.request_id])
  }
  check(!trials[over.request_id] && !evidence[over.request_id] && !chat.reviewedNative(target, trials, over))
  check(evidence[sibling.request_id] === sources()[sibling.request_id])
  for (const message of ['再深一些', '再加深 0.5 毫米']) {
    const before = chain[6]
    const proof = hash(evidence[before.request_id]) + '/' + version
    const draft = { message, attachments: [], trialOrigin: chat.candidateOrigin(before.candidate), pocketChoice: proof }
    const bound = chat.trialTarget(preview, project, draft, rows, trials, root, proof)
    check(bound)
    const forged = chat.prepare(draft, undefined, bound, version)
    check(chat.matchesCandidateRetry(forged, preview, trials, proof, rows))
    // A stale or fabricated choice cannot bypass the cap at either entry.
    draft.trialOrigin = chat.candidateOrigin(last.candidate)
    check(!chat.trialTarget(preview, project, draft, rows, trials, root, proof))
    forged.trial.origin = forged.payload.pcb_trial.origin = draft.trialOrigin
    check(!chat.matchesCandidateRetry(forged, preview, trials, proof, rows))
  }
  const terminal = chat.reviewedNative(target, trials, last)
  check(!native.nativeFile({ ...terminal, chain: terminal.chain.slice(1) }, last.candidate))
  check(!native.nativeFile({ ...terminal, chain: [...terminal.chain, terminal.chain.at(-1)] }, last.candidate))
  check(!native.nativeFile({ ...terminal, chain: terminal.chain.filter((_, i) => i !== 3) }, last.candidate))
  for (const [path, value] of [
    ['sessionId', uid()], ['projectId', uid()], ['root.preview_id', uid()], ['root.input_sha256', hash('other upload')],
    ['root.manifest_sha256', hash('other root')], ['rootSha', hash('other native')],
  ]) check(!chat.reviewedNative(change(target, path, value), trials, last), path)
  for (const [path, value] of [
    ['candidate.native_file.sha256', p.candidate.native_file.sha256],
    ['candidate.native_file.sha256', root.input_sha256], ['candidate.native_file.sha256', target.rootSha],
    ['confirmation.confirmation_id', p.confirmation.confirmation_id],
    ['confirmation.submission_id', p.confirmation.submission_id],
    ['origin.request_id', last.request_id], ['confirmation.session_id', uid()], ['project_id', uid()],
    ['session_id', uid()], ['candidate.parent.identity', root.cad_identity],
    ['candidate.native_file', undefined], ['candidate.parent.manifest_sha256', p.candidate.manifest_sha256],
    ['lineage.total_mm', 0.5], ['lineage.step_mm', 3.5], ['lineage.before_mm', 4],
  ]) {
    const bad = change(third, path, value)
    const rejected = review(all.map(x => x === third ? bad : x), rows)
    check(!rejected[third.request_id] && !rejected[last.request_id], path)
    check(rejected[q.request_id] === q && rejected[sibling.request_id] === sibling)
  }
  // Independently rotated but well-formed ancestor evidence must change the
  // frozen choice of every descendant without affecting another branch.
  for (const [path, value] of [
    ['confirmation.confirmation_id', uid()], ['confirmation.submission_id', uid()],
    ['candidate.native_file.sha256', hash('rotated native')], ['candidate.artifacts.0.sha256', hash('rotated mesh')],
  ]) {
    const next = sources(session, rows, all.map(x => x === p ? change(x, path, value) : x))
    for (const x of chain.slice(0, 7)) check(next[x.request_id] && next[x.request_id] !== evidence[x.request_id], path)
    check(next[sibling.request_id] === evidence[sibling.request_id])
  }
  // The later copy of a conflicting id must invalidate earlier descendants
  // even if the list used for display was already deduplicated.
  const raw = copy => chat.reviewedTrials(session, project, rows, trials, [...rows, copy])
  const original = rows[3]
  check(raw(structuredClone(original))[last.request_id] === last)
  check(raw(Object.fromEntries(Object.entries(original).reverse()))[last.request_id] === last)
  for (const copy of [
    { ...original, id: 77, submission_id: uid() },
    { ...original, id: 78, pcb_trial: { ...original.pcb_trial, request_id: uid() } },
    { ...original, text: '再深2mm' }, { ...original, session_id: uid() },
    change(first, 'attachments.0.source.view.point.0', 42),
  ]) {
    const rejected = raw(copy)
    check(!rejected[q.request_id] && !rejected[last.request_id])
  }
  // The same shape on an unrelated sibling is never an alternative parent.
  const identical = result(3, 6)
  identical.candidate.identity = { ...p.candidate.identity }
  identical.candidate.candidate_id = identical.confirmation.candidate_id = p.candidate.candidate_id
  identical.candidate.artifacts[2].sha256 = p.candidate.identity.geometry_sha256
  const parallel = [first, records[1], row(identical), ...rows.slice(3)]
  const coexist = review([identical, ...chain], parallel)
  check(coexist[identical.request_id] === identical && coexist[last.request_id] === last)
  check(!review([identical, ...chain.slice(1)], parallel)[last.request_id])
  const swapped = change(q, 'origin.request_id', identical.request_id)
  check(!review([identical, p, swapped], change(parallel, '3.pcb_trial.origin.request_id', identical.request_id))[q.request_id])
  const cyclic = change(q, 'origin.request_id', third.request_id)
  const cycle = review([p, cyclic, third], change(rows, '3.pcb_trial.origin.request_id', third.request_id))
  check(cycle[p.request_id] === p && !cycle[q.request_id] && !cycle[third.request_id])
  const future = result(6, 7, p)
  const past = result(5, 8, future)
  for (const order of [[row(past), row(future)], [row(future), row(past)]]) {
    const backward = review([future, past, p], [...records.slice(0, 2), ...order])
    check(backward[future.request_id] === future && !backward[past.request_id])
  }
}

async function verifyPrivateReceipts() {
  const t = result(5, 7.5, q)
  const rows = [...records, { ...row(t), text: '再加深 0.5 毫米' }]
  const trials = review([t, q, p], rows)
  const target = chat.reviewedNative(native.nativeTarget(session), trials, t)
  access.unlockNative(scope, token)
  const action = native.nativeAction(target, access.nativeAccess(), new AbortController().signal)
  let attempts = 0
  serve = async () => { attempts++; throw Error('unexpected transport') }
  for (const other of [p, q, sibling]) {
    // Even a plausible copy of T's receipt with just one substituted UUID
    // must be rejected locally, before a single private POST.
    for (const field of ['submission_id', 'confirmation_id']) {
      const swapped = { ...t.confirmation, [field]: other.confirmation[field] }
      await assert.rejects(async () => chat.downloadNative(action, t.candidate, swapped), /无法核对/)
      check(!attempts)
    }
    await assert.rejects(async () => chat.downloadNative(action, other.candidate, other.confirmation), /无法核对/)
    check(!attempts)
  }
  await assert.rejects(() => chat.confirmTrial(sid, project, t.candidate, uid(), action), /无法核对/)
  check(!attempts)
  access.revokeNative(access.nativeAccess())
}

async function verifyCache() {
  let status = session.status
  serve = async url => {
    if (url.endsWith('/events?after=0')) return Response.json([])
    if (url.endsWith('/source-version')) return Response.json(session.selectedSource)
    if (url.endsWith('/attempts/' + aid)) return Response.json(session.attempts[aid])
    assert.equal(url, '/v1/sessions/' + sid)
    return Response.json(status)
  }
  const load = previous => api.loadSession({ id: sid, projectId: project }, AbortSignal.timeout(3000), previous)
  let previous = session
  for (const mode of [undefined, 'live-v1', 'resume-v1', 'unsupported', undefined]) {
    status = { ...status, selected_pocket_continuation: mode }
    const current = await load(previous)
    check(current !== previous && current.status.selected_pocket_continuation === mode)
    check(await load(current) === current)
    previous = current
  }
}

async function main() {
  verifyEdges()
  verifyChoice()
  verifyChain()
  await verifyPrivateReceipts()
  await verifyCache()
  console.log(JSON.stringify({ checks, fixture: 'synthetic rectangular pocket history' }))
}

main().catch(error => {
  console.error(error)
  process.exitCode = 1
})
