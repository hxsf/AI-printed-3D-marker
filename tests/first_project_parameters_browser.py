#!/usr/bin/env python3
"""One real Chromium initial-project -> declared diameter parameter journey.

The initial decision is the existing offline fixture, not a model service. Only
two CAD candidates are requested. No slicing, fixture import, fault injection or
geometric Diff generation is performed. All synthetic API data stays in OUTPUT/
data after shutdown, including on failure. --resume reuses explicit receipts;
an unresolved submitted operation is never blindly replayed. Existing failed
first-use evidence is not modified.
"""
import argparse
import sys
import base64
import fcntl
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import subprocess
import traceback
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from first_use_journey_browser import FirstUseWorkbench, conversation_snapshot
from fixtures.initial_project_decision import INCOMPLETE, FOLLOWUP
from message_source_dialogue_browser import (
    ContainerObserver, api, cad, composer_send, download_archive, state, wait_attempt,
)
from message_source_scope import wait_cleanup
from mvp_initial_source_messages_http import Lifecycle
from single_host_deployment import record_web_crypto, secure_model

ROOT = Path(__file__).resolve().parents[1]
PARAMETER = 'hole_diameter_mm'
PROFILE = 'cad-source-parameters/v1'
CAD_PYTHON = Path(sys.executable)
REQUIRED_ASSETS = {'model.glb', 'model.stl', 'model.brep', 'model.step',
                   'geometry-index.json', 'source/model.py', 'source/inventory.json',
                   'source/dimensions.py', 'source/editable_parameters.py', 'manifest.json'}


def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
    temporary.replace(path)


class Evidence:
    def __init__(self, args):
        self.args = args
        self.path = args.output / 'checkpoint.json'
        if args.resume:
            self.report = json.loads(self.path.read_text())
            assert self.report['schema'] == 'first-project-parameters-browser/v1'
            assert self.report['owned_data'] == str(args.output / 'data')
            assert not self.report.get('pending_operation'), (
                'Previous POST outcome is unresolved; inspect saved network/data. Do not resend.',
                self.report.get('pending_operation'))
        else:
            self.report = {'schema': 'first-project-parameters-browser/v1', 'runs': [],
                           'owned_data': str(args.output / 'data'), 'startup_count': 0,
                           'decision': 'existing offline initial_project_decision fixture; no model API',
                           'previous_first_use_failures': 'retained separately; this run does not replace them'}
        self.run = {'number': len(self.report['runs']) + 1, 'resume': args.resume,
                    'network': [], 'browser_errors': [], 'external_requests': [], 'cleanup_errors': []}
        self.directory = args.output / f"run-{self.run['number']:02d}"
        self.directory.mkdir()
        self.report['runs'].append(self.run)
        self.save('prepared')

    def save(self, stage=None):
        if stage:
            self.report['stage'] = stage
        atomic_json(self.path, self.report)
        atomic_json(self.directory / 'report.json', self.report)

    def begin(self, operation):
        assert not self.report.get('pending_operation')
        self.report['pending_operation'] = operation
        self.save(operation + '_before_submit')

    def received(self, name, request, receipt):
        self.report[name] = {'request': request, 'receipt': receipt}
        self.report.pop('pending_operation', None)
        self.save(name + '_receipt_saved')


def observe(page, evidence):
    def requested(request):
        if request.method == 'POST' and urlsplit(request.url).path.startswith('/v1/'):
            evidence.run['network'].append({'phase': 'request', 'method': 'POST',
                'path': urlsplit(request.url).path, 'body': request.post_data_json})
            evidence.save()

    def received(response):
        path = urlsplit(response.url).path
        if not path.startswith('/v1/'):
            return
        row = {'phase': 'response', 'path': path, 'method': response.request.method,
               'status': response.status}
        if response.request.method == 'POST' or path.endswith('/editable-parameters'):
            try:
                row['body'] = response.json()
            except Exception as error:
                row['body_read_error'] = str(error)
        evidence.run['network'].append(row)
        evidence.save()
    page.on('request', requested)
    page.on('response', received)


def declaration(page, preview, diameter):
    value = api(page, f"/v1/previews/{preview['id']}/editable-parameters")
    assert value == {'preview_id': preview['id'], 'profile': PROFILE,
        'manual_rebuild_available': True, 'parameters': [{'id': PARAMETER, 'type': 'number',
            'unit': 'mm', 'minimum': 2, 'maximum': 36, 'step': .01, 'value': diameter},
            {'id': 'thickness_mm', 'type': 'number', 'unit': 'mm', 'minimum': 1, 'maximum': 30,
             'step': .01, 'value': 4}]}, value
    return value


