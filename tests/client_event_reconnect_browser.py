#!/usr/bin/env python3
"""One ordinary source message/CAD job, then baseline and fixed client reconnect.

The baseline Chromium sees useful tools while real CAD is gated, refreshes, and
recovers an already-loaded event cursor after API-only network failures. After
that one job finishes it reproduces initial project/history read failures. The
same API and store stay alive until fixed-build.json supplies a locally built
Web directory. The fixed phase only reads the same completed job. No replayed
POST, model call, API/Agent kill, stop call, slice, or image build is permitted.
"""
import argparse
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import traceback
from urllib.error import HTTPError
from urllib.parse import urlsplit, parse_qs
from urllib.request import Request, ProxyHandler, build_opener

from playwright.sync_api import expect, sync_playwright
from message_source_dialogue_browser import (
    MessageWorkbench, ContainerObserver, composer_send, seed_pair, cad, review,
)
from mvp_initial_source_messages_http import Lifecycle
from focused_source_target_browser import mark_visible


ROOT = Path(__file__).resolve().parents[1]
CAD_IMAGE = 'sha256:107cb166e5502b31eb1d0ae39161bc0f16d2aa321aae32db8c61c6bd521fe94b'
SOURCE_IMAGE = 'sha256:2a3142b3fe0a695f6d3622570ea3ea8281778c9d20d3137068e972dde36c3c24'
PROMPT = '开口半径改为 10 mm'


def digest(raw):
    return sha256(raw).hexdigest()


def write(path, value):
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
    temporary.replace(path)


def files(root):
    return {str(path.relative_to(root)): {'bytes': path.stat().st_size, 'sha256': digest(path.read_bytes())}
            for path in sorted(root.rglob('*')) if path.is_file()}


def wait(page, note, probe, seconds=30):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        result = probe()
        if result:
            return result
        page.wait_for_timeout(100)
    raise AssertionError('Timeout: ' + note)


@contextmanager
def browser_cleanup():
    browsers = []
    try:
        yield browsers
    finally:
        # This context exits before sync_playwright, including failed assertions.
        for browser in browsers:
            if browser.is_connected():
                browser.close()


