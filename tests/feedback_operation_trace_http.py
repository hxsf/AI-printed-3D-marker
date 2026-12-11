#!/usr/bin/env python3
"""One ordinary message, managed explicit resume, and one real CAD candidate.

Import the public A/B fixture without regenerating it. A1 is held by the existing
source-recovery-acceptance image after its accepted patch; capture its feedback
before CAD. The existing managed replace-agent HTTP action resumes A2 from that
checkpoint. No API/Agent crash, stop action, model, browser or slicer is used.
Every child environment is an explicit allowlist. No image is built here.
"""
import argparse
import sys
import json
from pathlib import Path
import re
import selectors
import subprocess
import threading
import time
import traceback
from uuid import uuid4

from cad_snapshot_contract import bundle
from feedback_capture_http import CaptureHTTP, capture, capture_body, capture_path, check_frozen
from feedback_materials_http import read_package
from feedback_snapshot_http import digest, encoded, finish, start_attempt, write


ROOT = Path(__file__).resolve().parents[1]
CAD_IMAGE = 'sha256:3131a9d26ff9ffeb0015f0690586c067f360868d8f6a23e9d4206784f23ff72e'
CAD_PYTHON = sys.executable
PROMPT = '开口半径改为 10 mm'


def wait(label, probe, seconds=45):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = probe()
        if value:
            return value
        time.sleep(.1)
    raise AssertionError('Timeout: ' + label)


