#!/usr/bin/env python3
"""Formal same-origin launcher: discover old slices from a fresh browser.

Complete copy of the stopped public SQLite/WAL/Git fixture. No catalog, browser
preferences, slice directory, toolpath, selected plate or verification state is
injected. No new CAD, slicing, feedback capture, queue or model operation.
"""
import argparse
import json
from pathlib import Path
import re
import shutil
import socket
import subprocess
import tempfile
import time
import traceback
from urllib.parse import urlsplit
from urllib.request import Request
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

from feedback_capture_http import CaptureHTTP
from feedback_slice_actions_browser import business_state, download_slice, plate_view, plate_button
from feedback_snapshot_http import digest, tree_hashes, write
from feedback_web_actions_browser import actions, expect_action

ROOT = Path(__file__).resolve().parents[1]
URL = 'http://127.0.0.1:3000'


def port_free():
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind(('127.0.0.1', 3000))


class Launcher(CaptureHTTP):
    def __init__(self, args, config):
        super().__init__(args)
        self.short_tmp = tempfile.TemporaryDirectory(prefix='shl-', dir='/tmp')
        self.env.update(config['environment_values'])
        self.env.update(TMPDIR=self.short_tmp.name, MARKER_DATA_DIR=str(args.data),
                        MARKER_SLICE_TEST_RUN_ID='slice-history-' + uuid4().hex)
        assert set(config['leave_unset']).isdisjoint(self.env)
        assert set(config['environment_values']) == {
            'MARKER_WEB_DIR', 'MARKER_CAD_PYTHON', 'MARKER_AGENT_IMAGE',
            'MARKER_DOCKER_SOCKET', 'BAMBU_STUDIO', 'BAMBU_PROFILES'}
        self.url = URL

    def start(self, label, web):
        assert self.process is None
        port_free()
        self.env['MARKER_WEB_DIR'] = str(web)
        log_path = self.args.output / (label + '-launcher.log')
        self.log = log_path.open('w')
        command = [str(ROOT / 'deploy/workbench'), 'run']
        self.process = subprocess.Popen(command, cwd=ROOT, env=self.env, stdin=subprocess.DEVNULL,
                                        stdout=self.log, stderr=self.log)
        self.starts.append({'label': label, 'pid': self.process.pid, 'command': command,
                            'environment_allowlist': dict(self.env), 'default_bind': URL})
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            text = log_path.read_text()
            assert self.process.poll() is None, text
            if 'LISTENING ' + URL in text:
                assert 'BambuStudio-02.09.02.62' in text and 'Agent mount check passed as ' in text
                assert self.static('/health', json_body=True) == {'status': 'ok'}
                html = self.static('/')
                assert html == (web / 'index.html').read_bytes() and b'/@vite/client' not in html
                assets = {}
                for encoded_path in re.findall(rb'(?:src|href)="(/assets/[^"\s]+)"', html):
                    path = encoded_path.decode()
                    raw = self.static(path)
                    assert raw == (web / path.lstrip('/')).read_bytes()
                    assets[path] = digest(raw)
                self.starts[-1]['same_origin_static'] = assets
                print(label + ': formal same-origin launcher ready', flush=True)
                return
            time.sleep(.1)
        raise AssertionError('Formal startup timeout')

    def stop(self):
        if self.process is None:
            return
        process = self.process
        if process.poll() is None:
            process.terminate()
        forced = False
        try:
            code = process.wait(timeout=45)
        except subprocess.TimeoutExpired:
            forced = True
            process.kill()
            code = process.wait(timeout=10)
        self.process = None
        self.log.close()
        self.exits.append({'pid': process.pid, 'exit_code': code, 'forced': forced,
                           'pid_absent': not Path('/proc/' + str(process.pid)).exists()})
        assert code == 0 and not forced
        port_free()
        assert not list(self.args.data.rglob('*.sock'))

    def static(self, path, json_body=False):
        assert path in ('/', '/health') or path.startswith('/assets/')
        with self.opener.open(Request(URL + path), timeout=30) as response:
            raw = response.read()
            assert response.status == 200
            self.requests.append({'method': 'GET', 'path': path, 'status': 200,
                                  'response_sha256': digest(raw), 'response_byte_length': len(raw)})
            return json.loads(raw) if json_body else raw


def docker(http, args):
    return subprocess.run(['docker', '--host=unix://' + http.env['MARKER_DOCKER_SOCKET'], *args],
                          env=http.env, capture_output=True, text=True, timeout=30)


