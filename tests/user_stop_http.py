#!/usr/bin/env python3
"""Focused explicit-stop acceptance with two real, isolated CAD gates.

Reuse the existing cached source CAD gate and public A/B archives. Stop A by
HTTP while A and B are gated after real BREP/STEP export. Assert the old write
fence, no automatic replacement, unaffected B, and one explicitly requested A
successor from its frozen source base. No kill injection, model, browser, slice,
image build, dependency installation, or base regeneration.
"""
import argparse
from pathlib import Path
import re
import sys
import time
import traceback
from urllib.error import HTTPError
from urllib.request import Request, ProxyHandler, build_opener
import json
from uuid import uuid4

from source_inflight_recovery_http import (
    Acceptance, DEFAULT_REPO, digest, process_start, save, wait,
)

CAD_GATE = 'sha256:107cb166e5502b31eb1d0ae39161bc0f16d2aa321aae32db8c61c6bd521fe94b'
SOURCE_AGENT = 'sha256:2ab8ba3f939ccec60f749b3137d2f4727ea41a93f0a10c3592e37967b384118b'


class StopAcceptance(Acceptance):
    def __init__(self, args, data, report):
        # Build the environment from constants; never read/inherit credentials.
        self.args, self.data, self.report = args, data, report
        self.env = {'PATH': '/usr/local/bin:/usr/bin:/bin',
                    'HOME': str(args.output / 'home'), 'TMPDIR': str(args.output / 'tmp'),
                    'LANG': 'C.UTF-8', 'LC_ALL': 'C.UTF-8',
                    'PYTHONPATH': str(args.repo), 'PYTHONDONTWRITEBYTECODE': '1',
                    'OMP_NUM_THREADS': '1', 'OPENBLAS_NUM_THREADS': '1'}
        for name in ('home', 'tmp'):
            (args.output / name).mkdir(mode=0o700)
        self.owner = 'io.marker.api-owner=' + digest(str(data.resolve()).encode())
        self.process = self.events_process = None
        self.events_thread = None
        self.events, self.network, self.gates = [], [], {}
        self.released_gates = set()
        self.opener = build_opener(ProxyHandler({}))
        self.log = (args.output / 'api.stderr.log').open('w')

    def request_status(self, path, body, expected):
        request = Request(self.url + path, method='POST', data=json.dumps(body).encode(),
                          headers={'Content-Type': 'application/json'})
        try:
            response = self.opener.open(request, timeout=20)
        except HTTPError as error:
            response = error
        with response:
            raw, status = response.read(), response.status
        value = json.loads(raw)
        record = {'method': 'POST', 'path': path, 'request': body, 'status': status,
                  'response': value, 'sha256': digest(raw), 'byte_length': len(raw)}
        self.network.append(record)
        assert status in expected, record
        return record

    def stop_request(self, sid, aid, revision, expected=(200, 202)):
        return self.request_status(f'/v1/sessions/{sid}/attempts/{aid}/stop',
                                   {'input_revision': revision}, expected)

    def no_owned_attempt(self, aid):
        rows = self.docker('ps', '-aq', '--no-trunc', '--filter', 'label=' + self.owner,
                           '--filter', 'label=io.marker.attempt=' + aid).stdout.split()
        assert all(re.fullmatch('[0-9a-f]{64}', row) for row in rows)
        return not rows

    def session_evidence(self, sid):
        root = '/v1/sessions/' + sid
        messages = self.request('GET', root + '/messages', raw=True)
        return {'session': self.get(root), 'events': self.get(root + '/events'),
                'previews': self.get(root + '/previews'),
                'messages': {'sha256': digest(messages), 'byte_length': len(messages),
                             'records': json.loads(messages)}}

    def seed(self):
        case = super().seed()
        case['all_old_assets'] = {pid: self.assets(self.get('/v1/previews/' + pid))
                                  for pid in case['seed_preview_ids']}
        root = '/v1/sessions/' + case['session_id']
        before = self.get(root)
        face = next(row for row in case['base']['geometry_refs'] if row['kind'] == 'face')
        reference = {'preview_id': case['base']['id'], **face}
        annotation = self.request('POST', '/v1/previews/' + case['base']['id'] + '/annotations',
                                  {'reference': reference, 'text': '停止验收公开基线参考面'}, expected=201)
        body = {'submission_id': str(uuid4()), 'text': '保存这份公开基线的审查备注，本条不发起修改。',
                'attachments': [{'id': annotation['id'], 'preview_id': case['base']['id'],
                                 'source': {'kind': 'annotation', 'annotation_id': annotation['id']}}]}
        receipt = self.request('POST', root + '/messages', body, expected=201)
        assert 'source_context' not in receipt and 'source_dispatch' not in receipt
        assert self.get(root) == before
        case['review_message'] = {'request': body, 'receipt': receipt, 'annotation': annotation,
                                  'scope': 'Legacy /messages persistence with a frozen public annotation; no source dispatch or CAD'}
        case['messages_before_stop'] = self.session_evidence(case['session_id'])['messages']
        assert len(case['messages_before_stop']['records']) == 1
        return case

    def verify_all_old_assets(self, case):
        for pid, hashes in case['all_old_assets'].items():
            assert self.assets(self.get('/v1/previews/' + pid)) == hashes

    def checkpoint(self, case):
        attempt = self.attempt(case['attempt']['id'])
        saved = attempt['checkpoint']
        if saved is None:
            return None
        assert saved['schema'] == 'cad-source-dialogue-checkpoint/v1'
        assert saved['base_preview_id'] == case['base']['id']
        assert saved['source_commit_id'] == case['base']['source_commit_id']
        assert len(saved['patches']) == 1 and set(saved['files']) == {'model.py'}
        assert digest(saved['files']['model.py'].encode()) == saved['patches'][0]['sha256']
        original = self.request('GET', '/v1/previews/' + case['base']['id'] + '/artifacts/source/model.py', raw=True)
        match = re.fullmatch(r'开口半径改为 (10|11|12) mm', case['request']['text'])
        assert match, case['request']
        radius = int(match.group(1))
        old_literal = b'"fan_opening_radius": 13.0,'
        assert original.count(old_literal) == 1
        expected = original.replace(old_literal, f'"fan_opening_radius": {radius}.0,'.encode(), 1)
        assert saved['files']['model.py'].encode() == expected
        case['checkpoint'] = saved
        return saved

    def release(self, cid):
        super().release(cid)
        self.released_gates.add(cid)

    def scan_gates(self):
        # B can still be meshing after release while A's successor reaches its
        # gate. Do not require B's intentionally released gate to be waiting.
        read = ("import json,os;from pathlib import Path; p=Path('/tmp/cad-gate.json'); "
                "g=json.loads(p.read_text()) if p.is_file() else None; "
                "os.kill(g['namespace_pid'],0) if g else None; "
                "g.update(live_pid_namespace=os.readlink('/proc/self/ns/pid'),live_cad_cmdline=Path('/proc/'+str(g['namespace_pid'])+'/cmdline').read_bytes().decode().replace('\\x00',' ')) if g else None; print(json.dumps(g))")
        for cid in self.owned():
            info = self.inspect(cid)
            if (not info or info['id'] in self.released_gates
                    or not info['name'].startswith('/marker-cad-source-') or not info['state']['Running']):
                continue
            result = self.docker('exec', info['id'], '/usr/local/bin/python', '-I', '-c', read, check=False)
            if result.returncode:
                continue
            gate = json.loads(result.stdout)
            if gate is None:
                continue
            assert gate['schema'] == 'source-cad-acceptance-gate/v1'
            assert gate['phase'] == 'real_step_exported_before_meshing'
            assert gate['state'] == 'waiting' and gate['maximum_wait_seconds'] <= 45
            assert all(gate[name]['byte_length'] > 0 and len(gate[name]['sha256']) == 64
                       for name in ('brep', 'step'))
            assert info['network'] == 'none' and info['readonly'] and not info['mounts']
            assert info['user'] == '65532:65532' and 'ALL' in info['cap_drop']
            self.gates.setdefault(info['id'], {'container': info, 'gate': gate,
                                              'observed_wall_ns': time.time_ns(),
                                              'host_pid_start': process_start(info['state']['Pid'])})