def history_panel(page):
    panel = page.get_by_role('region', name='项目版本历史', exact=True)
    if not panel.count():
        # The existing rail is deliberately scoped: Add controls has a second
        # button with the same accessible name when its menu is open.
        page.locator('.tool-rail.rail-left').get_by_role(
            'button', name='项目版本历史', exact=True).click()
    expect(panel).to_be_visible()
    return panel


def history_item(page, preview):
    panel = history_panel(page)
    item = panel.locator('.history-item').filter(has_text=preview['id'])
    expect(item).to_have_count(1)
    details = item.locator('details')
    if details.get_attribute('open') is None:
        item.locator('summary').click()
    expect(item.locator('dd').filter(has_text=preview['id'])).to_have_text(preview['id'])
    expect(item.locator('dd').filter(has_text=preview['source_commit_id'])).to_have_text(
        preview['source_commit_id'])
    return item


def open_history(page, preview):
    item = history_item(page, preview)
    item.locator('button.preview-card').click()
    # Both source snapshots may retain the same producer version caption. The
    # existing editor's archive-specific control ID disambiguates them.
    expect(page.locator(f'[role="tab"][aria-controls="viewer-model-{preview["id"]}"]')).to_have_attribute(
        'aria-selected', 'true')
    pane = cad.focused(page)
    glb = next(asset for asset in preview['snapshot']['artifacts'] if asset['name'] == 'model.glb')
    secure_model(page, pane, preview['id'], glb['sha256'])
    assert pane.locator('.model-canvas').get_attribute('data-diff-side') is None
    return pane


def exact_section(page, preview, radius, evidence, name):
    open_history(page, preview)
    cad.choose(page, '剖面', '新建切面')
    editor = page.get_by_label('坐标与角度', exact=True)
    cad.button(editor, 'XY').click()
    for axis, value in [('X', '0'), ('Y', '0'), ('Z', '2')]:
        editor.get_by_role('spinbutton', name=f'锚点 {axis}（mm）', exact=True).fill(value)
    cad.button(editor, '完成').click()
    endpoint = f"/v1/previews/{preview['id']}/cad-review"
    with page.expect_response(lambda response: urlsplit(response.url).path == endpoint
            and response.request.method == 'POST'
            and response.request.post_data_json.get('operation') == 'section') as pending:
        cad.choose(page, '剖面', '打开剖面')
    response = pending.value
    assert response.status == 200, (response.status, response.text())
    section = response.json()
    result = section['result']
    assert section['preview_id'] == preview['id']
    assert result['identity'] == preview['cad_identity']
    assert result['status'] == 'intersected' and result['plane']['origin'] == [0, 0, 2]
    circles = [edge for edge in result['edges'] if edge['geometry_type'] == 'CIRCLE']
    assert len(circles) == 1 and math.isclose(circles[0]['radius_mm'], radius, abs_tol=1e-7)
    drawing = cad.drawing(cad.focused(page))
    expect(drawing).to_have_attribute('data-section-digest', result['brep']['sha256'])
    assert drawing.get_attribute('data-comparison-id') is None
    raw = base64.b64decode(result['brep']['data_base64'])
    assert sha256(raw).hexdigest() == result['brep']['sha256']
    (evidence.directory / (name + '.brep')).write_bytes(raw)
    atomic_json(evidence.directory / (name + '.json'), section)
    page.screenshot(path=evidence.directory / (name + '.png'), animations='disabled')
    evidence.report[name] = {'preview_id': preview['id'], 'identity': result['identity'],
        'request': response.request.post_data_json, 'radius_mm': circles[0]['radius_mm'],
        'brep_sha256': result['brep']['sha256'], 'visible_bound_section': True}
    evidence.save(name + '_verified')


def archive(page, preview, evidence, name):
    hashes, bodies = download_archive(page, preview, evidence.args.output / (name + '-archive'))
    assert REQUIRED_ASSETS <= hashes.keys(), sorted(hashes)
    source = api(page, f"/v1/previews/{preview['id']}/source-version")['source']
    assert source['source_commit_id'] == preview['source_commit_id']
    for entry in source['files']:
        if entry['name'].startswith('source/'):
            body = bodies[entry['name']]
            assert sha256(body).hexdigest() == entry['sha256']
            assert len(body) == entry['byte_length']
    evidence.report[name] = {'preview': preview, 'source': source, 'archive_hashes': hashes}
    evidence.save(name + '_archived')
    return bodies


