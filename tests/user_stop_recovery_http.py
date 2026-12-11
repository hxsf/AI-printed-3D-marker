#!/usr/bin/env python3
"""Recover a sealed stop through the real launcher; leave an unsealed stop blocked.

One real source CAD job is stopped after export. A transparent test-only Docker
gate holds its final Agent removal after the supervisor's durable recovery seal.
A second session is stopped while its Agent launch has not reached Docker.
Only the API is killed. The original deploy/workbench restarts the same fresh
store, then one explicit corrected request builds a real candidate from the old
archive. No database edits, model calls, browser, slicing, or image builds.
"""
import argparse
import ast
import json
import math
import os
from pathlib import Path
import re
import selectors
import shutil
import subprocess
import sys
import time
import traceback

from source_inflight_recovery_http import digest, process_start, save, wait
from user_stop_http import StopAcceptance, CAD_GATE, SOURCE_AGENT, fixed_attempt, same_stop_identity


ROOT = Path(__file__).resolve().parents[1]
RELEASE = 'sha256:b8949e377adc51812ef38aff8b31659956501430bf1fb293e2deca8df152addd'


def atomic(path, value):
    temporary = path.with_suffix('.tmp')
    save(temporary, value)
    temporary.replace(path)


def live_process(pid, ticks):
    try:
        fields = (Path('/proc') / str(pid) / 'stat').read_text().rpartition(')')[2].split()
        return fields[0] != 'Z' and int(fields[19]) == ticks
    except (FileNotFoundError, ProcessLookupError):
        return False


def gate_source(real_docker, control, records):
    """No synthetic Docker output: forward real argv or abort after API death."""
    return f'''#!{sys.executable}
import json, os, re, sys, time
from pathlib import Path
REAL = {str(real_docker)!r}
CONTROL = Path({str(control)!r})
RECORDS = Path({str(records)!r})
def stat(pid):
    try:
        fields=(Path('/proc')/str(pid)/'stat').read_text().rpartition(')')[2].split()
        return None if fields[0]=='Z' else int(fields[19])
    except (FileNotFoundError, ProcessLookupError):
        return None
def write(path, record):
    pending=path.with_suffix('.tmp')
    pending.write_text(json.dumps(record,ensure_ascii=False,indent=2)+'\\n')
    pending.replace(path)
args=sys.argv[1:]
cfg=json.loads(CONTROL.read_text()) if CONTROL.is_file() else {{}}
role=None
if cfg.get('armed') and os.getppid()==cfg.get('api_pid') and stat(os.getppid())==cfg.get('api_start_ticks'):
    if len(args)==5 and args[:2]==['--host',cfg['host']] and args[2:4]==['rm','--force'] and args[4] in (cfg.get('a_agent_name'),cfg.get('a_agent_cid')):
        role='a_agent_rm'
    if len(args)>4 and args[:3]==['--host',cfg['host'],'run'] and '--detach' in args:
        labels=[args[i+1] for i,x in enumerate(args[:-1]) if x=='--label']
        if 'io.marker.api-owner='+cfg['owner'] in labels and 'io.marker.session='+cfg.get('b_session','') in labels:
            role='b_agent_run'
if role:
    record={{'role':role,'argv':args,'pid':os.getpid(),'process_start_ticks':stat(os.getpid()),'api_pid':os.getppid(),'api_start_ticks':stat(os.getppid()),'observed_unix_ns':time.time_ns(),'forwarded':False,'status':'held_before_real_docker'}}
    path=RECORDS/(role+'.json')
    write(path,record)
    deadline=time.monotonic()+25
    while time.monotonic()<deadline:
        if stat(record['api_pid'])!=record['api_start_ticks']:
            record.update(status='aborted_after_api_exit',finished_unix_ns=time.time_ns())
            write(path,record)
            raise SystemExit(97)
        current=json.loads(CONTROL.read_text())
        if not current.get('armed'):
            record.update(status='released_to_real_docker',forwarded=True,finished_unix_ns=time.time_ns())
            write(path,record)
            break
        time.sleep(.025)
    else:
        record.update(status='gate_timeout_not_forwarded',finished_unix_ns=time.time_ns())
        write(path,record)
        raise SystemExit(98)
os.execv(REAL,[REAL,*args])
'''


