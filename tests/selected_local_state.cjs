#!/usr/bin/env node
// Synthetic state boundaries for the actual composer. Browser, HTTP and
// retained-host checks run separately in selected_local*.py.
const assert = require('node:assert/strict');
const { randomUUID } = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const web = path.resolve(__dirname, '../web');
const ts = require(require.resolve('typescript', { paths: [web] }));
const code = [];
function extract(file, names) {
  const ast = ts.createSourceFile(file, fs.readFileSync(path.join(web, 'src/review', file), 'utf8'),
    ts.ScriptTarget.Latest, true);
  const wanted = new Set(names.split(' '));
  function visit(node) {
    const name = ts.isVariableStatement(node) && node.parent === ast
      ? node.declarationList.declarations[0].name.getText(ast)
      : (ts.isFunctionDeclaration(node) || ts.isClassDeclaration(node)) && node.name?.getText(ast);
    if (wanted.delete(name)) code.push(node.getText(ast));
    ts.forEachChild(node, visit);
  }
  visit(ast);
  assert.deepEqual([...wanted], [], file);
}
extract('App.tsx', 'nativeTrial resolvedSourceTarget messagePcbPreview sendMessage');
extract('api.ts', 'RequestError loadSession needsRefresh');
extract('providerAccess.ts', 'active unlock activeProvider revokeProvider');
extract('messageFiles.ts', 'sameFiles');
extract('conversation.ts', 'canSend draftAttachment freezeInput requestId trialFace trialTarget matchesTrial prepare ' +
  'matchesPartDesignRetry messagesPath send selectedFailure updateDraft matchesTrialReceipt checkedReceipt');
extract('ReviewPanels.tsx', 'trialCaption');
const script = new vm.Script(ts.transpileModule(code.join('\n'), {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS },
}).outputText);
const sid = 'owner', project = 'project', commit = 'a'.repeat(40), manifest = '0'.repeat(64);
const context = { base_preview_id: 'original', source_commit_id: commit, expected_input_revision: 1 };
function sample() {
  // An arbitrary entity ID checks that the UI never chooses a face by ordinal.
  const face = { kind: 'face', entity_id: 'Body/face-9876' };
  const preview = { id: 'original', session_id: sid, base_preview_id: null, binding_status: 'bound',
    input_revision: 1, source_commit_id: commit, snapshot: { manifest_sha256: manifest }, geometry_refs: [face],
    cad_identity: { model_uid: 'public-freecad-partdesign', part_id: 'Body', version: 'partdesign-v1' } };
  const view = { id: 'model', kind: 'model', preview };
  const session = { id: sid, projectId: project, previews: [preview], status: { id: sid, input_revision: 1,
    current_preview_id: preview.id, state: 'idle', pcb_trial_available: true } };
  const mark = { checked: true, view: { point: [.01, -.01, -15] }, annotation: { id: randomUUID(),
    reference: { ...face, preview_id: preview.id } } };
  const s = {
    exports: {}, AbortSignal, performance, structuredClone, crypto: { randomUUID }, session, sessionId: sid, projectId: project,
    pcbEnabled: true, view, preview, mark, selectedSession: { project: { project_id: project },
      member: { project_id: project, session_id: sid }, source: { id: sid, projectId: project } },
    editors: { focused: view.id }, views: { model: view }, panes: [{ active: view.id, tabs: [view.id] }],
    sourceTargets: { current: { [sid]: view.id } }, evidenceViews: { current: new Set() }, visiblePartMask: [],
    data: {}, directory: { changed() {} }, frozen: false, activeExplosion: undefined, problem: undefined,
    draft: { message: '这个槽再深一点', attachments: [mark] }, messages: [], trials: {}, posts: [],
    inFlight: { current: new Set() }, selection: undefined, writeError: e => e.message,
    setDrafts(update) { s.draft = update({ [sid]: s.draft })[sid]; },
    setReceived(update) { s.received = update({})[sid]; },
    setActivity(update) { s.error = update({})[sid].error; },
    messageSourceContext() { return { ...context }; },
    async json(url, signal, body, auth) {
      s.posts.push({ url, auth, body: JSON.parse(JSON.stringify(body)) });
      if (s.failure) throw s.failure;
      if (s.receipt) return s.receipt;
      throw new Error('Lost response');
    },
  };
  script.runInNewContext(s);
  s.conversation = { get draft() { return s.draft; }, messages: s.messages, send: s.send };
  return s;
}
function question() {
  const s = sample();
  const rid = randomUUID();
  s.messages.push({ id: 1, session_id: sid, attachments: [s.draftAttachment(s.mark)], source_context: { ...context },
    source_dispatch: { status: 'disabled' }, pcb_trial: { request_id: rid, root_message_id: 1 } });
  s.ask = s.trials[rid] = { request_id: rid, root_message_id: 1, message_id: 1, session_id: sid, project_id: project,
    source_context: { ...context }, manifest_sha256: manifest, status: 'awaiting_input',
    write_supported: false, missing: ['operand_mm'] };
  s.draft = { message: '2 毫米', attachments: [] };
  return s;
}
let passed = 0;
async function reject(make, cases) {
  for (const [name, change] of Object.entries(cases)) {
    const s = await make();
    const before = s.posts.length;
    change(s);
    await s.sendMessage();
    assert.equal(s.posts.length, before, name);
    assert.match(s.error, /无法核对试算来源/, name);
    passed++;
  }
}
async function lost(make) {
  const s = make();
  await s.sendMessage();
  assert.equal(s.posts.length, 1);
  const { url, body, auth } = s.posts[0];
  assert.equal(url, '/v1/sessions/owner/messages');
  assert.equal(auth, undefined);
  assert.deepEqual(body.source_context, context);
  assert.deepEqual(body.pcb_trial, { project_id: project, manifest_sha256: manifest, ...(s.ask ? { reply_to: s.ask.request_id } : {}) });
  assert.equal(body.attachments.length, s.ask ? 0 : 1);
  assert.equal(s.error, 'Lost response');
  return s;
}

