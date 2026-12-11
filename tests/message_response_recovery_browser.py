#!/usr/bin/env python3
"""Formal launcher, real Chromium, lost message ACK and explicit retry.

Only Case A executes one real managed source/CAD job. Case B is ordinary
no-action chat. Playwright aborts transport, never invents a successful API
response. Public archived A/B bytes are imported through actual HTTP; browser
storage is read for evidence but never injected. All child envs are allowlists.
"""
import argparse
import json
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import time
import traceback
from urllib.parse import urlsplit
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

from feedback_operation_trace_http import ManagedHTTP, assets, attempt_events, completed_attempt, wait
from feedback_snapshot_http import digest, finish, publish, start_attempt, write
from focused_source_target_browser import mark_visible
from first_project_parameters_browser import open_history
from slice_history_launcher_browser import Launcher, URL, cleanup_containers, port_free
from single_host_deployment import record_web_crypto

ROOT = Path(__file__).resolve().parents[1]
PROMPT = '开口半径改为 10 mm'
CHAT = '这是一条不发起源码执行的记录。'
API_SHA = '23345549691dd49e8274cc385b5bce314bfcaaa33967acec567fd76283c3abb3'


class FormalManaged(ManagedHTTP):
    static = Launcher.static
    stop = Launcher.stop

    def __init__(self, args, config):
        super().__init__(args)
        self.short_tmp = tempfile.TemporaryDirectory(prefix='mrr-', dir='/tmp')
        self.env.update(config['environment_values'])
        self.env.update(TMPDIR=self.short_tmp.name, MARKER_DATA_DIR=str(args.data),
                        MARKER_SLICE_TEST_RUN_ID='message-response-' + uuid4().hex)
        assert set(config['leave_unset']).isdisjoint(self.env)
        assert set(config['environment_values']) == {
            'MARKER_WEB_DIR', 'MARKER_CAD_PYTHON', 'MARKER_AGENT_IMAGE',
            'MARKER_SOURCE_AGENT_IMAGE', 'MARKER_SCRIPTED_REPLAY',
            'MARKER_DOCKER_SOCKET', 'BAMBU_STUDIO', 'BAMBU_PROFILES'}
        self.url = URL

    def start(self):
        assert self.process is None and not self.owned()
        self.event_process = subprocess.Popen([
            'docker', '--host', 'unix://' + self.socket, 'events', '--since', str(int(time.time())),
            '--filter', 'type=container', '--filter', 'label=' + self.label, '--format', '{{json .}}'],
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)

        def collect():
            for line in self.event_process.stdout:
                try:
                    event = json.loads(line)
                    actor = event.get('Actor', {})
                    attr = actor.get('Attributes', {})
                    self.lifecycle.append({'id': actor.get('ID'), 'action': event.get('Action'),
                        'time_nano': event.get('timeNano'), 'name': attr.get('name'),
                        'image': attr.get('image'), 'owner': attr.get('io.marker.api-owner'),
                        'attempt': attr.get('io.marker.attempt'), 'session': attr.get('io.marker.session')})
                except Exception as error:
                    self.observe_errors.append('event: ' + repr(error))
        self.event_thread = threading.Thread(target=collect, daemon=True)
        self.event_thread.start()
        self.observer = threading.Thread(target=self.observe, daemon=True)
        self.observer.start()
        Launcher.start(self, 'formal', ROOT / 'web/dist')

    def guard_probe(self):
        env = dict(self.env)
        del env['MARKER_SCRIPTED_REPLAY']
        result = subprocess.run([str(ROOT / 'deploy/workbench'), 'run'], cwd=ROOT, env=env,
                                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10)
        assert result.returncode != 0
        assert 'MARKER_SOURCE_AGENT_IMAGE requires MARKER_SCRIPTED_REPLAY=1.' in result.stderr
        assert not self.args.data.exists() and not self.owned()
        port_free()
        return {'exit_code': result.returncode, 'stdout': result.stdout, 'stderr': result.stderr,
                'data_not_created': True, 'API_not_started': True}


def textbox(page):
    return page.get_by_role('textbox', name='对话草稿', exact=True)


def send(page):
    # The existing submit control labels its retained-payload state explicitly.
    return page.get_by_role('button', name=re.compile(r'^(发送消息|重试上次发送)$'))


def draft(page, sid):
    return page.evaluate("sid => JSON.parse(localStorage.getItem('marker-workbench/drafts-v1') || '{}')[sid]", sid)