class RecoveryAcceptance(StopAcceptance):
    def __init__(self, args, report):
        super().__init__(args, args.data, report)
        self.control = args.output / 'docker-gate-control.json'
        self.gate_records = args.output / 'docker-gates'
        self.gate_records.mkdir()
        self.gate_bin = args.output / 'gate-bin'
        self.gate_bin.mkdir()
        real = shutil.which('docker', path=self.env['PATH'])
        assert real and Path(real).is_file()
        wrapper = self.gate_bin / 'docker'
        wrapper.write_text(gate_source(real, self.control, self.gate_records))
        wrapper.chmod(0o700)
        atomic(self.control, {'armed': False})
        self.env['PATH'] = str(self.gate_bin) + ':' + self.env['PATH']
        self.report['docker_gate'] = {'path': str(wrapper), 'sha256': digest(wrapper.read_bytes()),
                                     'real_docker': real, 'scope': 'Exact initial API parent and two explicitly armed targets only'}
        self.bambu_records = args.output / 'bambu-preflight-cids'
        self.prepare_launcher()

    def prepare_launcher(self):
        source = self.args.bin_dir / 'marker-api'
        target = self.args.repo / 'target/release/marker-api'
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            assert digest(target.read_bytes()) == digest(source.read_bytes()), 'Refuse to replace a different worktree binary'
        else:
            shutil.copy2(source, target)
        assert os.access(target, os.X_OK)
        original = self.args.bambu_wrapper.read_text()
        pattern = r'^RECORDS = Path\([^\n]+\)$'
        replacement = 'RECORDS = Path(' + repr(str(self.bambu_records)) + ')'
        copied, count = re.subn(pattern, replacement, original, flags=re.MULTILINE)
        assert count == 1
        adapter = self.args.output / 'bambu-preflight.py'
        adapter.write_text(copied)
        adapter.chmod(0o700)
        self.launcher_env = {**self.env,
            'MARKER_DATA_DIR': str(self.data), 'MARKER_BIND': '127.0.0.1:0',
            'MARKER_WEB_DIR': str(self.args.web_dist), 'MARKER_CAD_PYTHON': sys.executable,
            'MARKER_DOCKER_SOCKET': self.args.socket, 'MARKER_SCRIPTED_REPLAY': '1',
            'MARKER_AGENT_IMAGE': self.args.release_image, 'BAMBU_STUDIO': str(adapter),
            'BAMBU_PROFILES': str(self.args.bambu_profiles),
            'MARKER_SLICE_TEST_RUN_ID': 'stop-recovery-preflight-' + self.owner.split('=', 1)[1][:16]}
        self.report['launcher'] = {'command': [str(self.args.repo / 'deploy/workbench'), 'run'],
            'launcher_sha256': digest((self.args.repo / 'deploy/workbench').read_bytes()),
            'frozen_api': str(target), 'api_sha256': digest(target.read_bytes()),
            'web_dist': str(self.args.web_dist), 'web_index_sha256': digest((self.args.web_dist / 'index.html').read_bytes()),
            'cad_python': sys.executable, 'release_image': self.args.release_image,
            'bambu_wrapper_source_sha256': digest(self.args.bambu_wrapper.read_bytes()),
            'bambu_wrapper_sha256': digest(adapter.read_bytes()), 'bambu_profiles': str(self.args.bambu_profiles),
            'wrapper_only_change': 'RECORDS points to this run; real Bambu used for --help preflight only',
            'initial_entry': 'Official marker-api CLI with the already-verified separate CAD gate and source coordinator',
            'restart_entry': 'Unmodified deploy/workbench run; no source-agent flag injection'}

    def arm(self, b_session, agent):
        ticks = process_start(self.process.pid)
        assert ticks is not None
        atomic(self.control, {'armed': True, 'api_pid': self.process.pid,
            'api_start_ticks': ticks, 'host': 'unix://' + self.args.socket,
            'owner': self.owner.split('=', 1)[1], 'b_session': b_session,
            'a_agent_name': agent['name'].removeprefix('/'), 'a_agent_cid': agent['id']})

    def gate(self, role):
        path = self.gate_records / (role + '.json')
        return json.loads(path.read_text()) if path.is_file() else None

    def gates_aborted(self):
        rows = [self.gate(role) for role in ('a_agent_rm', 'b_agent_run')]
        return rows if all(row and row['status'] == 'aborted_after_api_exit'
                           and not row['forwarded'] and not live_process(row['pid'], row['process_start_ticks'])
                           for row in rows) else None

    def relaunch(self):
        assert self.process.poll() == -9
        self.process.stdout.close()
        assert self.gates_aborted()
        atomic(self.control, {'armed': False})
        command = [str(self.args.repo / 'deploy/workbench'), 'run']
        self.process = subprocess.Popen(command, cwd=self.args.repo, env=self.launcher_env,
                                        stdout=subprocess.PIPE, stderr=self.log, text=True)
        deadline = time.monotonic() + 140
        lines = []
        with selectors.DefaultSelector() as selector:
            selector.register(self.process.stdout, selectors.EVENT_READ)
            while time.monotonic() < deadline:
                if not selector.select(1):
                    assert self.process.poll() is None, ('Launcher exited before LISTENING', lines)
                    continue
                line = self.process.stdout.readline().strip()
                lines.append(line)
                if line.startswith('LISTENING http://127.0.0.1:'):
                    self.url = line.removeprefix('LISTENING ')
                    break
                assert self.process.poll() is None, ('Launcher exited before LISTENING', lines)
            else:
                raise AssertionError('Formal launcher restart timed out')
        self.report['restart'] = {'entry': command, 'api_pid': self.process.pid, 'url': self.url,
            'same_data_dir': str(self.data), 'same_owner': self.owner,
            'ready_time_ns': time.time_ns(), 'stdout': lines, 'docker_event_reader_reused': True}
        assert Path('/proc', str(self.process.pid), 'exe').resolve() == (self.args.repo / 'target/release/marker-api').resolve()

    def exact_absent(self, cid):
        assert re.fullmatch('[0-9a-f]{64}', cid)
        row = self.docker('inspect', '--format', '{{.Id}}', cid, check=False)
        assert row.returncode and ('no such object: ' + cid in row.stderr.lower()
                                   or 'no such container: ' + cid in row.stderr.lower()), row.stderr
        return {'id': cid, 'returncode': row.returncode, 'stderr': row.stderr.strip()}

    def close(self):
        active_gates = [row for role in ('a_agent_rm', 'b_agent_run')
                        if (row := self.gate(role)) and row['status'] == 'held_before_real_docker']
        if active_gates and self.process is not None and self.process.poll() is None:
            self.report['failure_teardown_api_kill'] = self.process.pid
            self.process.kill()
            self.process.wait(timeout=10)
        if active_gates:
            wait('test gate children abort after API death', lambda: all(
                not live_process(row['pid'], row['process_start_ticks']) for row in active_gates), 5)
        atomic(self.control, {'armed': False})
        return super().close()

    def cleanup_preflight(self):
        # A startup-check timeout can kill the adapter before its finally block.
        # Clean only this test's exact run label, never a general Bambu prefix.
        run_id = self.launcher_env['MARKER_SLICE_TEST_RUN_ID']
        rows = self.docker('ps', '-aq', '--no-trunc', '--filter',
                           'label=io.marker.slice-test-run=' + run_id).stdout.split()
        removed = []
        for cid in rows:
            assert re.fullmatch('[0-9a-f]{64}', cid)
            fmt = '{"Id":{{json .Id}},"Labels":{{json .Config.Labels}}}'
            record = json.loads(self.docker('inspect', '--format', fmt, cid).stdout)
            assert record['Id'] == cid and record['Labels']['io.marker.slice-test-run'] == run_id
            assert re.fullmatch('[0-9a-f]{32}', record['Labels']['io.marker.slice-call'])
            self.docker('rm', '--force', cid)
            removed.append(self.exact_absent(cid))
        remaining = self.docker('ps', '-aq', '--no-trunc', '--filter',
                                'label=io.marker.slice-test-run=' + run_id).stdout.split()
        assert not remaining
        self.report['preflight_cleanup'] = {'run_id': run_id, 'before': rows,
                                            'removed': removed, 'remaining': remaining}
        if self.report['result'].startswith('passed'):
            assert not rows, 'A successful preflight must clean itself before test teardown'


