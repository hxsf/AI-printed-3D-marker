#!/usr/bin/env python3
"""Reproduce the existing legacy Diff / comparison_section contract boundary.

Only a stopped copy of the fixed public synthetic three-version session is used.
No model, Diff, source commit, or archive is generated or changed. The single
POST is a diagnostic using the stored legacy change_id, explicitly NOT a valid
multipart comparison_id; rejection precedes that ID's semantic comparison.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
SID = 'bb6831b3-9ab9-4bd8-8489-2021bd5cb3dd'
BASE = '1317bc13-f122-4b0e-bea4-edd78e6772b1'
OLD = '63668c2c-c1e8-415f-8b7c-de3f5ffbbed8'
NEW = '29acf4d7-06f3-48e1-bc81-f109b84fafb4'
API_SHA = 'df4c6169cb7faa48f8b4aff1346704f4ee0682c5ee423bcd8e3bfee6f422afb8'


def digest(data):
    return hashlib.sha256(data).hexdigest()


def files(root):
    rows = {}
    for path in sorted(root.rglob('*')):
        assert not path.is_symlink(), path
        if path.is_file():
            rows[str(path.relative_to(root))] = digest(path.read_bytes())
        else:
            assert path.is_dir(), path
    return rows


def archive_state(data):
    with sqlite3.connect(f'file:{data / "state.sqlite3"}?mode=ro&immutable=1', uri=True) as db:
        assert db.execute('SELECT id,state FROM sessions').fetchall() == [(SID, 'idle')]
        assert db.execute("SELECT count(*) FROM attempts WHERE state='running'").fetchone()[0] == 0
        assert db.execute('SELECT id FROM previews ORDER BY id').fetchall() == sorted([(BASE,), (OLD,), (NEW,)])
        # Include actual BLOB hashes, not merely the database's declared digest.
        assets = [[preview, name, declared, digest(content)] for preview, name, declared, content in
                  db.execute('SELECT preview_id,name,sha256,content FROM snapshot_artifacts ORDER BY preview_id,name')]
        commits = db.execute('SELECT preview_id,commit_id FROM preview_source_commits ORDER BY preview_id').fetchall()
        state = {table: db.execute('SELECT * FROM ' + table).fetchall()
                 for table in ('sessions', 'attempts', 'events')}
        return {'assets': assets, 'commits': commits, 'state': state}


def request(url, path, payload=None):
    body = json.dumps(payload).encode() if payload is not None else None
    req = Request(url + path, data=body, headers={'Content-Type': 'application/json'})
    try:
        response = urlopen(req, timeout=15)
    except HTTPError as error:
        response = error
    with response:
        return response.status, json.loads(response.read())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-data', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--api', type=Path, required=True)
    parser.add_argument('--cad-python', type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=False)
    for suffix in ('-wal', '-journal'):
        journal = args.source_data / ('state.sqlite3' + suffix)
        assert not journal.exists() or journal.stat().st_size == 0, journal
    assert digest(args.api.read_bytes()) == API_SHA
    original = files(args.source_data)
    before = archive_state(args.source_data)
    owned = args.output / 'data'
    shutil.copytree(args.source_data, owned)
    assert files(owned) == original
    command = [str(args.api), '--data-dir', str(owned), '--bind', '127.0.0.1:0',
               '--cad-python', str(args.cad_python)]
    env = {'PATH': '/usr/local/bin:/usr/bin:/bin', 'LANG': 'C.UTF-8',
           'PYTHONDONTWRITEBYTECODE': '1', 'OMP_NUM_THREADS': '1', 'OPENBLAS_NUM_THREADS': '1'}
    report = {'schema': 'legacy-diff-section-boundary/v1', 'status': 'running',
              'base_commit': 'cdf6d496e7fee32ee209c883c8099f55a37b37d3',
              'script_sha256': digest(Path(__file__).read_bytes()), 'api_sha256': API_SHA,
              'command': command, 'environment': env, 'source_data': str(args.source_data),
              'source_files_before': original, 'before': before,
              'new_models': 0, 'new_previews': 0, 'browser_run_this_round': False,
              'region_section_success': False, 'managed_agent_configured': False}
    process = None
    try:
        with (args.output / 'api.log').open('w') as log:
            process = subprocess.Popen(command, cwd=ROOT, env=env, stdout=log, stderr=log)
        report['api_pid'] = process.pid
        deadline = time.monotonic() + 30
        while True:
            assert process.poll() is None, (args.output / 'api.log').read_text()
            urls = [line.removeprefix('LISTENING ') for line in (args.output / 'api.log').read_text().splitlines()
                    if line.startswith('LISTENING ')]
            if urls:
                url = urls[0]
                break
            assert time.monotonic() < deadline, 'API startup timeout'
            time.sleep(0.05)
        status, candidate = request(url, '/v1/previews/' + NEW)
        assert status == 200 and candidate['base_preview_id'] == BASE
        paths = [asset['name'] for asset in candidate['snapshot']['artifacts']]
        assert 'diff/diff.json' in paths and 'comparison/parts.json' not in paths
        status, diff = request(url, f'/v1/previews/{NEW}/artifacts/diff/diff.json')
        assert status == 200 and diff['schema'] == 'cad-geometric-diff/v1'
        assert 'comparison_id' not in diff
        change, = diff['changes']
        assert change['change_id'] == 'solid-difference-1' and change['part_id'] == 'square-washer'
        payload = {'operation': 'comparison_section', 'comparison_id': change['change_id'],
                   'part_id': change['part_id'], 'side': 'removed',
                   'section_id': 'legacy-region-boundary-z2', 'revision': 0,
                   'origin_mm': [0, 0, 2], 'normal': [0, 0, 1]}
        endpoint = f'/v1/previews/{NEW}/cad-review'
        status, response = request(url, endpoint, payload)
        report.update(candidate=candidate, diff=diff, request={'path': endpoint, 'body': payload},
                      response={'status': status, 'body': response},
                      diagnostic_id='Stored legacy change_id; not asserted to be a supported comparison_id')
        assert status == 422 and response['error'] == {
            'code': 'bad_input', 'message': 'Comparison references an unavailable archived artifact'}
        assert response['section_id'] == payload['section_id'] and response['revision'] == 0
        report['status'] = 'confirmed_contract_boundary_not_region_section_success'
    finally:
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        report['api_exit_code'] = None if process is None else process.returncode
        report['all_test_services_stopped'] = process is None or process.poll() is not None
        report['source_files_after'] = files(args.source_data)
        report['after'] = archive_state(owned)
        report['original_data_bytes_unchanged'] = original == report['source_files_after']
        report['archives_commits_and_state_unchanged'] = before == report['after']
        (args.output / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    assert report['original_data_bytes_unchanged'] and report['archives_commits_and_state_unchanged']
    print(json.dumps({key: report[key] for key in ('status', 'api_exit_code', 'original_data_bytes_unchanged',
                                                'archives_commits_and_state_unchanged', 'all_test_services_stopped')}))


if __name__ == '__main__':
    main()