def initial_project(page, deploy, evidence, lifecycle):
    report = evidence.report
    if 'session_id' not in report:
        evidence.begin('create_empty_session')
        session = api(page, '/v1/sessions', {}, expected=201)
        report.update(session_id=session['id'], setup='API-created empty catalog session; no seeded model')
        report.pop('pending_operation')
        atomic_json(deploy.data / 'workbench-sessions.json', {'project': '首件参数公开验收',
            'sessions': [{'id': session['id'], 'name': '首件参数项目'}]})
        evidence.save('empty_session_saved')
    sid = report['session_id']
    page.goto('/?session=' + sid)
    expect(page.get_by_role('textbox', name='对话草稿', exact=True)).to_be_enabled()
    if 'ask' not in report:
        assert api(page, f'/v1/sessions/{sid}/previews') == []
        page.screenshot(path=evidence.directory/'01-empty.png', animations='disabled')
        evidence.begin('ask_message')
        request, receipt = composer_send(page, sid, INCOMPLETE)
        evidence.received('ask', request, receipt)
        assert request['source_context'] == {'base_preview_id': None,
            'source_commit_id': None, 'expected_input_revision': 0}
    if 'ask_complete' not in report:
        aid = report['ask']['receipt']['source_dispatch']['attempt_id']
        attempt = wait_attempt(page, aid, 'awaiting_input', timeout=70)
        question = attempt['initial_project']['clarification']
        assert question['need'] == 'initial_project_dimensions'
        card = page.get_by_role('article', name='已发送消息', exact=True).filter(has_text=INCOMPLETE)
        expect(card.locator('.conversation-reply')).to_have_text(question['message'])
        assert api(page, f'/v1/sessions/{sid}/previews') == []
        assert not any((row.get('name') or '').startswith('marker-cad-source-') for row in lifecycle.rows)
        report['ask_complete'] = {'attempt': attempt, 'no_CAD_or_preview': True}
        page.screenshot(path=evidence.directory/'02-ask.png', animations='disabled')
        wait_cleanup(deploy, aid)
        evidence.save('ask_complete')
    if 'answer' not in report:
        evidence.begin('answer_message')
        request, receipt = composer_send(page, sid, FOLLOWUP)
        evidence.received('answer', request, receipt)
    if 'root' not in report:
        aid = report['answer']['receipt']['source_dispatch']['attempt_id']
        done = wait_attempt(page, aid, 'completed', timeout=180)
        previews = api(page, f'/v1/sessions/{sid}/previews')
        assert len(previews) == 1
        root = previews[0]
        assert root['attempt_id'] == aid and root['session_id'] == sid
        assert root['base_preview_id'] is None and root['parameters'][PARAMETER] == 4
        report['answer']['attempt'] = done
        archive(page, root, evidence, 'root')
        assert report['root']['source']['parent_commit_id'] is None
        wait_cleanup(deploy, aid)
    root = report['root']['preview']
    open_history(page, root)
    page.screenshot(path=evidence.directory/'03-root-model.png', animations='disabled')
    report['conversation'] = conversation_snapshot(page)
    return sid, root


def parameter_edit(page, deploy, sid, root, evidence):
    report = evidence.report
    if 'parameter' not in report:
        report['root']['declaration'] = declaration(page, root, 4)
        panel = page.get_by_role('region', name='参数', exact=True)
        if not panel.count():
            cad.choose(page, '添加控件', '参数')
        expect(panel.locator('.parameter-panel')).to_have_attribute('data-parameter-preview', root['id'])
        panel.get_by_role('button', name='打开参数草稿', exact=True).click()
        field = panel.get_by_role('textbox', name=PARAMETER, exact=True)
        expect(field).to_have_value('4')
        before = api(page, f'/v1/sessions/{sid}')
        endpoint = f'/v1/sessions/{sid}/parameter-edits'
        evidence.begin('parameter_edit')
        with page.expect_response(lambda response: urlsplit(response.url).path == endpoint
                and response.request.method == 'POST', timeout=30000) as pending:
            field.fill('4.8')
        response = pending.value
        receipt = response.json()
        evidence.received('parameter', response.request.post_data_json, receipt)
        assert response.status == 201, receipt
        assert report['parameter']['request'] == {'submission_id': receipt['submission_id'],
            'expected_input_revision': before['input_revision'],
            'base_preview_id': root['id'], 'parameter': {'parameter_id': PARAMETER, 'value': 4.8}}
        assert receipt['parameter_edit'] == {'parameter_id': PARAMETER, 'value': 4.8,
                                             'result_preview_id': None}
        assert receipt['base_preview_id'] == root['id'] and receipt['session_id'] == sid
    if 'candidate' not in report:
        aid = report['parameter']['receipt']['id']
        done = wait_attempt(page, aid, 'completed', timeout=180)
        previews = api(page, f'/v1/sessions/{sid}/previews')
        assert len(previews) == 2
        candidates = [item for item in previews if item['id'] != root['id']]
        assert len(candidates) == 1
        candidate = candidates[0]
        assert candidate['attempt_id'] == aid and candidate['base_preview_id'] == root['id']
        assert candidate['session_id'] == sid and candidate['parameters'][PARAMETER] == 4.8
        assert done['parameter_edit']['result_preview_id'] == candidate['id']
        report['parameter']['attempt'] = done
        archive(page, candidate, evidence, 'candidate')
        wait_cleanup(deploy, aid)
    candidate = report['candidate']['preview']
    report['candidate']['declaration'] = declaration(page, candidate, 4.8)
    open_history(page, candidate)
    page.screenshot(path=evidence.directory/'05-candidate-model.png', animations='disabled')
    return candidate