def stop_record(test, case, expected):
    attempt = case['attempt']
    record = test.stop_request(case['session_id'], attempt['id'], attempt['input_revision'], expected=expected)
    value = record['response']
    assert value['status'] == 'accepted' and value['session_id'] == case['session_id']
    assert value['attempt_id'] == attempt['id'] and value['input_revision'] == attempt['input_revision']
    return record


def attempt_events(state, aid, kind):
    return [row for row in state['events'] if row['attempt_id'] == aid and row['kind'] == kind]


def verify(test):
    report = test.report
    a, b, idle = test.seed(), test.seed(), test.seed()
    report['cases'] = {'A': a, 'B': b, 'idle': idle}
    idle_before = test.session_evidence(idle['session_id'])
    old = test.begin(a, 12)
    wait('A source checkpoint', lambda: test.checkpoint(a))
    cad = wait('A real STEP/BREP export gate', lambda: test.gate_for(a))
    agent = test.inspect('marker-agent-' + old['id'])
    assert agent and agent['state']['Running']
    test.arm(b['session_id'], agent)
    blocked = test.begin(b, 11)
    run_gate = wait('B Agent run held before real Docker', lambda: test.gate('b_agent_run'))
    assert run_gate['status'] == 'held_before_real_docker' and not run_gate['forwarded']
    assert 'marker-agent-' + blocked['id'] in run_gate['argv'] and test.no_owned_attempt(blocked['id'])
    b_stop = stop_record(test, b, (202,))
    a_stop = stop_record(test, a, (202,))
    assert a_stop['response']['cleanup'] == b_stop['response']['cleanup'] == 'pending'
    rm_gate = wait('A final Agent removal held after seal', lambda: test.gate('a_agent_rm'))
    assert rm_gate['status'] == 'held_before_real_docker' and not rm_gate['forwarded']
    assert rm_gate['argv'][-1] == agent['id'], 'The sealed stop must delete the exact full CID'
    assert test.inspect(cad) is None
    assert test.inspect(agent['id'])['id'] == agent['id']
    before = {key: test.session_evidence(case['session_id']) for key, case in [('A', a), ('B', b), ('idle', idle)]}
    a_seals = attempt_events(before['A'], old['id'], 'attempt_stop_recovery_ready')
    assert len(a_seals) == 1
    assert a_seals[0]['payload'] == {'schema': 'managed-stop-recovery/v1',
        'input_revision': old['input_revision'], 'request_event_id': a_stop['response']['request_event_id'],
        'owner': test.owner.split('=', 1)[1], 'daemon_id': report['daemon_id'],
        'agent_container_id': agent['id'], 'cad_scope': 'drained'}
    assert not attempt_events(before['B'], blocked['id'], 'attempt_stop_recovery_ready')
    for key, attempt in [('A', old), ('B', blocked)]:
        assert not attempt_events(before[key], attempt['id'], 'attempt_stop_cleanup')
        assert test.attempt(attempt['id'])['state'] == 'failed'
    assert before['idle'] == idle_before
    frozen_a = test.attempt(old['id'])
    frozen_b = test.attempt(blocked['id'])
    inode = {'data': test.data.stat().st_ino, 'sqlite': (test.data / 'state.sqlite3').stat().st_ino}
    report['before_crash'] = {'sessions': before, 'A_stop': a_stop, 'B_stop': b_stop,
        'A_seal': a_seals[0], 'A_CAD': test.gates[cad], 'A_agent': test.inspect(agent['id']),
        'B_run_gate': run_gate, 'A_remove_gate': rm_gate, 'inodes': inode,
        'A_attempt': frozen_a, 'B_attempt': frozen_b}
    save(test.args.output / 'before-crash.json', report['before_crash'])
    pid = test.process.pid
    test.process.kill()
    test.process.wait(timeout=10)
    assert test.process.returncode == -9
    report['api_sigkill'] = {'pid': pid, 'returncode': -9, 'time_ns': time.time_ns()}
    report['gate_abort'] = wait('both transparent gates abort without forwarding', test.gates_aborted, 5)
    assert test.inspect(agent['id']) is not None and test.no_owned_attempt(blocked['id'])
    report['after_api_kill'] = {'A_agent': test.inspect(agent['id']), 'B_containers_absent': True}
    test.relaunch()
    assert inode == {'data': test.data.stat().st_ino, 'sqlite': (test.data / 'state.sqlite3').stat().st_ino}
    recovered = stop_record(test, a, (200,))
    blocked_receipt = stop_record(test, b, (200,))
    same_stop_identity(a_stop, recovered)
    same_stop_identity(b_stop, blocked_receipt)
    assert recovered['response']['cleanup'] == 'cleaned'
    assert blocked_receipt['response']['cleanup'] == 'blocked'
    assert isinstance(recovered['response']['cleanup_event_id'], int)
    assert isinstance(blocked_receipt['response']['cleanup_event_id'], int)
    report['after_restart_receipts'] = {'A': recovered, 'B': blocked_receipt}
    assert test.owned() == [], 'Restart must not automatically create a worker'
    report['old_agent_absent'] = test.exact_absent(agent['id'])
    after = {key: test.session_evidence(case['session_id']) for key, case in [('A', a), ('B', b), ('idle', idle)]}
    for key, attempt, frozen in [('A', old, frozen_a), ('B', blocked, frozen_b)]:
        assert fixed_attempt(test.attempt(attempt['id'])) == fixed_attempt(frozen)
        assert after[key]['session'] == before[key]['session']
        assert after[key]['previews'] == before[key]['previews'] and after[key]['messages'] == before[key]['messages']
        assert after[key]['events'][:-1] == before[key]['events']
        cleanup = after[key]['events'][-1]
        assert cleanup['kind'] == 'attempt_stop_cleanup' and cleanup['attempt_id'] == attempt['id']
        assert cleanup['payload']['status'] == ('cleaned' if key == 'A' else 'blocked')
    assert after['idle'] == idle_before
    refused = test.request('POST', '/v1/sessions/' + b['session_id'] + '/source-dialogues', {
        'expected_input_revision': blocked['input_revision'], 'base_preview_id': b['base']['id'],
        'text': '开口半径改为 10 mm'}, expected=409)
    assert refused['error']['code'] == 'agent_busy'
    assert test.session_evidence(b['session_id']) == after['B']
    report['unsealed_new_request_rejected'] = refused
    report['after_restart'] = after
    # All managed business starts so far belong to the single old A attempt.
    creates = [row for row in test.events if row.get('action') == 'create']
    assert len(creates) == 2 and {row['attempt'] for row in creates} == {old['id']}, creates
    successor = {key: value for key, value in a.items() if key not in ('attempt', 'request', 'checkpoint')}
    new = test.begin(successor, 10)
    assert new['base_preview_id'] == a['base']['id'] and new['input_revision'] == old['input_revision'] + 1
    assert json.loads(new['goal'])['text'] == '开口半径改为 10 mm'
    repeated = stop_record(test, a, (200,))
    assert repeated['response'] == recovered['response']
    assert test.get('/v1/sessions/' + a['session_id'])['current_attempt_id'] == new['id']
    wait('explicit corrected checkpoint', lambda: test.checkpoint(successor))
    assert successor['checkpoint']['files'] != a['checkpoint']['files']
    test.finish_case(successor, new, 10)
    wait('new A product cleanup complete', lambda: test.no_owned_attempt(new['id']), 20)
    for case in (a, b, idle):
        test.verify_all_old_assets(case)
        assert test.session_evidence(case['session_id'])['messages'] == case['messages_before_stop']
    assert test.session_evidence(b['session_id']) == after['B']
    assert test.session_evidence(idle['session_id']) == idle_before
    final_a = test.session_evidence(a['session_id'])
    assert stop_record(test, a, (200,))['response'] == recovered['response']
    assert test.session_evidence(a['session_id']) == final_a
    assert fixed_attempt(test.attempt(old['id'])) == fixed_attempt(frozen_a)
    assert attempt_events(final_a, old['id'], 'attempt_stop_recovery_ready') == a_seals
    assert len(attempt_events(final_a, old['id'], 'attempt_stop_cleanup')) == 1
    wait('four total managed business creates', lambda: len([e for e in test.events if e.get('action') == 'create']) >= 4, 5)
    creates = [row for row in test.events if row.get('action') == 'create']
    assert len(creates) == 4 and {row['attempt'] for row in creates} == {old['id'], new['id']}, creates
    assert all(row.get('image') == test.args.release_image for row in creates if row['attempt'] == new['id'])
    destroyed = wait('old Agent destroy event', lambda: next((row for row in test.events if row.get('id') == agent['id'] and row.get('action') == 'destroy'), None), 5)
    assert destroyed['time_nano'] < report['restart']['ready_time_ns']
    report.update(result='passed_sealed_stop_launcher_recovery', successor=successor, final_A=final_a,
        managed_creates=creates, old_A_destroy_before_LISTENING=destroyed,
        same_sqlite_inode=True, old_archives_and_messages_unchanged=True,
        unsealed_B_remains_blocked=True, idle_session_unchanged=True,
        no_automatic_attempt_or_CAD=True, old_stop_replay_leaves_successor=True)