def retained(page, sid, payload):
    expect(textbox(page)).to_have_value(payload['text'])
    expect(send(page)).to_be_enabled(timeout=15000)
    saved = draft(page, sid)
    assert saved['pending']['payload'] == payload, saved
    return saved


def ui_wait(page, label, probe, seconds=30):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = probe()
        if value:
            return value
        page.wait_for_timeout(100)
    raise AssertionError('Browser timeout: ' + label)


def retry(page, sid, payload, expected):
    path = f'/v1/sessions/{sid}/messages'
    with page.expect_response(lambda response: response.request.method == 'POST'
                              and urlsplit(response.url).path == path, timeout=30000) as pending:
        send(page).click()
    response = pending.value
    assert response.status == expected, response.text()
    assert response.request.post_data_json == payload
    receipt = response.json()
    expect(textbox(page)).to_have_value('')
    ui_wait(page, 'acknowledged pending removed', lambda: not (draft(page, sid) or {}).get('pending'))
    return receipt


def browser_cases(browser, http, args, report, old):
    base, sid = old[-1], old[-1]['session_id']
    path = f'/v1/sessions/{sid}/messages'
    context = browser.new_context(viewport={'width': 1700, 'height': 1000})
    assert context.storage_state() == {'cookies': [], 'origins': []}
    report['fresh_context_before_navigation'] = context.storage_state()
    # Observe actual browser digest calls; never replace their bytes/results.
    record_web_crypto(context)
    page = context.new_page()
    fault = {'mode': None, 'done': None, 'errors': []}

    def route_handler(route):
        request = route.request
        parsed = urlsplit(request.url)
        row = {'url': request.url, 'path': parsed.path, 'method': request.method}
        if request.method == 'POST':
            row['body'] = request.post_data_json
        report['browser_requests'].append(row)
        allowed = parsed.scheme == 'http' and parsed.netloc == '127.0.0.1:3000'
        if request.method != 'GET':
            allowed = allowed and request.method == 'POST' and parsed.path in {
                path, f"/v1/previews/{base['id']}/annotations", f"/v1/previews/{base['id']}/resolve",
                f'/v1/sessions/{sid}/feedback-actions'}
            if allowed and parsed.path.endswith('/feedback-actions'):
                allowed = row['body']['action']['kind'] in ('preview_opened', 'annotation_selected')
        if not allowed:
            report['rejected_browser_requests'].append(row)
            route.abort()
            return
        if request.method != 'POST' or parsed.path != path or fault['mode'] is None:
            route.continue_()
            return
        mode, fault['mode'] = fault['mode'], None
        result = {'mode': mode, 'payload': request.post_data_json}
        try:
            if mode == 'accepted_ack_lost':
                response = route.fetch()
                result['HTTP_status'] = response.status
                result['receipt'] = response.json()
                assert response.status == 201, result
                receipt = result['receipt']
                assert receipt['source_dispatch']['status'] == 'accepted'
                aid = receipt['source_dispatch']['attempt_id']
                assert http.messages(sid) == [receipt]
                result['attempt_before_abort'] = http.get('/v1/attempts/' + aid)
                result['agent_start_before_abort'] = wait('actual Agent start before losing ACK', lambda: next(
                    (item for item in http.lifecycle if item['action'] == 'start'
                     and item['name'] == 'marker-agent-' + aid), None))
                write(args.output / 'accepted-before-abort.json', result)
            else:
                assert mode == 'never_sent'
                result['fetch_called'] = False
            route.abort()
            result['browser_response_aborted'] = True
            fault['done'] = result
        except Exception as error:
            fault['errors'].append(traceback.format_exc())
            route.abort()
            fault['done'] = result
    context.route('**/*', route_handler)
    page.on('pageerror', lambda error: report['page_errors'].append(str(error)))
    try:
        page.goto(URL + '/?session=' + sid)
        open_history(page, base)
        report['annotation'] = mark_visible(page, base, args.output, 'public-B')
        expect(textbox(page)).to_be_visible()
        expect(send(page)).to_be_enabled()
        fault['mode'] = 'accepted_ack_lost'
        textbox(page).fill(PROMPT)
        send(page).click()
        first = ui_wait(page, 'accepted request aborted after persistence', lambda: fault['done'], seconds=60)
        assert not fault['errors'], fault['errors']
        payload, receipt = first['payload'], first['receipt']
        assert payload['text'] == PROMPT and len(payload['attachments']) == 1
        assert payload['attachments'][0]['id'] == report['annotation']['annotation']['id']
        assert payload['source_context'] == {'base_preview_id': base['id'],
            'source_commit_id': base['source_commit_id'], 'expected_input_revision': 2}
        first['draft_after_abort'] = retained(page, sid, payload)
        page.screenshot(path=args.output / 'A-lost-ACK.png', animations='disabled')
        page.reload()
        first['draft_after_reload'] = retained(page, sid, payload)
        first['retry_receipt'] = retry(page, sid, payload, 200)
        assert first['retry_receipt'] == receipt
        assert http.messages(sid) == [receipt]
        report['case_A'] = first
        write(args.output / 'A-retry-acknowledged.json', first)

        aid = receipt['source_dispatch']['attempt_id']
        final = wait('single real CAD candidate', lambda: completed_attempt(http, aid), seconds=150)
        wait('managed cleanup', lambda: not http.owned())
        previews = http.get(f'/v1/sessions/{sid}/previews')
        children = [item for item in previews if item['id'] not in {item['id'] for item in old}]
        assert len(children) == 1
        candidate = children[0]
        assert candidate['attempt_id'] == aid and candidate['base_preview_id'] == base['id']
        assert candidate['parameters']['fan_opening_radius'] == 10
        hashes, raw = assets(http, candidate, args.output / 'candidate')
        old_source, _ = http.request('GET', f"/v1/previews/{base['id']}/artifacts/source/model.py", raw=True)
        assert old_source.count(b'"fan_opening_radius": 13.0,') == 1
        assert raw['source/model.py'] == old_source.replace(b'"fan_opening_radius": 13.0,', b'"fan_opening_radius": 10.0,', 1)
        source_version = http.get(f"/v1/previews/{candidate['id']}/source-version")
        assert source_version['source']['parent_commit_id'] == base['source_commit_id']
        report['candidate'] = {'preview': candidate, 'assets': hashes, 'source_version': source_version,
                               'attempt': final, 'events': attempt_events(http, sid, aid)}
        write(args.output / 'single-CAD-completed.json', report['candidate'])
        page.screenshot(path=args.output / 'A-acknowledged-candidate.png', animations='disabled')
        print('Case A: actual 201 lost, reload/manual 200 same attempt; one real CAD completed', flush=True)

        before_chat = http.state(sid)
        fault.update(mode='never_sent', done=None)
        textbox(page).fill(CHAT)
        send(page).click()
        second = ui_wait(page, 'request aborted before fetch', lambda: fault['done'])
        assert not fault['errors'], fault['errors']
        payload2 = second['payload']
        assert payload2['text'] == CHAT and payload2['submission_id'] != payload['submission_id']
        assert http.state(sid) == before_chat
        assert all(item['submission_id'] != payload2['submission_id'] for item in http.messages(sid))
        second['API_state_unchanged_before_retry'] = True
        second['draft_after_abort'] = retained(page, sid, payload2)
        page.reload()
        second['draft_after_reload'] = retained(page, sid, payload2)
        second['retry_receipt'] = retry(page, sid, payload2, 201)
        assert second['retry_receipt']['submission_id'] == payload2['submission_id']
        assert second['retry_receipt']['source_dispatch']['status'] == 'no_action'
        after_chat = http.state(sid)
        assert after_chat['session'] == before_chat['session'] and after_chat['previews'] == before_chat['previews']
        assert len(after_chat['messages']) == 2 and after_chat['messages'][0] == receipt
        report['case_B'] = second
        page.screenshot(path=args.output / 'B-explicit-retry-acknowledged.png', animations='disabled')
        posts = [row for row in report['browser_requests'] if row['method'] == 'POST' and row['path'] == path]
        assert len(posts) == 4 and [row['body'] for row in posts] == [payload, payload, payload2, payload2]
        assert not report['rejected_browser_requests'] and not report['page_errors']
        report['browser_message_POSTs'] = {'attempted': 4, 'reached_API': 3, 'persisted_messages': 2,
                                         'responses': ['201 lost', '200 received', 'not sent', '201 received']}
        return candidate
    finally:
        context.close()