def verify_git(deploy, evidence):
    report = evidence.report
    root, candidate = report['root']['source'], report['candidate']['source']
    assert root['model_uid'] == candidate['model_uid']
    assert root['source_commit_id'] != candidate['source_commit_id']
    assert root['parent_commit_id'] is None
    assert candidate['parent_commit_id'] == root['source_commit_id']
    repository = deploy.data / 'model-sources' / (root['model_uid'] + '.git')
    def git(*argv):
        run = subprocess.run(['git', '--git-dir', str(repository), *argv], env=deploy.env,
                             check=True, capture_output=True, timeout=15)
        return run.stdout
    records = {}
    for label, source in [('root', root), ('candidate', candidate)]:
        commit = source['source_commit_id']
        parents = git('rev-list', '--parents', '-1', commit).decode().strip().split()
        expected = [commit] + ([root['source_commit_id']] if label == 'candidate' else [])
        assert parents == expected
        files = {}
        for entry in source['files']:
            body = git('show', commit + ':' + entry['name'])
            assert sha256(body).hexdigest() == entry['sha256'] and len(body) == entry['byte_length']
            files[entry['name']] = entry['sha256']
        records[label] = {'commit': commit, 'parents': parents[1:], 'files': files}
    assert git('rev-list', '--count', candidate['source_commit_id']).decode().strip() == '2'
    before = git('show', root['source_commit_id'] + ':source/dimensions.py').decode()
    after = git('show', candidate['source_commit_id'] + ':source/dimensions.py').decode()
    import re
    expected, count = re.subn(r'(?m)^(HOLE_DIAMETER_MM[ \t]*=[ \t]*)4(?:\.0)?(?=[ \t]*$)',
                             r'\g<1>4.8', before)
    assert count == 1 and expected == after, (before, after)
    for name in ['source/model.py', 'source/editable_parameters.py']:
        assert git('show', root['source_commit_id'] + ':' + name) == git('show', candidate['source_commit_id'] + ':' + name)
    report['git'] = {'repository': str(repository), 'reachable_commits': 2,
                     'records': records, 'only_parameter_literal_changed_in_python_source': True}
    evidence.save('git_lineage_verified')