def geometry_audit(test):
    """Inspect existing archived BREP; never execute make_model or rebuild CAD."""
    import cadquery as cq
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Cylinder
    case = test.report['successor']
    rows = {}
    for kind, pid, radius, assets in [('base', case['base']['id'], 13, case['old_assets']),
                                    ('candidate', case['candidate']['id'], 10, case['candidate_assets'])]:
        folder = test.args.output / 'downloads' / pid
        source, brep = folder / 'source/model.py', folder / 'model.brep'
        assert digest(brep.read_bytes()) == assets['model.brep']['sha256']
        assert digest(source.read_bytes()) == assets['source/model.py']['sha256']
        params = next(ast.literal_eval(n.value) for n in ast.parse(source.read_text()).body
                      if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == 'PARAMETERS' for t in n.targets))
        assert params['hole_centres'] == [[-18.0, -18.0], [-18.0, 18.0], [18.0, -18.0], [18.0, 18.0]]
        shape = cq.Shape.importBrep(str(brep))
        assert shape.isValid() and len(shape.Solids()) == 1
        cylinders = []
        for face in shape.Faces():
            surface = BRepAdaptor_Surface(face.wrapped)
            if surface.GetType() == GeomAbs_Cylinder:
                cylinder = surface.Cylinder()
                p, d = cylinder.Location(), cylinder.Axis().Direction()
                bbox = face.BoundingBox()
                cylinders.append({'axis_location_mm': [p.X(), p.Y(), p.Z()],
                    'axis_direction': [d.X(), d.Y(), d.Z()], 'radius_mm': cylinder.Radius(),
                    'z_range_mm': [bbox.zmin, bbox.zmax]})
        center = [row for row in cylinders if abs(row['axis_location_mm'][0]) < 1e-6 and abs(row['axis_location_mm'][1]) < 1e-6]
        assert len(center) == 1 and abs(center[0]['radius_mm'] - radius) < 1e-6
        assert abs(abs(center[0]['axis_direction'][2]) - 1) < 1e-6
        assert all(abs(a-b) < 1e-6 for a,b in zip(center[0]['z_range_mm'], [0, 6]))
        rows[kind] = {'preview_id': pid, 'brep_sha256': digest(brep.read_bytes()),
            'source_sha256': digest(source.read_bytes()), 'valid_single_solid': True,
            'volume_mm3': shape.Volume(), 'center_cylinder': center[0], 'all_cylinders': cylinders}
    delta = rows['candidate']['volume_mm3'] - rows['base']['volume_mm3']
    assert abs(delta - math.pi * (13**2 - 10**2) * 6) < 1e-6
    result = {'schema': 'stop-recovery-native-brep/v1', 'result': 'passed', 'records': rows,
        'source_location_evidence': 'Public model.py cuts default-axis center cylinder at (0,0,0) height6; mounting holes are at (+/-18,+/-18)',
        'volume_increase_mm3': delta, 'CAD_rebuild': False}
    save(test.args.output / 'postrun-geometry.json', result)
    test.report['geometry'] = result