const mode = 'responses-v1', scope = { sessionId: sid, projectId: project };
const access = randomUUID(), version = randomUUID();
function configured(make = sample) {
  const s = make();
  s.session.status.selected_agent_mode = mode;
  s.unlock(access, version, scope);
  if (s.ask) s.draft.selectedQuestion = { requestId: s.ask.request_id, version };
  return s;
}

function receipt(s) {
  const body = s.posts[0].body;
  return { id: s.ask ? 2 : 1, session_id: sid, submission_id: body.submission_id, role: 'user',
    text: body.text, attachments: s.ask ? [] : [s.draftAttachment(s.mark)], source_context: context,
    pcb_trial: { request_id: randomUUID(), root_message_id: 1 } };
}

async function dropped(make) {
  const s = configured(make);
  await s.sendMessage();
  assert.equal(s.posts.length, 1);
  const { body, auth } = s.posts[0];
  assert.equal(auth['x-workbench-access'] === access, true);
  assert.equal(auth['x-provider-version'], version);
  assert.equal(auth['x-selected-agent'], mode);
  assert.equal(Object.keys(auth).length, 3);
  assert.deepEqual(Object.keys(body).sort(), ['attachments', 'pcb_trial', 'source_context', 'submission_id', 'text']);
  assert.deepEqual(body.source_context, context);
  assert.deepEqual(body.pcb_trial, { project_id: project, manifest_sha256: manifest,
    ...(s.ask ? { reply_to: s.ask.request_id } : {}) });
  assert.deepEqual(body.attachments.map(item => item.source.view.point), s.ask ? [] : [[.01, -.01, -15]]);
  assert.equal(s.draft.pending.providerVersion, version);
  assert.equal(s.draft.pending.selectedAgentMode, mode);
  assert.ok(!JSON.stringify(s.draft).includes(access) && !JSON.stringify(body).includes(version));
  assert.match(s.error, /结果未知.*历史.*原提交/);
  return s;
}