class Workbench(MessageWorkbench):
    def __init__(self, args):
        # Do not call the older helper constructors: they copy os.environ.
        self.args, self.data, self.output = args, args.data, args.output
        for name in ('home', 'tmp'):
            (args.output / name).mkdir(mode=0o700)
        self.env = {'PATH': '/usr/local/bin:/usr/bin:/bin', 'HOME': str(args.output / 'home'),
            'TMPDIR': str(args.output / 'tmp'), 'LANG': 'C.UTF-8', 'LC_ALL': 'C.UTF-8',
            'PYTHONPATH': str(args.repo), 'PYTHONDONTWRITEBYTECODE': '1',
            'OMP_NUM_THREADS': '1', 'OPENBLAS_NUM_THREADS': '1'}
        self.docker_env = dict(self.env)
        self.socket = args.socket
        self.owner = 'io.marker.api-owner=' + digest(str(args.data.resolve()).encode())
        self.command = [args.bin_dir / 'marker-api', '--data-dir', args.data, '--bind', '127.0.0.1:0',
            '--cad-python', sys.executable, '--docker-socket', args.socket,
            '--agent-image', args.cad_image, '--source-agent-image', args.source_image, '--scripted-replay']
        self.web_dir = args.output / 'site'
        shutil.copytree(args.baseline_dist, self.web_dir)
        self.front = self.process = self.url = None
        self.stopped = False
        self.opener = build_opener(ProxyHandler({}))
        self.http = []
        self.gate_cid = None
        self.gate_released = False

    def request(self, path, body=None, expected=200, raw=False):
        request = Request(self.url + path, method='GET' if body is None else 'POST',
            data=None if body is None else json.dumps(body).encode(),
            headers={} if body is None else {'Content-Type': 'application/json'})
        try:
            response = self.opener.open(request, timeout=20)
        except HTTPError as error:
            response = error
        with response:
            content, status = response.read(), response.status
        record = {'path': path, 'method': request.method, 'status': status,
                  'sha256': digest(content), 'bytes': len(content)}
        if body is not None:
            record['request'] = body
        if not raw:
            record['response'] = json.loads(content)
        self.http.append(record)
        assert status == expected, record
        return content if raw else record['response']

    def snapshot(self, sid):
        root = '/v1/sessions/' + sid
        return {'session': self.request(root), 'events': self.request(root + '/events'),
                'previews': self.request(root + '/previews'), 'messages': self.request(root + '/messages')}

    def archive(self, preview, output):
        result = {}
        for item in preview['snapshot']['artifacts']:
            raw = self.request(item['download_url'], raw=True)
            assert len(raw) == item['byte_length'] and digest(raw) == item['sha256']
            result[item['name']] = {'sha256': digest(raw), 'bytes': len(raw)}
            target = output / item['name']
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
        return result

    def owned(self):
        return self.docker('ps', '-aq', '--no-trunc', '--filter', 'label=' + self.owner).stdout.split()

    def inspect(self, cid):
        result = self.docker('inspect', '--format', ContainerObserver.FORMAT, cid, check=False)
        if result.returncode:
            assert 'no such object' in result.stderr.lower() or 'no such container' in result.stderr.lower()
            return None
        row = json.loads(result.stdout)
        assert row['Labels']['io.marker.api-owner'] == self.owner.split('=', 1)[1]
        return row

    def gate(self, aid, expected_source_sha):
        code = "import json;from pathlib import Path;p=Path('/tmp/cad-gate.json');print(p.read_text() if p.is_file() else 'null')"
        for cid in self.owned():
            row = self.inspect(cid)
            if not row or not row['Name'].startswith('/marker-cad-source-') or not row['State']['Running']:
                continue
            if row['Labels'].get('io.marker.attempt') != aid:
                continue
            found = self.docker('exec', cid, '/usr/local/bin/python', '-I', '-c', code, check=False)
            if found.returncode:
                continue
            gate = json.loads(found.stdout)
            if not gate:
                continue
            assert gate['phase'] == 'real_step_exported_before_meshing' and gate['state'] == 'waiting'
            assert gate['maximum_wait_seconds'] <= 45
            assert gate['job_files']['model.py']['sha256'] == expected_source_sha
            assert gate['brep']['byte_length'] > 0 and gate['step']['byte_length'] > 0
            assert row['Image'] == self.args.cad_image and row['NetworkMode'] == 'none'
            assert row['ReadonlyRootfs'] and row['CapDrop'] == ['ALL'] and row['Mounts'] == []
            self.gate_cid = row['Id']
            return {'container': row, 'gate': gate, 'observed_unix_ns': time.time_ns()}
        return None

    def release_gate(self):
        if self.gate_cid and not self.gate_released:
            assert self.inspect(self.gate_cid) is not None
            self.docker('exec', self.gate_cid, '/usr/bin/touch', '/tmp/release-cad')
            self.gate_released = True

    def stop(self):
        # Only ordinary end-of-test SIGTERM, never API/Agent kill injection.
        try:
            if self.front is not None:
                self.front.shutdown()
                self.thread.join(timeout=10)
                self.front.server_close()
                assert not self.thread.is_alive()
                self.front = None
        finally:
            if self.process is not None:
                if self.process.poll() is None:
                    self.process.terminate()
                    self.process.wait(timeout=75)
                self.exit_code = self.process.returncode
                assert self.exit_code == 0
            self.stopped = True


class BrowserTraffic:
    def __init__(self, deploy, report):
        self.deploy, self.report = deploy, report
        self.mode, self.phase = 'online', 'setup'
        self.rows, self.failures, self.external, self.page_errors = [], [], [], []

    def bind(self, context, page):
        origin = urlsplit(self.deploy.url).netloc
        def route(request_route):
            request = request_route.request
            parsed = urlsplit(request.url)
            if parsed.scheme in ('http', 'https') and parsed.netloc != origin:
                self.external.append(request.url)
                request_route.abort('blockedbyclient')
                return
            api = parsed.path.startswith('/v1/') and request.method == 'GET'
            blocked = api and (self.mode == 'api' or (self.mode == 'messages' and parsed.path.endswith('/messages')))
            if blocked:
                self.failures.append({'phase': self.phase, 'mode': self.mode, 'path': parsed.path,
                    'query': parsed.query, 'method': request.method, 'at': time.monotonic(),
                    'action': 'Browser network abort; no fabricated HTTP response'})
                request_route.abort('internetdisconnected')
            else:
                request_route.continue_()
        context.route('**/*', route)
        def response(value):
            parsed = urlsplit(value.url)
            if parsed.netloc != origin:
                return
            if not (parsed.path.startswith('/v1/') or parsed.path == '/' or parsed.path.startswith('/assets/')):
                return
            row = {'phase': self.phase, 'path': parsed.path, 'query': parsed.query,
                   'method': value.request.method, 'status': value.status, 'at': time.monotonic()}
            if value.request.method == 'POST':
                row['request'] = value.request.post_data_json
            expected_json = parsed.path.endswith(('/events', '/messages')) or value.request.method == 'POST'
            if parsed.path.startswith('/v1/') and value.ok and expected_json:
                try:
                    body = value.json()
                    if parsed.path.endswith('/events') or parsed.path.endswith('/messages') or value.request.method == 'POST':
                        row['body'] = body
                    if parsed.path.endswith('/events'):
                        row['after'] = int(parse_qs(parsed.query).get('after', ['0'])[0])
                        row['ids'] = [event['id'] for event in body]
                        row['session_ids'] = sorted({event['session_id'] for event in body})
                        assert row['ids'] == sorted(set(row['ids']))
                        assert all(event_id > row['after'] for event_id in row['ids'])
                        assert all(event['session_id'] == parsed.path.split('/')[3] for event in body)
                except Exception as error:
                    row['body_error'] = str(error)
            self.rows.append(row)
        page.on('response', response)
        page.on('pageerror', lambda error: self.page_errors.append(str(error)))


