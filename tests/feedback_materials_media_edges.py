#!/usr/bin/env python3
"""Three rejected image-boundary requests against our stopped synthetic store."""
import argparse
import base64
import json
from pathlib import Path
import sqlite3
import sys
import traceback
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tests'))
from feedback_capture_http import CaptureHTTP, capture_path
from feedback_snapshot_http import digest, write
from feedback_materials_http import db_counts, image_path

SEED_SHA = '73a687850902788d6e28f380920149ee2ded70b54546ae18fcb74b2177394d88'


def existing_exports(http, seed):
    records = [seed['prepared']['old_export'], *seed['verification']['exports']]
    result = []
    for record in records:
        receipt = record['receipt']
        current = http.get(f"/v1/sessions/{receipt['session_id']}/feedback/{receipt['id']}")
        assert current == receipt
        raw, _ = http.request('GET', receipt['archive']['download_url'], raw=True)
        assert digest(raw) == record['sha256']
        result.append({'id': receipt['id'], 'sha256': digest(raw), 'byte_length': len(raw)})
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--repo', type=Path, default=ROOT)
    parser.add_argument('--api-binary', type=Path, default=ROOT / 'target/release/marker-api')
    parser.add_argument('--data', type=Path, required=True, help='Stopped synthetic store matching the pinned seed report')
    parser.add_argument('--seed-report', type=Path, required=True)
    parser.add_argument('--seed-script', type=Path, required=True, help='Original materials test source matching the pinned report')
    args = parser.parse_args()
    for name in ('repo', 'api_binary', 'data', 'seed_report', 'seed_script', 'output'):
        setattr(args, name, getattr(args, name).resolve())
    assert not args.output.exists()
    args.output.mkdir(parents=True)
    raw = args.seed_report.read_bytes()
    assert digest(raw) == SEED_SHA
    seed = json.loads(raw)
    assert seed['status'] == 'passed' and seed['cleanup']['API_processes_absent']
    assert all(not Path('/proc/' + str(row['pid'])).exists() for row in seed['cleanup']['starts'])
    assert digest(args.api_binary.read_bytes()) == seed['api_sha256']
    original_script = args.seed_script.read_bytes()
    assert digest(original_script) == seed['script_sha256']
    receipt = seed['prepared']['same_session_other_capture']
    sid, cid = receipt['session_id'], receipt['id']
    report = {'schema': 'feedback-material-media-edges/v1', 'status': 'running',
              'script_sha256': digest(Path(__file__).read_bytes()), 'source_report_sha256': SEED_SHA,
              'api_sha256': seed['api_sha256'], 'data': str(args.data), 'session_id': sid, 'capture_id': cid,
              'scope': 'Only three rejected requests; no successful upload or full regression rerun',
              'requests': []}
    http = CaptureHTTP(args)
    try:
        http.start('media-edges')
        with sqlite3.connect((args.data / 'state.sqlite3').as_uri() + '?mode=ro', uri=True) as db:
            assert db.execute('SELECT count(*) FROM feedback_images WHERE capture_id=?', [cid]).fetchone()[0] == 0
        initial = db_counts(args.data)
        state = http.state(sid)
        assert http.get(capture_path(sid, cid)) == receipt
        old = existing_exports(http, seed)
        for label, content, status in (
            ('PNG_magic_only_not_decodable', base64.b64encode(b'\x89PNG\r\n\x1a\nPUBLIC_INVALID_PNG').decode(), 422),
            ('JPEG_magic_only_not_decodable', base64.b64encode(b'\xff\xd8\xff\xe0\x00\x02PUBLIC_INVALID_JPEG').decode(), 422),
            ('HTTP_JSON_over_3MiB', 'A' * (3 * 1024 * 1024), 413),
        ):
            response = http.post(image_path(sid, cid), {
                'submission_id': str(uuid4()), 'alt': 'Public synthetic rejected boundary: ' + label,
                'data_base64': content}, expected=status)
            request_record = http.requests[-1]
            if status == 422:
                assert response['error']['code'] == 'bad_input'
                assert 'cannot be decoded' in response['error']['message']
            assert db_counts(args.data) == initial
            assert http.state(sid) == state
            assert http.get(capture_path(sid, cid)) == receipt
            report['requests'].append({'label': label, 'status': status, 'response': response,
                                       'http': request_record})
        assert existing_exports(http, seed) == old
        assert digest(args.seed_report.read_bytes()) == SEED_SHA
        assert args.seed_script.read_bytes() == original_script
        report.update(status='passed', previous_export_hashes=old, feedback_rows_unchanged=True,
                      capture_and_session_unchanged=True, original_report_and_script_unchanged=True)
    except BaseException:
        report.update(status='failed', traceback=traceback.format_exc())
    finally:
        errors = []
        try:
            http.stop()
        except BaseException:
            errors.append(traceback.format_exc())
        report['cleanup'] = {'starts': http.starts, 'exits': http.exits, 'errors': errors,
                             'API_processes_absent': all(not Path('/proc/' + str(row['pid'])).exists() for row in http.starts)}
        if errors or not report['cleanup']['API_processes_absent']:
            report['status'] = 'failed'
        write(args.output / 'http.json', http.requests)
        write(args.output / 'report.json', report)
    print(json.dumps({'status': report['status'], 'report': str(args.output / 'report.json')}))
    return 0 if report['status'] == 'passed' else 1


if __name__ == '__main__':
    raise SystemExit(main())
