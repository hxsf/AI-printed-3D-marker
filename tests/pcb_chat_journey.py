"""Real ordinary-message -> retained FreeCAD producer -> immutable, request-bound review files."""
import argparse
from contextlib import closing, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import socket
import sqlite3
import sys
from threading import Event
import time
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import http_contract
from pcb_chat_http import counts
from pcb_inspect_http import PcbTools, rearchive, seed
from freecad_pcb import expected_parts, files
from cad_samples.freecad_pcb import bridge
from cad_samples.freecad_pcb.archive import write_snapshot
from cad_samples.freecad_pcb.host import read_trial_artifact
from cad_samples.mesh import read_glb
import cadquery as cq

MOVE = '把选中的控制板沿装配 X 负方向移动 1 毫米'
ENVELOPE = '线束插拔包络沿 +X 方向 18×6×6 毫米'
GAP = '最小间隙 1 毫米'


def arguments(description):
    p = argparse.ArgumentParser(description=description)
    p.add_argument('--bin-dir', type=Path, default=http_contract.BIN_DIR)
    p.add_argument('--web-dir', type=Path, required=True)
    return p.parse_args()


@contextmanager
def prepared(args, *, r1=False):
    http_contract.BIN_DIR = args.bin_dir.resolve()
    c = http_contract.HttpContract('runTest')
    c.api_args = ('--single-worker', '--web-dir', str(args.web_dir.resolve()),
                  '--cad-python', sys.executable)
    c.request_timeout = 60
    try:
        c.setUp()
        work = Path(c.temp.name)
        def project():
            return c.request('POST', '/v1/projects', {'submission_id': str(uuid4()),
                             'start': {'kind': 'blank'}}, expected=201)
        other = project()['default_session_id']
        project_row = project()
        project_id = project_row['project_id']
        sid = project_row['default_session_id']
        root = work / 'producer'
        if r1:
            from cad_samples.selected_drivers import R1Tools
            tools = R1Tools(root)
            site = tools.inspect()
        else:
            tools = PcbTools(root)
            site = tools.inspect()['selections']['Board']
        snapshot = seed.prepare(root / 'base/snapshot', root / 'base/source')
        _, p = seed.archive(c.url, snapshot, sid)
        path = '/v1/sessions/' + sid
        assert 'pcb_trial_available' not in c.request('GET', path)
        before = counts(c)
        assert before == {'attempts': 1, 'previews': 1, 'remote_worker_jobs': 0,
                          'model_approvals': 0, 'slice_jobs': 0, 'print_queue': 0}
        c.stop(c.api)
        yield SimpleNamespace(c=c, web=args.web_dir, tools=tools, base=p, project=project_id,
                              site=site, path=path, other=other, sid=sid, work=work,
                              original=files(root / 'base'), before=before, snapshot=snapshot,
                              output=work / 'trials', source=root / 'base')
    finally:
        c.doCleanups()


@contextmanager
def connected(f):
    with bridge.local_api(f.tools, api_bin=http_contract.BIN_DIR / 'marker-api',
                          web_dir=f.web, data_dir=f.c.data_dir, project_id=f.project,
                          output_root=f.output) as url:
        f.c.url = url
        assert f.c.request('GET', f.path)['pcb_trial_available']
        assert 'pcb_trial_available' not in f.c.request('GET', '/v1/sessions/' + f.other)
        yield


def state(f, rid, wait=True):
    deadline = time.monotonic() + 120
    while True:
        result = f.c.request('GET', f.path + '/pcb-trials/' + rid)
        assert result['request_id'] == rid and result['session_id'] == f.sid
        assert result['project_id'] == f.project and not result['write_supported']
        if not wait or result['status'] not in ('queued', 'running'):
            return result
        assert time.monotonic() < deadline, result
        time.sleep(.12)


