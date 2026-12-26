#!/usr/bin/env node
// Exercise the production composer and receipt functions with synthetic session
// state and a controlled HTTP boundary. This does not run React, the API or CAD.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { createHash, randomUUID } = require('node:crypto');
const repo = path.resolve(__dirname, '..');
const ts = require(require.resolve('typescript', { paths: [path.join(repo, 'web')] }));
assert(process.argv.length === 4 && process.argv[2] === '--output', 'Use --output NEW_DIRECTORY');
const output = path.resolve(process.argv[3]);
assert(!fs.existsSync(output), 'Use a new output directory');
const plain = value => value === undefined ? undefined : JSON.parse(JSON.stringify(value));
const results = [];
const sources = {};
const code = [];
const entry = ['selectSourceTarget', 'sendMessage', 'checkedReceipt', 'checkedTrial', 'trialPath', 'useTrialStates', 'loadSession', 'unlock'];

// Keep each declaration (including nested App/useConversation functions) intact.
function load(file, names) {
  const source = fs.readFileSync(path.join(repo, 'web/src/review', file), 'utf8');
  sources[file] = createHash('sha256').update(source).digest('hex');
  const ast = ts.createSourceFile(file, source, ts.ScriptTarget.Latest, true);
  const found = new Set();
  function visit(node) {
    const name = ts.isVariableStatement(node) && node.parent === ast
      ? node.declarationList.declarations[0].name.getText(ast)
      : (ts.isFunctionDeclaration(node) || ts.isClassDeclaration(node)) && node.name?.getText(ast);
    if (names.includes(name)) {
      assert(!found.has(name), 'Duplicate production declaration ' + name);
      found.add(name);
      code.push(node.getText(ast));
    }
    ts.forEachChild(node, visit);
  }
  visit(ast);
  assert.deepEqual([...found].sort(), [...names].sort(), file);
}

load('App.tsx', ['nativeTrial', 'selectSourceTarget', 'resolvedSourceTarget', 'messageSourceContext', 'messagePcbPreview', 'sendMessage']);
load('conversation.ts', ['draftAttachment', 'freezeInput', 'canSend', 'requestId', 'trialFace', 'trialTarget',
  'prepare', 'checkedReceipt', 'matchesTrialReceipt', 'matchesTrial', 'matchesConfirmation', 'matchesCandidate', 'checkedTrial', 'messagesPath', 'trialPath',
  'useTrialStates', 'send']);
load('api.ts', ['RequestError', 'writeError', 'errorMessage', 'loadSession', 'needsRefresh']);
load('providerAccess.ts', ['active', 'activeProvider', 'unlock']);
load('messageFiles.ts', ['sameFiles', 'validFile', 'limit', 'uuid']);
const compiled = ts.transpileModule(code.join('\n') + '\nglobalThis.prod = {' + entry.join(',') + '}', {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS }, reportDiagnostics: true,
});
assert.equal(compiled.diagnostics.filter(d => d.category === ts.DiagnosticCategory.Error).length, 0);
const script = new vm.Script(compiled.outputText, { filename: 'production-composer.ts' });
const sid = 'public-session', project = 'public-project', id = 'model-pcb';
const sha = '5'.repeat(64), commit = 'a'.repeat(40);
const context = { base_preview_id: 'pcb', source_commit_id: commit, expected_input_revision: 7 };
const trial = { project_id: project, manifest_sha256: sha };
const first = '把选中的控制板沿装配 X 负方向移动 4 毫米';
function mark(name = 'pick') {
  return { checked: true, version: name, view: { point: [19, 11, 12.61] },
    annotation: { id: name, text: '板顶', reference: { preview_id: 'pcb', kind: 'face', entity_id: 'Board/face-0006' } } };
}