class ManagedHTTP(CaptureHTTP):
    def __init__(self, args):
        super().__init__(args)
        self.env['PYTHONPATH'] = str(args.repo)
        self.owner = digest(str(args.data).encode())
        self.label = 'io.marker.api-owner=' + self.owner
        self.lifecycle, self.observed, self.observe_errors = [], {}, []
        self.stop_observer = threading.Event()
        self.observer = self.event_process = self.event_thread = None
        self.event_reader_exit = None
        self.socket = args.socket

    def docker(self, *argv, check=True):
        return subprocess.run(['docker', '--host', 'unix://' + self.socket, *argv],
            cwd=self.args.repo, env=self.env, capture_output=True, text=True, timeout=20, check=check)

    def owned(self):
        return self.docker('ps', '-aq', '--no-trunc', '--filter', 'label=' + self.label).stdout.split()

    def inspect(self, cid):
        fmt = ('{"id":{{json .Id}},"name":{{json .Name}},"image":{{json .Image}},'
               '"state":{{json .State}},"labels":{{json .Config.Labels}},'
               '"entrypoint":{{json .Config.Entrypoint}},"cmd":{{json .Config.Cmd}},'
               '"mounts":{{json .Mounts}},"network":{{json .HostConfig.NetworkMode}},'
               '"readonly":{{json .HostConfig.ReadonlyRootfs}},"user":{{json .Config.User}},'
               '"cap_drop":{{json .HostConfig.CapDrop}}}')
        result = self.docker('inspect', '--format', fmt, cid, check=False)
        if result.returncode:
            assert any(text in result.stderr.lower() for text in ('no such object', 'no such container')), result.stderr
            return None
        value = json.loads(result.stdout)
        assert value['labels']['io.marker.api-owner'] == self.owner
        return value

    def observe(self):
        while not self.stop_observer.is_set():
            try:
                for cid in self.owned():
                    row = self.inspect(cid)
                    if row is not None:
                        saved = self.observed.setdefault(row['id'], {'first': row, 'states': []})
                        saved['last'] = row
                        if row['state']['Status'] not in saved['states']:
                            saved['states'].append(row['state']['Status'])
            except Exception as error:
                self.observe_errors.append(repr(error))
            self.stop_observer.wait(.1)

    def start(self, label):
        assert self.process is None and self.event_process is None
        assert not self.owned(), 'Fresh synthetic owner already has containers'
        self.event_process = subprocess.Popen([
            'docker', '--host', 'unix://' + self.socket, 'events', '--since', str(int(time.time())),
            '--filter', 'type=container', '--filter', 'label=' + self.label, '--format', '{{json .}}'],
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)

        def events():
            for line in self.event_process.stdout:
                try:
                    item = json.loads(line)
                    actor = item.get('Actor', {})
                    attrs = actor.get('Attributes', {})
                    self.lifecycle.append({'id': actor.get('ID'), 'action': item.get('Action'),
                        'time_nano': item.get('timeNano'), 'name': attrs.get('name'),
                        'image': attrs.get('image'), 'owner': attrs.get('io.marker.api-owner'),
                        'attempt': attrs.get('io.marker.attempt'), 'session': attrs.get('io.marker.session')})
                except Exception as error:
                    self.observe_errors.append('events: ' + repr(error))
        self.event_thread = threading.Thread(target=events, daemon=True)
        self.event_thread.start()
        self.observer = threading.Thread(target=self.observe, daemon=True)
        self.observer.start()
        self.log = (self.args.output / (label + '-api.log')).open('w')
        command = [str(self.args.api_binary), '--data-dir', str(self.args.data), '--bind', '127.0.0.1:0',
                   '--cad-python', str(self.args.cad_python), '--docker-socket', self.socket,
                   '--agent-image', self.args.cad_image, '--source-agent-image', self.args.source_image,
                   '--scripted-replay']
        self.process = subprocess.Popen(command, cwd=self.args.repo, env=self.env,
            stdout=subprocess.PIPE, stderr=self.log, text=True)
        self.starts.append({'label': label, 'pid': self.process.pid, 'command': command,
            'env_keys': sorted(self.env), 'model_configuration': False, 'managed_offline_source_agent': True})
        with selectors.DefaultSelector() as selector:
            selector.register(self.process.stdout, selectors.EVENT_READ)
            assert selector.select(30), 'API startup timed out'
            line = self.process.stdout.readline().strip()
        assert line.startswith('LISTENING http://127.0.0.1:'), line
        self.url = line.removeprefix('LISTENING ')

    def stop_observation(self):
        self.stop_observer.set()
        errors = []
        try:
            if self.observer is not None:
                self.observer.join(timeout=45)
                if self.observer.is_alive():
                    errors.append('Container observer did not stop')
        finally:
            if self.event_process is not None:
                process = self.event_process
                forced = False
                if process.poll() is None:
                    process.terminate()
                try:
                    code = process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    forced = True
                    process.kill()
                    code = process.wait(timeout=10)
                self.event_thread.join(timeout=10)
                process.stdout.close()
                absent = not Path('/proc/' + str(process.pid)).exists()
                self.event_reader_exit = {'pid': process.pid, 'exit_code': code,
                                         'forced': forced, 'process_absent': absent}
                if self.event_thread.is_alive() or not absent:
                    errors.append('Docker lifecycle reader did not stop')
        assert not errors, errors

    def cleanup_owned(self):
        before = self.owned()
        for cid in before:
            assert re.fullmatch('[0-9a-f]{64}', cid)
            assert self.inspect(cid) is not None
            self.docker('rm', '--force', cid)
            assert self.inspect(cid) is None
        after = self.owned()
        assert not after
        return {'owner': self.owner, 'before_final_cleanup': before, 'after_final_cleanup': after}


def assets(http, preview, destination=None):
    summary, contents = {}, {}
    for item in preview['snapshot']['artifacts']:
        raw, _ = http.request('GET', item['download_url'], raw=True)
        assert digest(raw) == item['sha256'] and len(raw) == item['byte_length']
        summary[item['name']] = {'sha256': digest(raw), 'byte_length': len(raw)}
        contents[item['name']] = raw
        if destination is not None:
            path = destination / item['name']
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)
    return summary, contents


def attempt_events(http, sid, aid):
    return [row for row in http.get(f'/v1/sessions/{sid}/events') if row['attempt_id'] == aid]


def stopped_container(http, cid):
    return http.inspect(cid) is None


def paused(http, attempt):
    value = http.get('/v1/attempts/' + attempt['id'])
    assert value['state'] == 'running', value
    row = http.inspect('marker-agent-' + attempt['id'])
    if row is None or not row['state']['Running']:
        return None
    logs = http.docker('logs', row['id'], check=False)
    if logs.returncode:
        return None
    if 'READY source-patch' not in logs.stdout.splitlines():
        return None
    # The checkpoint can commit between the first GET and reading READY.
    value = http.get('/v1/attempts/' + attempt['id'])
    assert value['state'] == 'running', value
    assert value['checkpoint'] is not None
    return {'attempt': value, 'container': row, 'stdout': logs.stdout, 'stderr': logs.stderr}


