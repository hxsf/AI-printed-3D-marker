#!/usr/bin/env node
// node tests/trial_review_state.cjs --output NEW_DIRECTORY [--browser | --baseline]
// --browser additionally uses the built web/dist, target/debug (--features
// pcb-inspect), Python Playwright, Chromium and the project's local FreeCAD.
// --baseline runs the real f411f51 negative cases instead of the controlled
// responses. Don't use it after integrating support for the new endpoints.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { spawnSync } = require('node:child_process');
const { createHash, randomUUID } = require('node:crypto');
const repo = path.resolve(__dirname, '..');
const ts = require(require.resolve('typescript', { paths: [path.join(repo, 'web')] }));
const [, , option, destination, browser] = process.argv;
assert(option === '--output' && destination && (!browser || ['--browser', '--baseline'].includes(browser)) && process.argv.length <= 5);
const out = path.resolve(destination);
assert(!fs.existsSync(out), 'Use a new output directory');
fs.mkdirSync(out, { recursive: true, mode: 0o700 });
const plain = value => JSON.parse(JSON.stringify(value));
const code = [], sources = {}, tests = [];
function extract(file, names) {
  const source = fs.readFileSync(path.join(repo, 'web/src/review', file), 'utf8');
  sources[file] = createHash('sha256').update(source).digest('hex');
  const ast = ts.createSourceFile(file, source, ts.ScriptTarget.Latest, true);
  const todo = new Set(names.split(' '));
  function visit(n) {
    const name = ts.isVariableStatement(n) && n.parent === ast ? n.declarationList.declarations[0].name.getText(ast)
      : (ts.isFunctionDeclaration(n) || ts.isClassDeclaration(n)) && n.name?.getText(ast);
    if (todo.delete(name)) code.push(n.getText(ast));
    ts.forEachChild(n, visit);
  }
  visit(ast);
  assert.deepEqual([...todo], [], file);
}
extract('api.ts', 'RequestError sameIdentity sameRevision writeError errorMessage loadSession needsRefresh');
extract('conversation.ts', 'candidateOrigin candidateAnswer sameOrigin draftAttachment canSend requestId trialFace trialTarget prepare matchesCandidateRetry matchesTrialReceipt ' +
  'checkedReceipt matchesTrial matchesConfirmation matchesCandidate checkedTrial reviewedTrials confirmationId confirmTrial trialPath messagesPath send');
extract('App.tsx', 'nativeTrial messagePcbPreview sendMessage');
const script = new vm.Script(ts.transpileModule(code.join('\n') +
  '\nglobalThis.prod = { RequestError, checkedTrial, reviewedTrials, candidateOrigin, candidateAnswer, sendMessage, confirmTrial, confirmationId, loadSession };',
  { compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS } }).outputText);