function fixture() {
  const preview = { id: 'pcb', session_id: sid, input_revision: 7, binding_status: 'bound', base_preview_id: null,
    source_commit_id: commit, snapshot: { manifest_sha256: sha }, geometry_refs: [{ kind: 'face', entity_id: 'Board/face-0006' }],
    cad_identity: { model_uid: 'public-freecad-pcb', part_id: 'pcb-assembly', version: 'pcb-v1' } };
  const view = { id, kind: 'model', preview };
  const session = { id: sid, projectId: project, attempts: {}, events: [], previews: [preview],
    status: { id: sid, state: 'idle', input_revision: 7, current_preview_id: preview.id, pcb_trial_available: true } };
  const state = {
    exports: {}, crypto: { randomUUID }, AbortSignal, AbortController, clearTimeout, performance, structuredClone, session, view, preview,
    selectedSession: { source: { id: sid, projectId: project }, member: { session_id: sid, project_id: project },
      project: { project_id: project } },
    sessionId: sid, projectId: project, pcbEnabled: true, sourceTargets: { current: {} },
    evidenceViews: { current: new Set() }, parameters: { drafts: {}, inputs: {} },
    activeExplosion: undefined, visiblePartMask: undefined, frozen: undefined,
    views: { [id]: view }, editors: { focused: id }, panes: [{ active: id, tabs: [id] }],
    directory: { changed() {} }, data: { retry() {} }, inFlight: { current: new Set() },
    local: { current: new Map() }, problem: undefined, selection: undefined, file: undefined,
    draft: { message: first, textVersion: 'text1', attachments: [mark()] },
    trials: {}, messages: [], posts: [], activity: {},
    updateDraft(owner, update) { assert.equal(owner, sid); state.draft = update(state.draft); },
    setActivity(update) { state.activity = update(state.activity); },
    setReceived(update) { state.messages = update({ [sid]: state.messages })[sid]; },
    async json(url, signal, body, auth) {
      state.posts.push({ url, body: plain(body), auth });
      if (state.offline) throw new Error('lost response');
      const refs = body.attachments.map(({ id, preview_id, source }) => ({
        id, preview_id, source: { kind: source.kind, annotation: mark(id).annotation, view: source.view },
      }));
      const { submission_id, text, source_context, pcb_trial } = body;
      const root = pcb_trial?.reply_to && state.messages.find(row =>
        row.pcb_trial?.request_id === pcb_trial.reply_to)?.pcb_trial.root_message_id;
      const number = 11 + state.messages.length;
      return { submission_id, text, source_context, session_id: sid, role: 'user', id: number, attachments: refs, files: body.files,
        ...(pcb_trial ? { source_dispatch: { status: 'no_action' }, pcb_trial: { request_id: randomUUID(), root_message_id: root ?? number } }
          : source_context ? { source_dispatch: { status: 'disabled' } } : {}) };
    },
  };
  script.runInNewContext(state);
  state.conversation = { get draft() { return state.draft; }, get messages() { return state.messages; }, send: state.send };
  state.prod.selectSourceTarget(view);
  state.submit = async () => {
    const receipt = await state.prod.sendMessage();
    assert.equal(state.posts.at(-1)?.url, '/v1/sessions/' + sid + '/messages');
    return receipt;
  };
  state.unlockTab = () => state.prod.unlock('synthetic-only', 'v1');
  return state;
}

async function test(name, check) {
  try { await check(fixture()); results.push({ name, status: 'passed' }); }
  catch (error) { results.push({ name, status: 'failed', error: error.stack }); }
}

async function question(s, status = 'awaiting_input') {
  const row = await s.submit();
  assert.ok(row?.pcb_trial, JSON.stringify(s.activity));
  const info = { ...row.pcb_trial, status, session_id: sid, project_id: project, message_id: row.id,
    manifest_sha256: sha, missing: ['minimum_gap_mm'] };
  if (status === 'preview_only') {
    const id = 'preview-' + sha;
    Object.assign(info, { source_context: context, write_supported: false, confirmation_required: true, missing: [],
      candidate: { request_id: info.request_id, candidate_id: id, manifest_sha256: sha,
        parent: { manifest_sha256: sha, identity: { model_uid: 'public-freecad-pcb', part_id: 'pcb-assembly',
          version: 'pcb-v1', preview_id: 'base', geometry_sha256: 'f'.repeat(64) } },
        identity: { model_uid: 'public-freecad-pcb', part_id: 'pcb-assembly', version: 'pcb-v2',
          preview_id: id, geometry_sha256: sha },
        before_mm: 20, after_mm: 16, gap_mm: 2, overlap_mm3: 0,
        artifacts: ['model.glb', 'model.stl', 'model.brep', 'geometry-index.json'].map(name => ({
          name, sha256: sha, byte_length: 123, download_url: s.prod.trialPath(sid, info.request_id) + '/artifacts/' + name,
        })) } });
  }
  s.trials[info.request_id] = s.prod.checkedTrial(info, project, row);
  s.draft = { message: '1 毫米', textVersion: 'text2', attachments: [] };
  return info;
}