def cleanup_containers(http, config):
    run_id = http.env['MARKER_SLICE_TEST_RUN_ID']
    records, cids, checks = [], set(), []
    for path in sorted(Path(config['bambu']['cid_records']).glob('*.json')):
        row = json.loads(path.read_text())
        if row['run_id'] != run_id:
            continue
        records.append(row)
        if row.get('cid'):
            cids.add(row['cid'])
        sidecar = Path(row['cid_file'])
        if sidecar.exists():
            cids.add(sidecar.read_text().strip())
    found = docker(http, ['ps', '-aq', '--no-trunc', '--filter', 'label=io.marker.slice-test-run=' + run_id])
    assert found.returncode == 0
    cids.update(found.stdout.splitlines())
    for cid in sorted(cids):
        assert re.fullmatch('[0-9a-f]{64}', cid)
        probe = docker(http, ['inspect', '--format', '{{.Id}}', cid])
        removed = False
        if probe.returncode == 0:
            result = docker(http, ['rm', '--force', cid])
            assert result.returncode == 0, result.stderr
            removed = True
        absent = docker(http, ['inspect', '--format', '{{.Id}}', cid])
        assert absent.returncode != 0 and re.search(r'No such (object|container)', absent.stderr, re.I)
        checks.append({'cid': cid, 'outer_cleanup_needed': removed, 'absent_message': absent.stderr.strip()})
    owner = digest(str(http.args.data.resolve()).encode())
    owned = docker(http, ['ps', '-aq', '--no-trunc', '--filter', 'label=io.marker.api-owner=' + owner])
    assert owned.returncode == 0 and not owned.stdout.strip()
    return {'bambu_calls': records, 'exact_cids_absent': checks, 'api_owner': owner, 'api_owned_remaining': []}


def list_history(http, sid, limit=100):
    path = f'/v1/sessions/{sid}/slices?limit={limit}'
    items, after, pages = [], None, []
    while True:
        page = http.get(path + ('&after=' + after if after else ''))
        assert http.requests[-1]['headers'].get('cache-control') == 'no-store'
        pages.append(page)
        assert set(page) == {'items', 'next_after'}
        assert all(set(item) == {'slice_id', 'preview_id', 'session_id'} and item['session_id'] == sid for item in page['items'])
        ids = [item['slice_id'] for item in page['items']]
        assert ids == sorted(set(ids)) and all(after is None or value > after for value in ids)
        items.extend(page['items'])
        if page['next_after'] is None:
            break
        assert ids and page['next_after'] == ids[-1]
        after = page['next_after']
        assert len(pages) <= 10
    return {'items': items, 'pages': pages}


def browser_context(browser, report, phase, sid):
    context = browser.new_context(viewport={'width': 1700, 'height': 1000})
    empty = context.storage_state()
    assert empty == {'cookies': [], 'origins': []}
    report['fresh_contexts'].append({'phase': phase, 'storage_before_navigation': empty})
    # No storage-state import, add_init_script, directory or selection injection.
    def guard(route):
        request = route.request
        parsed = urlsplit(request.url)
        allowed = parsed.scheme == 'http' and parsed.netloc == '127.0.0.1:3000'
        if request.method != 'GET':
            allowed = allowed and request.method == 'POST' and parsed.path == f'/v1/sessions/{sid}/feedback-actions'
            if allowed:
                allowed = request.post_data_json['action']['kind'] == 'slice_plate_opened'
        if allowed:
            route.continue_()
        else:
            report['rejected'].append({'phase': phase, 'url': request.url, 'method': request.method})
            route.abort()
    context.route('**/*', guard)
    page = context.new_page()
    def observed(request):
        parsed = urlsplit(request.url)
        row = {'phase': phase, 'url': request.url, 'path': parsed.path, 'method': request.method}
        if request.method == 'POST':
            row['body'] = request.post_data_json
        report['browser_requests'].append(row)
    page.on('request', observed)
    page.on('pageerror', lambda error: report['page_errors'].append({'phase': phase, 'error': str(error)}))
    return context, page


def cards(page):
    return page.get_by_role('region', name='对话', exact=True).get_by_role('button', name=re.compile(r'^打开切片结果 [0-9]+$'))


def open_card(page, case, index):
    page.get_by_role('region', name='对话', exact=True).get_by_role('button', name='打开切片结果 ' + str(index + 1), exact=True).click()
    return plate_view(page, case, 1)


def action_for(case, plate):
    return {'kind': 'slice_plate_opened', 'preview_id': case['preview']['id'],
            'slice_id': case['reference']['sliceId'], 'plate': plate}


