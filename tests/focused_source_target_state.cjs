#!/usr/bin/env node
// Actual App declarations with synthetic state; no React/browser/API/CAD run.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { createHash } = require('node:crypto');

const args = {};
for (let i = 2; i < process.argv.length; i += 2) {
  const key = process.argv[i];
  assert(['--repo', '--output'].includes(key) && process.argv[i + 1] && !args[key],
    'Usage: node tests/focused_source_target_state.cjs --output NEW_DIRECTORY [--repo REPOSITORY]');
  args[key] = process.argv[i + 1];
}
assert(args['--output'], '--output is required');
const repo = path.resolve(args['--repo'] ?? path.join(__dirname, '..'));
const output = path.resolve(args['--output']);
assert(!fs.existsSync(output), 'Use a new output directory');
const ts = require(require.resolve('typescript', { paths: [path.join(repo, 'web')] }));
const sha = value => createHash('sha256').update(value).digest('hex');
const file = 'web/src/review/App.tsx';
const source = fs.readFileSync(path.join(repo, file), 'utf8');
const providerFile = 'web/src/review/providerAccess.ts';
const providerSource = fs.readFileSync(path.join(repo, providerFile), 'utf8');
const provider = ts.transpileModule(providerSource, {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS }, reportDiagnostics: true,
});
assert.equal((provider.diagnostics ?? []).filter(item => item.category === ts.DiagnosticCategory.Error).length, 0);
const tree = ts.createSourceFile(file, source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
const names = ['selectSourceTarget', 'resolvedSourceTarget', 'messageSourceContext'];
const declarations = names.map(name => {
  const matches = [];
  function visit(node) {
    if (ts.isFunctionDeclaration(node) && node.name?.getText(tree) === name) matches.push(node);
    ts.forEachChild(node, visit);
  }
  visit(tree);
  assert.equal(matches.length, 1, name);
  const node = matches[0];
  return { name, line: tree.getLineAndCharacterOfPosition(node.getStart(tree)).line + 1,
    text: node.getText(tree) };
});
const compiled = ts.transpileModule(declarations.map(item => item.text).join('\n') +
  `\nglobalThis.original = { ${names.join(', ')} };`, {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS }, reportDiagnostics: true,
});
assert.equal((compiled.diagnostics ?? []).filter(item => item.category === ts.DiagnosticCategory.Error).length, 0);

const sid = 'synthetic-session';
const B = { id: 'B', session_id: sid, binding_status: 'bound', source_commit_id: 'b'.repeat(40) };
const C = { ...B, id: 'C', base_preview_id: B.id, source_commit_id: 'c'.repeat(40) };
const draftId = 'parameters-B';
const model = preview => ({ id: `model-${preview.id}`, kind: 'model', preview });
const plain = value => value === undefined ? undefined : JSON.parse(JSON.stringify(value));
const expected = (preview, clarification) => ({ base_preview_id: preview?.id ?? null,
  source_commit_id: preview?.source_commit_id ?? null, expected_input_revision: 7,
  ...(clarification ? { clarification_of: 'question' } : {}) });

function fixture() {
  // Use the production tab-local module, with a fresh instance for each case.
  const access = {};
  vm.runInNewContext(provider.outputText, { exports: access }, { filename: providerFile, timeout: 1000 });
  const state = {
    activeProvider: access.activeProvider, unlock: access.unlock,
    sourceTargets: { current: {} }, evidenceViews: { current: new Set() },
    session: { id: sid, status: { scripted_replay: true, input_revision: 7 }, attempts: {} },
    conversation: { messages: [] }, parameters: { drafts: {}, inputs: {} },
    views: { 'model-B': model(B), 'model-C': model(C) },
    editors: { focused: 'model-C' }, panes: [{ active: 'model-C', tabs: ['model-B', 'model-C', draftId] }],
  };
  state.parameters.drafts[draftId] = { id: draftId, sessionId: sid, sourcePreviewId: B.id, previewId: C.id };
  state.views[draftId] = { id: draftId, kind: 'model', draftId, preview: C };
  const runtime = vm.createContext(state);
  vm.runInContext(compiled.outputText, runtime, { filename: file, timeout: 1000 });
  state.focus = id => { state.editors.focused = id; state.panes[0].active = id; };
  state.select = id => { state.focus(id); runtime.original.selectSourceTarget(state.views[id]); };
  state.context = () => plain(runtime.original.messageSourceContext());
  state.question = () => {
    state.session.status.current_attempt_id = 'question';
    state.session.attempts.question = { id: 'question', state: 'awaiting_input', input_revision: 7,
      base_preview_id: C.id, source_dialogue: { message_id: 1, clarification: { need: 'dimension' } } };
    state.conversation.messages = [{ id: 1, source_dispatch: { status: 'accepted' }, source_context: expected(C) }];
  };
  return state;
}

const results = [];
function test(name, check) {
  try { check(); results.push({ name, status: 'passed' }); }
  catch (error) { results.push({ name, status: 'failed', error: error.stack }); }
}
function scenario(name, setup, preview, clarification = false) {
  test(name, () => { const state = fixture(); setup(state); assert.deepEqual(state.context(), expected(preview, clarification)); });
}