async function run() {
  for (const unlocked of [false, true]) await test('explicit Board face, unlocked=' + unlocked, async s => {
    if (unlocked) s.unlockTab();
    s.draft.attachments.push({ ...mark('unchecked'), checked: false });
    const ack = await s.submit();
    const { body, auth } = s.posts[0];
    assert.ok(ack?.pcb_trial);
    assert.deepEqual(body, { text: first, submission_id: ack.submission_id, pcb_trial: trial, source_context: context,
      attachments: [{ id: 'pick', preview_id: 'pcb', source: { kind: 'annotation', annotation_id: 'pick', view: mark().view } }] });
    assert.equal(auth, undefined);
    assert.equal(s.draft.attachments[0].annotation.id, 'unchecked');
    assert.equal(s.editors.focused, id);
  });
  const negatives = {
    'feature absent': s => delete s.session.status.pcb_trial_available,
    'feature off': s => s.session.status.pcb_trial_available = false,
    'implicit focus': s => delete s.sourceTargets.current[sid],
    'closed tab fallback': s => s.sourceTargets.current[sid] = null,
    'no focus': s => s.editors.focused = null,
    'hidden tab': s => s.panes[0].active = 'other',
    'two visible panes, wrong focus': s => {
      s.views.other = { ...s.view, id: 'other' };
      s.panes.push({ active: 'other', tabs: ['other'] }); s.editors.focused = 'other';
    },
    'evidence-only tab': s => s.evidenceViews.current.add(id),
    'section tab': s => s.view.kind = 'section',
    'explicit comparison': s => s.view.comparison = {},
    'exploded': s => s.activeExplosion = { amount: 20 },
    'hidden part': s => s.visiblePartMask = ['Board'],
    'other project': s => s.selectedSession.project.project_id = 'other',
    'other member': s => s.selectedSession.member.session_id = 'other',
    'mismatched catalog project': s => s.selectedSession.source.projectId = 'other',
    'switched to washer with PCB face': s => {
      s.views.other = { id: 'other', kind: 'model', preview: { ...s.preview, id: 'washer', cad_identity: { part_id: 'square-washer' } } };
      s.panes.push({ active: 'other', tabs: ['other'] }); s.editors.focused = 'other';
      s.prod.selectSourceTarget(s.views.other);
    },
    'other session': s => s.preview.session_id = 'other',
    'stale status': s => s.session.status.id = 'other',
    'running session': s => s.session.status.state = 'running',
    'load error': s => s.data.error = 'stale',
    'unverified history': s => s.conversation.historyError = 'stale',
    'unbound': s => s.preview.binding_status = 'legacy_unverified',
    'child': s => s.preview.base_preview_id = 'older',
    'changed revision': s => s.session.status.input_revision++,
    'same geometry newer archive': s => s.session.status.current_preview_id = 'next',
    'missing commit': s => delete s.preview.source_commit_id,
    'missing manifest': s => delete s.preview.snapshot.manifest_sha256,
    'different part': s => s.preview.cad_identity.part_id = 'other',
    'draft waiting': s => {
      s.view.draftId = 'draft'; s.parameters.drafts.draft = { previewId: 'pcb', sessionId: sid };
      s.parameters.inputs.draft = { phase: 'waiting' };
    },
    'unchecked face': s => s.draft.attachments[0].checked = false,
    'two faces': s => s.draft.attachments.push(mark('another')),
    'missing pick': s => delete s.draft.attachments[0].view,
    'not finite': s => s.draft.attachments[0].view.point[2] = Infinity,
    'other preview': s => s.draft.attachments[0].annotation.reference.preview_id = 'other',
    'edge': s => s.draft.attachments[0].annotation.reference.kind = 'edge',
    'unknown face': s => s.draft.attachments[0].annotation.reference.entity_id = 'Board/face-9999',
    'plain note': s => s.draft = { message: '谢谢', attachments: [] },
  };
  for (const [name, setup] of Object.entries(negatives)) await test(name, async s => {
    setup(s); await s.submit();
    assert.equal(s.posts.length, 1);
    assert.equal(s.posts[0].body.pcb_trial, undefined);
    assert.equal(s.posts[0].body.source_context, undefined);
    assert.equal(s.posts[0].auth, undefined);
  });
  await test('disabled feature preserves unlocked source path', async s => {
    s.unlockTab(); delete s.session.status.pcb_trial_available;
    s.draft.attachments = []; await s.submit();
    assert.deepEqual(s.posts[0].body.source_context, context);
    assert.equal(s.posts[0].body.pcb_trial, undefined);
    assert.equal(s.posts[0].auth['x-provider-version'], 'v1');
  });
  await test('locked washer diameter shortcut', async s => {
    s.preview.cad_identity = { part_id: 'square-washer' };
    s.draft = { message: '把孔径改为 8 mm', attachments: [] }; await s.submit();
    assert.deepEqual(s.posts[0].body.source_context, context);
    assert.equal(s.posts[0].body.pcb_trial, undefined);
  });
  await test('checked STEP stays on the ordinary file path', async s => {
    s.unlockTab();
    const file = { session_id: sid, file_id: randomUUID(), version: randomUUID(),
      sha256: sha, byte_length: 128, media_type: 'model/step' };
    s.draft.file = { checked: true, id: file.file_id };
    s.selection = { id: file.file_id }; s.file = {}; s.local.current.set(sid, s.selection);
    s.uploadFile = async () => file;
    const receipt = await s.submit();
    assert.deepEqual(plain(receipt.files), [file]);
    assert.equal(s.posts[0].body.source_context, undefined);
    assert.equal(s.posts[0].body.pcb_trial, undefined);
    assert.equal(s.posts[0].auth, undefined);
  });
  await test('lost POST survives tab change, newer edits and unlock', async s => {
    s.offline = true; await s.submit(); assert(s.draft.pending);
    s.draft.attachments[0].view.point[0] = 99;
    s.draft = plain(s.draft); s.draft.message = '另一个草稿'; s.draft.textVersion = 'new';
    s.draft.attachments.push(mark('new')); s.editors.focused = null; s.unlockTab();
    s.projectId = 'other'; await s.prod.sendMessage(); assert.equal(s.posts.length, 1);
    s.projectId = project; s.sessionId = 'sibling'; await s.prod.sendMessage(); assert.equal(s.posts.length, 1);
    s.offline = false; s.sessionId = sid; await s.submit();
    assert.deepEqual(s.posts[1], s.posts[0]);
    assert(s.posts[0].body.pcb_trial);
    assert.equal(s.draft.message, '另一个草稿');
    assert.deepEqual(plain(s.draft.attachments.map(item => item.annotation.id)), ['new']);
  });
  await test('adjacent answer keeps the original root after two rounds', async s => {
    const a = await question(s); s.unlockTab();
    const b = await question(s);
    assert.equal(b.root_message_id, a.root_message_id);
    await s.submit();
    for (const [index, info] of [[1, a], [2, b]]) {
      const { body, auth } = s.posts[index];
      assert.deepEqual(body.pcb_trial, { ...trial, reply_to: info.request_id });
      assert.deepEqual(body.source_context, context); assert.deepEqual(body.attachments, []);
      assert.equal(auth, undefined);
    }
  });
  await test('the immutable message owns the root when the status read only repeats its request ID', async s => {
    const first = await question(s);
    s.trials[first.request_id] = s.prod.checkedTrial({ request_id: first.request_id,
      status: 'awaiting_input', missing: ['minimum_gap_mm'] }, project, s.messages[0]);
    const ack = await s.submit();
    assert.equal(ack.pcb_trial.root_message_id, first.root_message_id);
    assert.equal(s.posts[1].body.pcb_trial.reply_to, first.request_id);
  });
  const stale = {
    'intervening note': s => s.messages.push({ id: 12, session_id: sid, attachments: [] }),
    'foreign session': (s, a) => a.session_id = 'foreign',
    'foreign project': (s, a) => a.project_id = 'foreign',
    'other root': (s, a) => a.root_message_id++,
    'other manifest': (s, a) => a.manifest_sha256 = '0'.repeat(64),
    'different revision': s => s.messages[0].source_context.expected_input_revision++,
    'different commit': s => s.messages[0].source_context.source_commit_id = 'b'.repeat(40),
    'source clarification': s => s.messages[0].source_context.clarification_of = 'question',
    'queued': (s, a) => a.status = 'queued',
    'older candidate': (s, a) => a.status = 'preview_only',
    'missing dynamic status': s => s.trials = {},
    'unrelated message': s => s.draft.message = '谢谢',
    'unrelated numbered note': s => s.draft.message = '备注版本 2 已查看',
    'measurement question': s => s.draft.message = '最小间隙是多少？',
  };
  for (const [name, change] of Object.entries(stale)) await test('bare answer blocked: ' + name, async s => {
    const a = await question(s); change(s, a); await s.submit();
    assert.equal(s.posts[1].body.pcb_trial, undefined);
    assert.equal(s.posts[1].body.source_context, undefined);
  });
  await test('explicit correction addresses the chosen older candidate only', async s => {
    const a = await question(s, 'preview_only');
    s.draft.trialReply = a.request_id;
    const b = await question(s, 'preview_only');
    assert.notEqual(a.request_id, b.request_id);
    s.draft.trialReply = a.request_id; s.draft.message = '改成 5 毫米'; await s.submit();
    assert.equal(s.posts[2].body.pcb_trial.reply_to, a.request_id);
    assert.equal(s.prod.trialPath(sid, a.request_id), '/v1/sessions/' + sid + '/pcb-trials/' + a.request_id);
    assert.equal(s.editors.focused, id);
  });
  await test('review files must belong to the same read-only request and source', async s => {
    const info = await question(s, 'preview_only');
    for (const change of [
      a => delete a.candidate, a => a.candidate.request_id = randomUUID(),
      a => a.candidate.parent.manifest_sha256 = 'b'.repeat(64),
      a => a.candidate.identity.preview_id = 'preview-' + 'a'.repeat(64),
      a => a.candidate.artifacts.pop(), a => a.candidate.artifacts[0].download_url = '/v1/previews/latest',
      a => a.candidate.artifacts[1].download_url = 'https://example.invalid/model.stl',
      a => a.candidate.artifacts[2].sha256 = 'e'.repeat(64), a => a.candidate.overlap_mm3 = 1,
      a => a.source_context.base_preview_id = 'other', a => a.write_supported = true,
      a => a.confirmation_required = false, a => a.status = 'rejected',
    ]) {
      const wrong = plain(info); change(wrong);
      assert.throws(() => s.prod.checkedTrial(wrong, project, s.messages[0]), /不匹配/);
    }
  });
  await test('stale explicit answer never falls through to a different request', async s => {
    const first = await question(s); await question(s);
    s.draft.trialReply = first.request_id; s.unlockTab();
    await s.prod.sendMessage();
    assert.equal(s.posts.length, 2);
    assert.equal(s.draft.trialReply, first.request_id);
    assert.ok(s.activity[sid].error);
  });
  await test('reply retry ignores a new checked face and provider change', async s => {
    const root = await question(s); s.unlockTab();
    s.offline = true; await s.submit();
    assert.equal(s.draft.pending.payload.pcb_trial.reply_to, root.request_id);
    s.draft.attachments.push(mark('new'));
    s.prod.unlock('another-synthetic-tab', 'v2');
    s.offline = false; await s.submit();
    assert.deepEqual(s.posts[1], s.posts[2]);
    assert.equal(s.posts[2].auth, undefined);
    assert.equal(s.draft.attachments[0].annotation.id, 'new');
    const receipt = s.messages.at(-1);
    assert.throws(() => s.prod.checkedReceipt(receipt, sid, s.posts[2].body,
      { sessionId: sid, root: root.root_message_id + 1 }), /不匹配/);
  });
  await test('receipt and status cannot borrow another binding', async s => {
    const a = await question(s); const row = s.messages[0]; const { body } = s.posts[0];
    const binding = { sessionId: sid, face: 'Board/face-0006' };
    s.prod.checkedReceipt(row, sid, body, binding);
    s.prod.checkedReceipt({ ...row, source_dispatch: { status: 'disabled' } }, sid, body, binding);
    for (const change of [
      r => delete r.pcb_trial, r => r.pcb_trial.root_message_id++, r => r.pcb_trial.request_id = 'latest',
      r => r.session_id = 'other', r => r.source_context.source_commit_id = 'other',
      r => r.attachments[0].source.view.point[0]++, r => r.source_dispatch = { status: 'accepted' },
      r => r.attachments[0].source.annotation.reference.entity_id = 'Board/face-0002',
    ]) {
      const other = plain(row); change(other);
      assert.throws(() => s.prod.checkedReceipt(other, sid, body, binding), /不匹配/);
    }
    for (const patch of [{ request_id: randomUUID() }, { request_id: undefined }, { root_message_id: 72 },
      { root_message_id: null }, { session_id: 'other' }, { project_id: 'other' }, { message_id: 0 },
      { missing: [1] }, { status: 'unknown' }]) {
      assert.throws(() => s.prod.checkedTrial({ ...a, ...patch }, project, row), /不匹配/);
    }
  });
  await test('capability changes without events invalidate the session cache', async s => {
    s.json = async url => url.endsWith('/events?after=0') ? [] : { ...s.session.status, pcb_trial_available: false };
    const next = await s.prod.loadSession({ id: sid, projectId: project }, AbortSignal.timeout(5000), s.session);
    assert.notEqual(next, s.session); assert.equal(next.status.pcb_trial_available, false);
    assert.equal(await s.prod.loadSession({ id: sid }, AbortSignal.timeout(5000), next), next);
  });
  await test('late status cannot cross a project change', async s => {
    const info = await question(s);
    let cleanup, release, route, signal;
    const writes = [];
    s.useState = () => [undefined, update => writes.push(update)];
    s.useEffect = effect => { cleanup = effect(); };
    s.json = (url, abort) => {
      route = url; signal = abort;
      return new Promise(resolve => { release = resolve; });
    };
    s.prod.useTrialStates(sid, project, s.messages);
    assert.equal(route, s.prod.trialPath(sid, info.request_id));
    cleanup(); assert.equal(signal.aborted, true);
    release(info); await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(writes, []);
  });
  const failed = results.filter(result => result.status === 'failed');
  const report = { schema: 'pcb-chat-target-state/v1', status: failed.length ? 'failed' : 'passed',
    scope: 'Production TypeScript declarations, synthetic state and HTTP. No live browser, API or CAD.',
    sources, script_sha256: createHash('sha256').update(fs.readFileSync(__filename)).digest('hex'),
    typescript_version: ts.version, passed: results.length - failed.length, failed: failed.length, results };
  fs.mkdirSync(output, { recursive: true, mode: 0o700 });
  fs.writeFileSync(path.join(output, 'report.json'), JSON.stringify(report, null, 2) + '\n');
  console.log(JSON.stringify({ status: report.status, passed: report.passed, failed: report.failed, output }));
  if (failed.length) { console.error(failed.slice(0, 3)); process.exitCode = 1; }
}
run().catch(error => { console.error(error); process.exitCode = 1; });