const sid = 'owner', project = 'project', sha = c => c.repeat(64);
const context = { base_preview_id: 'formal', source_commit_id: 'abc', expected_input_revision: 7 };
const base = { project_id: project, manifest_sha256: sha('a') };
const relative = '再沿装配 X 负方向移 1 mm';
function fixture() {
  const face = { kind: 'face', entity_id: 'Board/face-0006' };
  const identity = { model_uid: 'public-freecad-pcb', version: 'pcb-v1', preview_id: 'v1',
    part_id: 'pcb-assembly', geometry_sha256: sha('0') };
  const preview = { id: 'formal', session_id: sid, cad_identity: identity, input_revision: 7, source_commit_id: 'abc',
    snapshot: { manifest_sha256: base.manifest_sha256 }, base_preview_id: null, binding_status: 'bound', geometry_refs: [face] };
  const session = { id: sid, projectId: project, status: { id: sid, current_preview_id: preview.id, input_revision: 7,
    state: 'idle', pcb_trial_available: true }, previews: [preview], attempts: {}, events: [] };
  const storage = new Map();
  const s = { exports: {}, AbortSignal, structuredClone, performance, crypto: { randomUUID }, session, sessionId: sid,
    projectId: project, preview, pcbEnabled: true, views: {}, editors: {}, sourceTargets: { current: { [sid]: null } },
    selectedSession: { project: { project_id: project }, source: { id: sid, projectId: project },
      member: { session_id: sid, project_id: project } }, directory: { changed() {} }, data: {}, frozen: undefined,
    localStorage: { getItem: k => storage.get(k), setItem: (k, v) => storage.set(k, v) },
    messages: [], trials: {}, requests: [], inFlight: { current: new Set() }, activity: {},
    problem: undefined, selection: undefined, sameFiles: (owner, a, b) => owner === sid && !a && !b,
    activeProvider() { throw new Error('A trial must not reach the provider'); },
    updateDraft(id, update) { assert.equal(id, sid); s.draft = update(s.draft); },
    setActivity(update) { s.activity = update(s.activity); },
    setReceived(update) { s.messages = update({ [sid]: s.messages })[sid]; },
    async json(url, signal, body, auth) {
      assert.equal(auth, undefined);
      if (!body) return s.read(url);
      s.requests.push({ url, body: plain(body) });
      if (s.fail) throw s.fail;
      if (url.endsWith('/confirm')) return { ...body, request_id: s.x16.request_id, session_id: sid,
        status: 'confirmed', confirmation_id: randomUUID(), write_supported: false, ...s.patch };
      const pcb_trial = { request_id: randomUUID(), root_message_id: 1, origin: body.pcb_trial.origin, ...s.patch };
      return { session_id: sid, id: 10, text: body.text, submission_id: body.submission_id, source_context: context,
        attachments: [], source_dispatch: { status: 'no_action' }, pcb_trial };
    },
  };
  script.runInNewContext(s);
  const pick = { id: 'a', preview_id: preview.id, source: { kind: 'annotation', view: { point: [18,11,13] },
    annotation: { id: 'a', reference: { preview_id: preview.id, ...face } } } };
  function record(id, tag, x, from) {
    const rid = randomUUID();
    const origin = from && s.prod.candidateOrigin(from.candidate);
    const row = { id, session_id: sid, source_context: { ...context }, attachments: id === 1 ? [pick] : [],
      pcb_trial: { request_id: rid, root_message_id: 1, origin } };
    s.messages.push(row);
    const state = { ...row.pcb_trial, ...base, source_context: { ...context }, session_id: sid, message_id: id,
      write_supported: false, status: 'awaiting_input', missing: ['direction'] };
    if (x) {
      const candidate = 'preview-' + sha(tag), geometry = x === 15 ? sha('f') : sha('e');
      const parent = from?.candidate ?? { identity, manifest_sha256: base.manifest_sha256 };
      Object.assign(state, { status: 'preview_only', confirmation_required: true, missing: [],
        candidate: { request_id: rid, candidate_id: candidate, manifest_sha256: sha(tag),
          identity: { ...identity, version: 'pcb-v2', preview_id: candidate, geometry_sha256: geometry },
          parent: { identity: { ...parent.identity }, manifest_sha256: parent.manifest_sha256 },
          before_mm: parent.after_mm ?? 20, after_mm: x, gap_mm: 18 - x, overlap_mm3: 0,
          artifacts: ['model.glb', 'model.stl', 'model.brep', 'geometry-index.json'].map(name => ({
            name, sha256: geometry, byte_length: 131, download_url: '/v1/sessions/owner/pcb-trials/' + rid + '/artifacts/' + name })) } });
    }
    s.trials[rid] = s.prod.checkedTrial(state, project, row);
    return state;
  }
  s.record = record;
  s.x16 = record(1, 'b', 16);
  s.x15 = record(2, 'c', 15);
  s.origin = plain(s.prod.candidateOrigin(s.x16.candidate));
  s.draft = { message: relative, textVersion: 'one', attachments: [], trialOrigin: plain(s.origin) };
  s.conversation = { get draft() { return s.draft; }, send: s.send };
  s.review = () => s.trials = s.prod.reviewedTrials(session, project, s.messages, s.trials);
  s.review();
  return s;
}
async function test(name, check) {
  try { await check(fixture()); tests.push({ name, status: 'passed' }); }
  catch (error) { tests.push({ name, status: 'failed', error: error.stack }); }
}
async function run() {
  await test('earlier candidate is explicit and client extras are never trusted', async s => {
    Object.assign(s.draft.trialOrigin, { path: 'not-a-source', driver_id: 'untrusted', after_mm: 0 });
    s.draft = plain(s.draft);
    assert.ok(await s.prod.sendMessage());
    const payload = s.requests[0].body;
    assert.deepEqual(payload, { submission_id: payload.submission_id, text: relative, attachments: [],
      source_context: context, pcb_trial: { ...base, origin: s.origin } });
    assert.equal(s.draft.trialOrigin, undefined);
  });
  await test('identical X15 geometry still has two distinct parents', async s => {
    const via16 = s.record(3, 'd', 15, s.x16);
    const states = s.review();
    const child = states[via16.request_id].candidate, direct = states[s.x15.request_id].candidate;
    assert.equal(child.identity.geometry_sha256, direct.identity.geometry_sha256);
    assert.notEqual(child.candidate_id, direct.candidate_id);
    assert.deepEqual([child.after_mm-child.before_mm, direct.after_mm-direct.before_mm], [-1, -5]);
    assert.equal(child.parent.identity.preview_id, s.origin.candidate_id);
    assert.equal(direct.parent.identity.preview_id, 'v1');
    s.draft = { trialReply: via16.request_id, message: '更正原版总位移为 5 毫米', attachments: [] };
    assert.ok(await s.prod.sendMessage());
    assert.deepEqual(s.requests[0].body.pcb_trial, { ...base, reply_to: via16.request_id });
  });
  await test('lost acknowledgement, refresh and newer text retain the precise submission', async s => {
    s.fail = new Error('lost'); await s.prod.sendMessage();
    assert.ok(s.draft.pending);
    s.draft = plain(s.draft); s.draft.message = '后写草稿'; s.draft.textVersion = 'two';
    s.draft.attachments.push({ checked: true, annotation: s.messages[0].attachments[0].source.annotation }); s.fail = undefined;
    s.projectId = 'other'; await s.prod.sendMessage(); assert.equal(s.requests.length, 1);
    s.projectId = project; s.sessionId = 'other'; await s.prod.sendMessage(); assert.equal(s.requests.length, 1);
    s.sessionId = sid; s.session.status.current_preview_id = 'new'; await s.prod.sendMessage();
    assert.equal(s.requests.length, 1); s.session.status.current_preview_id = 'formal';
    assert.ok(await s.prod.sendMessage()); assert.deepEqual(s.requests[0], s.requests[1]);
    assert.equal(s.draft.message, '后写草稿'); assert.equal(s.draft.attachments.length, 1);
  });
  for (const explicit of [false, true]) await test('direction inherits the question origin, explicit=' + explicit, async s => {
    const q = s.record(3, null, null, s.x16);
    s.review();
    s.draft = { message: '沿装配 X 负方向', attachments: [],
      ...(explicit ? { trialReply: q.request_id, trialOrigin: s.origin } : {}) };
    if (!explicit) {
      const answer = s.prod.candidateAnswer(s.draft, s.messages, s.trials);
      assert.deepEqual(plain(answer), { trialReply: q.request_id, trialOrigin: s.origin });
      s.draft = { ...s.draft, ...answer };
      s.conversation.answeringCandidate = true;
    }
    assert.ok(await s.prod.sendMessage());
    assert.deepEqual(s.requests[0].body.pcb_trial, { ...base, origin: s.origin, reply_to: q.request_id });
  });
  for (const [name, change] of Object.entries({
    'missing request': s => delete s.trials[s.origin.request_id],
    'missing original message': s => s.messages.shift(),
    'different candidate': s => s.draft.trialOrigin.candidate_id = s.x15.candidate.candidate_id,
    'different request, unchanged identity': s => s.draft.trialOrigin.request_id = s.x15.request_id,
    'changed manifest': s => s.draft.trialOrigin.manifest_sha256 = sha('1'),
    'different project': s => s.selectedSession.member.project_id = 'other',
    'sibling session': s => s.selectedSession.member.session_id = 'sibling',
    'changed root, same manifest': s => s.session.status.current_preview_id = 'other',
    'changed original commit': s => s.preview.source_commit_id = 'other',
    'stale revision': s => s.session.status.input_revision++,
    'stale root digest': s => s.preview.snapshot.manifest_sha256 = sha('9'),
    'missing pick': s => s.messages[0].attachments = [],
    'history only': s => { s.session.status.pcb_trial_available = s.pcbEnabled = false; s.session.status.pcb_trial_history_available = true; },
    'another attachment': s => s.draft.attachments.push({ checked: true }),
    'file conflict': s => s.draft.file = { checked: true },
    'mismatched question selection': s => s.draft.trialReply = s.record(3, null, null, s.x15).request_id,
    'non-adjacent question': s => { s.draft.trialReply = s.record(3, null, null, s.x16).request_id;
      s.messages.push({ id: 4, session_id: sid }); },
  })) await test('keep draft and refuse fallback: ' + name, async s => {
    change(s); s.review();
    const draft = plain(s.draft);
    await s.prod.sendMessage();
    assert.deepEqual(plain(s.draft), draft);
    assert.equal(s.requests.length, 0); assert.ok(s.activity[sid].error);
  });
  for (const [name, change] of Object.entries({
    'before is the root value': (s,c) => c.candidate.before_mm = 20,
    'wrong source geometry': (s,c) => c.candidate.parent.identity.geometry_sha256 = sha('0'),
    'wrong parent manifest': (s,c) => c.candidate.parent.manifest_sha256 = sha('0'),
    'wrong candidate identity': (s,c) => c.candidate.parent.identity.preview_id = s.x15.candidate.candidate_id,
    'missing preceding request': s => delete s.trials[s.origin.request_id],
    'other artifact route': (s,c) => c.candidate.artifacts[0].download_url = s.x15.candidate.artifacts[0].download_url,
    'missing registered parent': (s,c) => c.origin.request_id = randomUUID(),
    'self-reference': (s,c) => c.origin.request_id = c.request_id,
    'different root message': (s,c) => c.root_message_id = 2,
    'other session': (s,c) => c.session_id = 'other',
  })) await test('no access to invalid lineage: ' + name, s => {
    const c = s.record(3, 'd', 15, s.x16);
    change(s,c);
    try { s.prod.checkedTrial(c, project, s.messages[2]); }
    catch (error) { assert.match(error.message, /不匹配/); return; }
    assert.equal(s.review()[c.request_id], null);
  });
  for (const [name, change] of Object.entries({
    'replacement with another valid origin': (s, pending) => pending.payload.pcb_trial.origin = s.prod.candidateOrigin(s.x15.candidate),
    'dropped origin': (s, pending) => delete pending.payload.pcb_trial.origin,
    'injected trusted value': (s, pending) => pending.payload.pcb_trial.origin.current_mm = 20,
    'injected context': (s, pending) => pending.payload.source_context.driver_id = 'foreign',
    'injected payload': (s, pending) => pending.payload.step_mm = -5,
    'changed dialogue link': (s, pending) => pending.payload.pcb_trial.reply_to = s.x15.request_id,
    'different root': (s, pending) => pending.trial.root++,
    'attachment inserted': (s, pending) => pending.payload.attachments.push({}),
    'missing parent': s => delete s.trials[s.origin.request_id],
    'host removed': s => { s.pcbEnabled = false; s.session.status.pcb_trial_available = false; },
  })) await test('no second POST after unresolved submission: ' + name, async s => {
    s.fail = new Error('lost'); await s.prod.sendMessage();
    s.draft = plain(s.draft); s.fail = undefined;
    change(s, s.draft.pending);
    await s.prod.sendMessage();
    assert.ok(s.draft.pending); assert.equal(s.requests.length, 1); assert.equal(s.draft.message, relative);
  });
  await test('different origin in response never clears the draft', async s => {
    s.patch = { origin: s.prod.candidateOrigin(s.x15.candidate) };
    await s.prod.sendMessage();
    assert.equal(s.draft.message, relative); assert.ok(s.draft.pending); assert.equal(s.messages.length, 2);
  });
  await test('status read 404 after successful POST retains immutable submission', async s => {
    s.patch = { origin: undefined };
    s.read = () => { throw new s.prod.RequestError('not_found', 'missing', 404); };
    await s.prod.sendMessage();
    assert.ok(s.draft.pending);
    assert.deepEqual(plain(s.draft.pending.payload), s.requests[0].body);
  });
  await test('history-only capability survives the no-events cache optimization', async s => {
    const status = { ...s.session.status, pcb_trial_history_available: true };
    s.json = async url => url.includes('/events') ? [] : status;
    const session = await s.prod.loadSession({ id: sid, projectId: project }, AbortSignal.timeout(5000), s.session);
    assert.notEqual(session, s.session); assert.equal(session.status.pcb_trial_history_available, true);
  });
  await test('an unrelated note never chooses a parent from an open question', s => {
    s.record(3, null, null, s.x16);
    s.review();
    for (const message of ['谢谢', '备注版本 2 已查看', '方向是什么？', '2026 年记录']) {
      assert.equal(s.prod.candidateAnswer({ message, attachments: [] }, s.messages, s.trials), undefined);
    }
  });
  for (const patch of [{ selected:false }, { write_supported:true }]) await test('no private success for ' + JSON.stringify(patch), async s => {
    s.patch = patch;
    await assert.rejects(s.prod.confirmTrial(sid, project, s.x16.candidate, randomUUID()), /回执/);
  });
  await test('confirmation identity is private, detached and idempotent', async s => {
    const c = s.x16.candidate, make = s.prod.confirmationId, id = make(sid, project, c);
    assert.equal(id, make(sid, project, c));
    assert.notEqual(id, make('other', project, c));
    assert.notEqual(id, make(sid, project, s.x15.candidate));
    const draft = plain(s.draft);
    await s.prod.confirmTrial(sid, project, c, id);
    assert.deepEqual(s.requests, [{ url: '/v1/sessions/owner/pcb-trials/' + c.request_id + '/confirm',
      body: { project_id: project, submission_id: id, candidate_id: c.candidate_id, manifest_sha256: c.manifest_sha256 } }]);
    assert.deepEqual(plain(s.draft), draft);
  });
  for (const field of ['request_id', 'candidate_id', 'manifest_sha256', 'submission_id', 'project_id', 'session_id', 'status'])
    await test('reject mismatched private confirmation ' + field, async s => {
      s.patch = { [field]: 'other' };
      await assert.rejects(s.prod.confirmTrial(sid, project, s.x16.candidate, randomUUID()), /回执/);
    });
  await test('cold receipt cannot move to the sibling or omit its private status', async s => {
    const candidate = s.x16.candidate;
    const confirmation = { status:'confirmed', submission_id:randomUUID(), confirmation_id:randomUUID(),
      session_id:sid, project_id:project, request_id:candidate.request_id,
      candidate_id:candidate.candidate_id, manifest_sha256:candidate.manifest_sha256, write_supported:false };
    const restored = { ...s.x16, confirmation_required:false, confirmation };
    const check = data => s.prod.checkedTrial(data, project, s.messages[0]);
    assert.equal(check(restored).confirmation.confirmation_id, confirmation.confirmation_id);
    for (const change of [{candidate_id:s.x15.candidate.candidate_id}, {request_id:s.x15.request_id},
      {manifest_sha256:s.x15.candidate.manifest_sha256}, {write_supported:true},
      {status:'approved'}, {confirmation_id:undefined}, {session_id:'other'}, {project_id:'other'}]) {
      assert.throws(() => check({ ...restored, confirmation:{ ...confirmation, ...change } }));
    }
  });
  const failed = tests.filter(t => t.status === 'failed');
  const report = { schema:'trial-review-state/v1', status:failed.length ? 'failed' : 'passed',
    scope:'Synthetic state and HTTP responses using production TypeScript. No CAD.', sources,
    passed:tests.length - failed.length, failed:failed.length, tests };
  fs.writeFileSync(path.join(out,'report.json'), JSON.stringify(report,null,2) + '\n');
  console.log(JSON.stringify({ status:report.status, passed:report.passed, failed:report.failed, output:out }));
  if (failed.length) { console.error(failed.slice(0,3)); process.exitCode=1; return; }
  if (browser) {
    const probe = browser === '--baseline' ? 'True' : 'False';
    const result = spawnSync('python3', ['-c', 'probe_original = ' + probe + '\n' + journey, '--bin-dir', 'target/debug', '--web-dir', 'web/dist'], {
      cwd:repo, encoding:'utf8', env:{ ...process.env, OPENAI_API_KEY:'', PYTHONDONTWRITEBYTECODE:'1',
        PYTHONPATH:[path.join(repo, 'tests'), repo].join(path.delimiter) } });
    if (result.error) throw result.error;
    process.stdout.write(result.stdout);
    process.stderr.write(result.stderr);
    assert.equal(result.status, 0, 'Chromium journey failed');
    const detail = JSON.parse(result.stdout.trim().split('\n').at(-1));
    fs.writeFileSync(path.join(out, 'browser.json'), JSON.stringify(detail, null, 2) + '\n');
  }
}