def chat(page):
    return page.get_by_role('region', name='对话', exact=True)


def detail(page):
    control = chat(page).get_by_role('group', name='对话操作详情', exact=True).get_by_role('button', name='详尽', exact=True)
    control.click()
    expect(control).to_have_attribute('aria-pressed', 'true')


def turn(page, sid, mid):
    return page.locator(f'#user-message-{sid}-{mid}')


def log_ids(page, sid, mid):
    return [int(text.removeprefix('#')) for text in
            turn(page, sid, mid).locator('.operation-log > ul > li > small').all_text_contents()]


def expected_log(events, aid):
    return [row['id'] for row in events if row['attempt_id'] == aid
            and row['kind'] not in ('preview', 'supplement')
            and row['payload'].get('stage') != 'scripted_reply'
            and not (row['kind'] == 'progress' and not row['payload'].get('stage') and row['payload'].get('message'))]


def assert_current_log(page, deploy, sid, mid, aid):
    expected = expected_log(deploy.request('/v1/sessions/' + sid + '/events'), aid)
    actual = wait(page, 'current message log matches ordered persistent event IDs',
                  lambda: (ids if (ids := log_ids(page, sid, mid)) == expected else None), 12)
    assert actual == sorted(set(actual))
    return actual


def failure_case(page, deploy, traffic, ids, mode, *, fixed):
    sid, mid, aid = ids
    label = ('fixed' if fixed else 'baseline') + '-initial-' + mode
    traffic.phase, traffic.mode = label + '-offline', mode
    failure_start = len(traffic.failures)
    page.reload(wait_until='domcontentloaded')
    if mode == 'api':
        error = page.locator('.workspace-error').filter(has_text='无法打开工作台')
    else:
        error = chat(page).get_by_role('alert').filter(has_text='无法读取消息记录')
    expect(error).to_be_visible(timeout=15_000)
    assert len(traffic.failures) > failure_start
    page.screenshot(path=deploy.output / (label + '-error.png'), animations='disabled')
    restored = time.monotonic()
    traffic.phase, traffic.mode = label + '-restored', 'online'
    # The backend stayed alive; this direct observation is outside Chromium's
    # injected request aborts and never supplies a synthetic browser response.
    assert deploy.request('/v1/sessions/' + sid)['current_attempt_id'] == aid
    if fixed:
        expect(error).to_have_count(0, timeout=12_000)
        expect(turn(page, sid, mid)).to_be_visible(timeout=12_000)
    else:
        page.wait_for_timeout(4200)  # More than two of the existing 1800ms idle intervals.
        expect(error).to_be_visible()
        matching = [row for row in traffic.rows if row['at'] > restored and row['method'] == 'GET'
                    and (row['path'].endswith('/events') if mode == 'api' else row['path'].endswith('/messages'))]
        assert not matching, ('Baseline unexpectedly automatically recovered', matching)
        error.get_by_role('button', name='重试', exact=True).click()
        expect(error).to_have_count(0, timeout=12_000)
        expect(turn(page, sid, mid)).to_be_visible(timeout=12_000)
    detail(page)
    actual = assert_current_log(page, deploy, sid, mid, aid)
    matching = [row for row in traffic.rows if row['at'] > restored and row['method'] == 'GET'
                and (row['path'].endswith('/events') if mode == 'api' else row['path'].endswith('/messages'))]
    assert any(row['status'] == 200 for row in matching)
    result = {'mode': mode, 'fixed': fixed, 'message_201_previously_confirmed': True,
        'automatic_recovery': fixed, 'manual_retry_clicked': not fixed,
        'restored_at': restored, 'network_failures': traffic.failures[failure_start:],
        'successful_read_requests_after_restore': matching, 'ordered_unique_log_ids': actual}
    write(deploy.output / (label + '.json'), result)
    page.screenshot(path=deploy.output / (label + '-recovered.png'), animations='disabled')
    return result


