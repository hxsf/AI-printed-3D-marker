#!/usr/bin/env python3
"""Existing preview/annotation clicks recorded by real Chromium and Rust HTTP.

Imports frozen public A/B archives into two fresh synthetic sessions. No Agent,
CAD worker, slicer, model service, existing database or browser profile is used.
Feedback capture/export is exercised directly through HTTP (there is no export
UI). Failure injection only returns errors; no successful response is fabricated.
"""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import time
import traceback
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

from annotation_agent_boundary_browser import measure
from feedback_capture_http import CaptureHTTP, capture, capture_body, capture_path, read_package
from feedback_snapshot_http import archive_hashes, tree_hashes
from first_project_parameters_browser import open_history
from focused_source_target_browser import mark_visible
from multipart_diff_consumer_browser import ConsumerWorkbench, seed
from multipart_source_release_workbench import LoopbackWorkbench
from single_host_deployment import cad_ui as cad, record_web_crypto

ROOT = Path(__file__).resolve().parents[1]


def digest(raw):
    return sha256(raw).hexdigest()


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')


class Workbench(LoopbackWorkbench):
    def __init__(self, args):
        self.data, self.output, self.web_dir = args.data, args.output, args.web_dir
        self.command = [str(args.api_binary), '--data-dir', str(args.data), '--bind', '127.0.0.1:0']
        self.env = {'PATH': '/usr/local/bin:/usr/bin:/bin', 'LANG': 'C.UTF-8',
                    'LC_ALL': 'C.UTF-8', 'PYTHONDONTWRITEBYTECODE': '1',
                    'OMP_NUM_THREADS': '1', 'OPENBLAS_NUM_THREADS': '1'}
        self.front = self.process = self.url = None
        self.stopped = False

    def stop(self):
        process = self.process
        ConsumerWorkbench.stop(self)
        self.exit_code = process.poll() if process is not None else None


def wait(page, label, probe, seconds=12):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        value = probe()
        if value:
            return value
        page.wait_for_timeout(80)
    raise AssertionError('Timeout: ' + label)


def ring(http, sid):
    return http.get(f'/v1/sessions/{sid}/feedback-actions')


def actions(http, sid):
    return ring(http, sid)['records']


def expect_action(page, http, sid, previous, action):
    current = wait(page, 'stored explicit action', lambda: (rows if len(rows := actions(http, sid)) > len(previous) else None))
    assert len(current) == len(previous) + 1, current
    assert current[:-1] == previous and current[-1]['action'] == action
    assert current[-1]['session_id'] == sid and current[-1]['origin'] == 'explicit_http_record'
    return current


def ready(page, preview):
    pane = cad.focused(page)
    expect(pane.locator('.model-stage')).to_have_attribute('data-state', 'ready')
    expect(pane.locator('.model-canvas')).to_have_attribute('data-preview-id', preview['id'])
    return pane


def conversation_panel(page):
    panel = page.get_by_role('region', name='对话', exact=True)
    if not panel.is_visible():
        page.locator('.tool-rail.rail-left').get_by_role('button', name='对话', exact=True).click()
    expect(panel).to_be_visible()
    return panel


def conversation_card(page, preview):
    # Existing conversation contains one card for each imported preview.
    panel = conversation_panel(page)
    label = {'a-countersink': '初版 · 沉头孔', 'b-counterbore': '修订版 · 平底沉孔'}[preview['cad_identity']['version']]
    card = panel.get_by_role('button', name='打开预览 ' + label, exact=True)
    expect(card).to_have_count(1)
    card.click()
    ready(page, preview)


def observe(page, report):
    def requested(request):
        path = urlsplit(request.url).path
        if path.startswith('/v1/'):
            row = {'phase': 'request', 'path': path, 'method': request.method}
            if request.method == 'POST':
                row['body'] = request.post_data_json
            report['network'].append(row)

    def responded(response):
        path = urlsplit(response.url).path
        if path.startswith('/v1/'):
            row = {'phase': 'response', 'path': path, 'method': response.request.method, 'status': response.status}
            if response.request.method == 'POST':
                row['body'] = response.json()
            report['network'].append(row)

    page.on('request', requested)
    page.on('response', responded)
    page.on('pageerror', lambda error: report['page_errors'].append(str(error)))