const journey = String.raw`
# Baseline roots, assets, API and FreeCAD are real. Only /confirm, origin
# responses and the history capability switch are controlled in this test.
from hashlib import sha256
import json, shutil
from unittest.mock import patch
from uuid import uuid4
from urllib.parse import urlsplit
from playwright.sync_api import expect, sync_playwright
from pcb_browser_journey import button, review, history_item
from pcb_chat_journey import (arguments, prepared, connected, state, unchanged,
    MOVE, ENVELOPE, GAP, write_snapshot, rearchive)

def run(page, f, builds):
    sibling = f.c.request('POST', '/v1/projects/' + f.project + '/sessions',
        {'name':'并行草稿', 'submission_id':str(uuid4())}, 201)['session_id']
    posts, confirms, errors, changes, raw = [], [], [], [], []
    page.on('pageerror', lambda error: errors.append(str(error)))
    path = f.path + '/messages'
    trials = f.path + '/pcb-trials/'
    history_only = False
    controlled, replay, history = {}, {}, []
    origin, first, root_id = None, None, None
    relative, ask = '再沿装配 X 负方向移 1 mm', '再向左 6 mm'
    original = dict(base_preview_id=f.base['id'], source_commit_id=f.base['source_commit_id'],
                    expected_input_revision=f.base['input_revision'])
    base = dict(project_id=f.project, manifest_sha256=f.base['snapshot']['manifest_sha256'])
    def handle(route):
        r = route.request
        if not r.url.startswith(f.c.url + '/'):
            return route.abort()
        url = urlsplit(r.url).path
        if r.method == 'GET':
            if history_only and url == f.path:
                info = route.fetch().json()
                info.pop('pcb_trial_available', None)
                return route.fulfill(json=dict(info, pcb_trial_history_available=True))
            if url == path and history:
                after = int(urlsplit(r.url).query.split('after=')[1])
                rows = route.fetch().json()
                return route.fulfill(json=rows + [m for m in history if m['id'] > after])
            if url in controlled:
                return route.fulfill(json=controlled[url])
            return route.continue_()
        if r.method != 'POST':
            return route.continue_()
        assert 'x-workbench-access' not in r.headers and 'x-provider-version' not in r.headers
        if url.endswith('/confirm'):
            assert url == trials + first + '/confirm', url
            body = r.post_data_json
            confirms.append(body)
            assert body == dict(project_id=f.project, candidate_id=origin['candidate_id'],
                manifest_sha256=origin['manifest_sha256'], submission_id=body['submission_id'])
            if probe_original:
                return route.continue_()
            ack = dict(body, request_id=first, session_id=f.sid, status='confirmed',
                       confirmation_id=str(uuid4()), write_supported=False)
            if len(confirms) == 1:
                return route.fulfill(json=dict(ack, session_id=sibling))
            if len(confirms) == 2:
                return route.abort('connectionreset')
            return route.fulfill(json=ack)
        if url != path:
            assert url.endswith(('/annotations', '/resolve', '/feedback-actions')), url
            return route.continue_()
        body = r.post_data_json
        posts.append(body)
        assert body['source_context'] == original
        info = body['pcb_trial']
        if 'origin' not in info:
            raw.append(body)
            if body['text'] == '改成 4 毫米' and len(raw) == 4:
                actual = route.fetch(max_retries=0, max_redirects=0)
                assert actual.status == 201
                replay['real'] = actual.json()
                return route.abort('connectionreset')
            return route.continue_()
        assert info['origin'] == origin and not body['attachments']
        changes.append(body)
        if probe_original:
            return route.continue_()
        if body['text'] not in [relative, ask]:
            return route.fulfill(status=422, json={'error':{'code':'invalid_pcb_intent', 'message':'受控拒绝'}})
        assert info == dict(base, origin=origin), info
        if body['text'] == relative and len(changes) == 1:
            return route.fulfill(status=409, json={'error':{'code':'stale_selection'}})
        if body['submission_id'] in replay:
            return route.fulfill(status=200, json=replay[body['submission_id']])
        rid = str(uuid4())
        receipt = dict(id=1000+len(changes), role='user', text=body['text'], submission_id=body['submission_id'],
            session_id=f.sid, attachments=[], source_context=original, source_dispatch={'status':'no_action'},
            pcb_trial=dict(request_id=rid, root_message_id=root_id))
        checked = dict(**base, request_id=rid, root_message_id=root_id, message_id=receipt['id'],
            source_context=original, session_id=f.sid, origin=origin, write_supported=False)
        if body['text'] == relative:
            # Synthetic status and identity only. Never present this as a native build.
            c = json.loads(json.dumps(c15))
            child = 'preview-' + sha256(rid.encode()).hexdigest()
            c.update(request_id=rid, candidate_id=child, manifest_sha256=sha256(child.encode()).hexdigest(),
                identity=dict(c['identity'], preview_id=child), before_mm=16,
                parent=dict(identity=c16['identity'], manifest_sha256=c16['manifest_sha256']))
            c.pop('delta_mm', None)
            for item in c['artifacts']:
                item['download_url'] = trials + rid + '/artifacts/' + item['name']
            checked.update(status='preview_only', confirmation_required=True, candidate=c)
            replay[body['submission_id']] = receipt
            controlled[trials + rid] = checked
            return route.abort('connectionreset')
        checked.update(status='awaiting_input', question='请说明装配 X 轴的移动方向。', missing=['direction'])
        controlled[trials + rid] = checked
        history.append(receipt)
        return route.fulfill(status=201, json=receipt)

    page.route('**/*', handle)
    page.goto('/?session=' + f.sid)
    history_item(page, f.base).locator('button.preview-card').click()
    focus = page.locator('.editor-pane[data-focused]')
    expect(focus.locator('.model-stage')).to_have_attribute('data-state', 'ready', timeout=15000)
    button(focus, '顶视图').click()
    button(page.get_by_role('toolbar', name='公共工具栏', exact=True), '标注').click()
    with page.expect_response(lambda r: r.request.method == 'POST' and r.url.endswith('/annotations')) as annotation:
        focus.locator('.model-canvas').click()
    assert annotation.value.json()['reference']['entity_id'] == 'Board/face-0006'
    composer = page.get_by_role('textbox', name='对话草稿', exact=True)
    source = page.locator('[data-trial-origin]')
    def send(label='发送消息'):
        with page.expect_response(lambda r: r.request.method == 'POST' and r.url.endswith(path)) as event:
            button(page, label).click()
        return event.value
    def message(text):
        return page.locator('article.sent-message').filter(has_text=text)
    def card(rid):
        return page.locator('[data-trial-request="' + rid + '"]')
    previous = None
    for i, text in enumerate([MOVE, ENVELOPE, GAP, '改成 4 毫米', '改成 5 毫米']):
        if i > 2:
            button(row, '更正原版总量').click()
        composer.fill(text)
        if i == 3:
            button(page, '发送消息').click()
            expect(button(page, '重试上次发送')).to_be_enabled()
            res = send('重试上次发送')
            assert res.status == 200 and raw[-1] == raw[-2] and res.json() == replay['real']
        else:
            res = send()
            assert res.status == 201
        receipt = res.json()['pcb_trial']
        assert raw[-1]['pcb_trial'] == (dict(base, reply_to=previous) if previous else base)
        assert len(raw[-1]['attachments']) == int(not i)
        previous = receipt['request_id']
        view = state(f, previous)
        row = message(text)
        if i < 2:
            expect(row).to_contain_text(view['question'])
        elif i == 2:
            expect(row).to_contain_text('插拔空间不足', timeout=15000)
        else:
            expect(card(previous)).to_be_visible(timeout=15000)
        if i == 3:
            first, c16, root_id = previous, view['candidate'], receipt['root_message_id']
    second, c15 = previous, view['candidate']
    assert len(raw) == 6 and builds.call_count == 3
    assert (c16['before_mm'], c16['after_mm'], c15['before_mm'], c15['after_mm']) == (20,16,20,15)
    assert c16['candidate_id'] != c15['candidate_id']
    origin = dict(kind='candidate', request_id=first, candidate_id=c16['candidate_id'], manifest_sha256=c16['manifest_sha256'])
    before = review(page, f, message('改成 4 毫米'), first, 16)
    expect(source).to_have_count(0)
    assert not changes and not confirms
    choose = button(card(first), '从此候选续改')
    choose.click()
    composer.fill(relative)
    def selected():
        expect(choose).to_have_attribute('aria-pressed', 'true', timeout=15000)
        expect(button(card(second), '从此候选续改')).to_have_attribute('aria-pressed', 'false')
        expect(source).to_have_attribute('data-trial-origin', first)
        expect(source).to_contain_text('X 16 mm')
    def switch(sid):
        if not page.locator('#project-directory').is_visible():
            button(page, '展开项目与会话').click()
        page.locator('button[data-session="' + sid + '"]').click()
        expect(page.locator('button[data-session="' + sid + '"]')).to_have_attribute('aria-current', 'page')
    selected()
    switch(sibling)
    expect(composer).to_have_value('')
    expect(source).to_have_count(0)
    expect(page.locator('[data-trial-request]')).to_have_count(0)
    composer.fill('另一会话草稿')
    switch(f.sid)
    selected()
    page.reload()
    selected()
    expect(composer).to_have_value(relative)
    review(page, f, message('改成 5 毫米'), second, 15)
    selected()
    again = review(page, f, message('改成 4 毫米'), first, 16)
    assert before['candidate'] == again['candidate'] and before['downloads'] == again['downloads']
    assert len(posts) == 6 and not confirms
    print('real: X20 -> X16, X20 -> X15, exact retry, sibling and reload, viewer and downloads', flush=True)
    if probe_original:
        response = send()
        assert response.status == 422 and response.json()['error']['code'] == 'bad_input'
        expect(page.locator('.compose-status.error-text')).to_contain_text('草稿和指定候选已保留')
        expect(composer).to_have_value(relative)
        selected()
        with page.expect_response(lambda r: r.request.method == 'POST' and r.url.endswith('/confirm')) as event:
            button(card(first), '确认此候选').click()
        assert event.value.status == 404
        expect(card(first).get_by_role('alert')).to_contain_text('未能选定')
        selected()
        assert len(changes) == 1 and len(confirms) == 1 and len(posts) == 7
        assert len(f.c.request('GET', path)) == 5 and builds.call_count == 3 and not errors, errors
        unchanged(f)
        return dict(status='passed', origin=origin, real_baseline=True, edit=422, confirm=404,
                    preserved_draft=True, extra_computations=0, unmodified=f.before)

    # Controlled responses begin here. Each attempt must keep the selected
    # request in origin, never in reply_to or the formal preview ID.
    assert send().status == 409
    expect(composer).to_have_value(relative)
    selected()
    button(page, '发送消息').click()
    expect(button(page, '重试上次发送')).to_be_enabled()
    expect(button(card(second), '从此候选续改')).to_be_disabled()
    composer.fill('新的草稿')
    page.reload()
    selected()
    expect(composer).to_have_value('新的草稿')
    assert send('重试上次发送').status == 200
    assert changes[1] == changes[2] and changes[0]['submission_id'] != changes[1]['submission_id']
    expect(message(relative)).to_contain_text('16 → 15 mm')
    expect(source).to_have_count(0)
    expect(composer).to_have_value('新的草稿')
    assert not confirms
    choose.click()
    composer.fill(ask)
    q = send().json()['pcb_trial']['request_id']
    expect(message(ask)).to_contain_text('请说明装配 X 轴的移动方向。')
    page.reload()
    expect(message(ask)).to_contain_text('续改来源 · 候选 X 16 mm')
    expect(source).to_have_count(0)
    composer.fill('沿装配 X 负方向')
    assert send().status == 422
    assert changes[-1]['pcb_trial'] == dict(base, origin=origin, reply_to=q)
    button(message(ask), '补答此试算').click()
    expect(source).to_have_attribute('data-trial-origin', first)
    assert send().status == 422
    assert changes[-1]['pcb_trial'] == dict(base, origin=origin, reply_to=q)
    expect(composer).to_have_value('沿装配 X 负方向')
    button(page, '取消续改').click()
    choose.click()
    composer.fill(relative)
    history.clear()
    history_only = True
    page.reload()
    selected()
    expect(choose).to_be_disabled()
    expect(button(page, '更正原版总量')).to_be_disabled()
    how_many = len(posts)
    button(page, '发送消息').click()
    expect(page.locator('.compose-status.error-text')).to_contain_text('草稿已保留')
    assert len(posts) == how_many
    expect(composer).to_have_value(relative)
    again = review(page, f, message('改成 4 毫米'), first, 16)
    assert before['downloads'] == again['downloads']
    confirm = button(card(first), '确认此候选')
    expect(card(first)).to_contain_text('不会替换原版、发起正式审批或加入打印队列')
    assert not confirms
    confirm.click()
    expect(card(first).get_by_role('alert')).to_contain_text('未核实选定结果')
    confirm.click()
    expect(card(first).get_by_role('alert')).to_contain_text('未核实选定结果')
    assert len(confirms) == 2
    page.reload()
    selected()
    confirm.click()
    expect(button(card(first), '已选定（私有）')).to_be_disabled()
    assert len(confirms) == 3 and confirms[0] == confirms[1] == confirms[2]
    expect(button(card(second), '确认此候选')).to_be_enabled()
    expect(composer).to_have_value(relative)
    assert builds.call_count == 3 and len(posts) == how_many and not errors, errors
    unchanged(f)
    history_only = False
    page.reload()
    selected()
    expect(choose).to_be_enabled()
    rearchive(f.c, f.sid, f.base, f.snapshot)
    expect(message('改成 4 毫米')).to_contain_text('原版或选区已失效', timeout=15000)
    expect(page.locator('[data-trial-request]')).to_have_count(0)
    button(page, '发送消息').click()
    expect(page.locator('.compose-status.error-text')).to_contain_text('草稿已保留')
    expect(composer).to_have_value(relative)
    expect(source).to_have_attribute('data-trial-origin', first)
    assert len(posts) == how_many and builds.call_count == 3 and not errors, errors
    return dict(status='passed', real=dict(sibling=True, restored=True, stale=True,
        original=f.base['id'], first=first, second=second, downloads=again['downloads'],
        original_posts=len(raw), native_calls=builds.call_count, extra_calls_on_replay=0, before=f.before),
        controlled=dict(origin=origin, edit_posts=len(changes), private_confirmation_posts=len(confirms),
            same_submission=True, question=q, history_capability=True, native_child_verified=False))

args = arguments('Selected PCB trial review through Chromium')
with prepared(args) as f, connected(f), sync_playwright() as pw, \
        patch('cad_samples.freecad_pcb.write_snapshot', wraps=write_snapshot) as builds:
    browser = pw.chromium.launch(executable_path=shutil.which('chromium'),
        args=['--use-angle=swiftshader', '--enable-unsafe-swiftshader', '--disable-dev-shm-usage',
              '--no-proxy-server', '--disable-background-networking', '--disable-sync'])
    try:
        page = browser.new_page(base_url=f.c.url, viewport=dict(width=1600, height=1000), service_workers='block')
        page.set_default_timeout(15000)
        print(json.dumps(dict(run(page, f, builds), chromium=browser.version)))
    except Exception:
        print(page.locator('body').inner_text()[-1650:])
        raise
    finally:
        browser.close()
`;
run().catch(error => { console.error(error); process.exitCode = 1; });