def audit_bambu_preflight(test):
    records = []
    for path in sorted(test.bambu_records.glob('*.json')):
        row = json.loads(path.read_text())
        assert row['argv'] == ['--help'], 'This acceptance permits preflight only, never slicing'
        assert row['status'] == 'finished' and row['exit_code'] == 0
        assert row['input_before'] == row['input_after'] == {}
        assert row['inspect_created']['NetworkMode'] == 'none' and row['inspect_created']['ReadonlyRootfs']
        records.append({'record': str(path), 'sha256': digest(path.read_bytes()),
                        'absence': test.exact_absent(row['cid']), 'argv': row['argv']})
    assert len(records) == 1, 'Exactly one formal launcher preflight is expected'
    test.report['bambu_preflight_only'] = records


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, default=ROOT)
    parser.add_argument('--bin-dir', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--data', type=Path, required=True)
    parser.add_argument('--fixture', type=Path)
    parser.add_argument('--socket', default='/var/run/docker.sock')
    parser.add_argument('--cad-image', default=CAD_GATE)
    parser.add_argument('--source-agent-image', default=SOURCE_AGENT)
    parser.add_argument('--release-image', default=RELEASE)
    parser.add_argument('--web-dist', type=Path, default=ROOT / 'web/dist')
    parser.add_argument('--bambu-wrapper', type=Path, required=True)
    parser.add_argument('--bambu-profiles', type=Path, required=True)
    args = parser.parse_args()
    assert args.socket == '/var/run/docker.sock', 'The reused Bambu wrapper is pinned to this rootless daemon socket'
    for key in ('repo', 'bin_dir', 'output', 'data', 'web_dist', 'bambu_wrapper', 'bambu_profiles'):
        setattr(args, key, getattr(args, key).resolve())
    args.fixture = (args.fixture or args.repo / 'artifacts/cad-sample').resolve()
    assert not args.data.exists() and args.data.parent == Path('/tmp') and args.data.name.startswith('usr-')
    args.output.mkdir(parents=True, exist_ok=False)
    report = {'schema': 'sealed-stop-launcher-recovery/v1', 'result': 'incomplete',
        'script_sha256': digest(Path(__file__).read_bytes()), 'api_sha256': digest((args.bin_dir / 'marker-api').read_bytes()),
        'scope': 'One real pre-stop CAD and one explicit corrected CAD after same-store formal launcher restart; unsealed launch negative control; no model/browser/slicing/image build',
        'data_retained': str(args.data), 'cad_image': args.cad_image, 'source_agent_image': args.source_agent_image}
    test = None
    failure = None
    try:
        test = RecoveryAcceptance(args, report)
        report['images'] = {name: test.docker('image', 'inspect', '--format', '{{.Id}}', name).stdout.strip()
                            for name in (args.cad_image, args.source_agent_image, args.release_image)}
        assert all(name == value for name,value in report['images'].items())
        assert 'name=rootless' in json.loads(test.docker('info', '--format', '{{json .SecurityOptions}}').stdout)
        report['daemon_id'] = test.docker('info', '--format', '{{.ID}}').stdout.strip()
        test.start()
        verify(test)
        geometry_audit(test)
        audit_bambu_preflight(test)
    except BaseException:
        failure = traceback.format_exc()
        report.update(result='failed', traceback=failure)
    finally:
        save(args.output / 'stage-report.json', report)
        if test is not None:
            try:
                clean = test.close()
                if not clean or report['cleanup']['api_exit_code'] != 0:
                    report['result'] = 'failed'
                if report['result'].startswith('passed'):
                    assert report['cleanup']['before'] == report['cleanup']['removed'] == report['cleanup']['remaining'] == []
                    creates = [row for row in test.events if row.get('action') == 'create']
                    assert len(creates) == 4
                    report['all_business_CIDs_absent'] = [test.exact_absent(row['id']) for row in creates]
            except BaseException:
                report.update(result='failed', cleanup_exception=traceback.format_exc())
                save(args.output / 'http.json', test.network)
                save(args.output / 'docker-events.json', test.events)
                save(args.output / 'cad-gates.json', test.gates)
            try:
                test.cleanup_preflight()
            except BaseException:
                report.update(result='failed', preflight_cleanup_exception=traceback.format_exc())
        save(args.output / 'report.json', report)
    print(json.dumps({'result': report['result'], 'report': str(args.output / 'report.json')}))
    if failure:
        print(failure, file=sys.stderr)
    return 0 if report['result'] == 'passed_sealed_stop_launcher_recovery' else 1


if __name__ == '__main__':
    raise SystemExit(main())