def run(page, http, deploy, args, report):
    sessions = []
    for label in ('A', 'B'):
        sid, first = seed.archive(deploy.url, seed.prepare(args.fixture / 'a-countersink', args.fixture / 'source'))
        _, second = seed.archive(deploy.url, seed.prepare(args.fixture / 'b-counterbore', args.fixture / 'source'), sid, first['id'])
        sessions.append({'id': sid, 'name': '公开反馈会话 ' + label, 'previews': [first, second]})
    report['sessions'] = sessions
    write(args.data / 'workbench-sessions.json', {'project': '公开反馈操作验收',
          'sessions': [{'id': row['id'], 'name': row['name'], 'fixtureReplay': True} for row in sessions]})
    before_archives = archive_hashes(http, [preview for row in sessions for preview in row['previews']])
    report['archive_hashes_before'] = before_archives
    a, b = sessions
    for row in sessions:
        assert actions(http, row['id']) == []
    page.goto(deploy.url)
    conversation_panel(page)
    expect(page.get_by_role('combobox', name='当前会话')).to_have_value(a['id'])
    page.wait_for_timeout(2200)
    assert actions(http, a['id']) == actions(http, b['id']) == []
    page.reload()
    expect(page.get_by_role('combobox', name='当前会话')).to_have_value(a['id'])
    page.wait_for_timeout(2200)
    assert actions(http, a['id']) == actions(http, b['id']) == []
    report['automatic_load_reload_poll_no_actions'] = True

    ar = actions(http, a['id'])
    open_history(page, a['previews'][1])
    ar = expect_action(page, http, a['id'], ar, {'kind': 'preview_opened', 'preview_id': a['previews'][1]['id']})
    conversation_card(page, a['previews'][0])
    ar = expect_action(page, http, a['id'], ar, {'kind': 'preview_opened', 'preview_id': a['previews'][0]['id']})
    pane = ready(page, a['previews'][0])
    cad.button(pane, '适合窗口').click()
    cad.button(pane, '顶视图').click()
    cad.choose(page, '选择', '表面')
    point = measure.project(page, (10, 10, 6))
    page.mouse.click(*point)
    page.wait_for_timeout(600)
    assert actions(http, a['id']) == ar
    report['raw_pick_not_recorded'] = {'mouse': point}
    mark = mark_visible(page, a['previews'][0], args.output, 'A-mark')
    annotation = mark['annotation']
    ar = expect_action(page, http, a['id'], ar, {'kind': 'annotation_selected', 'annotation_id': annotation['id']})
    saved = page.get_by_role('region', name='已保存标注', exact=True)
    if not saved.is_visible():
        rail = page.locator('.tool-rail').get_by_role('button', name='已保存标注', exact=True)
        if rail.count():
            rail.click()
        else:
            page.get_by_role('button', name='添加控件', exact=True).click()
            page.locator('.menu-popover').get_by_role('button', name='已保存标注', exact=True).click()
    expect(saved).to_be_visible()
    saved.get_by_role('button').filter(has_text=annotation['text']).click()
    expect(ready(page, a['previews'][0]).locator('.model-canvas')).to_have_attribute('data-pick-reference', annotation['reference']['entity_id'])
    ar = expect_action(page, http, a['id'], ar, {'kind': 'annotation_selected', 'annotation_id': annotation['id']})
    report['A_normal_actions'] = {'records': ar, 'persisted_mark': mark}
    page.screenshot(path=args.output / 'A-clicks.png', animations='disabled')

    page.get_by_role('combobox', name='当前会话').select_option(b['id'])
    # Chat selection does not change the explicitly visible A model. Hold only
    # its feedback request, then change chat while the original action is pending.
    ready(page, a['previews'][0])
    held = {}
    def hold_original(route):
        if route.request.method == 'POST':
            held.update(route=route, request=route.request.post_data_json, url=route.request.url)
        else:
            route.continue_()
    page.route('**/feedback-actions', hold_original)
    saved.get_by_role('button').filter(has_text=annotation['text']).click()
    wait(page, 'original A action held', lambda: held)
    assert urlsplit(held['url']).path == f'/v1/sessions/{a["id"]}/feedback-actions'
    assert held['request']['action'] == {'kind': 'annotation_selected', 'annotation_id': annotation['id']}
    page.get_by_role('combobox', name='当前会话').select_option(a['id'])
    page.get_by_role('combobox', name='当前会话').select_option(b['id'])
    held['route'].continue_()
    page.unroute('**/feedback-actions', hold_original)
    ar = expect_action(page, http, a['id'], ar, held['request']['action'])
    report['cross_context_original_A_binding'] = {'request': held['request'], 'path': urlsplit(held['url']).path,
        'chat_when_clicked': b['id'], 'visible_preview': a['previews'][0]['id'],
        'delayed_request_kept_original_session': True, 'records_after': ar}
    page.wait_for_timeout(500)
    assert actions(http, b['id']) == []
    open_history(page, b['previews'][1])
    br = expect_action(page, http, b['id'], [], {'kind': 'preview_opened', 'preview_id': b['previews'][1]['id']})
    bmark = mark_visible(page, b['previews'][1], args.output, 'B-mark')
    br = expect_action(page, http, b['id'], br, {'kind': 'annotation_selected', 'annotation_id': bmark['annotation']['id']})
    assert actions(http, a['id']) == ar
    report['B_isolated_actions'] = {'records': br, 'persisted_mark': bmark}

    selected = a['previews'][0]
    event = next(event for event in http.state(a['id'])['events'] if event['kind'] == 'preview' and event['preview_id'] == selected['id'])
    captured = capture(http, a['id'], capture_body(event['id'], selected['attempt_id'], selected['id']))
    report['capture'] = captured
    page.get_by_role('combobox', name='当前会话').select_option(a['id'])
    open_history(page, a['previews'][1])
    late = expect_action(page, http, a['id'], ar, {'kind': 'preview_opened', 'preview_id': a['previews'][1]['id']})
    exported = http.post(capture_path(a['id'], captured['receipt']['id']) + '/export', {
        'submission_id': str(uuid4()), 'expected': '反馈包含点击当时的公开合成操作。',
        'actual': '通过正常预览卡和已保存标注产生操作记录。', 'evidence': []})
    package, _ = read_package(http, a['id'], exported, args.output / 'frozen-A-package')
    assert package['documents']['actions.json'] == captured['actions']
    assert package['documents']['actions.json']['records'] == ar
    assert not any(row['session_id'] == b['id'] for row in package['documents']['actions.json']['records'])
    report['package'] = package
    report['frozen_before_late_A_and_excludes_B'] = True

    failures = []
    def fail_feedback(route):
        if route.request.method == 'POST':
            failures.append(route.request.post_data_json)
            route.fulfill(status=503, content_type='application/json', body=json.dumps({'error': {
                'code': 'feedback_storage_unavailable', 'message': 'Synthetic feedback-only failure'}}))
        else:
            route.continue_()
    page.route('**/feedback-actions', fail_feedback)
    open_history(page, a['previews'][0])
    failed_mark = mark_visible(page, a['previews'][0], args.output, 'feedback-unavailable-mark')
    wait(page, 'two failed telemetry POSTs', lambda: len(failures) >= 2)
    page.wait_for_timeout(700)
    assert len(failures) == 2 and actions(http, a['id']) == late
    saved_records = http.get('/v1/previews/' + a['previews'][0]['id'] + '/annotations')
    assert failed_mark['annotation'] in saved_records
    report['feedback_write_failure_original_UI_works'] = {'failed_requests': failures,
        'visible_preview': a['previews'][0]['id'], 'persisted_annotation': failed_mark['annotation'],
        'ring_unchanged': True, 'injection': 'Only feedback POST failed; no successful result fabricated'}
    page.unroute('**/feedback-actions', fail_feedback)

    read_failures = []
    def fail_project_read(route):
        if route.request.method == 'GET' and urlsplit(route.request.url).path.endswith('/events'):
            read_failures.append(route.request.url)
            route.fulfill(status=503, content_type='application/json', body=json.dumps({'error': {
                'code': 'synthetic_read_failure', 'message': 'Synthetic project-read outage'}}))
        else:
            route.continue_()
    page.route('**/v1/sessions/*/events?*', fail_project_read)
    wait(page, 'project polling failure', lambda: read_failures)
    expect(page.get_by_text('无法更新执行状态', exact=False)).to_be_visible()
    ready(page, a['previews'][0])
    cad.button(cad.focused(page), '适合窗口').click()
    open_history(page, a['previews'][1])
    late = expect_action(page, http, a['id'], late, {'kind': 'preview_opened', 'preview_id': a['previews'][1]['id']})
    assert actions(http, b['id']) == br
    page.screenshot(path=args.output / 'cached-UI-read-failure.png', animations='disabled')
    page.unroute('**/v1/sessions/*/events?*', fail_project_read)
    expect(page.get_by_text('无法更新执行状态', exact=False)).to_have_count(0, timeout=10000)
    report['project_read_failure'] = {'requests': read_failures, 'cached_model_operable': True,
        'explicit_preview_action_still_correct': late[-1],
        'scope': 'Existing project polling GET only; Web has no feedback ring GET dependency'}
    page.reload()
    page.wait_for_timeout(2400)
    assert actions(http, a['id']) == late and actions(http, b['id']) == br
    report['final_rings'] = {a['id']: ring(http, a['id']), b['id']: ring(http, b['id'])}
    assert archive_hashes(http, [preview for row in sessions for preview in row['previews']]) == before_archives
    report['archive_bytes_unchanged'] = True
    report['no_CAD_Agent_slicer'] = True
    assert not any('/cad-review' in row['path'] for row in report['network']), 'Unexpected CAD query'
    assert not report['page_errors'] and not report['external_requests']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('output', 'data', 'api-binary', 'web-dir'):
        parser.add_argument('--' + name, required=True, type=Path)
    parser.add_argument('--fixture', type=Path, default=ROOT / 'artifacts/cad-sample')
    args = parser.parse_args()
    for name in ('output', 'data', 'api_binary', 'web_dir', 'fixture'):
        setattr(args, name, getattr(args, name).resolve())
    assert not args.output.exists() and not args.data.exists()
    assert not args.output.is_relative_to(args.data) and not args.data.is_relative_to(args.output)
    assert not args.output.is_relative_to(args.fixture) and not args.data.is_relative_to(args.fixture)
    assert args.api_binary.is_file() and (args.web_dir / 'index.html').is_file()
    args.output.mkdir(parents=True); args.data.mkdir(mode=0o700)
    (args.output / 'http').mkdir()
    fixture_before = tree_hashes(args.fixture)
    report = {'schema': 'feedback-web-actions-browser/v1', 'status': 'prepared', 'network': [],
              'page_errors': [], 'external_requests': [], 'cleanup_errors': [],
              'script_sha256': digest(Path(__file__).read_bytes()), 'api_sha256': digest(args.api_binary.read_bytes()),
              'web_files': tree_hashes(args.web_dir), 'fixture_hashes': fixture_before,
              'data': str(args.data), 'excluded': ['model', 'Agent', 'CAD', 'slice', 'feedback export UI']}
    deploy = Workbench(args)
    http = CaptureHTTP(SimpleNamespace(output=args.output / 'http'))
    try:
        deploy.start('browser-api')
        # Browser requests use the existing same-origin proxy. Direct package
        # verification uses the API listener so its no-store/nosniff headers
        # are checked before the old generic proxy's header allowlist.
        http.url = next(line.removeprefix('LISTENING ') for line in
                        (args.output / 'browser-api.log').read_text().splitlines()
                        if line.startswith('LISTENING '))
        report['API_command'] = deploy.command
        report['API_pid'] = deploy.process.pid
        report['url'] = deploy.url
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path='/usr/bin/chromium', headless=True,
                args=['--no-sandbox', '--enable-webgl', '--use-gl=angle', '--use-angle=swiftshader',
                      '--enable-unsafe-swiftshader', '--disable-dev-shm-usage'], env=deploy.env)
            try:
                report['chromium_version'] = browser.version
                context = browser.new_context(base_url=deploy.url, viewport={'width': 1700, 'height': 1000})
                record_web_crypto(context)
                def local_only(route):
                    parsed = urlsplit(route.request.url)
                    if parsed.scheme in ('data', 'blob') or route.request.url.startswith(deploy.url + '/'):
                        route.continue_()
                    else:
                        report['external_requests'].append(route.request.url); route.abort()
                context.route('**/*', local_only)
                page = context.new_page(); observe(page, report)
                try:
                    run(page, http, deploy, args, report)
                    report['status'] = 'verified_pending_cleanup'
                except Exception:
                    page.screenshot(path=args.output / 'failure.png', animations='disabled')
                    (args.output / 'failure.html').write_text(page.content())
                    raise
                finally:
                    context.close()
            finally:
                browser.close(); report['browser_closed'] = not browser.is_connected()
    except Exception as error:
        report.update(status='failed', error=repr(error), traceback=traceback.format_exc())
    finally:
        try:
            deploy.stop(); report['API_proxy_stopped'] = deploy.stopped
            report['API_exit_code'] = deploy.exit_code
        except Exception as error:
            report['cleanup_errors'].append(str(error))
        report['fixture_unchanged'] = tree_hashes(args.fixture) == fixture_before
        report['HTTP'] = http.requests
        if report['cleanup_errors'] or not report.get('API_proxy_stopped') or not report['fixture_unchanged']:
            report['status'] = 'failed_cleanup'
        elif report['status'] == 'verified_pending_cleanup' and report.get('browser_closed'):
            report['status'] = 'passed'
        write(args.output / 'report.json', report)
        print(json.dumps({'status': report['status'], 'report': str(args.output / 'report.json')}))
    assert report['status'] == 'passed', report.get('traceback', report)


if __name__ == '__main__':
    main()