def completed_attempt(http, aid):
    row = http.get('/v1/attempts/' + aid)
    assert row['state'] in ('running', 'completed'), row
    return row if row['state'] == 'completed' else None


def check_clock(timing, *, incomplete=False):
    assert isinstance(timing['started_unix_ms'], int) and timing['started_unix_ms'] > 0
    if incomplete:
        assert timing['elapsed_ms'] is None, 'Unfinished timing must not be invented as zero'
    else:
        assert isinstance(timing['elapsed_ms'], int) and 0 <= timing['elapsed_ms'] <= 600_000
    assert timing['started_unix_ms'] <= int(time.time() * 1000) + 1000


def check_trace(trace, selected, first, message, events, first_events, captured, candidate, *, resumed):
    assert trace['schema'] == 'feedback-operation-trace/v1'
    assert trace['selected_attempt_id'] == selected['id']
    assert trace['input_revision'] == selected['input_revision']
    assert trace['cutoff_event_id'] == captured['receipt']['manifest']['cutoff']['events_through']
    assert trace['timing_inference'] == 'none' and trace['other_attempt_tool_and_cad_records'] == 'excluded'
    assert not trace['truncated'] and trace['counts']['omitted_trace_events'] == 0
    assert all(trace['counts'][key] == 0 for key in
               ('invalid_tool_records', 'invalid_cad_records', 'invalid_payloads', 'invalid_api_acceptance'))
    operation = trace['operation']
    assert operation['status'] == 'bound'
    assert operation['operation_id'] == message['submission_id']
    assert operation['message_id'] == message['id'] and operation['origin_attempt_id'] == first['id']
    assert operation['binding'] == ('explicit_resume' if resumed else 'direct')
    if resumed:
        chain = operation['resume_chain']
        assert len(chain) == 1 and chain[0]['attempt_id'] == selected['id']
        assert chain[0]['previous_attempt_id'] == first['id']
        assert chain[0]['event_id'] == events[0]['id']
    else:
        assert operation['resume_chain'] == []
    admission = trace['api_acceptance']
    assert admission['status'] == 'recorded'
    assert admission['attempt_id'] == first['id'] and admission['input_revision'] == first['input_revision']
    assert admission['event_id'] == first_events[0]['id']
    assert admission['record'] == first_events[0]['payload']['api_acceptance']
    assert admission['record']['operation_id'] == message['submission_id']
    assert admission['record']['message_id'] == message['id']
    assert admission['record']['observer'] == 'api'
    assert admission['record']['scope'] == 'decoded_message_validation_to_admission_before_commit'
    check_clock(admission['record'])
    tools = trace['agent_tools']
    assert tools['status'] == 'recorded' and tools['observer'] == 'agent_reported'
    by_id = {row['id']: row for row in events}
    for row in tools['records']:
        assert row['attempt_id'] == selected['id'] and row['input_revision'] == selected['input_revision']
        assert row['timing'] == by_id[row['event_id']]['payload']['tool_timing']
        assert row['timing']['status'] == ('started' if resumed else 'completed')
        assert row['interval_status'] == ('end_not_recorded' if resumed else 'recorded')
        check_clock(row['timing'], incomplete=resumed)
    names = [row['timing']['tool'] for row in tools['records']]
    assert names == (['build_source'] if resumed else ['list_source', 'read_source', 'patch_source']), names
    assert len({row['timing']['call_id'] for row in tools['records']}) == len(names)
    assert {row['call_id'] for row in tools['coverage']} == {row['timing']['call_id'] for row in tools['records']}
    assert all(row['start_records'] == int(resumed) and row['end_records'] == int(not resumed)
               and row['interval_status'] == ('end_not_recorded' if resumed else 'start_event_not_recorded')
               for row in tools['coverage'])
    builds = trace['cad_builds']
    assert builds['observer'] == 'api_coordinator' and builds['kernel_elapsed'] == 'not_recorded'
    if resumed:
        assert builds['status'] == 'recorded' and len(builds['records']) == 3
        assert [row['cad_trace']['phase'] for row in builds['records']] == ['requested', 'finished', 'archived']
        for row in builds['records']:
            assert row['attempt_id'] == selected['id'] and row['input_revision'] == selected['input_revision']
            cad = row['cad_trace']
            assert cad == by_id[row['event_id']]['payload']['cad_trace']
            assert cad['tool_call_id'] == tools['records'][0]['timing']['call_id']
            check_clock(cad, incomplete=cad['phase'] == 'requested')
            if cad['phase'] == 'requested':
                assert cad['preview_id'] is None and cad['source_commit_id'] is None
                assert cad['runner'] == {'status': 'not_started', 'container_id': None, 'elapsed_ms': None}
                assert cad['outcome'] == 'running' and cad['cleanup_confirmed'] is None
            else:
                assert cad['runner']['status'] == 'exited_success' and re.fullmatch('[0-9a-f]{64}', cad['runner']['container_id'])
                assert isinstance(cad['runner']['elapsed_ms'], int) and 0 <= cad['runner']['elapsed_ms'] <= cad['elapsed_ms']
                assert cad['cleanup_confirmed'] and cad['outcome'] == 'succeeded' and cad['error_code'] is None
                assert cad['preview_id'] == (candidate['id'] if cad['phase'] == 'archived' else None)
                assert cad['source_commit_id'] == (candidate['source_commit_id'] if cad['phase'] == 'archived' else None)
        build_ids = {row['cad_trace']['build_id'] for row in builds['records']}
        assert len(build_ids) == 1
        assert builds['coverage'] == [{'build_id': next(iter(build_ids)), 'request_recorded': True,
                                      'finish_recorded': True, 'archive_recorded': True, 'interval_status': 'recorded'}]
    else:
        assert builds['status'] == 'not_recorded' and builds['records'] == [] and builds['coverage'] == []


