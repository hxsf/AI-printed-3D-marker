#!/usr/bin/env python3
"""Explicit unexported-feedback discard, using a fresh synthetic HTTP store.

The frozen pre-discard API creates protected legacy captures and an export.
The candidate upgrades that same owned store, deletes only new opted-in drafts,
reclaims their logical feedback budget, and serializes one export/discard race.
No CAD, Agent, browser, slicer, model, credentials or external network is used.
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
from uuid import uuid4

from feedback_budget_http import accounting as legacy_accounting, ConcurrentClient
from feedback_capture_http import CaptureHTTP, capture, capture_path, export_body
from feedback_materials_http import initialize_old, image_path, read_package, upload_body, uploaded_image
from feedback_snapshot_http import digest, encoded, png, tree_hashes, write

ROOT = Path(__file__).resolve().parents[1]
BASELINE_SHA = '23345549691dd49e8274cc385b5bce314bfcaaa33967acec567fd76283c3abb3'
POLICY = 'explicit_unexported/v1'
DISCARDS = 'feedback_capture_discards'


def accounting(data):
    """Extend the old independent accounting helper only for this new table."""
    result = legacy_accounting(data)
    with closing(sqlite3.connect((data / 'state.sqlite3').as_uri() + '?mode=ro', uri=True)) as db:
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", [DISCARDS]).fetchone()
        if exists:
            columns = [row[1] for row in db.execute('PRAGMA table_info(' + DISCARDS + ')')]
            assert columns == ['id', 'session_id', 'submission_id', 'request_sha256'], columns
            rows = []
            for row in db.execute('SELECT * FROM ' + DISCARDS + ' ORDER BY rowid'):
                assert all(isinstance(value, str) for value in row)
                rows.append({'charged_bytes': 1024 + sum(len(value.encode()) for value in row),
                             'values': dict(zip(columns, row))})
            total = sum(row['charged_bytes'] for row in rows)
            result['tables'][DISCARDS] = {'count': len(rows), 'charged_bytes': total,
                'rows': rows, 'rows_sha256': digest(encoded(rows))}
            result['charged_bytes'] += total
            overlaps = db.execute('SELECT count(*) FROM feedback_captures c JOIN feedback_capture_discards d ON c.id=d.id').fetchone()[0]
            assert overlaps == 0
            result['discard_live_overlap'] = overlaps
    return result


class DiscardHTTP(CaptureHTTP):
    def start(self, label, *, baseline=False, limit=None):
        assert self.process is None
        self.log = (self.args.output / (label + '-api.log')).open('w')
        command = [str(self.args.baseline_binary if baseline else self.args.api_binary),
                   '--data-dir', str(self.args.data), '--bind', '127.0.0.1:0']
        if limit is not None:
            command.extend(['--feedback-storage-bytes', str(limit)])
        self.process = subprocess.Popen(command, cwd=ROOT, env=self.env, stdin=subprocess.DEVNULL,
                                        stdout=subprocess.PIPE, stderr=self.log, text=True)
        self.starts.append({'label': label, 'pid': self.process.pid, 'command': command,
                            'environment_allowlist': dict(self.env), 'baseline': baseline, 'limit': limit})
        with selectors.DefaultSelector() as selector:
            selector.register(self.process.stdout, selectors.EVENT_READ)
            assert selector.select(20), 'API startup timeout'
            line = self.process.stdout.readline().strip()
        assert line.startswith('LISTENING http://127.0.0.1:'), line
        self.url = line.removeprefix('LISTENING ')


def discard_path(sid, cid):
    return capture_path(sid, cid) + '/discard'


def error_request(http, method, path, body, status, code):
    result = http.request(method, path, body, expected=status)
    assert result['error']['code'] == code, result
    return {'method': method, 'path': path, 'status': status, 'response': result}


def new_capture(http, seed):
    result = capture(http, seed['session_id'], {**seed['same_capture']['request'], 'submission_id': str(uuid4())})
    assert result['receipt']['manifest']['discard_policy'] == POLICY
    return result


def read_old(http, seed):
    sid = seed['session_id']
    assert http.get(capture_path(sid, seed['captured']['receipt']['id'])) == seed['captured']['receipt']
    assert http.get(capture_path(sid, seed['same_capture']['receipt']['id'])) == seed['same_capture']['receipt']
    assert http.get(capture_path(seed['foreign_sid'], seed['foreign_capture']['receipt']['id'])) == seed['foreign_capture']['receipt']
    receipt = seed['old_receipt']
    assert http.get(f"/v1/sessions/{sid}/feedback/{receipt['id']}") == receipt
    assert http.post(capture_path(sid, seed['captured']['receipt']['id']) + '/export', seed['old_request'], expected=200) == receipt
    raw, _ = http.request('GET', receipt['archive']['download_url'], raw=True)
    assert digest(raw) == seed['old_package']['sha256']
    return {'old_export_id': receipt['id'], 'old_bundle_sha256': digest(raw), 'protected_captures_unchanged': True}


def exact_discard(before, after, captured, image_id=None):
    cid = captured['receipt']['id']
    assert before['schema'] == after['schema'] == 13
    assert before['settings'] == after['settings']
    assert before['feedback_actions_sequence'] == after['feedback_actions_sequence']
    removed, removed_bytes = {}, 0
    for name, table in before['tables'].items():
        if name == DISCARDS:
            continue
        key = 'id' if name == 'feedback_captures' else 'capture_id'
        matching = [row for row in table['rows'] if name in ('feedback_captures', 'feedback_capture_files', 'feedback_images')
                    and row['values'][key] == cid]
        kept = [row for row in table['rows'] if row not in matching]
        assert after['tables'][name]['rows'] == kept, name
        if matching:
            removed[name] = matching
            removed_bytes += sum(row['charged_bytes'] for row in matching)
    assert len(removed['feedback_captures']) == 1 and len(removed['feedback_capture_files']) == 5
    images = removed.get('feedback_images', [])
    assert len(images) == (1 if image_id else 0)
    if image_id:
        assert images[0]['values']['id'] == image_id
    old_tombs = before['tables'][DISCARDS]['rows']
    tombs = after['tables'][DISCARDS]['rows']
    assert len(tombs) == len(old_tombs) + 1
    assert all(row in tombs for row in old_tombs)
    tomb = next(row for row in tombs if row not in old_tombs)
    original = removed['feedback_captures'][0]['values']
    assert tomb['values'] == {key: original[key] for key in ('id', 'session_id', 'submission_id', 'request_sha256')}
    reclaimed = removed_bytes - tomb['charged_bytes']
    assert reclaimed > 0 and before['charged_bytes'] - after['charged_bytes'] == reclaimed
    return {'capture_id': cid, 'removed_rows': {key: len(value) for key, value in removed.items()},
            'removed_charged_bytes': removed_bytes, 'retained_tombstone': tomb,
            'net_reclaimed_bytes': reclaimed, 'all_unrelated_rows_unchanged': True}


def no_resurrection(http, seed, captured, image):
    sid, cid = seed['session_id'], captured['receipt']['id']
    before = accounting(http.args.data)
    image_request = upload_body(png(8, 8, seed=611, metadata=False), '公开小图',
                                image['request']['submission_id'] if image else None)
    cases = [
        ('GET', capture_path(sid, cid), None, 410, 'feedback_capture_discarded'),
        ('POST', capture_path(sid, cid) + '/export', export_body(), 410, 'feedback_capture_discarded'),
        ('POST', image_path(sid, cid), image_request, 410, 'feedback_capture_discarded'),
        ('POST', capture_path(sid), captured['request'], 410, 'feedback_capture_discarded'),
        ('POST', capture_path(sid), {**captured['request'], 'event_id': seed['synthetic_operation']['event']['id'] - 1}, 409, 'feedback_capture_conflict'),
    ]
    if image:
        cases.append(('GET', image['receipt']['download_url'], None, 410, 'feedback_capture_discarded'))
    results = [error_request(http, *case) for case in cases]
    assert http.post(discard_path(sid, cid), {}, expected=200) == {'id': cid, 'session_id': sid, 'status': 'discarded'}
    assert accounting(http.args.data) == before
    return results


def race(http, seed, captured, output):
    sid, cid = seed['session_id'], captured['receipt']['id']
    before = accounting(http.args.data)
    barrier = threading.Barrier(3)
    export_request = export_body()

    def worker(kind):
        client = ConcurrentClient(http.url)
        path = capture_path(sid, cid) + '/' + kind
        body = export_request if kind == 'export' else {}
        barrier.wait(timeout=10)
        started = time.monotonic_ns()
        result = client.post(path, body, expected=(200, 201, 409, 410))
        return {'kind': kind, 'status': client.requests[-1]['status'], 'body': result,
                'start_ns': started, 'end_ns': time.monotonic_ns(), 'HTTP': client.requests}
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(worker, kind) for kind in ('export', 'discard')]
        barrier.wait(timeout=10)
        results = [future.result(timeout=40) for future in futures]
    assert max(row['start_ns'] for row in results) < min(row['end_ns'] for row in results)
    for row in results:
        http.requests.extend(row['HTTP'])
    exported = next(row for row in results if row['kind'] == 'export')
    discarded = next(row for row in results if row['kind'] == 'discard')
    after = accounting(http.args.data)
    if exported['status'] == 201:
        assert discarded['status'] == 409 and discarded['body']['error']['code'] == 'feedback_capture_exported'
        assert http.get(capture_path(sid, cid)) == captured['receipt']
        package, _ = read_package(http, exported['body'], output / 'race-export')
        assert after['tables']['feedback_snapshots']['count'] == before['tables']['feedback_snapshots']['count'] + 1
        for name in before['tables']:
            if name != 'feedback_snapshots':
                assert after['tables'][name] == before['tables'][name]
        outcome = {'winner': 'export', 'package': package}
    else:
        assert exported['status'] == 410 and exported['body']['error']['code'] == 'feedback_capture_discarded'
        assert discarded['status'] == 200 and discarded['body'] == {'id': cid, 'session_id': sid, 'status': 'discarded'}
        outcome = {'winner': 'discard', 'exact_deletion': exact_discard(before, after, captured)}
    return {'capture': captured, 'requests': results, 'export_request': export_request, **outcome}


def verify(http, args, report, seed):
    sid = seed['session_id']
    business = {key: http.state(value) for key, value in [('A', sid), ('B', seed['foreign_sid'])]}
    report['legacy_readback_after_upgrade'] = read_old(http, seed)
    assert accounting(args.data)['schema'] == 13
    assert all('discard_policy' not in capture_['receipt']['manifest'] for capture_ in
               (seed['captured'], seed['same_capture'], seed['foreign_capture']))
    protection_before = accounting(args.data)
    report['legacy_protection'] = [
        error_request(http, 'POST', discard_path(sid, seed['captured']['receipt']['id']), {}, 409, 'feedback_capture_legacy'),
        error_request(http, 'POST', discard_path(sid, seed['same_capture']['receipt']['id']), {}, 409, 'feedback_capture_legacy')]
    assert accounting(args.data) == protection_before
    target = new_capture(http, seed)
    image, normalized = uploaded_image(http, sid, target, png(8, 8, seed=611, metadata=False),
                                      '公开小图', (8, 8), 'target')
    cid = target['receipt']['id']
    guarded = accounting(args.data)
    report['foreign_unknown'] = [
        error_request(http, 'POST', discard_path(seed['foreign_sid'], cid), {}, 404, 'not_found'),
        error_request(http, 'POST', discard_path(sid, str(uuid4())), {}, 404, 'not_found')]
    assert accounting(args.data) == guarded
    raced = race(http, seed, new_capture(http, seed), args.output)
    report['race'] = raced
    if raced['winner'] == 'export':
        exported_capture = raced['capture']
        protected_package = raced['package']
    else:
        # The single race may validly pick discard. Cover exported protection
        # deterministically without repeating the race or an old matrix.
        exported_capture = new_capture(http, seed)
        exported = http.post(capture_path(sid, exported_capture['receipt']['id']) + '/export', export_body())
        protected_package, _ = read_package(http, exported, args.output / 'new-protected-export')
    exported_before = accounting(args.data)
    protection = error_request(http, 'POST', discard_path(sid, exported_capture['receipt']['id']), {}, 409, 'feedback_capture_exported')
    assert accounting(args.data) == exported_before
    report['new_export_protection'] = {'capture': exported_capture, 'package': protected_package,
                                     'rejection': protection, 'race_result_reused': raced['winner'] == 'export'}
    full = accounting(args.data)
    limit = full['charged_bytes']
    http.stop()
    http.start('exact-current-usage-limit', limit=limit)
    full = accounting(args.data)
    assert full['charged_bytes'] == full['settings']['max_bytes'] == limit
    # A new explicit upload to the retained other-session capture demonstrates
    # budget reuse after first proving that discard itself leaves it untouched.
    upload_path = image_path(seed['foreign_sid'], seed['foreign_capture']['receipt']['id'])
    later_upload = upload_body(png(8, 8, seed=612, metadata=False), '预算回收后的明确新增图片')
    report['full_rejection'] = error_request(http, 'POST', upload_path, later_upload, 507, 'feedback_storage_full')
    assert accounting(args.data) == full
    receipt = http.post(discard_path(sid, cid), {}, expected=200)
    assert receipt == {'id': cid, 'session_id': sid, 'status': 'discarded'}
    after = accounting(args.data)
    report['target'] = {'capture': target, 'image': image, 'discard': receipt,
                        'normalized_image_sha256': digest(normalized),
                        'accounting_before': full, 'accounting_after': after,
                        'exact_deletion': exact_discard(full, after, target, image['receipt']['id'])}
    assert {key: http.state(value) for key, value in [('A', sid), ('B', seed['foreign_sid'])]} == business
    report['no_resurrection'] = no_resurrection(http, seed, target, image)
    report['legacy_readback_after_discard'] = read_old(http, seed)
    admitted = http.post(upload_path, later_upload)
    raw, _ = http.request('GET', admitted['download_url'], raw=True)
    assert digest(raw) == admitted['sha256'] and len(raw) == admitted['byte_length']
    recovered = accounting(args.data)
    assert recovered['charged_bytes'] <= limit
    assert recovered['tables']['feedback_images']['count'] == after['tables']['feedback_images']['count'] + 1
    for name in after['tables']:
        if name != 'feedback_images':
            assert recovered['tables'][name] == after['tables'][name]
    report['budget_reused'] = {'request_sha256': digest(encoded(later_upload)), 'receipt': admitted,
                              'accounting': recovered, 'same_request_507_then_201': True}
    http.stop()
    http.start('normal-restart-limit-omitted')
    assert accounting(args.data) == recovered
    report['restart_readback'] = read_old(http, seed)
    report['restart_no_resurrection'] = no_resurrection(http, seed, target, image)
    assert http.post(upload_path, later_upload, expected=200) == admitted
    assert http.get(capture_path(seed['foreign_sid'], seed['foreign_capture']['receipt']['id'])) == seed['foreign_capture']['receipt']
    raw, _ = http.request('GET', protected_package['receipt']['archive']['download_url'], raw=True)
    assert digest(raw) == protected_package['sha256']
    error_request(http, 'POST', discard_path(sid, exported_capture['receipt']['id']), {}, 409, 'feedback_capture_exported')
    if raced['winner'] == 'discard':
        assert http.post(discard_path(sid, raced['capture']['receipt']['id']), {}, expected=200)['status'] == 'discarded'
    assert accounting(args.data) == recovered
    assert {key: http.state(value) for key, value in [('A', sid), ('B', seed['foreign_sid'])]} == business
    report['business_unchanged'] = True
    report['final_accounting'] = recovered


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--api-binary', type=Path, default=ROOT / 'target/release/marker-api')
    parser.add_argument('--baseline-binary', type=Path, required=True, help='Pinned legacy message-response-recovery binary')
    parser.add_argument('--data', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    args.repo = ROOT
    for name in ('api_binary', 'baseline_binary', 'data', 'output'):
        setattr(args, name, getattr(args, name).resolve())
    assert args.data.parent == Path('/tmp') and args.data.name.startswith('fdd-')
    assert not args.data.exists() and not args.output.exists()
    assert digest(args.baseline_binary.read_bytes()) == BASELINE_SHA
    args.output.mkdir(mode=0o700, parents=True)
    report = {'schema': 'feedback-discard-http/v1', 'status': 'running',
              'script_sha256': digest(Path(__file__).read_bytes()), 'command': [sys.executable, *sys.argv],
              'baseline_API_sha256': BASELINE_SHA, 'candidate_API_sha256': digest(args.api_binary.read_bytes()),
              'data': str(args.data), 'new_CAD_Agent_browser_slicer_model_runs': 0,
              'scope': 'Synthetic manual failed HTTP attempts only, no geometry; protected legacy captures upgraded12→13; one concurrent export/discard race.'}
    http = DiscardHTTP(args)
    seed_files = None
    try:
        http.start('baseline-4c87', baseline=True)
        seed = initialize_old(http, args)
        report['baseline'] = seed
        assert accounting(args.data)['schema'] == 12
        assert DISCARDS not in accounting(args.data)['tables']
        http.stop()
        shutil.copytree(args.data, args.output / 'baseline-seed')
        seed_files = tree_hashes(args.output / 'baseline-seed')
        report['saved_baseline_seed'] = seed_files
        write(args.output / 'stage-report.json', report)
        http.start('candidate-schema13')
        verify(http, args, report, seed)
        report['status'] = 'passed'
    except BaseException:
        report.update(status='failed', error=traceback.format_exc())
    finally:
        errors = []
        try:
            http.stop()
        except BaseException:
            errors.append(traceback.format_exc())
        if seed_files is not None:
            try:
                assert tree_hashes(args.output / 'baseline-seed') == seed_files
            except BaseException:
                errors.append(traceback.format_exc())
        report['cleanup'] = {'starts': http.starts, 'exits': http.exits, 'errors': errors,
                            'API_PIDs_absent': all(not Path('/proc/' + str(row['pid'])).exists() for row in http.starts)}
        if errors or not report['cleanup']['API_PIDs_absent']:
            report['status'] = 'failed'
        write(args.output / 'http.json', http.requests)
        write(args.output / 'report.json', report)
    print(json.dumps({'status': report['status'], 'report': str(args.output / 'report.json'), 'error': report.get('error')}), flush=True)
    return 0 if report['status'] == 'passed' else 1


if __name__ == '__main__':
    raise SystemExit(main())