test('anchored draft follows archived B to C without another selection', () => {
  const state = fixture();
  state.views[draftId].preview = B;
  state.parameters.drafts[draftId].previewId = B.id;
  state.select(draftId);
  assert.deepEqual(state.context(), expected(B));
  state.views[draftId].preview = C;
  state.parameters.drafts[draftId].previewId = C.id;
  assert.equal(state.sourceTargets.current[sid], draftId);
  assert.deepEqual(state.context(), expected(C));
});
for (const phase of ['waiting', 'sending', 'accepted', 'invalid', 'error']) {
  scenario(`draft ${phase} cannot reuse displayed archive`, state => {
    state.select(draftId); state.parameters.inputs[draftId] = { phase };
  }, null);
}
for (const field of ['build', 'held']) scenario(`draft ${field} blocks target`, state => {
  state.select(draftId); state.parameters.drafts[draftId][field] = field === 'build' ? { id: 'build' } : true;
}, null);
scenario('settled unchanged-value held input retains C', state => {
  state.select(draftId); state.parameters.inputs[draftId] = { phase: 'held', value: 4.8 };
}, C);
scenario('explicit historical B is a deliberate target', state => state.select('model-B'), B);
scenario('cross-version evidence B preserves explicit C', state => {
  state.select(draftId); state.evidenceViews.current.add('model-B'); state.focus('model-B');
}, C);
scenario('closed anchor cannot reuse its stale view object', state => {
  state.select(draftId); state.evidenceViews.current.add('model-B'); state.focus('model-B');
  state.panes[0].tabs = ['model-B', 'model-C'];
}, null);
scenario('explicit close tombstone blocks automatic B focus', state => {
  state.sourceTargets.current[sid] = null; state.focus('model-B');
}, null);
scenario('automatic focus without explicit anchor is not a target', state => state.focus('model-B'), null);
scenario('no focused view cannot use another pane', state => { state.select(draftId); state.editors.focused = null; }, null);
scenario('another pane focus cannot silently reuse C', state => {
  state.select(draftId); state.panes.push({ active: 'model-B', tabs: ['model-B'] });
  state.editors.focused = 'model-B'; state.panes[0].tabs = [draftId, 'model-C'];
}, null);
scenario('ordinary section retains its frozen C archive', state => {
  state.views.section = { id: 'section', kind: 'section', preview: C, cut: { previewId: C.id } };
  state.panes[0].tabs.push('section'); state.select('section');
}, C);
for (const field of ['comparison', 'replay', 'inkReplay', 'supplement']) scenario(`${field} view cannot become target`, state => {
  state.views['model-C'][field] = {}; state.select('model-C');
}, null);
scenario('unbound archived view cannot become target', state => {
  state.views['model-C'].preview = { ...C, binding_status: 'unbound' }; state.select('model-C');
}, null);
scenario('different-session view cannot target current conversation', state => {
  state.views['model-C'].preview = { ...C, session_id: 'other-session' }; state.select('model-C');
}, null);
scenario('reload restores only the visible exact frozen question pair', state => state.question(), C, true);
scenario('question does not restore background C while B is visible', state => { state.question(); state.focus('model-B'); }, null);
scenario('question commit mismatch cannot restore target', state => {
  state.question(); state.conversation.messages[0].source_context.source_commit_id = B.source_commit_id;
}, null);
scenario('evidence-only view without anchor cannot restore question', state => {
  state.question(); state.evidenceViews.current.add('model-C');
}, null);
scenario('explicit null takes precedence over matching question', state => {
  state.question(); state.sourceTargets.current[sid] = null;
}, null);
scenario('unfinished draft cannot fall back to frozen question C', state => {
  state.question(); state.select(draftId); state.parameters.inputs[draftId] = { phase: 'waiting' };
}, null);
scenario('manual B selection does not inherit C clarification', state => { state.question(); state.select('model-B'); }, B);
test('unconfigured replay preserves absent source context', () => {
  const state = fixture(); state.select('model-C'); state.session.status.scripted_replay = false;
  assert.equal(state.context(), undefined);
});
test('provider unlock is isolated to one tab and does not promote fallback focus', () => {
  const state = fixture();
  state.session.status.scripted_replay = false;
  state.unlock('fixture-only', 'version-one');
  assert.deepEqual(state.context(), expected(null));
  state.select('model-C');
  assert.deepEqual(state.context(), expected(C));
  const other = fixture();
  other.session.status.scripted_replay = false;
  other.select('model-C');
  assert.equal(other.context(), undefined);
});
test('locked washer requires explicit selection and a settled draft', () => {
  const state = fixture();
  state.session.status.scripted_replay = false;
  const washer = { ...C, cad_identity: { part_id: 'square-washer' } };
  state.views['model-C'].preview = washer;
  state.views[draftId].preview = washer;
  assert.equal(state.context(), undefined);
  state.select(draftId);
  assert.deepEqual(state.context(), expected(C));
  state.parameters.inputs[draftId] = { phase: 'waiting' };
  assert.equal(state.context(), undefined);
});

const failed = results.filter(item => item.status === 'failed').length;
const report = { schema: 'focused-source-target-state/v1', status: failed ? 'failed' : 'passed',
  scope: 'Actual TypeScript declarations with synthetic state only; no React/browser/network/API/Agent/CAD execution. Closed tabs and draft completion are supplied states, not lifecycle tests.',
  repository: repo, source_file: file, source_file_sha256: sha(source), script_sha256: sha(fs.readFileSync(__filename)),
  provider_file: providerFile, provider_file_sha256: sha(providerSource),
  typescript_version: ts.version,
  declarations: declarations.map(({ name, line, text }) => ({ name, line, sha256: sha(text) })),
  passed: results.length - failed, failed, results };
fs.mkdirSync(output, { recursive: true, mode: 0o700 });
fs.writeFileSync(path.join(output, 'report.json'), JSON.stringify(report, null, 2) + '\n');
console.log(JSON.stringify({ status: report.status, passed: report.passed, failed, report: path.join(output, 'report.json') }));
if (failed) process.exitCode = 1;
