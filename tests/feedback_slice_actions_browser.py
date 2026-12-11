#!/usr/bin/env python3
"""Existing public slice archives, normal Web controls and frozen action records.

Restore only the browser's old slice-jobs directory from verified API records;
never inject tabs, verification, rendering or successful responses. Baseline and
candidate use the same copied store and API. No CAD, slicing, model or printer.
"""
import argparse
from contextlib import closing
import json
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile
import traceback
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

from feedback_capture_http import CaptureHTTP, capture_body, capture_path, check_frozen, read_package
from feedback_snapshot_http import digest, encoded, tree_hashes, write
from feedback_web_actions_browser import Workbench, actions, expect_action, ring, wait

ROOT = Path(__file__).resolve().parents[1]


def business_state(data):
    with closing(sqlite3.connect((data / 'state.sqlite3').as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute('PRAGMA quick_check').fetchone()[0] == 'ok'
        result = {'schema': db.execute('PRAGMA user_version').fetchone()[0], 'tables': {}, 'sequences': {}}
        for name, schema in db.execute("SELECT name,sql FROM sqlite_master WHERE type='table' ORDER BY name"):
            if name.startswith('feedback_') or name == 'sqlite_sequence':
                continue
            rows = db.execute('SELECT * FROM "' + name.replace('"', '""') + '"').fetchall()
            values = sorted(json.dumps(row, ensure_ascii=False, default=lambda raw:
                {'sha256': digest(raw), 'byte_length': len(raw)}) for row in rows)
            result['tables'][name] = {'count': len(rows), 'schema_sha256': digest(schema.encode()),
                                      'rows_sha256': digest(encoded(values))}
        for name, seq in db.execute('SELECT name,seq FROM sqlite_sequence'):
            if not name.startswith('feedback_'):
                result['sequences'][name] = seq
        return result


def download_slice(http, slice_id):
    path = '/v1/slices/' + slice_id
    ready = http.get(path)
    assert ready['state'] == 'ready'
    raw, _ = http.request('GET', path + '/artifacts/receipt.json', raw=True)
    assert digest(raw) == ready['receipt']['sha256'] and json.loads(raw) == ready['result']
    artifacts = {'receipt.json': {'sha256': digest(raw), 'byte_length': len(raw)}}
    for name, expected in ready['result']['artifacts'].items():
        body, _ = http.request('GET', path + '/artifacts/' + name, raw=True)
        actual = {'sha256': digest(body), 'byte_length': len(body)}
        assert actual == expected
        artifacts[name] = actual
    preview = http.get('/v1/previews/' + ready['job']['approval']['preview_id'])
    return {'ready': ready, 'preview': preview, 'artifacts': artifacts,
            'reference': {'sliceId': slice_id, 'previewId': preview['id'],
                          'sessionId': preview['session_id'], 'label': '公开归档 ' + slice_id[:8]}}


def action_for(case, plate):
    return {'kind': 'slice_plate_opened', 'preview_id': case['preview']['id'],
            'slice_id': case['reference']['sliceId'], 'plate': plate}


def plate_view(page, case, number):
    view = page.locator('.slice-view[data-slice-id="' + case['reference']['sliceId'] + '"]')
    expect(view).to_have_count(1)
    expect(view).to_have_attribute('data-preview-id', case['preview']['id'])
    expect(view).to_have_attribute('data-plate', str(number))
    expect(view).to_have_attribute('data-gcode-sha256', case['artifacts'][f'plate_{number}.gcode']['sha256'])
    expect(view.locator('canvas')).to_be_visible(timeout=30000)
    expect(view.locator('.slice-canvas')).to_be_visible()
    expect(view.get_by_role('slider', name='显示至切片层')).to_be_enabled()
    return view


def chat(page):
    panel = page.get_by_role('region', name='对话', exact=True)
    if not panel.is_visible():
        page.locator('.tool-rail.rail-left').get_by_role('button', name='对话', exact=True).click()
    return panel


def choose_chat(page, sid):
    chat(page).get_by_role('combobox', name='当前会话', exact=True).select_option(sid)


def open_slice(page, case, index=1):
    choose_chat(page, case['preview']['session_id'])
    chat(page).get_by_role('button', name='打开切片结果 ' + str(index), exact=True).click()
    return plate_view(page, case, 1)


def plate_button(page, number):
    panel = page.get_by_role('region', name='切片结果', exact=True)
    expect(panel).to_be_visible()
    return panel.get_by_role('button', name='盘 ' + str(number), exact=True)


def new_context(browser, url, jobs, report, phase):
    context = browser.new_context(base_url=url, viewport={'width': 1700, 'height': 1000})
    # Only the existing directory preference is restored, once in this profile.
    context.add_init_script('''(() => {
      const key = 'marker-workbench/slice-jobs-v1';
      if (localStorage.getItem(key) === null) localStorage.setItem(key, %s);
    })();''' % json.dumps(json.dumps(jobs, ensure_ascii=False)))
    def guard(route):
        request = route.request
        parsed = urlsplit(request.url)
        allowed = request.url.startswith(url + '/')
        if request.method != 'GET':
            allowed = allowed and request.method == 'POST' and parsed.path.endswith('/feedback-actions')
        if not allowed:
            report['rejected_requests'].append({'phase': phase, 'url': request.url, 'method': request.method})
            route.abort()
        else:
            route.continue_()
    context.route('**/*', guard)
    page = context.new_page()
    def request_seen(request):
        if urlsplit(request.url).path.startswith('/v1/'):
            row = {'phase': phase, 'method': request.method, 'path': urlsplit(request.url).path}
            if request.method == 'POST':
                row['body'] = request.post_data_json
            report['browser_requests'].append(row)
    page.on('request', request_seen)
    page.on('pageerror', lambda error: report['page_errors'].append({'phase': phase, 'error': str(error)}))
    return context, page


def baseline(browser, http, deploy, a, b, jobs, args, report):
    before = {case['preview']['session_id']: actions(http, case['preview']['session_id']) for case in (a, b)}
    context, page = new_context(browser, deploy.url, jobs, report, 'baseline')
    try:
        page.goto(deploy.url)
        open_slice(page, a)
        plate_button(page, 2).click()
        view = plate_view(page, a, 2)
        page.wait_for_timeout(800)
        assert {sid: actions(http, sid) for sid in before} == before
        page.screenshot(path=args.output / 'baseline-plate2-no-action.png', animations='disabled')
        report['baseline'] = {'real_plate1_and_plate2_rendered': True, 'rings_before': before,
                              'rings_after': before, 'no_slice_action_recorded': True,
                              'plate2_gcode_sha256': view.get_attribute('data-gcode-sha256')}
    finally:
        context.close()


def fixed(browser, http, deploy, a, b, jobs, args, report):
    sid, other = a['preview']['session_id'], b['preview']['session_id']
    ar, br = actions(http, sid), actions(http, other)
    original_ar, original_br = ar[:], br[:]
    context, page = new_context(browser, deploy.url, jobs, report, 'fixed')
    held_get, held_post = {}, {}
    try:
        page.goto(deploy.url)
        chat(page)
        page.wait_for_timeout(1000)
        assert actions(http, sid) == ar and actions(http, other) == br
        open_slice(page, a)
        ar = expect_action(page, http, sid, ar, action_for(a, 1))
        report['normal_plate1'] = ar[-1]

        gcode_path = '/v1/slices/' + a['reference']['sliceId'] + '/artifacts/plate_2.gcode'
        def delay_gcode(route):
            assert route.request.method == 'GET'
            response = route.fetch()
            body = response.body()
            assert response.status == 200 and digest(body) == a['artifacts']['plate_2.gcode']['sha256']
            held_get.update(route=route, response=response, sha256=digest(body), byte_length=len(body))
        page.route('**' + gcode_path, delay_gcode)
        plate_button(page, 2).click()
        wait(page, 'plate2 genuine G-code response held before render', lambda: held_get)
        expect(page.locator('.slice-view').get_by_text('正在校验并读取刀路…')).to_be_visible()
        assert actions(http, sid) == ar
        plate_button(page, 1).click()
        plate_view(page, a, 1)
        ar = expect_action(page, http, sid, ar, action_for(a, 1))
        # The original consumer may already have aborted. No fetch override or
        # verification state is injected; either cancellation or late bytes is real.
        delivery_error = None
        try:
            held_get['route'].fulfill(response=held_get['response'])
        except Exception as error:
            delivery_error = str(error)
        page.unroute('**' + gcode_path, delay_gcode)
        page.wait_for_timeout(600)
        assert actions(http, sid) == ar and not any(row['action'] == action_for(a, 2) for row in ar[len(original_ar):])
        report['unrendered_plate2'] = {'real_response_sha256': held_get['sha256'],
            'real_response_bytes': held_get['byte_length'], 'delivery_after_cancel_error': delivery_error,
            'no_plate2_action': True, 'returned_plate1_action': ar[-1]}

        action_path = f'/v1/sessions/{sid}/feedback-actions'
        def delay_action_response(route):
            request = route.request
            assert request.method == 'POST' and request.post_data_json['action'] == action_for(a, 2)
            response = route.fetch()
            assert response.status == 201
            held_post.update(route=route, response=response, request=request.post_data_json,
                             path=urlsplit(request.url).path, status=response.status,
                             response_sha256=digest(response.body()))
        page.route('**' + action_path, delay_action_response)
        plate_button(page, 2).click()
        plate_view(page, a, 2)
        wait(page, 'real plate2 POST accepted; response held', lambda: held_post)
        ar = expect_action(page, http, sid, ar, action_for(a, 2))
        choose_chat(page, other)
        plate_view(page, a, 2)
        assert actions(http, other) == br
        held_post['route'].fulfill(response=held_post['response'])
        page.unroute('**' + action_path, delay_action_response)
        page.wait_for_timeout(600)
        assert actions(http, sid) == ar and actions(http, other) == br
        report['delayed_POST_original_binding'] = {key: value for key, value in held_post.items() if key not in ('route', 'response')}
        report['delayed_POST_original_binding'].update(chat_after=other, visible_slice_session=sid, no_retry_or_retarget=True)

        page.reload()
        view = plate_view(page, a, 2)
        slider = view.get_by_role('slider', name='显示至切片层')
        slider.focus()
        slider.press('Home')
        expect(slider).to_have_value('1')
        slider.press('ArrowUp')
        expect(slider).to_have_value('2')
        page.wait_for_timeout(2200)
        assert actions(http, sid) == ar and actions(http, other) == br
        report['reload_poll_and_layer_no_actions'] = True
        page.screenshot(path=args.output / 'fixed-plate2-layer2.png', animations='disabled')

        before_capture = http.state(sid)
        event = next(row for row in before_capture['events'] if row['kind'] == 'preview' and row['preview_id'] == a['preview']['id'])
        request = capture_body(event['id'], a['preview']['attempt_id'], a['preview']['id'])
        request.update(slice_id=a['reference']['sliceId'], plate_number=2)
        captured_receipt = http.post(capture_path(sid), request)
        captured = {'request': request, 'receipt': captured_receipt, 'before': before_capture, 'actions': ring(http, sid)}
        assert captured['actions']['records'] == ar
        report['capture'] = captured

        plate_button(page, 1).click()
        plate_view(page, a, 1)
        late_ar = expect_action(page, http, sid, ar, action_for(a, 1))
        open_slice(page, b)
        late_br = expect_action(page, http, other, br, action_for(b, 1))
        negatives = []
        for label, target, action in (
            ('actual_other_session', other, action_for(a, 2)),
            ('nonexistent_plate3', sid, action_for(a, 3)),
        ):
            response = http.post(f'/v1/sessions/{target}/feedback-actions',
                {'submission_id': str(uuid4()), 'action': action}, expected=422)
            assert response['error']['code'] == 'invalid_reference'
            assert actions(http, sid) == late_ar and actions(http, other) == late_br
            negatives.append({'label': label, 'target': target, 'action': action, 'response': response})
        report['negative_actions'] = negatives
        exported = http.post(capture_path(sid, captured_receipt['id']) + '/export', {
            'submission_id': str(uuid4()), 'expected': '反馈保留捕获时实际查看的旧切片第二盘。',
            'actual': '捕获之后已查看第一盘和另一会话；旧反馈仍应保留原盘和操作。',
            'description': '公开归档刀路只读验收；本轮未产生 CAD、切片或打印任务。', 'evidence': []})
        package, contents = read_package(http, sid, exported, args.output / 'frozen-plate2-package')
        check_frozen(captured, package, contents)
        assert package['documents']['actions.json']['records'] == ar
        process = package['documents']['process.json']
        assert process['slice_id'] == a['reference']['sliceId'] and process['plate_number'] == 2
        assert process['preview_id'] == a['preview']['id'] and process['session_id'] == sid
        assert process['artifacts']['gcode']['sha256'] == a['artifacts']['plate_2.gcode']['sha256']
        assert exported['manifest']['selection']['plate_number'] == 2
        assert http.get(capture_path(sid, captured_receipt['id'])) == captured_receipt
        report['package'] = package
        report['final_actions'] = {sid: late_ar, other: late_br}
        report['action_deltas'] = {sid: late_ar[len(original_ar):], other: late_br[len(original_br):]}
        assert not report['page_errors'] and not report['rejected_requests']
        expected_posts = len(late_ar) - len(original_ar) + len(late_br) - len(original_br)
        actual_posts = [row for row in report['browser_requests'] if row['phase'] == 'fixed' and row['method'] == 'POST']
        assert len(actual_posts) == expected_posts
        assert all(row['path'].endswith('/feedback-actions') and row['body']['action']['kind'] == 'slice_plate_opened' for row in actual_posts)
        page.screenshot(path=args.output / 'late-other-session-plate1.png', animations='disabled')
    except Exception:
        page.screenshot(path=args.output / 'failure.png', animations='disabled')
        (args.output / 'failure.html').write_text(page.content())
        raise
    finally:
        context.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('output', 'data', 'api-binary', 'web-dir', 'baseline-web', 'fixture-config'):
        parser.add_argument('--' + name, type=Path, required=True)
    args = parser.parse_args()
    for name in ('output', 'data', 'api_binary', 'web_dir', 'baseline_web', 'fixture_config'):
        setattr(args, name, getattr(args, name).resolve())
    config = json.loads(args.fixture_config.read_bytes())
    seed = Path(config['seed']['path'])
    assert not args.output.exists() and not args.data.exists()
    assert not args.output.is_relative_to(seed) and not args.data.is_relative_to(seed)
    args.output.mkdir(parents=True)
    (args.output / 'http').mkdir()
    original = tree_hashes(seed)
    assert original == config['seed']['inventory']
    source_report = Path(config['seed']['report']['path'])
    assert digest(source_report.read_bytes()) == config['seed']['report']['sha256']
    assert json.loads(source_report.read_bytes())['status'] == 'passed'
    wal = seed / 'state.sqlite3-wal'
    # This stopped public seed has a nonempty WAL. Copy all inventory files;
    # never open its original SQLite or discard sidecars.
    safe_env = {'PATH': '/usr/local/bin:/usr/bin:/bin', 'LANG': 'C.UTF-8'}
    probe = subprocess.run(['fuser', str(seed / 'state.sqlite3'), str(wal), str(seed / 'state.sqlite3-shm')],
                           env=safe_env, capture_output=True, text=True, timeout=10)
    assert probe.returncode == 1 and not probe.stdout.strip()
    shutil.copytree(seed, args.data)
    assert tree_hashes(args.data) == original
    business_before = business_state(args.data)
    git_before = tree_hashes(args.data / 'model-sources')
    baseline_files, fixed_files = tree_hashes(args.baseline_web), tree_hashes(args.web_dir)
    served = args.output / 'served-dist'
    shutil.copytree(args.baseline_web, served)
    short_tmp = tempfile.TemporaryDirectory(prefix='fsa-', dir='/tmp')
    (args.output / 'home').mkdir()
    deploy = Workbench(SimpleNamespace(data=args.data, output=args.output, web_dir=served, api_binary=args.api_binary))
    deploy.env.update(HOME=str(args.output / 'home'), TMPDIR=short_tmp.name)
    http = CaptureHTTP(SimpleNamespace(output=args.output / 'http'))
    report = {'schema': 'feedback-slice-actions-browser/v1', 'status': 'prepared',
        'script_sha256': digest(Path(__file__).read_bytes()), 'api_sha256': digest(args.api_binary.read_bytes()),
        'fixture_config_sha256': digest(args.fixture_config.read_bytes()), 'source_inventory_before': original,
        'baseline_web': baseline_files, 'fixed_web': fixed_files, 'business_before': business_before,
        'browser_requests': [], 'rejected_requests': [], 'page_errors': [], 'cleanup_errors': [],
        'scope': 'Verified old public archive + jobs-directory-only browser fixture; normal clicks; no service-side slice discovery',
        'new_CAD_builds': 0, 'new_slice_jobs': 0, 'new_model_messages': 0}
    try:
        deploy.start('slice-actions-api')
        http.url = next(line.removeprefix('LISTENING ') for line in (args.output / 'slice-actions-api.log').read_text().splitlines() if line.startswith('LISTENING '))
        report['API'] = {'pid': deploy.process.pid, 'command': deploy.command, 'env': deploy.env, 'browser_origin': deploy.url, 'api_origin': http.url}
        migrated = business_state(args.data)
        assert migrated['schema'] == 12
        assert migrated['tables'] == business_before['tables'] and migrated['sequences'] == business_before['sequences']
        report['schema_migration'] = {'before': business_before['schema'], 'after': migrated['schema'], 'legacy_rows_and_sequences_unchanged': True}
        cases = {key: download_slice(http, value) for key, value in config['slice_ids'].items()}
        a, later, b = cases['a_two_plate'], cases['a_later'], cases['b_other_session']
        assert len(a['ready']['result']['slicer_observations']['plates']) == 2
        assert a['preview']['session_id'] == later['preview']['session_id'] != b['preview']['session_id']
        jobs = [case['reference'] for case in (a, later, b)]
        report['archives_before'] = cases
        report['browser_jobs_fixture'] = jobs
        write(args.data / 'workbench-sessions.json', {'project': '公开双盘反馈操作验收', 'sessions': [
            {'id': a['preview']['session_id'], 'name': '公开双盘会话 A'},
            {'id': b['preview']['session_id'], 'name': '公开历史会话 B'}]})
        report['catalog_fixture'] = 'Explicit synthetic A/B selector directory written only to owned copy; not claimed to be part of the original store'
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path='/usr/bin/chromium', env=deploy.env,
                args=['--no-sandbox', '--enable-webgl', '--use-gl=angle', '--use-angle=swiftshader',
                      '--enable-unsafe-swiftshader', '--disable-dev-shm-usage'])
            try:
                report['chromium_version'] = browser.version
                baseline(browser, http, deploy, a, b, jobs, args, report)
                write(args.output / 'baseline-evidence.json', report['baseline'])
                for path in sorted(served.rglob('*'), reverse=True):
                    if path.is_file():
                        path.unlink()
                shutil.copytree(args.web_dir, served, dirs_exist_ok=True)
                assert tree_hashes(served) == fixed_files
                fixed(browser, http, deploy, a, b, jobs, args, report)
            finally:
                browser.close()
                report['browser_closed'] = not browser.is_connected()
        assert {key: download_slice(http, value) for key, value in config['slice_ids'].items()} == cases
        final_business = business_state(args.data)
        assert final_business == migrated
        report['business_after'] = final_business
        assert tree_hashes(args.data / 'model-sources') == git_before
        report['old_business_archives_and_git_unchanged'] = True
        report['checks_passed'] = True
    except BaseException:
        report['failure'] = traceback.format_exc()
    finally:
        try:
            pid = deploy.process.pid if deploy.process else None
            if deploy.process is not None or not deploy.stopped:
                deploy.stop()
            report['cleanup'] = {'api_proxy_stopped': deploy.stopped, 'api_exit_code': deploy.exit_code,
                                  'pid': pid, 'pid_absent': pid is None or not Path('/proc/' + str(pid)).exists()}
            assert deploy.stopped and deploy.exit_code == 0
        except BaseException:
            report['cleanup_errors'].append(traceback.format_exc())
        try:
            short_tmp.cleanup()
        except BaseException:
            report['cleanup_errors'].append(traceback.format_exc())
        report['source_unchanged'] = tree_hashes(seed) == original
        report['builds_unchanged'] = tree_hashes(args.baseline_web) == baseline_files and tree_hashes(args.web_dir) == fixed_files
        report['HTTP'] = http.requests
        report['status'] = 'passed' if report.get('checks_passed') and report['source_unchanged'] and report['builds_unchanged'] and not report['cleanup_errors'] else 'failed'
        write(args.output / 'report.json', report)
        print(json.dumps({'status': report['status'], 'report': str(args.output / 'report.json')}), flush=True)
    assert report['status'] == 'passed', report.get('failure', report['cleanup_errors'])


if __name__ == '__main__':
    main()