def baseline(browser, http, a, b, args, report):
    sid = a['preview']['session_id']
    before = {sid: actions(http, sid), b['preview']['session_id']: actions(http, b['preview']['session_id'])}
    context, page = browser_context(browser, report, 'baseline-9f', sid)
    try:
        page.goto(URL + '/?session=' + sid)
        expect(page.get_by_role('region', name='对话', exact=True)).to_be_visible()
        expect(page.locator('.model-stage').first).to_have_attribute('data-state', 'ready', timeout=30000)
        page.wait_for_timeout(2200)
        expect(cards(page)).to_have_count(0)
        assert page.evaluate("localStorage.getItem('marker-workbench/slice-jobs-v1')") == '[]'
        assert {key: actions(http, key) for key in before} == before
        page.screenshot(path=args.output / 'baseline-fresh-no-slice-cards.png', animations='disabled')
        report['baseline'] = {'no_cards_in_fresh_context': True, 'automatic_directory_preference': [],
                              'rings_unchanged': True, 'new_endpoint_not_requested': not any(
                                  row['phase'] == 'baseline-9f' and row['path'].endswith('/slices') for row in report['browser_requests'])}
        assert report['baseline']['new_endpoint_not_requested']
    finally:
        context.close()


def current(browser, http, a, b, listing, args, report):
    sid = a['preview']['session_id']
    ar, br = actions(http, sid), actions(http, b['preview']['session_id'])
    original = ar[:]
    index = next(i for i, item in enumerate(listing['items']) if item['slice_id'] == a['reference']['sliceId'])
    for phase in ('new-Web-fresh', 'new-Web-second-fresh'):
        context, page = browser_context(browser, report, phase, sid)
        try:
            page.goto(URL + '/?session=' + sid)
            expect(cards(page)).to_have_count(2, timeout=15000)
            assert actions(http, sid) == ar and actions(http, b['preview']['session_id']) == br
            before_requests = len(report['browser_requests'])
            open_card(page, a, index)
            ar = expect_action(page, http, sid, ar, action_for(a, 1))
            if phase == 'new-Web-fresh':
                plate_button(page, 2).click()
                plate_view(page, a, 2)
                ar = expect_action(page, http, sid, ar, action_for(a, 2))
                page.screenshot(path=args.output / 'new-fresh-plate2.png', animations='disabled')
                page.reload()
                expect(cards(page)).to_have_count(2)
                plate_view(page, a, 2)
                page.wait_for_timeout(800)
                assert actions(http, sid) == ar
                report['reload'] = {'history_cards': 2, 'natural_restored_plate': 2, 'no_action_added': True}
            else:
                page.screenshot(path=args.output / 'second-fresh-reopened-plate1.png', animations='disabled')
            assert any(row['phase'] == phase and row['path'] == f'/v1/sessions/{sid}/slices' for row in report['browser_requests'])
            assert any(row['path'].endswith('/plate_1.gcode') for row in report['browser_requests'][before_requests:])
        except Exception:
            page.screenshot(path=args.output / (phase + '-failure.png'), animations='disabled')
            raise
        finally:
            context.close()
    assert actions(http, b['preview']['session_id']) == br
    report['action_delta'] = ar[len(original):]
    assert [row['action'] for row in report['action_delta']] == [action_for(a, 1), action_for(a, 2), action_for(a, 1)]
    posts = [row for row in report['browser_requests'] if row['method'] == 'POST']
    assert len(posts) == 3
    assert not report['rejected'] and not report['page_errors']
    assert not any(row['path'] == '/workbench-sessions.json' for row in report['browser_requests'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('config', 'data', 'output', 'baseline-web'):
        parser.add_argument('--' + name, type=Path, required=True)
    args = parser.parse_args()
    args.repo = ROOT
    assert args.data.is_absolute() and args.output.is_absolute()
    assert not args.data.exists() and not args.output.exists()
    config = json.loads(args.config.read_bytes())
    seed = Path(config['seed']['path'])
    web = Path(config['environment_values']['MARKER_WEB_DIR'])
    assert not args.data.is_relative_to(seed) and not args.output.is_relative_to(seed)
    args.output.mkdir(parents=True, mode=0o700)
    report = {'schema': 'slice-history-formal-launcher-browser/v1', 'status': 'running',
        'script_sha256': digest(Path(__file__).read_bytes()), 'config_sha256': digest(args.config.read_bytes()),
        'browser_requests': [], 'fresh_contexts': [], 'rejected': [], 'page_errors': [], 'cleanup_errors': [],
        'new_CAD_builds': 0, 'new_slice_jobs': 0, 'new_captures': 0, 'new_model_messages': 0,
        'scope': 'Formal default launcher; same origin; untouched old public archive; fresh browser contexts without state injection'}
    http = None
    try:
        original = tree_hashes(seed)
        assert original == config['seed']['inventory']
        report['source_inventory_before'] = original
        assert not (seed / 'workbench-sessions.json').exists()
        safe_env = {'PATH': '/usr/local/bin:/usr/bin:/bin', 'LANG': 'C.UTF-8'}
        probe = subprocess.run(['fuser', *[str(seed / name) for name in ('state.sqlite3', 'state.sqlite3-wal', 'state.sqlite3-shm')]],
                               env=safe_env, capture_output=True, text=True, timeout=10)
        assert probe.returncode == 1 and not probe.stdout.strip()
        shutil.copytree(seed, args.data)
        assert tree_hashes(args.data) == original
        report['complete_main_WAL_SHM_Git_copy'] = True
        before = business_state(args.data)
        git_before = tree_hashes(args.data / 'model-sources')
        baseline_files, fixed_files = tree_hashes(args.baseline_web), tree_hashes(web)
        report.update(api_sha256=digest((ROOT / 'target/release/marker-api').read_bytes()),
                      baseline_web=baseline_files, current_web=fixed_files, business_before=before)
        http = Launcher(args, config)
        http.start('baseline', args.baseline_web)
        migrated = business_state(args.data)
        assert migrated['schema'] == 12 and migrated['tables'] == before['tables'] and migrated['sequences'] == before['sequences']
        report['migration'] = {'before': before['schema'], 'after': migrated['schema'], 'business_unchanged': True}
        cases = {key: download_slice(http, value) for key, value in config['slice_ids'].items()}
        a, later, b = cases['a_two_plate'], cases['a_later'], cases['b_other_session']
        sid = a['preview']['session_id']
        assert sid == later['preview']['session_id'] != b['preview']['session_id']
        listing = list_history(http, sid)
        assert listing['items'] == sorted([{'slice_id': case['reference']['sliceId'],
            'preview_id': case['preview']['id'], 'session_id': sid} for case in (a, later)], key=lambda row: row['slice_id'])
        report['history_API'] = listing
        paged = list_history(http, sid, limit=1)
        assert paged['items'] == listing['items'] and len(paged['pages']) == 2
        other_listing = list_history(http, b['preview']['session_id'])
        assert other_listing['items'] == [{'slice_id': b['reference']['sliceId'],
            'preview_id': b['preview']['id'], 'session_id': b['preview']['session_id']}]
        report['history_API_limit1'] = paged
        report['history_API_other_session'] = other_listing
        report['archives_before'] = cases
        env = {key: http.env[key] for key in ('PATH', 'HOME', 'TMPDIR', 'LANG', 'LC_ALL')}
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path='/usr/bin/chromium', env=env,
                args=['--use-angle=swiftshader', '--enable-unsafe-swiftshader', '--disable-dev-shm-usage'])
            try:
                report['chromium_version'] = browser.version
                baseline(browser, http, a, b, args, report)
                write(args.output / 'baseline-evidence.json', report['baseline'])
                http.stop()
                http.start('current', web)
                assert list_history(http, sid) == listing
                current(browser, http, a, b, listing, args, report)
            finally:
                browser.close()
                report['browser_closed'] = not browser.is_connected()
        assert {key: download_slice(http, value) for key, value in config['slice_ids'].items()} == cases
        assert business_state(args.data) == migrated
        assert tree_hashes(args.data / 'model-sources') == git_before
        assert not (args.data / 'workbench-sessions.json').exists()
        report['old_business_Git_archive_hashes_unchanged'] = True
        report['no_catalog_created'] = True
        http.stop()
        assert tree_hashes(args.baseline_web) == baseline_files and tree_hashes(web) == fixed_files
        report['web_builds_unchanged'] = True
        report['checks_passed'] = True
    except BaseException:
        report['failure'] = traceback.format_exc()
    finally:
        if http is not None:
            try:
                http.stop()
            except BaseException:
                report['cleanup_errors'].append(traceback.format_exc())
            try:
                report['containers'] = cleanup_containers(http, config)
                if report.get('checks_passed'):
                    calls = report['containers']['bambu_calls']
                    assert len(calls) == 2
                    for call in calls:
                        assert call['argv'] == ['--help'] and call['exit_code'] == 0
                        assert call['input_before'] == call['input_after'] == {}
                        for key in ('inspect_created', 'inspect_started'):
                            observed = call[key]
                            assert observed['Image'] == config['images']['bambu_runtime']['id']
                            assert observed['NetworkMode'] == 'none' and observed['ReadonlyRootfs'] is True
            except BaseException:
                report['cleanup_errors'].append(traceback.format_exc())
            report['starts'], report['exits'], report['HTTP'] = http.starts, http.exits, http.requests
            try:
                http.short_tmp.cleanup()
            except BaseException:
                report['cleanup_errors'].append(traceback.format_exc())
        report['source_unchanged'] = tree_hashes(seed) == config['seed']['inventory']
        report['status'] = 'passed' if report.get('checks_passed') and report['source_unchanged'] and not report['cleanup_errors'] else 'failed'
        write(args.output / 'report.json', report)
        print(json.dumps({'status': report['status'], 'report': str(args.output / 'report.json')}), flush=True)
    assert report['status'] == 'passed', report.get('failure', report['cleanup_errors'])


if __name__ == '__main__':
    main()