def complete_backend(page, deploy, sid, aid, seed_ids):
    def completed():
        value = deploy.request('/v1/attempts/' + aid)
        assert value['state'] in ('running', 'completed'), value
        return value if value['state'] == 'completed' else None
    attempt = wait(page, 'the one CAD job completes while client requests are disconnected', completed, 60)
    previews = deploy.request('/v1/sessions/' + sid + '/previews')
    candidates = [row for row in previews if row['id'] not in seed_ids]
    assert len(candidates) == 1 and candidates[0]['attempt_id'] == aid
    return attempt, deploy.request('/v1/previews/' + candidates[0]['id'])


def baseline(page, context, deploy, traffic, report):
    sid, first, base = seed_pair(deploy, deploy.url, deploy.args.fixture)
    other_sid, other_first, other_base = seed_pair(deploy, deploy.url, deploy.args.fixture)
    write(deploy.data / 'workbench-sessions.json', {'project': '客户端事件重连公开验收',
        'sessions': [{'id': sid, 'name': '事件会话 A', 'fixtureReplay': True},
                     {'id': other_sid, 'name': '只读会话 B', 'fixtureReplay': True}]})
    before_b = deploy.snapshot(other_sid)
    old = {preview['id']: deploy.archive(preview, deploy.output / 'old-archives' / preview['id'])
           for preview in (first, base, other_first, other_base)}
    traffic.phase = 'baseline-live'
    page.goto('/')
    expect(chat(page).get_by_role('combobox', name='当前会话', exact=True)).to_have_value(sid)
    expect(chat(page).get_by_role('textbox', name='对话草稿', exact=True)).to_be_visible()
    expect(chat(page).get_by_role('button', name='发送消息', exact=True)).to_be_visible()
    chat(page).get_by_role('button', name='打开预览 ' + review.B, exact=True).click()
    expect(cad.focused(page).locator('.model-stage')).to_have_attribute('data-state', 'ready')
    marked = mark_visible(page, base, deploy.output, 'source-base-annotation')
    annotation = marked['annotation']
    revision = deploy.request('/v1/sessions/' + sid)['input_revision']
    payload, receipt = composer_send(page, sid, PROMPT)
    assert payload['text'] == PROMPT and len(payload['attachments']) == len(receipt['attachments']) == 1
    assert payload['attachments'][0]['preview_id'] == base['id']
    assert payload['attachments'][0]['source']['annotation_id'] == annotation['id']
    assert receipt['attachments'][0]['source']['annotation']['reference'] == annotation['reference']
    assert payload['source_context'] == {'base_preview_id': base['id'],
        'source_commit_id': base['source_commit_id'], 'expected_input_revision': revision}
    assert receipt['source_context'] == payload['source_context'] and receipt['source_dispatch']['status'] == 'accepted'
    aid, mid = receipt['source_dispatch']['attempt_id'], receipt['id']
    card = turn(page, sid, mid)
    expect(card.get_by_text('已列出选定版本的源码清单。', exact=True)).to_be_visible(timeout=70_000)
    expect(card.get_by_text('已读取 model.py 的指定行。', exact=True)).to_be_visible(timeout=70_000)
    initial_density = chat(page).get_by_role('group', name='对话操作详情', exact=True).get_by_role('button', pressed=True).inner_text()
    page.screenshot(path=deploy.output / 'baseline-default-density-live-tools.png', animations='disabled')
    detail(page)
    current = deploy.request('/v1/attempts/' + aid)
    assert current['state'] == 'running'
    goal = json.loads(current['goal'])
    assert goal['text'] == PROMPT and goal['source_commit_id'] == base['source_commit_id']
    assert goal['message']['message_id'] == mid and len(goal['message']['attachments']) == 1
    assert goal['message']['attachments'][0]['attachment'] == receipt['attachments'][0]
    assert goal['message']['attachments'][0]['source_commit_id'] == base['source_commit_id']
    events = deploy.request('/v1/sessions/' + sid + '/events')
    useful = [row for row in events if row['attempt_id'] == aid and row['payload'].get('stage') == 'source_tool']
    assert {row['payload']['source_tool']['tool'] for row in useful} >= {'list_source', 'read_source'}
    assert not any(row['kind'] == 'preview' and row['attempt_id'] == aid for row in events)
    expect(card.locator('.preview-card')).to_have_count(0)
    before_ids = log_ids(page, sid, mid)
    assert all(row['id'] in before_ids for row in useful if row['payload']['source_tool']['tool'] in ('list_source', 'read_source'))
    page.screenshot(path=deploy.output / 'baseline-live-tools.png', animations='disabled')
    checkpoint = wait(page, 'source checkpoint accepted', lambda: deploy.request('/v1/attempts/' + aid)['checkpoint'])
    expected_source = (deploy.output / 'old-archives' / base['id'] / 'source/model.py').read_bytes().replace(
        b'"fan_opening_radius": 13.0,', b'"fan_opening_radius": 10.0,', 1)
    assert checkpoint['files']['model.py'].encode() == expected_source
    gate = wait(page, 'one real source CAD export gate', lambda: deploy.gate(aid, digest(expected_source)), 35)
    traffic.phase = 'baseline-online-reload'
    page.reload(wait_until='domcontentloaded')
    expect(card).to_be_visible(timeout=15_000)
    detail(page)
    reload_ids = assert_current_log(page, deploy, sid, mid, aid)
    assert set(before_ids).issubset(reload_ids)
    assert deploy.request('/v1/attempts/' + aid)['state'] == 'running'
    again = deploy.gate(aid, digest(expected_source))
    assert again and again['container']['Id'] == gate['container']['Id']
    assert again['container']['State']['Pid'] == gate['container']['State']['Pid']
    assert again['gate']['gate_id'] == gate['gate']['gate_id']
    page.screenshot(path=deploy.output / 'baseline-inflight-reload.png', animations='disabled')
    loaded_cursor = max(row['id'] for row in deploy.request('/v1/sessions/' + sid + '/events'))
    traffic.phase, traffic.mode = 'baseline-loaded-offline', 'api'
    failure_count = len(traffic.failures)
    wait(page, 'loaded polling request is actually disconnected', lambda: len(traffic.failures) > failure_count, 5)
    deploy.release_gate()
    finished, candidate = complete_backend(page, deploy, sid, aid, [first['id'], base['id']])
    traffic.phase, traffic.mode = 'baseline-loaded-reconnected', 'online'
    expect(card.locator('.preview-card')).to_have_count(1, timeout=15_000)
    final_ids = assert_current_log(page, deploy, sid, mid, aid)
    tail = [row for row in traffic.rows if row['phase'] == 'baseline-loaded-reconnected'
            and row['path'] == '/v1/sessions/' + sid + '/events' and row.get('ids')]
    assert tail and any(row['after'] >= loaded_cursor and any(i > loaded_cursor for i in row['ids']) for row in tail)
    assert candidate['base_preview_id'] == base['id'] and candidate['parameters']['fan_opening_radius'] == 10
    candidate_files = deploy.archive(candidate, deploy.output / 'candidate-archive')
    assert candidate_files['model.brep']['sha256'] == gate['gate']['brep']['sha256']
    assert (deploy.output / 'candidate-archive/source/model.py').read_bytes() == expected_source
    source = deploy.request('/v1/previews/' + candidate['id'] + '/source-version')
    assert source['source']['parent_commit_id'] == base['source_commit_id']
    report['live_control'] = {'session_id': sid, 'other_session_id': other_sid,
        'base_preview': base, 'message_request': payload, 'message_receipt': receipt,
        'source_annotation': marked, 'initial_visible_tools_density': initial_density,
        'attempt_id': aid, 'goal': goal, 'useful_precompletion_events': useful,
        'precompletion_log_ids': before_ids, 'same_gate_after_online_reload': again,
        'first_gate': gate, 'reload_log_ids': reload_ids, 'loaded_cursor': loaded_cursor,
        'loaded_reconnect_tail': tail, 'final_log_ids': final_ids, 'finished_attempt': finished,
        'candidate': candidate, 'candidate_source': source, 'candidate_assets': candidate_files,
        'old_assets': old, 'other_session_before': before_b}
    page.screenshot(path=deploy.output / 'baseline-loaded-tail-complete.png', animations='disabled')
    report['baseline_failures'] = {
        'project': failure_case(page, deploy, traffic, (sid, mid, aid), 'api', fixed=False),
        'history': failure_case(page, deploy, traffic, (sid, mid, aid), 'messages', fixed=False)}
    assert deploy.snapshot(other_sid) == before_b
    report['frozen_final_A'] = deploy.snapshot(sid)
    assert not any(row.get('body_error') for row in traffic.rows)
    write(deploy.output / 'baseline-browser-network.json', traffic.rows)
    write(deploy.output / 'baseline-browser-network-failures.json', traffic.failures)
    context.storage_state(path=deploy.output / 'baseline-browser-state.json')
    write(deploy.output / 'baseline-report.json', report)
    ready = {'stage': 'baseline_ready', 'API_retained': True, 'data': str(deploy.data),
        'url': deploy.url, 'api_pid': deploy.process.pid, 'session_id': sid, 'attempt_id': aid,
        'candidate_preview_id': candidate['id'], 'one_message_201_confirmed': True,
        'one_CAD_job_finished': True, 'fixed_control': str(deploy.output / 'fixed-build.json'),
        'report': str(deploy.output / 'baseline-report.json')}
    write(deploy.output / 'stage-1-ready.json', ready)
    print(json.dumps(ready), flush=True)


