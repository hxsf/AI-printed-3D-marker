#!/usr/bin/env python3
"""Two real public-fixture slices, then export the earlier plate capture.

The old public #88 API store is copied intact. Root-produced public CAD bundles
are imported through the normal preview HTTP contract (not a managed Agent).
Only the two new approvals are sliced; the original archived slice is never
resubmitted. No model, browser, printer, download or CAD build is performed here.
"""
import argparse
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import re
import selectors
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
import traceback
from uuid import uuid4
import xml.etree.ElementTree as ET
import zipfile

from feedback_capture_http import CaptureHTTP, capture, capture_body, capture_path, check_frozen, read_package
from feedback_snapshot_http import action, archive_hashes, digest, finish, ordinary_message, start_attempt, tree_hashes, write

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from slicer.bambu_job import CORE, stl_mesh

SOURCE_REPORT_SHA = '097b0888afe6974e4eb13bb2157443a31cc64beb12f1af38ddbfce2497d9be39'
OLD_SLICE = '779f4c7d-d7ef-4f26-8689-cf5af09adda1'
OLD_RECEIPT = 'b4a67bd2d6d4aeb209966e90fdf20aaeeb42c9f8796b02f2a6a0912946303263'
IMAGE = 'sha256:e0eac451b194f59aba92e10a3310a78d869e5926138325e59a3e5d4b3fc5fc1d'
WRAPPER_SHA = 'b8042eebe2286158a190547f341f86d4dfd3e4f845535013624dd2257114932f'
SAFE_ENV = {'PATH': '/usr/local/bin:/usr/bin:/bin', 'HOME': '/tmp', 'LANG': 'C.UTF-8', 'LC_ALL': 'C.UTF-8'}
DOCKER = ['docker', '--host=unix:///var/run/docker.sock']
PLAN_A = {'plates': [{'center_mm': [100, 110], 'orientation': 'upright'},
                     {'center_mm': [104, 130], 'orientation': 'upright'}], 'enable_support': True}
PLAN_B = {'plates': [{'center_mm': [100, 110], 'orientation': 'upright'}], 'enable_support': True}


def docker(*arguments):
    return subprocess.run([*DOCKER, *arguments], env=SAFE_ENV, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=25)


def counts(data, *, immutable=False):
    suffix = '?mode=ro' + ('&immutable=1' if immutable else '')
    with sqlite3.connect((data / 'state.sqlite3').as_uri() + suffix, uri=True) as db:
        names = ('sessions', 'attempts', 'previews', 'slice_jobs', 'print_queue')
        return {'schema': db.execute('PRAGMA user_version').fetchone()[0],
                **{name: db.execute('SELECT count(*) FROM ' + name).fetchone()[0] for name in names}}


def install_wrapper(output, original):
    raw = original.read_bytes()
    assert digest(raw) == WRAPPER_SHA
    source = raw.decode()
    # Preserve the existing genuine CLI protocol and isolation arguments.
    start = source.index('CLIENT_ENV = ')
    end = source.index('\nINSPECT = ', start)
    source = source[:start] + 'CLIENT_ENV = ' + repr(SAFE_ENV) + source[end:]
    source, record_assignments = re.subn(
        r"(?m)^RECORDS = Path\([^\n]+\)$",
        lambda _: 'RECORDS = Path(' + repr(str(output / 'cids')) + ')', source)
    assert record_assignments == 1, 'Expected one explicit wrapper record directory'
    path = output / 'bambu-container-cli.py'
    path.write_text(source)
    path.chmod(0o700)
    return path


class SliceHTTP(CaptureHTTP):
    def start(self, label):
        assert self.process is None
        self.env['MARKER_SLICE_TEST_RUN_ID'] = self.args.run_id
        self.log = (self.args.output / (label + '-api.log')).open('w')
        command = [str(self.args.api_binary), '--data-dir', str(self.args.data), '--bind', '127.0.0.1:0',
                   '--bambu-studio', str(self.args.wrapper), '--bambu-profiles', str(self.args.bambu_profiles)]
        self.process = subprocess.Popen(command, cwd=self.args.repo, env=self.env,
                                        stdout=subprocess.PIPE, stderr=self.log, text=True,
                                        start_new_session=True)
        self.starts.append({'label': label, 'pid': self.process.pid, 'command': command,
                            'env_keys': sorted(self.env), 'model_or_Agent_configuration': False})
        with selectors.DefaultSelector() as selector:
            selector.register(self.process.stdout, selectors.EVENT_READ)
            assert selector.select(20), 'API did not report readiness'
            line = self.process.stdout.readline().strip()
        assert line.startswith('LISTENING http://127.0.0.1:'), line
        self.url = line.removeprefix('LISTENING ')

    def stop(self):
        process = self.process
        try:
            super().stop()
        finally:
            if process is not None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