async function verifyResponses() {
  let count = 0;
  const owner = configured();
  assert.ok(owner.activeProvider(scope));
  assert.equal(owner.activeProvider(), undefined); // Ordinary sends and parameter proposals.
  assert.equal(owner.activeProvider({ ...scope, projectId: 'other' }), undefined);
  assert.equal(owner.activeProvider({ ...scope, sessionId: 'other' }), undefined);
  assert.equal(sample().activeProvider(scope), undefined); // Independent tab.
  count += 5;
  let previous = { ...owner.session, events: [], attempts: {} };
  for (const next of [undefined, mode]) {
    owner.json = async url => url.includes('/events') ? [] : { ...previous.status, selected_agent_mode: next };
    const review = await owner.loadSession({ id: sid }, undefined, previous);
    assert.notEqual(review, previous);
    assert.equal(review.status.selected_agent_mode, next);
    assert.equal(await owner.loadSession({ id: sid }, undefined, review), review);
    previous = review;
    count++;
  }
  for (const make of [sample, question]) {
    for (const [change, reason] of [
      [s => s.unlock(''), /未解锁/],
      [s => s.unlock(access, version), /未解锁/],
      [s => s.unlock(access, version, { ...scope, sessionId: 'other' }), /未解锁/],
      [s => s.unlock(access, version, { ...scope, projectId: 'other' }), /未解锁/],
      [s => delete s.session.status.selected_agent_mode, /模式已变化/],
      [s => s.session.status.pcb_trial_available = false, /模式已变化|无法核对/],
      [s => s.selectedSession.member.session_id = 'other', /无法核对/],
      [s => s.projectId = 'other', /无法核对/],
    ]) {
      for (const retry of [false, true]) {
        const s = retry ? await dropped(make) : configured(make);
        change(s);
        const before = JSON.stringify(s.draft);
        await s.sendMessage();
        assert.equal(s.posts.length, Number(retry));
        assert.equal(JSON.stringify(s.draft), before);
        assert.match(s.error, reason);
        count++;
      }
    }
    const stale = await dropped(make);
    stale.unlock(access, randomUUID(), scope);
    await stale.sendMessage();
    assert.match(stale.error, /设置已更改.*历史/);
    assert.equal(stale.posts.length, 1);
    assert.equal(stale.draft.pending.providerVersion, version);
    stale.updateDraft(sid, draft => ({ ...draft, message: '新请求', textVersion: randomUUID() }));
    assert.equal(stale.draft.pending, undefined);
    assert.equal(stale.posts.length, 1);
    count++;

    const retry = await dropped(make);
    retry.receipt = receipt(retry);
    retry.updateDraft(sid, draft => ({ ...draft, message: '正在编辑', textVersion: randomUUID(), attachments: [] }));
    retry.messages.push({ id: 7, session_id: sid });
    await retry.sendMessage();
    assert.equal(retry.posts.length, 2);
    assert.ok(JSON.stringify(retry.posts[0]) === JSON.stringify(retry.posts[1]));
    assert.equal(retry.draft.pending, undefined);
    assert.equal(retry.draft.message, '正在编辑');
    if (retry.ask) assert.equal(retry.draft.selectedQuestion, undefined);
    else {
      assert.equal(retry.draft.selectedQuestion.version, version);
      assert.equal(retry.draft.selectedQuestion.requestId, retry.receipt.pcb_trial.request_id);
    }
    count++;

    for (const match of [true, false]) {
      const history = await dropped(make);
      const saved = receipt(history);
      if (!match) saved.text += '不同';
      history.messages.push(saved);
      history.unlock('');
      await history.sendMessage();
      assert.equal(history.posts.length, 1);
      assert.equal(Boolean(history.draft.pending), !match);
      assert.equal(history.received?.[0], match ? saved : undefined);
      count++;
    }
  }
  for (const change of [s => delete s.draft.selectedQuestion, s => s.unlock(access, randomUUID(), scope),
    s => s.draft.selectedQuestion.requestId = randomUUID()]) {
    const s = configured(question);
    change(s);
    await s.sendMessage();
    assert.match(s.error, /追问时的模型设置/);
    assert.equal(s.posts.length, 0);
    count++;
  }
  const plain = configured();
  plain.draft.attachments = [];
  await plain.sendMessage();
  assert.equal(plain.posts.length, 0);
  assert.match(plain.error, /勾选/);
  count++;
  for (const [status, code, message, notice] of [
    [403, 'provider_off', '', /未启用/],
    [403, 'provider_locked', '', /重新解锁/],
    [409, 'provider_changed', '', /设置已更改/],
    [409, 'selected_agent_unavailable', '', /不可用/],
    [409, 'stale_selection', '', /失效/],
    [409, 'selected_provider_uncertain', '', /已尝试.*结果未知.*历史/],
    [422, 'invalid_selected_decision', '', /校验/],
    [422, 'unsupported_selected_request', '', /不支持/],
    [422, 'selected_provider_failed', '模型请求超时', /超时/],
    [422, 'selected_provider_failed', '模型服务认证或授权失败', /认证/],
    [422, 'selected_provider_failed', '模型达到输出上限', /输出上限/],
    [422, 'selected_provider_failed', '模型响应格式错误', /格式/],
    [422, 'selected_provider_failed', '模型拒绝了本次请求', /拒绝/],
    [422, 'selected_provider_failed', 'HTTPS 连接失败', /证书/],
    [422, 'selected_provider_failed', '', /模型请求失败/],
    [422, 'other', '', /未接受/],
    [503, 'other', '', /结果未知/],
  ]) {
    const s = configured();
    s.failure = new s.exports.RequestError(code, message + access, status);
    await s.sendMessage();
    assert.equal(s.posts.length, 1);
    assert.ok(!s.error.includes(access) && !JSON.stringify(s.draft).includes(access));
    assert.match(s.error, notice);
    assert.equal(s.draft.message, '这个槽再深一点');
    assert.equal(s.draft.attachments[0], s.mark);
    const frozen = code === 'selected_provider_uncertain' || status >= 500;
    assert.equal(Boolean(s.draft.pending), frozen);
    await s.sendMessage();
    if (code.startsWith('provider_')) {
      assert.equal(s.activeProvider(scope), undefined);
      assert.equal(s.posts.length, 1);
    } else {
      assert.equal(s.posts[0].body.submission_id === s.posts[1].body.submission_id, frozen);
    }
    count++;
  }
  const busy = configured();
  let rejectOld;
  busy.json = () => new Promise((_, reject) => { rejectOld = reject; });
  const inFlight = busy.sendMessage();
  const replacement = randomUUID();
  busy.unlock(access, replacement, scope);
  rejectOld(new busy.exports.RequestError('provider_changed', '', 409));
  await inFlight;
  assert.equal(busy.activeProvider(scope).version, replacement);
  assert.equal(busy.draft.message, '这个槽再深一点');
  count++;
  return count;
}