def assert_live_same(test, cad_id, cad_before, coordinator_before, checkpoint, aid):
    cad = test.inspect(cad_id)
    coordinator = test.inspect(coordinator_before['id'])
    assert cad and cad['state']['Running']
    assert cad['id'] == cad_before['id']
    assert cad['state']['Pid'] == cad_before['state']['Pid']
    assert process_start(cad['state']['Pid']) == cad_before['host_pid_start_ticks']
    assert coordinator and coordinator['state']['Running']
    assert coordinator['id'] == coordinator_before['id']
    assert coordinator['state']['Pid'] == coordinator_before['state']['Pid']
    assert process_start(coordinator['state']['Pid']) == coordinator_before['host_pid_start_ticks']
    assert test.attempt(aid)['checkpoint'] == checkpoint
    return {'cad': cad, 'coordinator': coordinator, 'checkpoint_unchanged': True}


def assert_stop_response(record, sid, aid, revision):
    assert record['request'] == {'input_revision': revision}
    assert record['path'] == f'/v1/sessions/{sid}/attempts/{aid}/stop'
    assert record['status'] in (200, 202)
    value = record['response']
    assert value['status'] == 'accepted'
    assert value['session_id'] == sid and value['attempt_id'] == aid
    assert value['input_revision'] == revision and isinstance(value['request_event_id'], int)
    if record['status'] == 202:
        assert value['cleanup'] == 'pending' and value['cleanup_event_id'] is None
    else:
        assert value['cleanup'] == 'cleaned', 'A blocked cleanup cannot pass this acceptance'
        assert isinstance(value['cleanup_event_id'], int)