def verify(http, args, report):
    sid = http.post('/v1/sessions', {})['id']
    root = '/v1/sessions/' + sid
    old = []
    for variant in ('v1', 'v2'):
        imported = start_attempt(http, sid, old[-1]['id'] if old else None, 'Import public archived fixture bytes; no CAD generation')
        preview = http.post('/v1/attempts/' + imported['id'] + '/previews', {
            'input_revision': imported['input_revision'], 'snapshot': bundle(variant, sample_root=args.fixture)})
        finish(http, imported, 'completed')
        old.append(preview)
    base = old[-1]
    old_assets = {preview['id']: assets(http, preview, args.output / 'old' / preview['id'])[0] for preview in old}
    base_source, _ = http.request('GET', f"/v1/previews/{base['id']}/artifacts/source/model.py", raw=True)
    assert base_source.count(b'"fan_opening_radius": 13.0,') == 1
    expected_source = base_source.replace(b'"fan_opening_radius": 13.0,', b'"fan_opening_radius": 10.0,', 1)
    assert base['sample_recess_wall'] == 'fan-seat/face-0011'
    saved_annotation = http.post(f"/v1/previews/{base['id']}/annotations", {
        'reference': {'preview_id': base['id'], 'kind': 'face', 'entity_id': base['sample_recess_wall']},
        'text': '公开合成版本引用：本轮明确文字要求只修改中心开口半径。'})
    revision = http.get(root)['input_revision']
    message_input = {'submission_id': str(uuid4()), 'text': PROMPT,
        'attachments': [{'id': saved_annotation['id'], 'preview_id': base['id'],
                         'source': {'kind': 'annotation', 'annotation_id': saved_annotation['id']}}],
        'source_context': {'base_preview_id': base['id'], 'source_commit_id': base['source_commit_id'],
                           'expected_input_revision': revision}}
    message = http.post(root + '/messages', message_input)
    assert message['source_dispatch']['status'] == 'accepted'
    aid1 = message['source_dispatch']['attempt_id']
    first = http.get('/v1/attempts/' + aid1)
    hold = wait('A1 accepted patch and existing coordinator pause', lambda: paused(http, first))
    first = hold['attempt']
    goal = json.loads(first['goal'])
    assert goal['text'] == PROMPT and goal['source_commit_id'] == base['source_commit_id']
    assert goal['message']['message_id'] == message['id'] and len(goal['message']['attachments']) == 1
    assert goal['message']['attachments'][0]['attachment'] == message['attachments'][0]
    assert goal['message']['attachments'][0]['source_commit_id'] == base['source_commit_id']
    assert goal['message']['attachments'][0]['cad_identity'] == base['cad_identity']
    checkpoint = first['checkpoint']
    assert checkpoint['schema'] == 'cad-source-dialogue-checkpoint/v1'
    assert checkpoint['base_preview_id'] == base['id'] and checkpoint['source_commit_id'] == base['source_commit_id']
    assert len(checkpoint['patches']) == 1 and checkpoint['files']['model.py'].encode() == expected_source
    assert checkpoint['patches'][0]['sha256'] == digest(expected_source)
    before_retry = http.state(sid)
    assert http.post(root + '/messages', message_input, expected=200) == message
    assert http.state(sid) == before_retry
    events1 = attempt_events(http, sid, aid1)
    assert [row['payload']['source_tool']['tool'] for row in events1 if row['payload'].get('source_tool')] == ['list_source', 'read_source', 'patch_source']
    assert not any(row['payload'].get('stage') == 'cad_build' or row['kind'] == 'preview' for row in events1)
    checkpoint_event = next(row for row in events1 if row['kind'] == 'checkpoint')
    captured1 = capture(http, sid, capture_body(checkpoint_event['id'], aid1, base['id'], message['id']))
    assert not any((row.get('name') or '').startswith('marker-cad-source-') for row in http.lifecycle)
    a1_core = http.get(capture_path(sid, captured1['receipt']['id']))
    report['before_resume'] = {'session_id': sid, 'message_input': message_input, 'message': message,
        'attempt': first, 'events': events1, 'pause': hold, 'capture': captured1,
        'base': base, 'old_assets': old_assets, 'same_submission_retry_no_event': True,
        'no_CAD_before_capture': True}
    write(args.output / 'before-resume.json', report['before_resume'])

    second = http.post('/v1/attempts/' + aid1 + '/replace-agent', {'input_revision': first['input_revision']})
    aid2 = second['id']
    assert aid2 != aid1 and second['input_revision'] == first['input_revision'] + 1
    assert second['workspace_path'] != first['workspace_path']
    assert second['checkpoint'] == checkpoint and second['goal'] == first['goal']
    assert http.get('/v1/attempts/' + aid1)['state'] == 'superseded'
    wait('A1 coordinator removed by managed explicit replacement', lambda: stopped_container(http, hold['container']['id']))
    second = wait('A2 completes its one real isolated CAD build', lambda: completed_attempt(http, aid2), seconds=150)
    wait('managed containers clean after A2 completion', lambda: not http.owned(), seconds=45)
    events2 = attempt_events(http, sid, aid2)
    assert events2[0]['kind'] == 'attempt_resumed' and events2[0]['payload']['previous_attempt_id'] == aid1
    assert not any(row['payload'].get('source_tool') for row in events2), 'Resume must not invent/replay list/read/patch'
    assert sum(row['payload'].get('tool_timing', {}).get('tool') == 'build_source' for row in events2) == 1
    assert sum(row['payload'].get('cad_trace') is not None for row in events2) == 3
    previews = http.get(root + '/previews')
    children = [preview for preview in previews if preview['id'] not in old_assets]
    assert len(children) == 1
    candidate = children[0]
    assert candidate['attempt_id'] == aid2 and candidate['base_preview_id'] == base['id']
    assert candidate['parameters']['fan_opening_radius'] == 10
    candidate_assets, candidate_bytes = assets(http, candidate, args.output / 'candidate')
    assert candidate_bytes['source/model.py'] == expected_source
    assert all(name in candidate_assets and candidate_assets[name]['byte_length'] > 0 for name in ('model.brep', 'model.step', 'model.glb', 'model.stl'))
    source_version = http.get('/v1/previews/' + candidate['id'] + '/source-version')
    assert source_version['source']['parent_commit_id'] == base['source_commit_id']
    assert http.get(root)['current_preview_id'] == candidate['id']
    finished_event = next(row for row in reversed(events2) if row['kind'] == 'attempt_finished')
    captured2 = capture(http, sid, capture_body(finished_event['id'], aid2, candidate['id']))
    report['after_CAD'] = {'attempt': second, 'events': events2, 'candidate': candidate,
                          'candidate_assets': candidate_assets, 'source_version': source_version,
                          'capture': captured2, 'real_CAD_builds': 1}
    write(args.output / 'after-CAD.json', report['after_CAD'])
    packages = []
    for label, captured in (('A1-before-CAD', captured1), ('A2-after-CAD', captured2)):
        export_request = {'submission_id': str(uuid4()), 'expected': '准确冻结这次操作的诊断过程。',
                          'actual': '公开合成显式恢复验收：' + label}
        receipt = http.post(capture_path(sid, captured['receipt']['id']) + '/export', export_request)
        package, contents = read_package(http, receipt, args.output / label)
        check_frozen(captured, package, contents)
        trace = json.loads(contents['events.json'])['operation_trace']
        check_trace(trace, second if label.startswith('A2') else first, first, message,
                    events2 if label.startswith('A2') else events1, events1, captured, candidate,
                    resumed=label.startswith('A2'))
        if label.startswith('A1'):
            assert aid2.encode() not in contents['events.json']
            assert candidate['id'].encode() not in contents['events.json']
        packages.append({'label': label, 'receipt': receipt, 'trace': trace, 'sha256': package['sha256'],
                         'events_sha256': digest(contents['events.json'])})
    assert http.get(capture_path(sid, captured1['receipt']['id'])) == a1_core
    assert packages[0]['trace']['api_acceptance'] == packages[1]['trace']['api_acceptance']
    final_before_retry = http.state(sid)
    assert http.post(root + '/messages', message_input, expected=200) == message
    assert http.state(sid) == final_before_retry
    assert len(http.messages(sid)) == 1
    for preview in old:
        assert assets(http, preview)[0] == old_assets[preview['id']]
    return {'session_id': sid, 'message': message, 'first': first, 'second': second,
        'explicit_retry_entrypoint': '/v1/attempts/{id}/replace-agent', 'no_crash_or_stop': True,
        'candidate': candidate, 'candidate_assets': candidate_assets, 'source_version': source_version,
        'events_A1': events1, 'events_A2': events2, 'captures': [captured1, captured2], 'exports': packages,
        'old_archives_unchanged': True, 'message_UUID_retry_creates_no_new_attempt_or_event': True,
        'new_CAD_builds': 1, 'new_candidates': 1}


