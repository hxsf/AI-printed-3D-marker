#!/usr/bin/env python3
"""Exact, persistent data-store feedback budget through real localhost HTTP.

Only fresh public synthetic data is used. The frozen pre-budget API imports an
existing public CAD bundle as bytes (no CAD worker) and creates tiny feedback
records. The candidate then exercises one-byte refusal, one-slot concurrent
admission, persistent limits, and read/idempotency behavior above a lowered
limit. No Agent, model, browser, slicer, credentials or external network.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import selectors
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
from urllib.request import ProxyHandler, build_opener
from uuid import uuid4

from feedback_capture_http import CaptureHTTP, capture, capture_body, capture_path, export_body
from feedback_materials_http import image_path, read_package, upload_body, uploaded_image
from feedback_snapshot_http import action, digest, encoded, finish, png, progress, start_attempt, tree_hashes, write

ROOT = Path(__file__).resolve().parents[1]
OLD_API_SHA = '45f6a20dcb1bb70fae68512df27aea3845c37d82ee607467affb29cca0b98305'
FIXTURE_SHA = '9a849c68040b42a14e5bee94747c3da12aa728290f3903f5f58a5e3a342793f2'
TABLES = ('feedback_actions', 'feedback_action_stats', 'feedback_captures',
          'feedback_capture_files', 'feedback_images', 'feedback_snapshots', 'feedback_budget_settings')
ALT = '公开相同字节的预算图片'


def accounting(data):
    """Independent measurement of actual stored SQLite values, not descriptors."""
    with closing(sqlite3.connect((data / 'state.sqlite3').as_uri() + '?mode=ro', uri=True)) as db:
        existing = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        tables = {}
        for table in TABLES:
            if table not in existing:
                assert table == 'feedback_budget_settings'
                continue
            columns = [row[1] for row in db.execute('PRAGMA table_info(' + table + ')')]
            rows = []
            for values in db.execute('SELECT * FROM ' + table + ' ORDER BY rowid'):
                cost, record = 1024, {}
                for name, value in zip(columns, values):
                    if type(value) is int:
                        cost += 8
                        record[name] = value
                    elif isinstance(value, str):
                        cost += len(value.encode())
                        record[name] = value
                    elif isinstance(value, bytes):
                        cost += len(value)
                        record[name] = {'byte_length': len(value), 'sha256': digest(value)}
                    else:
                        raise AssertionError(('Unexpected accounting value', table, name, type(value).__name__))
                rows.append({'charged_bytes': cost, 'values': record})
            tables[table] = {'count': len(rows), 'charged_bytes': sum(row['charged_bytes'] for row in rows),
                             'rows': rows, 'rows_sha256': digest(encoded(rows))}
        settings = tables.get('feedback_budget_settings', {}).get('rows', [])
        if settings:
            assert len(settings) == 1 and settings[0]['charged_bytes'] == 1048
            settings = settings[0]['values']
        else:
            settings = None
        orphans = {
            'capture_files': db.execute('SELECT count(*) FROM feedback_capture_files f LEFT JOIN feedback_captures c ON c.id=f.capture_id WHERE c.id IS NULL').fetchone()[0],
            'images': db.execute('SELECT count(*) FROM feedback_images i LEFT JOIN feedback_captures c ON c.id=i.capture_id WHERE c.id IS NULL').fetchone()[0],
        }
        assert not any(orphans.values())
        sequence = db.execute("SELECT seq FROM sqlite_sequence WHERE name='feedback_actions'").fetchone()
        return {'schema': db.execute('PRAGMA user_version').fetchone()[0], 'tables': tables,
                'charged_bytes': sum(table['charged_bytes'] for table in tables.values()),
                'settings': settings, 'orphans': orphans,
                'feedback_actions_sequence': sequence[0] if sequence else None}


class BudgetHTTP(CaptureHTTP):
    def start(self, label, limit=None, old=False):
        assert self.process is None
        self.log = (self.args.output / (label + '-api.log')).open('w')
        command = [str(self.args.old_api if old else self.args.api_binary), '--data-dir', str(self.args.data),
                   '--bind', '127.0.0.1:0']
        if limit is not None:
            command.extend(['--feedback-storage-bytes', str(limit)])
        self.process = subprocess.Popen(command, cwd=self.args.repo, env=self.env,
                                        stdout=subprocess.PIPE, stderr=self.log, text=True)
        self.starts.append({'label': label, 'pid': self.process.pid, 'command': command,
                            'env_keys': sorted(self.env), 'configured_limit': limit,
                            'model_or_Agent_configuration': False})
        with selectors.DefaultSelector() as selector:
            selector.register(self.process.stdout, selectors.EVENT_READ)
            assert selector.select(20), 'API did not report readiness'
            line = self.process.stdout.readline().strip()
        assert line.startswith('LISTENING http://127.0.0.1:'), line
        self.url = line.removeprefix('LISTENING ')


class ConcurrentClient(CaptureHTTP):
    def __init__(self, url):
        self.url = url
        self.opener = build_opener(ProxyHandler({}))
        self.requests = []


def fresh_capture(http, *, imported=False):
    sid = http.post('/v1/sessions', {})['id']
    attempt = start_attempt(http, sid, None, 'Public synthetic budget fixture; no Agent or CAD')
    preview = None
    if imported:
        preview = http.post('/v1/attempts/' + attempt['id'] + '/previews', {
            'input_revision': attempt['input_revision'], 'snapshot': json.loads(http.args.fixture.read_text())})
    progress(http, attempt, '公开合成预算操作事件；归档仅为已存在 producer 字节的 HTTP 导入。')
    finish(http, attempt, 'completed' if imported else 'failed')
    event = http.get('/v1/sessions/' + sid + '/events')[-1]
    action_request, action_receipt = action(http, sid, {'kind': 'event_inspected', 'event_id': event['id']})
    body = capture_body(event['id'], attempt['id'], preview['id'] if preview else None)
    captured = capture(http, sid, body)
    return {'sid': sid, 'attempt': attempt, 'event': event, 'preview': preview, 'captured': captured,
            'action_request': action_request, 'action_receipt': action_receipt}


def initialize(http, args):
    a = fresh_capture(http, imported=True)
    b = fresh_capture(http)
    raw = png(64, 64, seed=501, metadata=False)
    image, normalized = uploaded_image(http, a['sid'], a['captured'], raw, ALT, (64, 64), 'seed-image')
    image_request = upload_body(raw, ALT, image['request']['submission_id'])
    legacy_request = {'submission_id': str(uuid4()), 'event_id': a['event']['id'],
                      'preview_id': a['preview']['id'], 'expected': '保留公开合成基准。',
                      'actual': '本次只验证反馈存储预算。', 'description': 'No CAD execution.', 'evidence': []}
    legacy = http.post('/v1/sessions/' + a['sid'] + '/feedback', legacy_request)
    legacy_package, _ = read_package(http, legacy, args.output / 'legacy-package')
    export_request = export_body()
    exported = http.post(capture_path(a['sid'], a['captured']['receipt']['id']) + '/export', export_request)
    exported_package, _ = read_package(http, exported, args.output / 'capture-package')
    state = accounting(args.data)
    assert state['schema'] == 11 and state['settings'] is None
    image_row = next(row for row in state['tables']['feedback_images']['rows']
                     if row['values']['id'] == image['receipt']['id'])
    assert image_row['values']['content']['sha256'] == digest(normalized)
    return {'a': a, 'b': b, 'image': image, 'image_request': image_request,
            'legacy_request': legacy_request, 'legacy_package': legacy_package,
            'export_request': export_request, 'capture_package': exported_package,
            'accounting': state, 'new_image_cost': image_row['charged_bytes'],
            'raw_image': raw, 'normalized_image': normalized}


def read_existing(http, seed, *, winner=None):
    results = []
    for side in ('a', 'b'):
        case = seed[side]
        captured = case['captured']
        path = capture_path(case['sid'])
        assert http.post(path, captured['request'], expected=200) == captured['receipt']
        assert http.get(capture_path(case['sid'], captured['receipt']['id'])) == captured['receipt']
        assert http.post('/v1/sessions/' + case['sid'] + '/feedback-actions', case['action_request'], expected=200) == case['action_receipt']
    a = seed['a']
    image = seed['image']['receipt']
    assert http.post(image_path(a['sid'], a['captured']['receipt']['id']), seed['image_request'], expected=200) == image
    raw, _ = http.request('GET', image['download_url'], raw=True)
    assert raw == seed['normalized_image']
    results.append({'kind': 'seed_image', 'id': image['id'], 'sha256': digest(raw)})
    for label, path, request, package in (
        ('legacy', '/v1/sessions/' + a['sid'] + '/feedback', seed['legacy_request'], seed['legacy_package']),
        ('capture_export', capture_path(a['sid'], a['captured']['receipt']['id']) + '/export', seed['export_request'], seed['capture_package']),
    ):
        receipt = package['receipt']
        assert http.post(path, request, expected=200) == receipt
        assert http.get(f"/v1/sessions/{a['sid']}/feedback/{receipt['id']}") == receipt
        raw, _ = http.request('GET', receipt['archive']['download_url'], raw=True)
        assert digest(raw) == package['sha256']
        results.append({'kind': label, 'id': receipt['id'], 'sha256': digest(raw)})
    if winner:
        receipt = winner['response']
        assert http.post(winner['path'], winner['request'], expected=200) == receipt
        raw, _ = http.request('GET', receipt['download_url'], raw=True)
        assert raw == seed['normalized_image']
        results.append({'kind': 'winning_image', 'id': receipt['id'], 'sha256': digest(raw)})
    return results


def budget_rejection(http, args, seed, path, body, label):
    before = accounting(args.data)
    sessions = {side: http.state(seed[side]['sid']) for side in ('a', 'b')}
    response = http.post(path, body, expected=507)
    assert response['error']['code'] == 'feedback_storage_full'
    assert accounting(args.data) == before
    assert {side: http.state(seed[side]['sid']) for side in ('a', 'b')} == sessions
    return {'label': label, 'path': path, 'request': body if 'data_base64' not in body else
            {key: value for key, value in body.items() if key != 'data_base64'},
            'request_sha256': digest(encoded(body)), 'response': response,
            'all_feedback_rows_and_charged_bytes_unchanged': True, 'no_orphans': True}


def concurrent_one_slot(http, args, seed):
    barrier = threading.Barrier(3)
    def worker(side):
        case = seed[side]
        client = ConcurrentClient(http.url)
        path = image_path(case['sid'], case['captured']['receipt']['id'])
        request = upload_body(seed['raw_image'], ALT)
        barrier.wait(timeout=10)
        started = time.monotonic_ns()
        result = client.post(path, request, expected=(201, 507))
        finished = time.monotonic_ns()
        return {'side': side, 'path': path, 'request': request, 'response': result,
                'status': client.requests[-1]['status'], 'started_monotonic_ns': started,
                'finished_monotonic_ns': finished, 'http': client.requests}
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(worker, side) for side in ('a', 'b')]
        barrier.wait(timeout=10)
        results = [future.result(timeout=40) for future in futures]
    for result in results:
        http.requests.extend(result['http'])
    assert sorted(row['status'] for row in results) == [201, 507]
    assert max(row['started_monotonic_ns'] for row in results) < min(row['finished_monotonic_ns'] for row in results)
    loser = next(row for row in results if row['status'] == 507)
    assert loser['response']['error']['code'] == 'feedback_storage_full'
    winner = next(row for row in results if row['status'] == 201)
    after = accounting(args.data)
    assert after['tables']['feedback_images']['count'] == seed['accounting']['tables']['feedback_images']['count'] + 1
    assert not any(row['values']['submission_id'] == loser['request']['submission_id'] for row in after['tables']['feedback_images']['rows'])
    assert after['charged_bytes'] == after['settings']['max_bytes']
    return winner, results


def verify(http, args, seed, report):
    original_usage = seed['accounting']['charged_bytes']
    used = original_usage + 1048
    cost = seed['new_image_cost']
    limit = used + cost
    report['budget_design'] = {'old_payload_bytes': original_usage, 'new_settings_row_bytes': 1048,
                               'initial_used_bytes': used, 'one_new_image_cost': cost,
                               'one_byte_short_limit': limit - 1, 'exact_limit': limit}
    http.start('one-byte-short', limit=limit - 1)
    current = accounting(args.data)
    assert current['schema'] == 12 and current['charged_bytes'] == used
    assert current['settings'] == {'id': 1, 'max_bytes': limit - 1, 'accounting_version': 1}
    report['initial_candidate_accounting'] = current
    read_existing(http, seed)
    a = seed['a']
    image_route = image_path(a['sid'], a['captured']['receipt']['id'])
    report['one_byte_short'] = budget_rejection(http, args, seed, image_route,
                                               upload_body(seed['raw_image'], ALT), 'image_exceeds_limit_by_one_byte')
    http.stop()

    http.start('exact-one-image-slot', limit=limit)
    exact_opened = accounting(args.data)
    report['exact_start_accounting'] = exact_opened
    assert exact_opened['charged_bytes'] == used, exact_opened
    assert exact_opened['settings']['max_bytes'] == limit, exact_opened['settings']
    winner, results = concurrent_one_slot(http, args, seed)
    report['concurrent_requests'] = [{**row, 'request': {key: value for key, value in row['request'].items()
                                                       if key != 'data_base64'}} for row in results]
    report['full_accounting'] = accounting(args.data)
    report['readback_at_exact_limit'] = read_existing(http, seed, winner=winner)
    assert accounting(args.data) == report['full_accounting']
    rejected = []
    for label, path, body in (
        ('new_capture', capture_path(a['sid']), {**a['captured']['request'], 'submission_id': str(uuid4())}),
        ('new_image', image_route, upload_body(seed['raw_image'], ALT)),
        ('new_capture_export', capture_path(a['sid'], a['captured']['receipt']['id']) + '/export',
         {**seed['export_request'], 'submission_id': str(uuid4())}),
        ('new_legacy_feedback', '/v1/sessions/' + a['sid'] + '/feedback',
         {**seed['legacy_request'], 'submission_id': str(uuid4())}),
        ('new_action_transaction', '/v1/sessions/' + a['sid'] + '/feedback-actions',
         {**a['action_request'], 'submission_id': str(uuid4())}),
    ):
        rejected.append(budget_rejection(http, args, seed, path, body, label))
    report['full_rejections'] = rejected
    http.stop()

    http.start('restart-without-admin-flag')
    restarted = accounting(args.data)
    assert restarted == report['full_accounting']
    report['restart_without_flag_persisted_limit'] = True
    assert read_existing(http, seed, winner=winner) == report['readback_at_exact_limit']
    report['restart_rejection'] = budget_rejection(http, args, seed, image_route,
                                                  upload_body(seed['raw_image'], ALT), 'restart_still_full')
    http.stop()

    http.start('lower-limit-below-existing-data', limit=limit - 1)
    lowered = accounting(args.data)
    assert lowered['charged_bytes'] == limit and lowered['settings']['max_bytes'] == limit - 1
    report['over_limit_startup_readback'] = read_existing(http, seed, winner=winner)
    assert report['over_limit_startup_readback'] == report['readback_at_exact_limit']
    report['over_limit_rejection'] = budget_rejection(http, args, seed, image_route,
                                                     upload_body(seed['raw_image'], ALT), 'old_data_above_lowered_limit')
    report['lowered_accounting'] = accounting(args.data)
    assert report['lowered_accounting'] == lowered
    report['original_archives_and_images_unchanged'] = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, default=ROOT)
    parser.add_argument('--api-binary', type=Path, required=True)
    parser.add_argument('--old-api', type=Path, required=True, help='Pinned legacy feedback-materials binary')
    parser.add_argument('--fixture', type=Path, required=True, help='Pinned public synthetic snapshot JSON')
    parser.add_argument('--data', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--reuse-seed-report', type=Path)
    args = parser.parse_args()
    for name in ('repo', 'api_binary', 'old_api', 'fixture', 'data', 'output'):
        setattr(args, name, getattr(args, name).resolve())
    assert args.repo == ROOT and args.data.parent == Path('/tmp') and args.data.name.startswith('fb-')
    assert not args.data.exists() and not args.output.exists()
    assert digest(args.old_api.read_bytes()) == OLD_API_SHA and digest(args.fixture.read_bytes()) == FIXTURE_SHA
    args.output.mkdir(mode=0o700, parents=True)
    report = {'schema': 'feedback-budget-http/v1', 'status': 'running',
              'script_sha256': digest(Path(__file__).read_bytes()), 'command': [sys.executable, *sys.argv],
              'old_api_sha256': OLD_API_SHA, 'api_sha256': digest(args.api_binary.read_bytes()),
              'public_fixture_sha256': FIXTURE_SHA, 'new_CAD_Agent_slicer_model_runs': 0,
              'accounting_scope': 'Actual SQLite TEXT UTF8 bytes/BLOB bytes/INTEGER8 plus1024 perrow; logical payload, not total filesystem/WAL size',
              'not_run': ['old materials matrix', 'unknown accounting fault injection', 'browser', 'full backup restore', 'real user data']}
    http = BudgetHTTP(args)
    legacy_hashes = None
    try:
        if args.reuse_seed_report:
            source_report = args.reuse_seed_report.resolve()
            previous = json.loads(source_report.read_text())
            assert previous['old_api_sha256'] == OLD_API_SHA
            assert previous['cleanup']['API_processes_absent'] and previous['saved_legacy_seed_unchanged']
            assert all(not Path('/proc/' + str(row['pid'])).exists() for row in previous['cleanup']['starts'])
            saved_source = Path(previous['saved_legacy_seed']['path'])
            assert tree_hashes(saved_source) == previous['saved_legacy_seed']['files']
            shutil.copytree(saved_source, args.data)
            seed = previous['seed']
            seed['raw_image'] = png(64, 64, seed=501, metadata=False)
            seed['normalized_image'] = (source_report.parent / 'seed-image-normalized.png').read_bytes()
            seed['image_request'] = upload_body(seed['raw_image'], ALT, seed['image']['request']['submission_id'])
            assert digest(encoded(seed['image_request'])) == seed['image_request_sha256']
            assert digest(seed['normalized_image']) == seed['image']['normalized_sha256']
            assert accounting(args.data) == seed['accounting']
            report['reused_real_old_seed'] = {'report': str(source_report), 'report_sha256': digest(source_report.read_bytes()),
                                             'path': str(saved_source), 'no_repeated_import_or_old_API': True}
        else:
            http.start('legacy-caae-seed', old=True)
            seed = initialize(http, args)
            http.stop()
        report['seed'] = {key: value for key, value in seed.items() if key not in ('raw_image', 'normalized_image', 'image_request')}
        report['seed']['image_request_sha256'] = digest(encoded(seed['image_request']))
        saved = args.output / 'legacy-seed'
        shutil.copytree(args.data, saved)
        legacy_hashes = tree_hashes(saved)
        assert tree_hashes(args.data) == legacy_hashes
        report['saved_legacy_seed'] = {'path': str(saved), 'files': legacy_hashes}
        write(args.output / 'stage-report.json', report)
        verify(http, args, seed, report)
        report['status'] = 'passed'
    except BaseException:
        report.update(status='failed', traceback=traceback.format_exc())
    finally:
        errors = []
        try:
            http.stop()
        except BaseException:
            errors.append(traceback.format_exc())
        if legacy_hashes is not None:
            try:
                assert tree_hashes(args.output / 'legacy-seed') == legacy_hashes
                report['saved_legacy_seed_unchanged'] = True
            except BaseException:
                errors.append(traceback.format_exc())
        report['cleanup'] = {'starts': http.starts, 'exits': http.exits, 'errors': errors,
                             'API_processes_absent': all(not Path('/proc/' + str(row['pid'])).exists() for row in http.starts),
                             'no_Docker_CAD_browser_model_slicer_or_external_network': True}
        if errors or not report['cleanup']['API_processes_absent']:
            report['status'] = 'failed'
        write(args.output / 'http.json', http.requests)
        write(args.output / 'report.json', report)
    print(json.dumps({'status': report['status'], 'report': str(args.output / 'report.json')}))
    return 0 if report['status'] == 'passed' else 1


if __name__ == '__main__':
    raise SystemExit(main())