def readback(page, deploy, sid, root, candidate, evidence):
    report = evidence.report
    before = state(page, sid)
    if 'repeat_parameter' not in report:
        endpoint = f'/v1/sessions/{sid}/parameter-edits'
        response = page.request.post(endpoint, data=report['parameter']['request'])
        assert response.status == 200 and response.json() == report['parameter']['receipt']
        legacy = {k: v for k, v in report['parameter']['request'].items() if k != 'submission_id'}
        response = page.request.post(endpoint, data=legacy)
        assert response.status == 409, response.text()
        rejection = response.json()
        assert rejection['error']['code'] == 'revision_conflict', rejection
        assert state(page, sid) == before
        report['repeat_parameter'] = {'status': 200, 'response': report['parameter']['receipt'],
            'exact_original_payload': report['parameter']['request'], 'legacy_rejection': rejection,
            'state_events_previews_unchanged': True}
        evidence.save('repeat_parameter_replayed')
    assert len(before['previews']) == 2
    verify_git(deploy, evidence)
    history = history_panel(page)
    expect(history.locator('.history-item')).to_have_count(2)
    for preview in [root, candidate, root, candidate]:
        open_history(page, preview)
        value = 4 if preview['id'] == root['id'] else 4.8
        declaration(page, preview, value)
    report['history'] = {'selector': '.tool-rail.rail-left -> 项目版本历史 -> .history-item by exact preview ID',
        'item_count': 2, 'preview_ids': [root['id'], candidate['id']],
        'source_commits': [root['source_commit_id'], candidate['source_commit_id']],
        'both_real_GLBs_opened_without_cross_version_binding': True}
    page.screenshot(path=evidence.directory/'08-history.png', animations='disabled')
    names = {entry['name'] for entry in candidate['snapshot']['artifacts']}
    assert not ({'diff/diff.json', 'comparison/parts.json'} & names), 'Unexpected Diff archive; review this explicit contract'
    diff = page.get_by_role('region', name='变更审查', exact=True)
    if not diff.count():
        rail = page.locator('.tool-rail').get_by_role('button', name='变更审查', exact=True)
        if rail.count():
            rail.click()
        else:
            cad.choose(page, '添加控件', '变更审查')
    expect(diff.get_by_text('此版本没有可核对的归档差异', exact=True)).to_be_visible()
    assert diff.get_by_role('button', name='并排精确剖面', exact=True).count() == 0
    report['diff'] = {'archive_available': False, 'visible_text': diff.inner_text(),
        'no_fake_diff_or_geometric_guess': True, 'fallback': 'existing version history and two independent exact sections'}
    page.screenshot(path=evidence.directory/'09-diff-unavailable.png', animations='disabled')
    for label, preview in [('root', root), ('candidate', candidate)]:
        hashes, _ = download_archive(page, preview)
        assert hashes == report[label]['archive_hashes']
    assert declaration(page, root, 4) == report['root']['declaration']
    report['historical_assets_unchanged'] = True
    assert state(page, sid) == before
    page.reload()
    expect(page.get_by_role('article', name='已发送消息', exact=True)).to_have_count(2)
    expect(history_panel(page).locator('.history-item')).to_have_count(2)
    open_history(page, root)
    open_history(page, candidate)
    assert state(page, sid) == before
    report['refresh_same_two_versions'] = True
    report['final_state'] = before
    evidence.save('readback_verified')


def journey(page, deploy, evidence, lifecycle):
    sid, root = initial_project(page, deploy, evidence, lifecycle)
    if 'root_section' not in evidence.report:
        exact_section(page, root, 2, evidence, 'root_section')
    open_history(page, root)
    candidate = parameter_edit(page, deploy, sid, root, evidence)
    if 'candidate_section' not in evidence.report:
        exact_section(page, candidate, 2.4, evidence, 'candidate_section')
    readback(page, deploy, sid, root, candidate, evidence)
    assert not evidence.run['browser_errors'], evidence.run['browser_errors']
    assert not evidence.run['external_requests'], evidence.run['external_requests']
    assert not [row for row in evidence.run['network'] if row.get('status') == 503]
    evidence.report['status'] = 'passed_parameters_and_versions_diff_unavailable'
    evidence.save('journey_complete')