def validate_runtime(http):
    creates = [row for row in http.lifecycle if row['action'] == 'create']
    cad = [row for row in creates if (row.get('name') or '').startswith('marker-cad-source-')]
    agents = [row for row in creates if (row.get('name') or '').startswith('marker-agent-')]
    assert len(cad) == len(agents) == 1, creates
    assert len(creates) == 2 and not http.observe_errors
    for created in creates:
        seen = {row['action'] for row in http.lifecycle if row['id'] == created['id']}
        assert {'create', 'start', 'die', 'destroy'} <= seen, (created, seen)
        observed = http.observed[created['id']]['first']
        is_cad = created in cad
        assert observed['image'] == http.env['MARKER_AGENT_IMAGE' if is_cad else 'MARKER_SOURCE_AGENT_IMAGE']
        assert observed['network'] == 'none' and observed['readonly'] and 'ALL' in observed['cap_drop']
        for mount in observed['mounts']:
            assert Path(mount['Source']).is_relative_to(http.args.data) and mount['Source'] != str(http.args.data)
            assert mount['Destination'] in ('/work', '/run/marker-agent.sock')
        if is_cad:
            assert observed['mounts'] == []
    return {'CAD_creates': cad, 'Agent_creates': agents, 'new_CAD_builds': 1,
            'new_candidates': 1, 'no_second_attempt_for_retry_or_chat': True}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--data', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--config', type=Path, required=True)
    args = parser.parse_args()
    args.repo, args.api_binary = ROOT, ROOT / 'target/release/marker-api'
    args.fixture, args.socket = ROOT / 'artifacts/cad-sample', '/var/run/docker.sock'
    assert not args.data.exists() and not args.output.exists()
    args.output.mkdir(parents=True)
    config = json.loads(args.config.read_text())
    assert digest(args.api_binary.read_bytes()) == API_SHA
    report = {'schema': 'message-response-recovery-browser/v1', 'status': 'running',
              'data': str(args.data), 'config_sha256': digest(args.config.read_bytes()),
              'script_sha256': digest(Path(__file__).read_bytes()), 'API_sha256': API_SHA,
              'browser_requests': [], 'rejected_browser_requests': [], 'page_errors': [],
              'scope': 'Formal launcher; manual explicit retry after reload; public imports, one actual managed CAD; no model or slicing.',
              'cleanup_errors': []}
    http = FormalManaged(args, config)
    try:
        report['launcher_optin_guard'] = http.guard_probe()
        http.start()
        sid = http.post('/v1/sessions', {})['id']
        old = []
        for version in ('v1', 'v2'):
            attempt = start_attempt(http, sid, old[-1]['id'] if old else None, 'Import existing public synthetic archive bytes; no CAD generation')
            preview = publish(http, attempt, args.fixture, version)
            finish(http, attempt, 'completed')
            old.append(preview)
        report['session_id'], report['old_previews'] = sid, old
        before = {preview['id']: assets(http, preview)[0] for preview in old}
        report['old_archive_assets'] = before
        write(args.output / 'seed-ready.json', {'session_id': sid, 'previews': old, 'assets': before})
        print('Formal launcher and fresh public seed ready: ' + sid, flush=True)
        with sync_playwright() as playwright:
            browser_env = {key: http.env[key] for key in ('PATH', 'HOME', 'TMPDIR', 'LANG', 'LC_ALL')}
            browser = playwright.chromium.launch(executable_path='/usr/bin/chromium', headless=True,
                env=browser_env, args=['--no-sandbox', '--disable-dev-shm-usage', '--enable-unsafe-swiftshader'])
            try:
                browser_cases(browser, http, args, report, old)
            finally:
                browser.close()
                report['browser_closed'] = True
        for preview in old:
            assert assets(http, preview)[0] == before[preview['id']]
        report['old_archive_assets_unchanged'] = True
        report['runtime'] = validate_runtime(http)
        report['status'] = 'passed'
    except Exception:
        report['status'] = 'failed'
        report['error'] = traceback.format_exc()
    finally:
        for label, operation in [('formal_launcher', http.stop), ('managed_containers', http.cleanup_owned),
                                 ('observers', http.stop_observation),
                                 ('Bambu_preflight', lambda: cleanup_containers(http, config))]:
            try:
                value = operation()
                if value is not None:
                    report[label + '_cleanup'] = value
            except Exception:
                report['cleanup_errors'].append({'stage': label, 'error': traceback.format_exc()})
        report.update(starts=http.starts, exits=http.exits, HTTP_requests=http.requests,
                      lifecycle=http.lifecycle, observed=http.observed, observe_errors=http.observe_errors,
                      event_reader_exit=http.event_reader_exit)
        http.short_tmp.cleanup()
        if report['cleanup_errors']:
            report['status'] = 'failed'
        write(args.output / 'report.json', report)
    print(json.dumps({'status': report['status'], 'report': str(args.output / 'report.json'),
                      'error': report.get('error'), 'cleanup_errors': report['cleanup_errors']}, ensure_ascii=False), flush=True)
    return 0 if report['status'] == 'passed' else 1


if __name__ == '__main__':
    raise SystemExit(main())