def import_snapshot(http, sid, base, path, label):
    raw = path.read_bytes()
    snapshot = json.loads(raw)
    assert set(snapshot) == {'manifest_base64', 'artifacts', 'source_files'}
    attempt = start_attempt(http, sid, base, 'Public synthetic HTTP import: ' + label)
    preview = http.post('/v1/attempts/' + attempt['id'] + '/previews', {
        'input_revision': attempt['input_revision'], 'snapshot': snapshot})
    finish(http, attempt, 'completed')
    events = http.get('/v1/sessions/' + sid + '/events')
    owned = [event for event in events if event['attempt_id'] == attempt['id']]
    assert owned
    event = owned[-1]
    assert http.get('/v1/attempts/' + attempt['id'])['state'] == 'completed'
    assert preview['session_id'] == sid and preview['base_preview_id'] == base
    assert archive_hashes(http, [preview])
    manifest = base64.b64decode(snapshot['manifest_base64'], validate=True)
    assert digest(manifest) == preview['snapshot']['manifest_sha256']
    return {'attempt': attempt, 'preview': preview, 'event': event,
            'fixture_file_sha256': digest(raw), 'manual_import_not_managed_Agent': True}


def download_slice(http, slice_id, output=None):
    path = '/v1/slices/' + slice_id
    ready = http.get(path)
    assert ready['state'] == 'ready'
    receipt, _ = http.request('GET', path + '/artifacts/receipt.json', raw=True)
    assert digest(receipt) == ready['receipt']['sha256']
    assert json.loads(receipt) == ready['result']
    blobs = {'receipt.json': receipt}
    descriptors = {'receipt.json': {'sha256': digest(receipt), 'byte_length': len(receipt)}}
    for name, expected in ready['result']['artifacts'].items():
        raw, _ = http.request('GET', path + '/artifacts/' + name, raw=True)
        assert {'sha256': digest(raw), 'byte_length': len(raw)} == expected
        descriptors[name] = expected
        blobs[name] = raw
    if output is not None:
        output.mkdir(parents=True, exist_ok=False)
        for name, raw in blobs.items():
            assert '/' not in name and '\\' not in name
            (output / name).write_bytes(raw)
        write(output / 'http-ready.json', ready)
    return ready, descriptors, blobs