def readback(f, rid, x, *, parent=None, r1=False):
    view = state(f, rid)
    assert view['status'] == 'preview_only' and view['confirmation_required'], view
    meta = view['candidate']
    before = parent['after_mm'] if parent else (10 if r1 else 20)
    assert meta['request_id'] == rid and meta['before_mm'] == before and meta['after_mm'] == x
    if r1:
        assert abs(meta['added_mm3'] - 64*(x-before)) < 1e-7 and meta['left_top_mm'] == x+3
        assert 'gap_mm' not in meta and 'delta_mm' not in meta
    else:
        assert abs(meta['gap_mm'] - (18 - x)) < 1e-7 and meta['overlap_mm3'] == 0
    assert meta['candidate_id'] == meta['identity']['preview_id']
    assert meta['parent'] == {'identity': parent['identity'] if parent else f.base['cad_identity'],
                              'manifest_sha256': (parent or f.base['snapshot'])['manifest_sha256']}
    check = f.work / ('readback-' + rid)
    check.mkdir(exist_ok=True)
    descriptors = {item['name']: item for item in meta['artifacts']}
    assert set(descriptors) == {'model.glb', 'model.stl', 'model.brep', 'geometry-index.json'}
    for name, item in descriptors.items():
        url = f.path + '/pcb-trials/' + rid + '/artifacts/' + name
        assert item['download_url'] == url
        data = f.c.request('GET', url, raw=True, media_type=item['media_type'])
        assert len(data) == item['byte_length'] and sha256(data).hexdigest() == item['sha256']
        assert data == read_trial_artifact(f.output, request_id=rid, name=name)
        (check / name).write_bytes(data)
    glb, _ = read_glb(check / 'model.glb')
    assert glb['asset']['extras']['identity'] == meta['identity']
    assert json.loads((check / 'geometry-index.json').read_bytes())['identity'] == meta['identity']
    stl = (check / 'model.stl').read_bytes()
    assert len(stl) == 84 + 50 * int.from_bytes(stl[80: 84], 'little') > 84
    assert descriptors['model.brep']['sha256'] == meta['identity']['geometry_sha256']
    shape = cq.Shape.importBrep(str(check / 'model.brep'))
    assert shape.isValid()
    if r1:
        from cad_samples.multipart_fixture.model import r1_model
        parts = r1_model(x).Solids()
    else:
        parts = expected_parts(x)
    for actual, expected in zip(shape.Solids(), parts, strict=True):
        assert actual.cut(expected).Volume() < 1e-7 and expected.cut(actual).Volume() < 1e-7
    native = json.loads(read_trial_artifact(f.output, request_id=rid, name='readback.json'))
    assert native['left_height_mm' if r1 else 'board_x_mm'] == x and native['kernel']['FreeCAD']
    proof = json.loads(read_trial_artifact(f.output, request_id=rid, name='provenance.json'))
    assert proof['mark']['request_id'] == rid
    assert all(proof['parent'][key] == value for key, value in meta['parent'].items())
    if r1:
        assert native['left_top_mm'] == x+3 and proof['driver'] == 'Left.Height'
        return meta
    assert proof['mark']['inspection']['message_id'] == view['root_message_id']
    assert meta['delta_mm'] == {name: [x-before if name in ('Board', 'KnobHole', 'Recess', 'Stop') else 0, 0, 0]
                                for name in ('Board', 'KnobHole', 'Recess', 'Stop', 'Housing', 'CableOpening')}
    return meta


def unchanged(f):
    assert counts(f.c) == f.before
    assert f.c.request('GET', f.path)['current_preview_id'] == f.base['id']
    assert f.c.request('GET', f.path + '/previews') == [f.base]
    assert files(f.source) == f.original
    for item in f.base['snapshot']['artifacts']:
        data = f.c.request('GET', item['download_url'], raw=True)
        assert sha256(data).hexdigest() == item['sha256']