def fixed(page, deploy, traffic, report):
    live = report['live_control']
    sid, mid, aid = live['session_id'], live['message_receipt']['id'], live['attempt_id']
    traffic.phase = 'fixed-initial-online'
    page.goto('/')
    expect(turn(page, sid, mid)).to_be_visible(timeout=15_000)
    detail(page)
    assert_current_log(page, deploy, sid, mid, aid)
    report['fixed_recovery'] = {
        'project': failure_case(page, deploy, traffic, (sid, mid, aid), 'api', fixed=True),
        'history': failure_case(page, deploy, traffic, (sid, mid, aid), 'messages', fixed=True)}
    traffic.phase = 'fixed-switch-session'
    select = chat(page).get_by_role('combobox', name='当前会话', exact=True)
    select.select_option(value=live['other_session_id'])
    expect(select).to_have_value(live['other_session_id'])
    expect(turn(page, sid, mid)).to_have_count(0)
    detail(page)
    b_expected = {row['id'] for row in live['other_session_before']['events']}
    b_ids = [int(text.removeprefix('#')) for text in chat(page).locator('.operation-log > ul > li > small').all_text_contents()]
    assert b_ids and set(b_ids).issubset(b_expected)
    assert not set(b_ids).intersection(live['final_log_ids'])
    page.screenshot(path=deploy.output / 'fixed-session-B-isolated.png', animations='disabled')
    select.select_option(value=sid)
    expect(select).to_have_value(sid)
    expect(turn(page, sid, mid)).to_be_visible()
    detail(page)
    ids = assert_current_log(page, deploy, sid, mid, aid)
    assert ids == live['final_log_ids']
    candidate = live['candidate']
    card = turn(page, sid, mid)
    expect(card.locator('.preview-card')).to_have_count(1)
    card.locator('.preview-card').click()
    expect(cad.focused(page).locator('.model-stage')).to_have_attribute('data-state', 'ready')
    expect(cad.focused(page).locator('.model-canvas')).to_have_attribute('data-preview-id', candidate['id'])
    assert deploy.snapshot(sid) == report['frozen_final_A']
    assert deploy.snapshot(live['other_session_id']) == live['other_session_before']
    old_after = {}
    for pid, hashes in live['old_assets'].items():
        preview = deploy.request('/v1/previews/' + pid)
        old_after[pid] = deploy.archive(preview, deploy.output / 'old-archives-after' / pid)
        assert old_after[pid] == hashes
    assert deploy.archive(candidate, deploy.output / 'candidate-archive-after') == live['candidate_assets']
    report['old_archive_bytes_unchanged'] = old_after
    report['candidate_archive_bytes_unchanged'] = True
    report['session_isolation'] = {'B_log_ids': b_ids, 'A_restored_log_ids': ids,
        'actual_current_session_select': True, 'no_cross_session_message_or_steps': True}
    report['no_new_API_attempt_or_candidate_after_client_repair'] = True
    page.screenshot(path=deploy.output / 'fixed-candidate-restored.png', animations='disabled')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, default=ROOT)
    parser.add_argument('--bin-dir', type=Path, default=ROOT / 'target/release')
    parser.add_argument('--baseline-dist', type=Path, required=True, help='Explicit pre-fix production Web build')
    parser.add_argument('--fixture', type=Path)
    parser.add_argument('--data', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--socket', default='/var/run/docker.sock')
    parser.add_argument('--cad-image', default=CAD_IMAGE)
    parser.add_argument('--source-image', default=SOURCE_IMAGE)
    parser.add_argument('--wait-seconds', type=int, default=1200)
    args = parser.parse_args()
    for name in ('repo', 'bin_dir', 'baseline_dist', 'data', 'output'):
        setattr(args, name, getattr(args, name).resolve())
    args.fixture = (args.fixture or args.repo / 'artifacts/cad-sample').resolve()
    assert not args.data.exists() and args.data.parent == Path('/tmp')
    args.output.mkdir(parents=True, exist_ok=False)
    expect.set_options(timeout=15_000)
    report = {'schema': 'ordinary-message-client-reconnect/v1', 'status': 'running',
        'script_sha256': digest(Path(__file__).read_bytes()),
        'api_sha256': digest((args.bin_dir / 'marker-api').read_bytes()),
        'baseline_web_files': files(args.baseline_dist),
        'scope': 'One confirmed ordinary message, one managed source Agent/CAD; same live API and completed attempt across client-only repair',
        'excluded': ['POST acknowledgement loss', 'message resubmission', 'API/Agent failure injection', 'stop', 'external model', 'slicing']}
    deploy = Workbench(args)
    lifecycle = observer = browser = context = None
    traffic = BrowserTraffic(deploy, report)
    failure = None
    try:
        report['images'] = {name: deploy.docker('image', 'inspect', '--format', '{{.Id}}', name).stdout.strip()
                            for name in (args.cad_image, args.source_image)}
        assert all(key == value for key,value in report['images'].items())
        lifecycle = Lifecycle(deploy)
        deploy.start('api')
        report['API_command'] = [str(value) for value in deploy.command]
        report['url'], report['api_pid'] = deploy.url, deploy.process.pid
        observer = ContainerObserver(deploy)
        observer.start()
        with sync_playwright() as pw, TemporaryDirectory(prefix='cer-b-', dir='/tmp') as browser_tmp, browser_cleanup() as browsers:
            browser = pw.chromium.launch(executable_path='/usr/bin/chromium', env={**deploy.env, 'TMPDIR': browser_tmp}, args=[
                '--use-angle=swiftshader', '--enable-unsafe-swiftshader', '--disable-dev-shm-usage',
                '--no-proxy-server', '--disable-background-networking', '--disable-component-update', '--disable-sync'])
            browsers.append(browser)
            report['chromium_version'] = browser.version
            context = browser.new_context(base_url=deploy.url, viewport={'width':1560,'height':990}, service_workers='block')
            page = context.new_page()
            traffic.bind(context, page)
            baseline(page, context, deploy, traffic, report)
            context.close()
            context = None
            deadline = time.monotonic() + args.wait_seconds
            control = args.output / 'fixed-build.json'
            while not control.exists():
                assert not (args.output / 'STOP').exists(), 'Cancelled by parent STOP file'
                assert deploy.process.poll() is None, 'Same API exited while awaiting fixed Web build'
                assert time.monotonic() < deadline, 'Timed out awaiting local fixed Web build'
                time.sleep(.2)
            build = json.loads(control.read_text())
            dist = Path(build['dist']).resolve()
            assert dist == (args.repo / 'web/dist').resolve(), 'Use only the independent current worktree build'
            assert (dist / 'index.html').is_file()
            replacement = args.output / 'fixed-site-ready'
            shutil.copytree(dist, replacement)
            report['fixed_web_files'] = files(replacement)
            assert report['fixed_web_files'] != report['baseline_web_files'], 'Expected the reviewed client repair build'
            deploy.web_dir.rename(args.output / 'baseline-site')
            replacement.rename(deploy.web_dir)
            context = browser.new_context(base_url=deploy.url, viewport={'width':1560,'height':990}, service_workers='block',
                                          storage_state=args.output / 'baseline-browser-state.json')
            page = context.new_page()
            traffic.bind(context, page)
            fixed(page, deploy, traffic, report)
            assert not traffic.external and not traffic.page_errors
            assert not any(row.get('body_error') for row in traffic.rows), 'A successful API response could not be verified'
            posts = [row for row in traffic.rows if row['method'] == 'POST']
            modeling = [row for row in posts if row['path'].endswith('/messages')]
            assert len(modeling) == 1 and modeling[0]['status'] == 201, modeling
            assert all(row['path'].endswith(('/messages', '/annotations', '/resolve')) for row in posts), posts
            assert len([row for row in posts if row['path'].endswith('/annotations')]) == 1, posts
            assert not any(row['phase'].startswith('fixed') for row in posts), posts
            report['browser_model_POSTs'], report['browser_all_POSTs'] = modeling, posts
            report['status'] = 'passed'
            context.close()
            context = None
            browser.close()
            browser = None
    except BaseException:
        failure = traceback.format_exc()
        report.update(status='failed', traceback=failure)
    finally:
        if context is not None:
            try:
                context.close()
            except Exception:
                pass
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
        cleanup_errors = []
        before = after = None
        try:
            if deploy.gate_cid and not deploy.gate_released:
                if deploy.inspect(deploy.gate_cid) is not None:
                    deploy.release_gate()
                else:
                    report['gate_absent_during_failed_test_cleanup'] = True
            deadline = time.monotonic() + 40
            while deploy.owned() and time.monotonic() < deadline:
                time.sleep(.1)
            before = deploy.owned()
        except BaseException:
            cleanup_errors.append({'stage': 'release_and_observe', 'error': traceback.format_exc()})
        # Each shutdown runs even when a preceding cleanup observation failed.
        try:
            deploy.stop()
        except BaseException:
            cleanup_errors.append({'stage': 'API_and_proxy_shutdown', 'error': traceback.format_exc()})
        try:
            if observer is not None:
                report['container_observation'] = observer.stop()
        except BaseException:
            cleanup_errors.append({'stage': 'container_observer_shutdown', 'error': traceback.format_exc()})
        try:
            if lifecycle is not None:
                report['lifecycle'] = lifecycle.stop()
        except BaseException:
            cleanup_errors.append({'stage': 'Docker_event_reader_shutdown', 'error': traceback.format_exc()})
        try:
            after = deploy.owned()
        except BaseException:
            cleanup_errors.append({'stage': 'final_owner_list', 'error': traceback.format_exc()})
        report['cleanup'] = {'before_shutdown': before, 'after_shutdown': after,
            'api_exit_code': getattr(deploy, 'exit_code', None), 'proxy_stopped': deploy.stopped,
            'browser_closed': browser is None or not browser.is_connected(),
            'forced_container_removals': [], 'errors': cleanup_errors}
        try:
            assert not cleanup_errors and before == after == []
            if report['status'] == 'passed':
                creates = [row for row in report['lifecycle'] if row['action'] == 'create']
                assert len(creates) == 2 and {row['attempt'] for row in creates} == {report['live_control']['attempt_id']}
                assert sum(row['name'].startswith('marker-cad-source-') for row in creates) == 1
                assert sum(row['name'].startswith('marker-agent-') for row in creates) == 1
                assert not report['container_observation']['errors']
                for entry in report['container_observation']['containers']:
                    row = entry['first']
                    assert row['NetworkMode'] == 'none' and row['ReadonlyRootfs'] and row['CapDrop'] == ['ALL']
                    assert row['Image'] == (args.cad_image if row['Name'].startswith('/marker-cad-source-') else args.source_image)
                report['one_agent_one_CAD_no_restart'] = True
                report['exact_CID_absence'] = []
                for row in creates:
                    cid = row['id']
                    assert re.fullmatch('[0-9a-f]{64}', cid)
                    missing = deploy.docker('inspect', '--format', '{{.Id}}', cid, check=False)
                    assert missing.returncode and ('no such object: ' + cid in missing.stderr.lower() or 'no such container: ' + cid in missing.stderr.lower())
                    report['exact_CID_absence'].append({'cid': cid, 'stderr': missing.stderr.strip()})
        except BaseException:
            report.update(status='failed', cleanup_validation=traceback.format_exc())
        write(args.output / 'browser-network.json', traffic.rows)
        write(args.output / 'browser-network-failures.json', traffic.failures)
        write(args.output / 'backend-observations.json', deploy.http)
        report['external_requests'], report['page_errors'] = traffic.external, traffic.page_errors
        write(args.output / 'report.json', report)
    print(json.dumps({'status': report['status'], 'report': str(args.output / 'report.json')}), flush=True)
    if failure:
        print(failure, file=sys.stderr)
    return 0 if report['status'] == 'passed' else 1


if __name__ == '__main__':
    raise SystemExit(main())