def validate_runtime(http, verification):
    creates = [row for row in http.lifecycle if row['action'] == 'create']
    cad = [row for row in creates if (row.get('name') or '').startswith('marker-cad-source-')]
    agents = [row for row in creates if (row.get('name') or '').startswith('marker-agent-')]
    assert len(cad) == 1 and len(agents) == 2, creates
    archived = verification['exports'][1]['trace']['cad_builds']['records'][-1]['cad_trace']
    assert archived['runner']['container_id'] == cad[0]['id']
    aid1, aid2 = verification['first']['id'], verification['second']['id']
    old_agent = next(row for row in agents if row['attempt'] == aid1)
    new_agent = next(row for row in agents if row['attempt'] == aid2)
    destroyed = [row['time_nano'] for row in http.lifecycle if row['id'] == old_agent['id'] and row['action'] == 'destroy']
    started = [row['time_nano'] for row in http.lifecycle if row['id'] == new_agent['id'] and row['action'] == 'start']
    assert len(destroyed) == len(started) == 1 and destroyed[0] < started[0]
    assert not http.observe_errors, http.observe_errors
    for created in creates:
        row = http.observed[created['id']]['first']
        is_cad = row['name'].startswith('/marker-cad-source-')
        assert row['image'] == (http.args.cad_image if is_cad else http.args.source_image)
        assert row['network'] == 'none' and row['readonly'] and 'ALL' in row['cap_drop']
        assert row['labels']['io.marker.api-owner'] == http.owner
        for mount in row['mounts']:
            assert Path(mount['Source']).is_relative_to(http.args.data), mount
            assert mount['Source'] != str(http.args.data), mount
            assert mount['Destination'] in ('/work', '/run/marker-agent.sock'), mount
        if is_cad:
            assert row['mounts'] == [], row
        else:
            assert {mount['Destination'] for mount in row['mounts']} == {'/work', '/run/marker-agent.sock'}
            assert all(mount['RW'] == (mount['Destination'] == '/work') for mount in row['mounts'])
        assert http.inspect(created['id']) is None
    return {'agent_creates': len(agents), 'CAD_creates': len(cad),
            'A1_destroy_before_A2_start': True, 'all_exact_CIDs_absent': True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, default=ROOT)
    parser.add_argument('--api-binary', type=Path, required=True)
    parser.add_argument('--source-image', required=True)
    parser.add_argument('--cad-image', default=CAD_IMAGE)
    parser.add_argument('--cad-python', type=Path, default=Path(CAD_PYTHON))
    parser.add_argument('--socket', default='/var/run/docker.sock')
    parser.add_argument('--fixture', type=Path)
    parser.add_argument('--data', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    for name in ('repo', 'api_binary', 'cad_python', 'data', 'output'):
        setattr(args, name, getattr(args, name).resolve())
    args.fixture = (args.fixture or args.repo / 'artifacts/cad-sample').resolve()
    assert args.data.is_relative_to('/tmp') and not args.data.exists()
    assert not args.output.exists()
    assert all(re.fullmatch(r'sha256:[0-9a-f]{64}', value) for value in (args.cad_image, args.source_image))
    args.output.mkdir(parents=True)
    http = ManagedHTTP(args)
    report = {'status': 'running', 'data_dir': str(args.data), 'api_sha256': digest(args.api_binary.read_bytes()),
              'script_sha256': digest(Path(__file__).read_bytes()), 'env_keys': sorted(http.env),
              'scope': 'One ordinary offline source message, explicit managed retry, real CAD; no model/slice/browser/crash/stop',
              'owner': http.owner, 'images': {}}
    exit_code = 1
    try:
        for image in (args.cad_image, args.source_image):
            record = json.loads(http.docker('image', 'inspect', '--format',
                '{"id":{{json .Id}},"entrypoint":{{json .Config.Entrypoint}},"os":{{json .Os}}}', image).stdout)
            assert record['id'] == image
            report['images'][image] = record
        assert report['images'][args.source_image]['entrypoint'] == ['/usr/local/bin/source-recovery-gate']
        http.start('operation-trace')
        report['verification'] = verify(http, args, report)
        report['status'], exit_code = 'passed', 0
    except Exception:
        report['status'] = 'failed'
        report['exception'] = traceback.format_exc()
    finally:
        for label, action in (('api', http.stop), ('observation', http.stop_observation)):
            try:
                action()
            except Exception:
                report['status'], exit_code = 'failed', 1
                report[label + '_cleanup_exception'] = traceback.format_exc()
        try:
            report['owned_cleanup'] = http.cleanup_owned()
            if report['status'] == 'passed':
                assert not report['owned_cleanup']['before_final_cleanup'], 'Product left owned containers'
                report['runtime_verification'] = validate_runtime(http, report['verification'])
        except Exception:
            report['status'], exit_code = 'failed', 1
            report['owned_cleanup_exception'] = traceback.format_exc()
        report['api_starts'], report['api_exits'] = http.starts, http.exits
        report['event_reader_exit'] = http.event_reader_exit
        report['lifecycle'], report['observed'], report['observer_errors'] = http.lifecycle, http.observed, http.observe_errors
        report['http_requests'] = http.requests
        report['api_processes_absent'] = all(not Path('/proc/' + str(row['pid'])).exists() for row in http.starts)
        if not report['api_processes_absent']:
            report['status'], exit_code = 'failed', 1
        write(args.output / 'report.json', report)
    print(json.dumps({'status': report['status'], 'report': str(args.output / 'report.json'),
                      'report_sha256': digest((args.output / 'report.json').read_bytes())}))
    raise SystemExit(exit_code)


if __name__ == '__main__':
    main()