def verify(args):
    with prepared(args) as f, patch('cad_samples.freecad_pcb.write_snapshot', wraps=write_snapshot) as builds:
        c, pid = f.c, f.base['id']
        route = f.path + '/messages'
        # Even a feature build with a project ID and the transport name must
        # stay off when there is no private producer socket on stdin.
        with patch.dict(os.environ, {'MARKER_PCB_TRIAL_PROJECT_ID': f.project,
                                     'MARKER_PCB_TRIAL_TRANSPORT': 'socketpair-v1'}):
            c.start_api()
            try:
                assert 'pcb_trial_available' not in c.request('GET', f.path)
                c.request('GET', f.path + '/pcb-trials/' + str(uuid4()), expected=404, raw=True)
                unchanged(f)
            finally:
                c.stop(c.api)
        with connected(f):
            a = c.annotate(f.base, {'preview_id': pid, 'kind': 'face',
                           'entity_id': 'Board/' + f.site['reference']['element_id']})['id']
            picked = {'id': a, 'preview_id': pid, 'source': {'kind': 'annotation', 'annotation_id': a,
                                                          'view': {'point': [19, 11, 12.61]}}}
            def body(text, reply=None):
                return {'text': text, 'submission_id': str(uuid4()), 'attachments': [] if reply else [picked],
                        'source_context': {'base_preview_id': pid, 'source_commit_id': f.base['source_commit_id'],
                                          'expected_input_revision': f.base['input_revision']},
                        'pcb_trial': {'project_id': f.project, 'manifest_sha256': f.base['snapshot']['manifest_sha256'],
                                     **({'reply_to': reply} if reply else {})}}
            def send(payload):
                msg = c.request('POST', route, payload, 201)
                assert c.request('POST', route, payload, 200) == msg
                return msg['pcb_trial']['request_id']
            start = body(MOVE)
            rid = send(start)
            assert state(f, rid)['missing'] == ['harness_insertion_envelope_mm', 'minimum_gap_mm']
            two = send(body(ENVELOPE, rid))
            assert state(f, two)['missing'] == ['minimum_gap_mm']
            assert builds.call_count == 0
            c.reject('POST', route, body('1毫米', rid), 'stale_selection')
            c.reject('POST', route, body('最小间隙0毫米', two), 'unknown_clearance_basis', 422)
            c.reject('POST', route, {**start, 'text': '改成 6 毫米'}, 'submission_conflict')
            assert builds.call_count == 0
            third = send(body(GAP, two))
            rejected = state(f, third)
            assert rejected.get('reason') == 'insufficient_clearance', rejected
            print('X19', rejected['reason'], flush=True)
            assert builds.call_count == 1
            first_payload = body('改成 4 毫米', third)
            first = send(first_payload)
            p16 = readback(f, first, 16)
            print('X16', p16['gap_mm'], p16['candidate_id'], flush=True)
            second = send(body('改成 5 毫米', first))
            p15 = readback(f, second, 15)
            assert p15['candidate_id'] != p16['candidate_id']
            print('X15', p15['gap_mm'], p15['candidate_id'], flush=True)
            assert readback(f, first, 16) == p16 and builds.call_count == 3
            assert c.request('POST', route, first_payload, 200)['pcb_trial']['request_id'] == first
            old = p16['artifacts'][0]['download_url']
            c.reject('GET', old.replace(f.sid, f.other), None, 'not_found', 404)
            c.reject('GET', f.path.replace(f.sid, f.other)+'/pcb-trials/'+first, None, 'not_found', 404)
            c.reject('POST', '/v1/sessions/'+f.other+'/messages', body('改成 6 毫米', second), 'stale_selection')
            other_project = str(uuid4())
            unrelated = body('改成 6 毫米', second)
            unrelated['pcb_trial']['project_id'] = other_project
            c.reject('POST', route, unrelated, 'stale_selection')
            c.reject('GET', old.replace('model.glb', 'model.FCStd'), None, 'not_found', 404)
            c.reject('GET', old.replace(first, third), None, 'not_found', 404)
            c.reject('POST', route, body('改成 6 毫米', first), 'stale_selection')
            unchanged(f)
        # Fault injection only. Closing the channel AFTER claim supplies no
        # reply and no geometry. It must never cause a second automatic claim.
        drained = []
        def disconnect(stream, *args, **kwargs):
            with stream.makefile('rb') as pipe:
                drained.append(json.loads(pipe.readline(65536)))
            stream.shutdown(socket.SHUT_RDWR)
        with patch.object(bridge, 'serve', disconnect), connected(f):
            interrupted = body('总位移改成 6 毫米', second)
            lost = send(interrupted)
            assert state(f, lost)['reason'] == 'execution_uncertain'
            assert [j['request_id'] for j in drained] == [lost]
            assert 'pcb_trial_available' not in c.request('GET', f.path)
            c.reject('POST', route, body('改成 7 毫米', lost), 'pcb_trial_unavailable')
            assert builds.call_count == 3
            unchanged(f)
        with connected(f):
            assert c.request('POST', route, interrupted, 200)['pcb_trial']['request_id'] == lost
            assert state(f, lost)['reason'] == 'execution_uncertain'
            assert c.request('POST', route, first_payload, 200)['pcb_trial']['request_id'] == first
            assert readback(f, first, 16) == p16 and readback(f, second, 15) == p15
            assert builds.call_count == 3
            unchanged(f)
            # New id with the same explicit displacement is a no-op, not a retry.
            c.reject('POST', route, body('总位移改成 6 毫米', lost), 'invalid_pcb_intent', 422)
            assert builds.call_count == 3
            # Delay only the transport AFTER genuine computation and the host's
            # final current check, then switch the API to identical bytes.
            ready, release = Event(), Event()
            original = bridge._reply
            def withheld(*a):
                response = original(*a)
                assert response['result']['status'] == 'preview_only'
                ready.set()
                assert release.wait(30)
                return response
            with patch.object(bridge, '_reply', withheld):
                late = send(body('总位移改成 7 毫米', lost))
                try:
                    assert ready.wait(75), state(f, late, False)
                    rearchive(c, f.sid, f.base, f.snapshot)
                finally:
                    release.set()
            assert state(f, late)['reason'] == 'stale_selection'
            c.reject('GET', old, None, 'stale_selection')
            c.reject('POST', route, body('改成 8 毫米', late), 'stale_selection')
            with closing(sqlite3.connect(f'file:{c.data_dir}/state.sqlite3?mode=ro', uri=True)) as db:
                rows = dict(db.execute('SELECT request_id,count(*) FROM pcb_trial_artifacts GROUP BY request_id'))
                assert rows == {first: 4, second: 4}, rows
                assert not db.execute('PRAGMA foreign_key_check').fetchall()
            assert builds.call_count == 4
            print(json.dumps(dict(result='passed', actual_cad=builds.call_count, accepted=[p16, p15],
                late='stale_selection', replay_after_restart=True, original_unchanged=True,
                disconnected='execution_uncertain', no_socket='disabled', reclaimed=False, foreign_session_and_project='rejected',
                counters_before_explicit_switch=f.before)))


if __name__ == '__main__':
    verify(arguments(__doc__))