def same_stop_identity(before, after):
    for key in ('status', 'session_id', 'attempt_id', 'input_revision', 'request_event_id'):
        assert before['response'][key] == after['response'][key]


def without_cleanup_event(evidence):
    return {**evidence, 'events': [row for row in evidence['events']
                                  if row['kind'] not in ('attempt_stop_cleanup',
                                                         'attempt_stop_recovery_ready')]}


def fixed_attempt(row):
    return {key: row[key] for key in ('id', 'session_id', 'state', 'input_revision',
                                     'base_preview_id', 'goal', 'checkpoint', 'workspace_path')}


def session_target(row):
    # A live successor may legitimately advance its checkpoint while HTTP
    # negative probes run. Only its ownership/visible-result fence must stay put.
    return {key: row[key] for key in ('id', 'state', 'input_revision',
                                     'current_attempt_id', 'current_preview_id')}


def verify(test):
    report = test.report
    a, b = test.seed(), test.seed()
    report['cases'] = {'A': a, 'B': b}
    old, independent = test.begin(a, 12), test.begin(b, 11)
    wait('A accepted checkpoint', lambda: test.checkpoint(a))
    wait('B accepted checkpoint', lambda: test.checkpoint(b))
    old_cad = wait('A real BREP/STEP gate', lambda: test.gate_for(a))
    b_cad = wait('B real BREP/STEP gate', lambda: test.gate_for(b))
    assert old_cad != b_cad
    old_agent = test.inspect('marker-agent-' + old['id'])
    b_agent = test.inspect('marker-agent-' + independent['id'])
    old_cad_info = test.inspect(old_cad)
    b_cad_info = test.inspect(b_cad)
    assert old_agent and old_agent['state']['Running']
    assert b_agent and b_agent['state']['Running'] and old_cad_info['state']['Running']
    for row in (b_agent, b_cad_info):
        row['host_pid_start_ticks'] = process_start(row['state']['Pid'])
        assert row['host_pid_start_ticks'] is not None
    old_pids = {str(row['state']['Pid']): process_start(row['state']['Pid'])
                for row in (old_agent, old_cad_info)}
    assert all(value is not None for value in old_pids.values())
    assert test.gates[old_cad]['gate']['live_pid_namespace'] != test.gates[b_cad]['gate']['live_pid_namespace']
    report['before_stop'] = {'A_cad': old_cad_info, 'A_agent': old_agent,
                             'B_cad': b_cad_info, 'B_agent': b_agent,
                             'A_session': test.session_evidence(a['session_id']),
                             'B_session': test.session_evidence(b['session_id'])}
    save(test.args.output / 'before-stop.json', report['before_stop'])

    # Wrong session/revision cannot fence either live target.
    report['pre_stop_rejections'] = [
        test.stop_request(b['session_id'], old['id'], old['input_revision'], expected=(422,)),
        test.stop_request(a['session_id'], old['id'], old['input_revision'] - 1, expected=(409,)),
    ]
    assert report['pre_stop_rejections'][0]['response']['error']['code'] == 'invalid_reference'
    assert report['pre_stop_rejections'][1]['response']['error']['code'] == 'stale_attempt'
    assert test.session_evidence(a['session_id']) == report['before_stop']['A_session']
    assert test.session_evidence(b['session_id']) == report['before_stop']['B_session']
    assert_live_same(test, b_cad, b_cad_info, b_agent, b['checkpoint'], independent['id'])
    report['stop_requested_wall_ns'] = time.time_ns()
    stop = test.stop_request(a['session_id'], old['id'], old['input_revision'])
    assert_stop_response(stop, a['session_id'], old['id'], old['input_revision'])
    report['first_stop'] = stop
    fenced = test.attempt(old['id'])
    assert fenced['state'] == 'failed'
    assert fenced['input_revision'] == old['input_revision']
    assert fenced['checkpoint'] == a['checkpoint']
    after_fence = test.session_evidence(a['session_id'])
    assert after_fence['previews'] == report['before_stop']['A_session']['previews']
    assert after_fence['session']['current_attempt_id'] == old['id']
    assert after_fence['session']['input_revision'] == old['input_revision']
    assert after_fence['session']['current_preview_id'] == a['base']['id']
    report['fenced_after_stop'] = {'attempt': fenced, **after_fence}

    # All are otherwise well-formed public writes. The old revision must fail
    # at the durable fence before a checkpoint or event can change.
    probes = [
        ('events', {'input_revision': old['input_revision'], 'message': 'Synthetic late event after explicit stop', 'preview_id': None}),
        ('checkpoint', {'input_revision': old['input_revision'], 'checkpoint': a['checkpoint']}),
        ('finish', {'input_revision': old['input_revision'], 'outcome': 'failed'}),
    ]
    from cad_snapshot_contract import bundle
    old_snapshot = bundle('v2', sample_root=test.args.fixture)
    probes.append(('previews', {'input_revision': old['input_revision'],
                                'snapshot': old_snapshot, 'complete': True}))
    report['late_preview_probe_scope'] = {
        'payload': 'The same valid public v2 snapshot protocol used by successful seed imports; no new CAD or fabricated geometry.',
        'snapshot_sha256': digest(json.dumps(old_snapshot, sort_keys=True, separators=(',', ':')).encode()),
        'endpoint': 'Public attempt previews/archive write',
        'claim': 'Old stopped revision is rejected at the durable write fence before source-build/base-specific validation; not a private build-runner replay.'}
    report['late_writes'] = {}
    for suffix, body in probes:
        value = test.request('POST', f"/v1/attempts/{old['id']}/{suffix}", body, expected=409)
        assert value['error']['code'] == 'stale_attempt'
        report['late_writes'][suffix] = value
    assert test.attempt(old['id'])['checkpoint'] == a['checkpoint']
    assert without_cleanup_event(test.session_evidence(a['session_id'])) == without_cleanup_event(after_fence)

    # Observe a real pending receipt; do not sleep or fake a cleanup delay. If
    # cleanup wins the admission race, reuse this one accepted explicit request
    # as the successor rather than issue another CAD build.
    early_successor = None
    successor_case = {key: value for key, value in a.items() if key not in ('attempt', 'request', 'checkpoint')}
    if stop['status'] == 202:
        body = {'expected_input_revision': old['input_revision'],
                'base_preview_id': a['base']['id'], 'text': '开口半径改为 10 mm'}
        probe = test.request_status('/v1/sessions/' + a['session_id'] + '/source-dialogues', body, (201, 409))
        report['pending_admission_probe'] = probe
        if probe['status'] == 409:
            assert probe['response']['error']['code'] == 'agent_busy'
            report['pending_admission_outcome'] = 'rejected_busy'
        else:
            early_successor = probe['response']
            successor_case.update(request=body, attempt=early_successor)
            assert test.no_owned_attempt(old['id']), 'New attempt admitted before old cleanup'
            report['pending_admission_outcome'] = 'cleanup_won_race_accepted_once_as_explicit_successor'
    else:
        report['pending_admission_outcome'] = 'initial_response_already_cleaned_pending_window_not_observed'

    replies = []
    def cleaned():
        row = test.stop_request(a['session_id'], old['id'], old['input_revision'])
        assert_stop_response(row, a['session_id'], old['id'], old['input_revision'])
        same_stop_identity(stop, row)
        replies.append(row)
        return row if row['status'] == 200 else None
    report['cleaned_stop'] = wait('explicit stop reports completed cleanup', cleaned, 20)
    report['cleanup_status_polls'] = replies
    assert test.no_owned_attempt(old['id'])
    assert test.inspect(old_cad) is None and test.inspect(old_agent['id']) is None
    wait('old A host processes gone', lambda: all(process_start(int(pid)) != ticks for pid,ticks in old_pids.items()), 5)
    report['old_A_processes_gone'] = True
    if early_successor is None:
        assert without_cleanup_event(test.session_evidence(a['session_id'])) == without_cleanup_event(after_fence)
    else:
        assert test.get('/v1/sessions/' + a['session_id'])['current_attempt_id'] == early_successor['id']
    report['B_unaffected_at_A_cleanup'] = assert_live_same(test, b_cad, b_cad_info, b_agent, b['checkpoint'], independent['id'])

    # Only this explicit source request may create A's successor. Reuse the
    # original frozen B preview; never resume the stopped checkpoint implicitly.
    successor = early_successor or test.begin(successor_case, 10)
    assert successor['id'] != old['id']
    assert successor['input_revision'] == old['input_revision'] + 1
    assert successor['base_preview_id'] == a['base']['id']
    assert json.loads(successor['goal'])['text'] == '开口半径改为 10 mm'
    report['successor'] = successor_case
    successor_session = test.get('/v1/sessions/' + a['session_id'])
    replay = test.stop_request(a['session_id'], old['id'], old['input_revision'], expected=(200,))
    assert_stop_response(replay, a['session_id'], old['id'], old['input_revision'])
    same_stop_identity(stop, replay)
    wrong = test.stop_request(b['session_id'], successor['id'], successor['input_revision'], expected=(422,))
    stale = test.stop_request(a['session_id'], successor['id'], old['input_revision'], expected=(409,))
    assert wrong['response']['error']['code'] == 'invalid_reference'
    assert stale['response']['error']['code'] == 'stale_attempt'
    report['after_successor_stop_rejections'] = {'old_stop_replay': replay, 'wrong_session': wrong, 'stale_revision': stale}
    assert session_target(test.get('/v1/sessions/' + a['session_id'])) == session_target(successor_session)
    assert test.attempt(successor['id'])['state'] == 'running'
    report['B_unaffected_after_stale_stop'] = assert_live_same(test, b_cad, b_cad_info, b_agent, b['checkpoint'], independent['id'])
    # Release B promptly: cached gate has a deliberate 45-second upper bound.
    test.release(b_cad)
    wait('A successor accepted checkpoint', lambda: test.checkpoint(successor_case))
    assert successor_case['checkpoint']['files'] != a['checkpoint']['files']
    successor_cad = wait('A successor real BREP/STEP gate', lambda: test.gate_for(successor_case, {old_cad}))
    assert successor_cad != old_cad
    assert test.gates[successor_cad]['gate']['gate_id'] != test.gates[old_cad]['gate']['gate_id']
    assert test.gates[successor_cad]['gate']['job_files'] != test.gates[old_cad]['gate']['job_files']
    report['successor_cad'] = successor_cad
    test.release(successor_cad)
    test.finish_case(b, independent, 11)
    test.finish_case(successor_case, successor, 10)
    wait('B complete container cleanup', lambda: test.no_owned_attempt(independent['id']), 20)
    wait('A successor complete container cleanup', lambda: test.no_owned_attempt(successor['id']), 20)
    test.verify_all_old_assets(a)
    test.verify_all_old_assets(b)
    final_a = test.session_evidence(a['session_id'])
    final_b = test.session_evidence(b['session_id'])
    assert final_a['messages'] == a['messages_before_stop']
    assert final_b['messages'] == b['messages_before_stop']
    again = test.stop_request(a['session_id'], old['id'], old['input_revision'], expected=(200,))
    assert_stop_response(again, a['session_id'], old['id'], old['input_revision'])
    same_stop_identity(stop, again)
    assert replay['response']['cleanup_event_id'] == again['response']['cleanup_event_id']
    assert test.session_evidence(a['session_id']) == final_a
    assert test.session_evidence(b['session_id']) == final_b
    assert fixed_attempt(test.attempt(old['id'])) == fixed_attempt(fenced)
    requested = [row for row in final_a['events'] if row['kind'] == 'attempt_stop_requested']
    cleaned_events = [row for row in final_a['events'] if row['kind'] == 'attempt_stop_cleanup']
    assert len(requested) == len(cleaned_events) == 1
    assert requested[0]['id'] == stop['response']['request_event_id']
    assert requested[0]['payload'] == {'reason': 'user_stop', 'input_revision': old['input_revision']}
    assert cleaned_events[0]['id'] == again['response']['cleanup_event_id']
    assert cleaned_events[0]['payload']['status'] == 'cleaned'
    a_starts = [row['attempt_id'] for row in final_a['events'] if row['kind'] == 'attempt_started']
    b_starts = [row['attempt_id'] for row in final_b['events'] if row['kind'] == 'attempt_started']
    assert len(a_starts) == 4 and a_starts[-2:] == [old['id'], successor['id']]
    assert len(b_starts) == 3 and b_starts[-1] == independent['id']
    wait('all 6 expected managed create events', lambda: len([r for r in test.events if r.get('action') == 'create']) >= 6, 5)
    creates = [row for row in test.events if row.get('action') == 'create']
    assert len(creates) == 6, creates
    by_attempt = {aid: [row for row in creates if row.get('attempt') == aid]
                  for aid in (old['id'], independent['id'], successor['id'])}
    assert all(len(rows) == 2 for rows in by_attempt.values()), by_attempt
    stopped_destroy = wait('old A CAD destroy event', lambda: next((row for row in test.events if row.get('id') == old_cad and row.get('action') == 'destroy'), None), 5)
    successor_start = next(row for row in test.events if row.get('name') == 'marker-agent-' + successor['id'] and row.get('action') == 'start')
    assert stopped_destroy['time_nano'] < successor_start['time_nano']
    report.update(final_A=final_a, final_B=final_b, final_old_stop_replay=again,
                  all_old_assets_unchanged=True, no_automatic_successor=True,
                  prior_message_and_frozen_attachment_bytes_unchanged=True,
                  correction={'original_base_radius': 13, 'stopped_requested_radius': 12,
                              'explicit_successor_radius': 10, 'independent_B_radius': 11,
                              'changed_checkpoint_and_CAD_job': True,
                              'scope': 'Coverage correction only; unchanged product API binary and cached images'},
                  old_CAD_destroy_before_explicit_successor_start=True,
                  expected_managed_creates=by_attempt, result='passed_explicit_user_stop')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, default=DEFAULT_REPO)
    parser.add_argument('--bin-dir', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--data', type=Path, required=True, help='New short owned data path; retained after stop')
    parser.add_argument('--fixture', type=Path)
    parser.add_argument('--socket', default='/var/run/docker.sock')
    parser.add_argument('--cad-image', default=CAD_GATE)
    parser.add_argument('--source-agent-image', default=SOURCE_AGENT)
    args = parser.parse_args()
    for key in ('repo', 'bin_dir', 'output', 'data'):
        setattr(args, key, getattr(args, key).resolve())
    args.fixture = (args.fixture or args.repo / 'artifacts/cad-sample').resolve()
    assert not args.data.exists(), 'Refuse existing data path; no uncertain POST replay'
    args.output.mkdir(parents=True, exist_ok=False)
    report = {'schema': 'explicit-user-stop-http/v1', 'result': 'incomplete',
              'script_sha256': digest(Path(__file__).read_bytes()),
              'api_sha256': digest((args.bin_dir / 'marker-api').read_bytes()),
              'scope': 'Two public synthetic sessions, existing source-dialogues, explicit HTTP stop at real export gate; no model/browser/slice or kill injection',
              'data_retained': str(args.data), 'source_agent_image': args.source_agent_image,
              'cad_image': args.cad_image}
    test = StopAcceptance(args, args.data, report)
    failure = None
    try:
        report['images'] = {name: test.docker('image', 'inspect', '--format', '{{.Id}}', name).stdout.strip()
                            for name in (args.cad_image, args.source_agent_image)}
        assert 'name=rootless' in json.loads(test.docker('info', '--format', '{{json .SecurityOptions}}').stdout)
        test.start()
        verify(test)
    except BaseException:
        failure = traceback.format_exc()
        report.update(result='failed', traceback=failure)
    finally:
        save(args.output / 'stage-report.json', report)
        try:
            clean = test.close()
        except BaseException:
            clean = False
            report['cleanup_exception'] = traceback.format_exc()
            save(args.output / 'http.json', test.network)
            save(args.output / 'docker-events.json', test.events)
            save(args.output / 'cad-gates.json', test.gates)
        if not clean or report.get('cleanup', {}).get('api_exit_code') != 0:
            report['result'] = 'failed'
        if report['result'] == 'passed_explicit_user_stop' and report['cleanup']['before']:
            report['result'] = 'failed'
            report['teardown_boundary_error'] = 'Owned containers remained before test teardown; product cleanup was not complete'
        save(args.output / 'report.json', report)
    print(json.dumps({'result': report['result'], 'report': str(args.output / 'report.json')}))
    if failure:
        print(failure, file=sys.stderr)
    return 0 if report['result'] == 'passed_explicit_user_stop' else 1


if __name__ == '__main__':
    raise SystemExit(main())