async function verify() {
  const invalid = {
    'no host': s => s.session.status.pcb_trial_available = false,
    'wrong project': s => s.selectedSession.member.project_id = 'other',
    'composer project': s => s.projectId = 'other',
    'different session': s => s.selectedSession.source.id = 'other',
    'different current preview': s => s.session.status.current_preview_id = 'new',
    'new revision': s => s.session.status.input_revision++,
    'closed editor': s => s.editors.focused = null,
    'hidden tab': s => s.panes[0].active = 'other',
    'changed target': s => s.sourceTargets.current[sid] = null,
    'section': s => s.view.kind = 'section',
    'hidden Body': s => s.visiblePartMask.push('Body'),
    'replayed view': s => s.evidenceViews.current.add(s.view.id),
    'parameter draft': s => s.view.draftId = 'unsaved',
    'version': s => s.preview.cad_identity.version = 'partdesign-v2',
    'wrong part': s => s.preview.cad_identity.part_id = 'Pocket',
    'wrong source': s => s.preview.binding_status = 'legacy_unverified',
    'message history unavailable': s => s.conversation.historyError = 'offline',
  };
  await reject(sample, {
    ...invalid,
    'empty message': s => s.draft.message = '   ',
    'no saved annotation': s => s.mark.annotation.id = '',
    'cross-preview attachment': s => s.mark.annotation.reference.preview_id = 'other',
    'edge': s => s.mark.annotation.reference.kind = 'edge',
    'unknown face': s => s.mark.annotation.reference.entity_id = 'Body/face-0001',
    'nonfinite': s => s.mark.view.point[1] = Infinity,
    'missing pick': s => delete s.mark.view,
    'multiple attachments': s => s.draft.attachments.push(s.mark),
    'additional file': s => s.draft.file = { checked: true },
    'origin': s => s.draft.trialOrigin = { request_id: randomUUID() },
  });
  await reject(question, {
    ...invalid,
    'older question': s => s.messages.push({ id: 2, session_id: sid, attachments: [] }),
    'rejected correction': s => { s.ask.status = 'rejected'; s.draft.trialReply = s.ask.request_id; },
    'stale question': s => s.ask.source_context.expected_input_revision++,
    'unknown scope': s => delete s.ask.project_id,
    'manifest': s => s.ask.manifest_sha256 = '1'.repeat(64),
    'unknown question': s => s.ask.missing.push('direction'),
    'wrong request': s => s.draft.trialReply = randomUUID(),
    'additional pick': s => { s.draft.trialReply = s.ask.request_id; s.draft.attachments.push(s.mark); },
  });
  for (const make of [sample, question]) {
    await reject(() => lost(make), {
      ...invalid,
      'switched source commit': s => s.preview.source_commit_id = 'b'.repeat(40),
      'same shape different manifest': s => s.preview.snapshot.manifest_sha256 = 'c'.repeat(64),
      'same owner different revision': s => { s.session.status.input_revision++; s.preview.input_revision++; },
      'tampered reply': s => s.draft.pending.payload.pcb_trial.reply_to = randomUUID(),
      'missing frozen binding': s => delete s.draft.pending.trial.partDesign,
      'injected decision': s => s.draft.pending.payload.pcb_trial.decision = {},
    });
    const s = await lost(make);
    s.draft.message = '保留本轮新草稿';
    s.mark.view.point[0] = 42;
    s.draft.attachments = [];
    await s.sendMessage();
    assert.deepEqual(s.posts, [s.posts[0], s.posts[0]]);
    passed++;
  }
  const s = question();
  assert.equal(s.trialCaption(s.ask, true, true), '请补充槽的加深量（毫米）。');
  assert.equal(s.trialCaption(s.ask, false, true), '当时缺少槽的加深量。');
  s.draft.message = '  ';
  await s.sendMessage();
  assert.equal(s.posts.length, 0);
  const responses = await verifyResponses();
  console.log(JSON.stringify({ passed: passed + 3 + responses, responses, failed: 0, kind: 'synthetic composer state' }));
}
verify().catch(error => { console.error(error); process.exitCode = 1; });