def main():
    os.environ.pop('OPENAI_API_KEY', None)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--resume', action='store_true', help='Reuse saved receipts and owned data; never reissue unresolved writes')
    parser.add_argument('--bin-dir', type=Path, default=ROOT/'target/release')
    parser.add_argument('--web-dir', type=Path, default=ROOT/'web/dist')
    parser.add_argument('--source-agent-image', required=True)
    parser.add_argument('--image', required=True, help='Explicit authorized real CAD runner image; no implicit rebuild')
    parser.add_argument('--socket', default='/var/run/docker.sock')
    parser.add_argument('--cad-python', type=Path, default=CAD_PYTHON)
    parser.add_argument('--chromium', default='/usr/bin/chromium')
    parser.add_argument('--initial-project-decision', type=Path, default=ROOT/'tests/fixtures/initial_project_decision.py')
    args = parser.parse_args()
    for key in ['output', 'bin_dir', 'web_dir', 'cad_python', 'initial_project_decision']:
        setattr(args, key, getattr(args, key).resolve())
    args.output.mkdir(parents=True, exist_ok=args.resume)
    with (args.output/'.acceptance.lock').open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        evidence = Evidence(args)
        deploy = observer = lifecycle = browser = context = page = None
        try:
            deploy = FirstUseWorkbench(args.output/'data', evidence.directory, args)
            evidence.run.update(script_sha256=sha256(Path(__file__).read_bytes()).hexdigest(),
                api_sha256=sha256((args.bin_dir/'marker-api').read_bytes()).hexdigest(),
                command=[str(arg) for arg in deploy.command], source_image=args.source_agent_image,
                CAD_image=args.image, decision_sha256=sha256(args.initial_project_decision.read_bytes()).hexdigest())
            lifecycle = Lifecycle(deploy)
            url = deploy.start('api')
            evidence.report['startup_count'] += 1
            evidence.run['api_pid'] = deploy.process.pid
            observer = ContainerObserver(deploy)
            observer.start()
            evidence.save('API_started')
            with sync_playwright() as playwright:
                try:
                    browser = playwright.chromium.launch(executable_path=args.chromium, env=deploy.env,
                        args=['--use-angle=swiftshader', '--enable-unsafe-swiftshader', '--disable-dev-shm-usage',
                              '--no-proxy-server', '--disable-background-networking', '--disable-component-update', '--disable-sync'])
                    context = browser.new_context(base_url=url, viewport={'width':1560, 'height':1000})
                    origin = urlsplit(url).netloc
                    def local_only(route):
                        target = urlsplit(route.request.url)
                        if target.scheme in ('http', 'https') and target.netloc != origin:
                            evidence.run['external_requests'].append(route.request.url)
                            route.abort()
                        else:
                            route.continue_()
                    context.route('**/*', local_only)
                    record_web_crypto(context)
                    page = context.new_page()
                    page.set_default_timeout(25000)
                    observe(page, evidence)
                    page.on('pageerror', lambda error: evidence.run['browser_errors'].append(str(error)))
                    evidence.run['browser_version'] = browser.version
                    journey(page, deploy, evidence, lifecycle)
                except BaseException:
                    evidence.run['traceback'] = traceback.format_exc()
                    evidence.report['status'] = 'failed'
                    evidence.save('failed_data_preserved')
                    if page:
                        try:
                            page.screenshot(path=evidence.directory/'failure.png', animations='disabled')
                            (evidence.directory/'failure-page.txt').write_text(page.locator('body').inner_text())
                        except Exception as error:
                            evidence.run['failure_capture_error'] = str(error)
                    raise
                finally:
                    if browser:
                        try:
                            browser.close()
                        except BaseException:
                            evidence.run['cleanup_errors'].append({'operation':'close_browser',
                                'traceback':traceback.format_exc()})
                        browser = None
        except BaseException:
            evidence.report['status'] = 'failed'
            evidence.run.setdefault('traceback', traceback.format_exc())
            evidence.save('failed_data_preserved')
        finally:
            # Independent cleanup steps: an observer or browser failure must not
            # skip stopping the API or exact-owner Docker cleanup.
            for label, action in [('stop_API_and_proxy', deploy.stop if deploy else None),
                ('container_observation', observer.stop if observer else None),
                ('container_cleanup', deploy.cleanup_owned if deploy else None),
                ('docker_events', lifecycle.stop if lifecycle else None)]:
                if action:
                    try:
                        evidence.run[label] = action()
                    except BaseException:
                        evidence.run['cleanup_errors'].append({'operation':label,'traceback':traceback.format_exc()})
            evidence.run['all_test_services_stopped'] = deploy is None or deploy.stopped
            evidence.run['synthetic_data_preserved'] = (args.output/'data').exists()
            if evidence.report.get('status') == 'passed_parameters_and_versions_diff_unavailable':
                cad_starts = {row['id'] for run in evidence.report['runs']
                    for row in run.get('docker_events', []) if row['action'] == 'start'
                    and (row.get('name') or '').startswith('marker-cad-source-')}
                evidence.report['real_CAD_start_cids'] = sorted(cad_starts)
                if len(cad_starts) != 2:
                    evidence.run['cleanup_errors'].append({'operation':'verify_two_real_CAD_starts',
                        'actual_CIDs':sorted(cad_starts), 'expected_count':2})
            if evidence.run['cleanup_errors']:
                evidence.report['status'] = 'failed'
            evidence.save()
        print(json.dumps({'status':evidence.report.get('status'), 'report':str(evidence.directory/'report.json'),
                          'data':str(args.output/'data'), 'startup_count':evidence.report['startup_count']}, ensure_ascii=False))
        return int(evidence.report.get('status') != 'passed_parameters_and_versions_diff_unavailable')


if __name__ == '__main__':
    raise SystemExit(main())
