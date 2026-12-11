#!/usr/bin/env python3
"""Query the existing parameter Diff region through the real HTTP CAD worker.

Reads only a stopped copy of the fixed public synthetic three-version session.
No Agent, model build, boolean difference, archive import or archive rewrite.
"""
import argparse
import base64
import hashlib
import importlib.metadata
import json
import math
from pathlib import Path
import shutil
import sqlite3
import subprocess
import time
import traceback

import cadquery as cq
from OCP.BRepAdaptor import BRepAdaptor_Curve
from legacy_diff_section_boundary_http import BASE, NEW, OLD, SID, archive_state, files, request

ROOT = Path(__file__).resolve().parents[1]


def sha(data):
    return hashlib.sha256(data).hexdigest()


def database_tables(data):
    result = {}
    with sqlite3.connect(f'file:{data / "state.sqlite3"}?mode=ro&immutable=1', uri=True) as db:
        for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"):
            assert name.replace('_', '').isalnum()
            rows = [[{'bytes': len(value), 'sha256': sha(value)} if isinstance(value, bytes) else value
                     for value in row] for row in db.execute('SELECT * FROM "' + name + '"')]
            rows.sort(key=lambda row: json.dumps(row, sort_keys=True))
            result[name] = {'rows': len(rows), 'sha256': sha(json.dumps(rows, sort_keys=True).encode())}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-data', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--api', type=Path, required=True)
    parser.add_argument('--cad-python', type=Path, required=True)
    args = parser.parse_args()
    for name in ('source_data', 'output', 'api', 'cad_python'):
        setattr(args, name, getattr(args, name).resolve())
    assert args.source_data.is_dir()
    assert not args.output.is_relative_to(args.source_data) and not args.source_data.is_relative_to(args.output), (
        'Source and output must be separate directories', args.source_data, args.output)
    args.output.mkdir(parents=True, exist_ok=False)
    for suffix in ('-wal', '-journal'):
        journal = args.source_data / ('state.sqlite3' + suffix)
        assert not journal.exists() or journal.stat().st_size == 0, journal
    archive_state(args.source_data)
    original_files = files(args.source_data)
    tables = database_tables(args.source_data)
    owned = args.output / 'data'
    shutil.copytree(args.source_data, owned)
    assert files(owned) == original_files
    command = [str(args.api), '--data-dir', str(owned), '--bind', '127.0.0.1:0',
               '--cad-python', str(args.cad_python)]
    env = {'PATH': '/usr/local/bin:/usr/bin:/bin', 'LANG': 'C.UTF-8', 'PYTHONDONTWRITEBYTECODE': '1',
           'OMP_NUM_THREADS': '1', 'OPENBLAS_NUM_THREADS': '1'}
    report = {'schema': 'legacy-diff-region-section-http/v1', 'status': 'running',
              'implementation_base': '47e5f019bf00bd066384ede618076d3545a7bf9d',
              'script_sha256': sha(Path(__file__).read_bytes()), 'api_sha256': sha(args.api.read_bytes()),
              'worker_source_sha256': sha((ROOT / 'cad_samples/review/comparison.py').read_bytes()),
              'command': command, 'environment': env, 'source_data': str(args.source_data),
              'source_files_before': original_files, 'tables_before': tables,
              'cadquery': cq.__version__, 'cadquery_ocp': importlib.metadata.version('cadquery-ocp'),
              'browser_run': False, 'agent_started': False, 'model_builds': 0, 'boolean_computations': 0}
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
        status, parent = request(url, '/v1/previews/' + BASE)
        assert status == 200
        status, diff = request(url, f'/v1/previews/{NEW}/artifacts/diff/diff.json')
        assert status == 200 and diff['schema'] == 'cad-geometric-diff/v1'
        report_entry, = (row for row in candidate['snapshot']['artifacts'] if row['name'] == 'diff/diff.json')
        change, = diff['changes']
        region = change['regions']['removed']
        identifier = f"legacy-diff:{report_entry['sha256']}:solid-difference-1"
        binding = {'comparison_id': identifier, 'part_id': 'square-washer', 'side': 'removed',
                   'report_sha256': report_entry['sha256'],
                   'region_sha256': diff['artifacts'][region['brep']]['sha256'],
                   'before': parent['cad_identity'], 'after': candidate['cad_identity']}
        payload = {'operation': 'comparison_section', 'comparison_id': identifier,
                   'part_id': 'square-washer', 'side': 'removed', 'section_id': 'archived-region-z2',
                   'revision': 0, 'origin_mm': [0, 0, 2], 'normal': [0, 0, 1]}
        endpoint = f'/v1/previews/{NEW}/cad-review'
        status, response = request(url, endpoint, payload)
        report.update(candidate=candidate, diff=diff, expected_binding=binding,
                      positive={'path': endpoint, 'request': payload, 'status': status, 'response': response})
        assert status == 200, response
        section = response['result']
        assert response['preview_id'] == NEW and section['identity'] == candidate['cad_identity']
        assert section['comparison'] == binding and section['section_id'] == payload['section_id']
        assert section['revision'] == 0 and section['status'] == 'intersected'
        assert section['plane']['origin'] == [0, 0, 2] and section['plane']['normal'] == [0, 0, 1]
        assert section['method'] == 'OpenCascade BRepAlgoAPI_Section on archived comparison region BREP'
        assert section['coincident_faces'] == [] and len(section['edges']) == 2
        assert all(edge['geometry_type'] == 'CIRCLE' for edge in section['edges'])
        radii = sorted(edge['radius_mm'] for edge in section['edges'])
        assert all(math.isclose(a, b, abs_tol=1e-9) for a, b in zip(radii, [2, 2.4]))
        assert all(all(math.isclose(a, b, abs_tol=1e-9) for a, b in zip(edge['centre_mm'], [0, 0, 2]))
                   for edge in section['edges'])
        raw = base64.b64decode(section['brep']['data_base64'], validate=True)
        assert sha(raw) == section['brep']['sha256'] and len(raw) == section['brep']['byte_length']
        brep = args.output / 'region-z2-section.brep'
        brep.write_bytes(raw)
        shape = cq.Shape.importBrep(str(brep))
        actual = sorted(BRepAdaptor_Curve(edge.wrapped).Circle().Radius() for edge in shape.Edges())
        assert len(actual) == 2 and all(math.isclose(a, b, abs_tol=1e-9) for a, b in zip(actual, radii))
        report['exact_brep_readback'] = {'radii_mm': actual, 'sha256': sha(raw), 'edge_count': len(shape.Edges())}
        negative = []
        for label, preview, changes in [
            ('wrong-report-digest', NEW, {'comparison_id': 'legacy-diff:' + '0' * 64 + ':solid-difference-1'}),
            ('wrong-change', NEW, {'comparison_id': identifier.replace('solid-difference-1', 'solid-difference-2')}),
            ('wrong-part', NEW, {'part_id': 'not-this-part'}),
            ('empty-side', NEW, {'side': 'added'}),
            ('invalid-side', NEW, {'side': 'outside'}),
            ('root-cannot-borrow-candidate-diff', BASE, {}),
            ('old-candidate-without-diff', OLD, {}),
        ]:
            body = {**payload, **changes}
            path = f'/v1/previews/{preview}/cad-review'
            status, error = request(url, path, body)
            negative.append({'label': label, 'path': path, 'request': body, 'status': status, 'response': error})
            report['rejections'] = negative
            assert status == 422 and error['error']['code'] == 'bad_input', (label, status, error)
            assert error['section_id'] == payload['section_id'] and error['revision'] == 0
        report['queries_verified'] = True
    except BaseException:
        report['failure'] = traceback.format_exc()
        raise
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
        report['tables_after'] = database_tables(owned)
        report['original_data_bytes_unchanged'] = original_files == report['source_files_after']
        report['all_eighteen_tables_unchanged'] = len(tables) == 18 and tables == report['tables_after']
        report['status'] = ('passed_exact_archived_region_z2_and_seven_binding_rejections'
                            if report.get('queries_verified') and report['api_exit_code'] == 0
                            and report['all_test_services_stopped'] and report['original_data_bytes_unchanged']
                            and report['all_eighteen_tables_unchanged'] else 'failed')
        (args.output / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    assert report['status'] == 'passed_exact_archived_region_z2_and_seven_binding_rejections'
    print(json.dumps({key: report[key] for key in ('status', 'exact_brep_readback', 'api_exit_code',
                                                'original_data_bytes_unchanged', 'all_eighteen_tables_unchanged')}))


if __name__ == '__main__':
    main()