def mesh_identity(raw_stl, raw_project, ready):
    vertices, indices, _ = stl_mesh(raw_stl)
    with zipfile.ZipFile(io.BytesIO(raw_project)) as package:
        assert package.testzip() is None
        model = ET.fromstring(package.read('3D/3dmodel.model'))
    objects = model.findall(f'./{{{CORE}}}resources/{{{CORE}}}object')
    items = model.findall(f'./{{{CORE}}}build/{{{CORE}}}item')
    planned = ready['job']['plan']['plates']
    assert len(objects) == len(items) == len(planned)
    by_id = {obj.attrib['id']: obj for obj in objects}
    for item in items:
        mesh = by_id[item.attrib['objectid']].find(f'{{{CORE}}}mesh')
        actual = [tuple(float(v.attrib[k]) for k in ('x', 'y', 'z'))
                  for v in mesh.findall(f'./{{{CORE}}}vertices/{{{CORE}}}vertex')]
        actual_i = [int(t.attrib[k]) for t in mesh.findall(f'./{{{CORE}}}triangles/{{{CORE}}}triangle')
                    for k in ('v1', 'v2', 'v3')]
        assert actual == list(vertices) and actual_i == indices
    return {'ordered_vertices_and_indices_equal': True, 'plate_instances': len(items),
            'vertex_count': len(vertices), 'triangle_count': len(indices) // 3}


def real_slice(http, imported, plan, label, report):
    preview = imported['preview']
    approval = http.post('/v1/previews/' + preview['id'] + '/approve',
                         {'manifest_sha256': preview['snapshot']['manifest_sha256']}, expected=200)
    assert len(report['submitted_slices']) < 2, 'Only two real slices are authorized'
    accepted = http.post('/v1/model-approvals/' + approval['id'] + '/slices', plan, expected=202)
    sid = accepted['job']['slice_id']
    report['submitted_slices'].append({'label': label, 'accepted': accepted})
    write(http.args.output / 'stage-report.json', report)
    deadline = time.monotonic() + 165
    while time.monotonic() < deadline:
        settled = http.get('/v1/slices/' + sid)
        if settled['state'] != 'running':
            write(http.args.output / (label + '-settled.json'), settled)
            if settled['state'] != 'ready':
                log = settled.get('failure', {}).get('log_url')
                if log:
                    raw, _ = http.request('GET', log, raw=True)
                    (http.args.output / (label + '-failure.log')).write_bytes(raw)
                raise AssertionError(('Real slicer did not archive ready; no retry', label, settled))
            break
        time.sleep(.1)
    else:
        raise AssertionError(('Real slicer did not settle within 165 seconds; no retry', label, sid))
    ready, descriptors, blobs = download_slice(http, sid, http.args.output / (label + '-slice'))
    assert ready['job']['approval'] == approval and ready['job']['plan'] == plan
    assert ready['result']['slicer_observations']['slicer'] == {'name': 'Bambu Studio', 'version': '02.09.02.62'}
    effective = json.loads(blobs['effective-config.json'])
    assert effective['printer_settings_id'] == 'Bambu Lab H2C 0.4 nozzle'
    assert effective['filament_settings_id'] == ['Bambu PETG Basic @BBL H2C 0.4 nozzle']
    assert effective['print_settings_id'] == '0.20mm Standard @BBL H2C'
    assert effective['enable_support'] == '1' and effective['support_type'] == 'tree(auto)'
    assert json.loads(blobs['result.json'])['return_code'] == 0
    stl, _ = http.request('GET', preview['artifact']['download_url'], raw=True)
    assert digest(stl) == approval['model_stl_sha256']
    mesh = mesh_identity(stl, blobs['input.3mf'], ready)
    plates = ready['result']['slicer_observations']['plates']
    assert len(plates) == len(plan['plates'])
    with zipfile.ZipFile(io.BytesIO(blobs['sliced.3mf'])) as package:
        assert package.testzip() is None
        assert package.read('Metadata/project_settings.config') == blobs['effective-config.json']
        for number, plate in enumerate(plates, 1):
            assert plate['plate'] == number and plate['center_mm'] == plan['plates'][number - 1]['center_mm']
            assert plate['orientation'] == 'upright'
            name = 'plate_' + str(number) + '.gcode'
            assert package.read('Metadata/' + name) == blobs[name]
            assert package.read('Metadata/' + name + '.md5').decode().strip().lower() == hashlib.md5(blobs[name], usedforsecurity=False).hexdigest()
            assert f'; marker_slice_job={sid}'.encode() in blobs[name].splitlines()
            assert ready['confirm_with']['plate_gcode_sha256'][number - 1] == digest(blobs[name])
            plate_input = json.loads(blobs[f'plate_{number}-input.json'])
            assert plate_input['slice_id'] == sid and plate_input['approval'] == approval
            for name, value in plate_input['input_sha256'].items():
                assert digest(blobs[name]) == value
    return {'approval': approval, 'ready': ready, 'artifacts': descriptors, 'mesh_identity': mesh,
            'effective_support_type': effective['support_type']}, blobs


def verify_process(process, imported, sliced, number):
    ready, preview = sliced['ready'], imported['preview']
    plate = ready['result']['slicer_observations']['plates'][number - 1]
    assert process['schema'] == 'feedback-slice-plate/v1'
    assert process['execution_kind'] == 'slice_job' and process['state'] == 'ready'
    assert process['slice_id'] == ready['job']['slice_id'] and process['plate_number'] == number
    assert process['session_id'] == preview['session_id'] and process['preview_id'] == preview['id']
    assert process['source_commit_id'] == preview['source_commit_id']
    assert process['approval'] == sliced['approval'] and process['receipt_sha256'] == ready['receipt']['sha256']
    assert process['confirmation'] is None
    assert process['selected_plan'] == {'plate': number, **ready['job']['plan']['plates'][number - 1], 'enable_support': True}
    for key in ('plate', 'center_mm', 'orientation', 'support_used', 'estimated_seconds', 'total_filament_g', 'support_filament_g'):
        assert process['selected_plate'][key] == plate[key]
    for item in process['artifacts'].values():
        assert {k: item[k] for k in ('sha256', 'byte_length')} == sliced['artifacts'][item['name']]
    assert process['artifacts']['gcode']['name'] == f'plate_{number}.gcode'
    assert process['included_binary_or_log_bytes'] is False


def verify(http, args, report):
    old_ready, old_hashes, _ = download_slice(http, OLD_SLICE)
    assert old_ready['receipt']['sha256'] == OLD_RECEIPT
    report['old_slice_before'] = {'ready': old_ready, 'artifacts': old_hashes}
    original_sid = old_ready['job']['approval']['preview_id']
    original_sid = http.get('/v1/previews/' + original_sid)['session_id']
    old_session = http.state(original_sid)
    created = http.post('/v1/sessions', {})
    sid = created['id']
    imported_a = import_snapshot(http, sid, None, args.snapshot_a, 'A old flat blind-hole block')
    report['import_a'] = imported_a
    sliced_a, _ = real_slice(http, imported_a, PLAN_A, 'a', report)
    report['slice_a'] = sliced_a
    action(http, sid, {'kind': 'preview_opened', 'preview_id': imported_a['preview']['id']})
    body = capture_body(imported_a['event']['id'], imported_a['attempt']['id'], imported_a['preview']['id'])
    body.update(slice_id=sliced_a['ready']['job']['slice_id'], plate_number=2)
    captured = capture(http, sid, body)
    assert captured['receipt']['manifest']['selection']['origin_message_id'] is None
    assert captured['receipt']['manifest']['selection']['slice_execution_kind'] == 'slice_job'
    report['capture_a_plate2'] = captured
    write(args.output / 'stage-report.json', report)
    negatives = []
    def reject(label, patch, *, target=sid, code='invalid_reference', status=422):
        payload = {**body, 'submission_id': str(uuid4()), **patch}
        before = http.state(sid)
        result = http.post(capture_path(target), payload, expected=status)
        assert result['error']['code'] == code and http.state(sid) == before
        negatives.append({'label': label, 'status': status, 'body': result})
    reject('absent_plate3', {'plate_number': 3})
    reject('zero_plate', {'plate_number': 0})
    reject('plate_without_slice', {'slice_id': None})
    reject('cross_session_actual_existing_slice', {'slice_id': OLD_SLICE})
    reject('cross_session_capture', {}, target=original_sid)
    ordinary_message(http, sid, '公开合成迟填反馈：捕获 A 第二盘后才增加这条说明。')
    imported_b = import_snapshot(http, sid, imported_a['preview']['id'], args.snapshot_b, 'B same blind hole with block height changed to 7.2 mm')
    assert imported_b['preview']['source_commit_id'] != imported_a['preview']['source_commit_id']
    assert imported_b['preview']['id'] != imported_a['preview']['id']
    report['import_b'] = imported_b
    sliced_b, _ = real_slice(http, imported_b, PLAN_B, 'b', report)
    assert sliced_b['ready']['job']['slice_id'] != sliced_a['ready']['job']['slice_id']
    report['slice_b'] = sliced_b
    reject('later_slice_cannot_retarget_old_preview', {'slice_id': sliced_b['ready']['job']['slice_id'], 'plate_number': 1})
    action(http, sid, {'kind': 'preview_opened', 'preview_id': imported_b['preview']['id']})
    assert http.get(capture_path(sid, captured['receipt']['id'])) == captured['receipt']
    export_request = {'submission_id': str(uuid4()), 'expected': '希望旧版第二盘的盲孔内没有多余支撑，并保留当时的切片与参数。',
                      'actual': '用户对旧版第二盘的支撑结果不满意；现在已切新版，具体孔内挤出由对应旧盘 G-code 独立分析核实。',
                      'description': '公开16×16毫米合成试块；手工HTTP导入真CAD快照，正式真实Bambu切片。未连接模型或打印机。', 'evidence': []}
    export_path = capture_path(sid, captured['receipt']['id']) + '/export'
    exported = http.post(export_path, export_request)
    assert http.post(export_path, export_request, expected=200) == exported
    package, contents = read_package(http, sid, exported, args.output / 'feedback-package')
    check_frozen(captured, package, contents)
    verify_process(package['documents']['process.json'], imported_a, sliced_a, 2)
    assert all(name.endswith('.json') for name in contents)
    assert all(sliced_b['ready']['job']['slice_id'].encode() not in raw for raw in contents.values())
    assert http.get('/v1/sessions/' + sid)['current_preview_id'] == imported_b['preview']['id']
    a_ready_after, a_hashes_after, _ = download_slice(http, sliced_a['ready']['job']['slice_id'])
    old_after, old_hashes_after, _ = download_slice(http, OLD_SLICE)
    assert a_ready_after == sliced_a['ready'] and a_hashes_after == sliced_a['artifacts']
    assert old_after == old_ready and old_hashes_after == old_hashes
    assert http.state(original_sid) == old_session
    report.update(negatives=negatives, exported=package, original_slice_and_session_unchanged=True,
                  earlier_slice_unchanged=True, captured_core_exact_after_later_slice=True,
                  final_counts=counts(args.data), new_slice_count=2,
                  manual_import_scope='HTTP fixture producer; no managed Agent or ordinary-message modeling',
                  no_confirmation_or_queue_mutation=True)
    assert report['final_counts']['slice_jobs'] == report['initial_counts']['slice_jobs'] + 2
    assert report['final_counts']['previews'] == report['initial_counts']['previews'] + 2
    assert report['final_counts']['attempts'] == report['initial_counts']['attempts'] + 2
    assert report['final_counts']['print_queue'] == report['initial_counts']['print_queue']


def runtime_audit(args, report):
    records = [json.loads(path.read_text()) for path in sorted((args.output / 'cids').glob('*.json'))]
    assert len(records) == 2
    expected = {entry['ready']['job']['slice_id']: entry for entry in (report['slice_a'], report['slice_b'])}
    for record in records:
        assert record['run_id'] == args.run_id and record['image_id'] == IMAGE and record['exit_code'] == 0
        cwd = Path(record['cwd'])
        assert cwd.parent == args.data and cwd.name.startswith('slice-work-')
        slice_id = cwd.name.removeprefix('slice-work-')
        sliced = expected.pop(slice_id)
        assert record['input_before'] == record['input_after']
        assert record['input_before']['model.stl']['sha256'] == sliced['approval']['model_stl_sha256']
        for name in ('job.json', 'input.3mf'):
            assert record['input_before'][name] == sliced['artifacts'][name]
        for label in ('inspect_created', 'inspect_started', 'inspect_completed'):
            actual = record[label]
            assert actual and actual['Id'] == record['cid'] and actual['Image'] == IMAGE
            assert actual['NetworkMode'] == 'none' and actual['ReadonlyRootfs'] is True
            assert 'ALL' in actual['CapDrop'] and 'no-new-privileges' in actual['SecurityOpt']
            assert actual['Labels']['io.marker.slice-test-run'] == args.run_id
            binds = [mount for mount in actual['Mounts'] if mount['Type'] == 'bind']
            assert len(binds) == 2
            assert any(mount['Source'] == str(args.bambu_app) and mount['Destination'] == '/opt/bambu' and not mount['RW'] for mount in binds)
            assert any(mount['Source'] == str(cwd) and mount['Destination'] == str(cwd) and mount['RW'] for mount in binds)
        assert record['inspect_completed']['State']['ExitCode'] == 0
    assert not expected
    return records


def cleanup_containers(args):
    ids = set()
    for path in (args.output / 'cids').glob('*.json'):
        record = json.loads(path.read_text())
        assert record['run_id'] == args.run_id
        if record.get('cid'):
            ids.add(record['cid'])
    for path in (args.output / 'cids').glob('*.cid'):
        ids.add(path.read_text().strip())
    listed = docker('ps', '-aq', '--no-trunc', '--filter', 'label=io.marker.slice-test-run=' + args.run_id)
    assert listed.returncode == 0, listed.stderr
    ids.update(listed.stdout.split())
    results = []
    for cid in sorted(ids):
        assert re.fullmatch('[0-9a-f]{64}', cid)
        removed = docker('rm', '--force', cid)
        absent = docker('inspect', '--format', '{{.Id}}', cid)
        assert absent.returncode != 0 and re.search(r'no such (object|container)', absent.stderr, re.I), absent.stderr
        results.append({'cid': cid, 'rm_exit_code': removed.returncode, 'absent_stderr': absent.stderr.strip()})
    remaining = docker('ps', '-aq', '--filter', 'label=io.marker.slice-test-run=' + args.run_id)
    assert remaining.returncode == 0 and not remaining.stdout.strip()
    return {'exact_cids': results, 'remaining_for_exact_run_label': [], 'all_recorded_cids_absent': True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, default=ROOT)
    parser.add_argument('--api-binary', type=Path, required=True)
    parser.add_argument('--snapshot-a', type=Path, required=True)
    parser.add_argument('--snapshot-b', type=Path, required=True)
    parser.add_argument('--source-data', type=Path, required=True, help='Stopped public synthetic #88 store')
    parser.add_argument('--source-report', type=Path, required=True, help='Pinned source-store report')
    parser.add_argument('--bambu-wrapper', type=Path, required=True, help='Pinned genuine isolated Bambu CLI wrapper')
    parser.add_argument('--bambu-app', type=Path, required=True, help='Bambu distribution mounted read-only by that wrapper')
    parser.add_argument('--bambu-profiles', type=Path, required=True)
    parser.add_argument('--data', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    for key in ('repo', 'api_binary', 'snapshot_a', 'snapshot_b', 'source_data', 'source_report', 'bambu_wrapper', 'bambu_app', 'bambu_profiles', 'data', 'output'):
        setattr(args, key, getattr(args, key).resolve())
    assert args.repo == ROOT and not args.data.exists() and not args.output.exists()
    assert args.data.parent == Path('/tmp') and args.data.name.startswith('fsl-')
    assert digest(args.source_report.read_bytes()) == SOURCE_REPORT_SHA
    assert (args.source_data / 'state.sqlite3-wal').stat().st_size == 0
    args.output.mkdir(parents=True)
    args.run_id = 'feedback-slice-' + str(uuid4())
    report = {'status': 'running', 'script_sha256': digest(Path(__file__).read_bytes()),
              'command': [sys.executable, *sys.argv], 'source_store': str(args.source_data),
              'source_report_sha256': SOURCE_REPORT_SHA, 'api_binary_sha256': digest(args.api_binary.read_bytes()),
              'submitted_slices': [], 'run_id': args.run_id, 'cached_image': IMAGE,
              'new_CAD_builds': 0, 'external_model_calls': 0, 'browser_runs': 0, 'printer_contact': False}
    source_hashes = tree_hashes(args.source_data)
    report['source_before'] = source_hashes
    http = None
    passed = False
    try:
        available = docker('image', 'inspect', '--format', '{{.Id}}', IMAGE)
        assert available.returncode == 0 and available.stdout.strip() == IMAGE
        args.wrapper = install_wrapper(args.output, args.bambu_wrapper)
        report['wrapper_sha256'] = digest(args.wrapper.read_bytes())
        report['wrapper_adaptation'] = 'Only evidence record path and Docker-client environment allowlist; original CLI argv/isolation unchanged'
        shutil.copytree(args.source_data, args.data)
        assert tree_hashes(args.data) == source_hashes
        report['initial_counts'] = counts(args.data, immutable=True)
        http = SliceHTTP(args)
        http.start('real-slice-feedback')
        verify(http, args, report)
        report['runtime_calls'] = runtime_audit(args, report)
        passed = True
    except BaseException as error:
        report['failure'] = {'type': type(error).__name__, 'message': str(error), 'traceback': traceback.format_exc()}
    finally:
        cleanup_errors = []
        if http:
            try:
                http.stop()
            except BaseException:
                cleanup_errors.append(traceback.format_exc())
            report['http_requests'] = http.requests
            report['api_starts'] = http.starts
            report['api_exits'] = http.exits
        try:
            report['container_cleanup'] = cleanup_containers(args)
        except BaseException:
            cleanup_errors.append(traceback.format_exc())
        try:
            report['source_store_unchanged'] = tree_hashes(args.source_data) == source_hashes
            assert report['source_store_unchanged']
        except BaseException:
            cleanup_errors.append(traceback.format_exc())
        report['cleanup_errors'] = cleanup_errors
        report['status'] = 'passed' if passed and not cleanup_errors else 'failed'
        write(args.output / 'report.json', report)
    print(json.dumps({'status': report['status'], 'report': str(args.output / 'report.json'),
                      'submitted_real_slices': len(report['submitted_slices'])}))
    return 0 if report['status'] == 'passed' else 1


if __name__ == '__main__':
    raise SystemExit(main())
