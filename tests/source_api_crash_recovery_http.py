#!/usr/bin/env python3
"""Kill only the API during a real source CAD gate; restart its same fresh store.

Requires an already-built acceptance CAD gate image and source coordinator.
No image build, browser, slicer, external model, or baseline CAD regeneration.
baseline captures cleaned containers plus the unreconciled running DB attempt;
fixed requires safe failure, old-revision fencing and zero new CAD workers/candidates.
The foreign-owner canary is created by this test and only sleeps; it is not CAD.
"""
import argparse
import json
from pathlib import Path
import selectors
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import traceback
from uuid import uuid4

from source_inflight_recovery_http import Acceptance, digest, process_start, save, wait


ROOT = Path(__file__).resolve().parents[1]


class CrashAcceptance(Acceptance):
    """Keep the original Docker event reader alive across the API SIGKILL."""
    canary_id = None

    def relaunch(self):
        assert self.process.poll() == -9, 'Only an observed API SIGKILL may use relaunch'
        self.process.stdout.close()
        command = self.report['api_command']
        assert command[command.index('--data-dir') + 1] == str(self.data)
        self.process = subprocess.Popen(command, cwd=self.args.repo, env=self.env,
            stdout=subprocess.PIPE, stderr=self.log, text=True)
        with selectors.DefaultSelector() as selector:
            selector.register(self.process.stdout, selectors.EVENT_READ)
            assert selector.select(30), 'Restarted API startup timed out'
            line = self.process.stdout.readline().strip()
        assert line.startswith('LISTENING http://127.0.0.1:'), line
        self.url = line.removeprefix('LISTENING ')
        self.report['restart'] = {'pid': self.process.pid, 'url': self.url,
            'same_data_dir': str(self.data), 'same_owner': self.owner,
            'ready_time_ns': time.time_ns(), 'docker_event_reader_reused': True}

    def canary(self):
        if not self.canary_id:
            return None
        fmt = ('{"id":{{json .Id}},"name":{{json .Name}},"image":{{json .Image}},'
               '"state":{{json .State}},"labels":{{json .Config.Labels}},'
               '"mounts":{{json .Mounts}},"network":{{json .HostConfig.NetworkMode}},'
               '"readonly":{{json .HostConfig.ReadonlyRootfs}},'
               '"entrypoint":{{json .Config.Entrypoint}},"cmd":{{json .Config.Cmd}}}')
        result = self.docker('inspect', '--format', fmt, self.canary_id, check=False)
        if result.returncode:
            assert any(text in result.stderr.lower() for text in ('no such object', 'no such container')), result.stderr
            return None
        row = json.loads(result.stdout)
        assert row['id'] == self.canary_id
        assert row['labels'].get('io.marker.api-owner') == self.canary_owner
        assert self.canary_owner != self.owner.split('=', 1)[1]
        assert row['labels'].get('io.marker.acceptance-canary') == self.canary_token
        assert row['entrypoint'] == ['/bin/sleep'] and row['cmd'] == ['180']
        assert row['network'] == 'none' and row['readonly'] and not row['mounts']
        return row

    def create_canary(self):
        self.canary_token = str(uuid4())
        self.canary_owner = digest((self.owner + self.canary_token).encode())
        self.canary_name = 'marker-cad-source-api-crash-canary-' + self.canary_token
        result = self.docker('create', '--name', self.canary_name, '--pull', 'never',
            '--label', 'io.marker.api-owner=' + self.canary_owner,
            '--label', 'io.marker.acceptance-canary=' + self.canary_token,
            '--network', 'none', '--read-only', '--cap-drop', 'ALL',
            '--security-opt', 'no-new-privileges', '--user', '65532:65532',
            '--log-driver', 'none', '--entrypoint', '/bin/sleep', self.args.cad_image, '180')
        self.canary_id = result.stdout.strip()
        assert len(self.canary_id) == 64
        self.docker('start', self.canary_id)
        row = self.canary()
        assert row['state']['Running']
        self.report['canary_before'] = row
        self.report['canary_note'] = 'Test-owned foreign API owner; sleep only, no CAD, no mounts, no network'

    def canary_unchanged(self):
        row = self.canary()
        old = self.report['canary_before']
        assert row and row['state']['Running']
        assert row['state']['Pid'] == old['state']['Pid']
        assert row['state']['StartedAt'] == old['state']['StartedAt']
        self.report['canary_after_restart'] = row

    def cleanup_canary(self):
        record = {'id': self.canary_id}
        if self.canary_id:
            row = self.canary()
            record['before'] = row
            if row:
                self.docker('rm', '-f', self.canary_id)
            record['absent'] = self.canary() is None
            assert record['absent']
        self.report['canary_cleanup'] = record

    def data_evidence(self, stage, case):
        """Only this run's newly-created synthetic SQLite and Git directory."""
        database = self.data / 'state.sqlite3'
        with sqlite3.connect(database.as_uri() + '?mode=ro', uri=True) as connection:
            connection.row_factory = sqlite3.Row
            integrity = connection.execute('PRAGMA quick_check').fetchone()[0]
            session = dict(connection.execute(
                'SELECT id,state,current_attempt_id,current_preview_id,input_revision FROM sessions WHERE id=?',
                (case['session_id'],)).fetchone())
            attempts = [dict(row) for row in connection.execute(
                'SELECT id,state,input_revision,base_preview_id,goal,workspace_path,checkpoint FROM attempts WHERE session_id=? ORDER BY rowid',
                (case['session_id'],))]
        assert integrity == 'ok'
        sources = self.data / 'model-sources'
        git_files = {str(path.relative_to(sources)): {'sha256': digest(path.read_bytes()), 'bytes': path.stat().st_size}
                     for path in sorted(sources.rglob('*')) if path.is_file()}
        assert git_files, 'The same-store source Git archive must exist'
        record = {'stage': stage, 'data_dir': str(self.data), 'quick_check': integrity,
            'data_inode': self.data.stat().st_ino, 'sqlite_inode': database.stat().st_ino,
            'session': session, 'attempts': attempts, 'source_git_files': git_files}
        save(self.args.output / ('data-' + stage + '.json'), record)
        return record


def verify(test):
    report = test.report
    case = test.seed()
    report['case'] = case
    historical_assets = {
        pid: case['old_assets'] if pid == case['base']['id'] else test.assets(test.get('/v1/previews/' + pid))
        for pid in case['seed_preview_ids']
    }
    report['historical_archive_hashes_before'] = historical_assets
    test.create_canary()
    old = test.begin(case, 12)
    wait('source checkpoint', lambda: test.checkpoint(case))
    old_cad = wait('real BREP/STEP gate', lambda: test.gate_for(case))
    cad_before = test.inspect(old_cad)
    agent_before = test.inspect('marker-agent-' + old['id'])
    assert cad_before['state']['Running'] and agent_before['state']['Running']
    agent_start_ticks = process_start(agent_before['state']['Pid'])
    assert agent_start_ticks is not None and test.gates[old_cad]['host_pid_start'] is not None
    root = '/v1/sessions/' + case['session_id']
    before = {'session': test.get(root), 'attempt': test.attempt(old['id']),
              'events': test.get(root + '/events'), 'previews': test.get(root + '/previews'),
              'source': test.get('/v1/previews/' + case['base']['id'] + '/source-version')}
    report['before_crash'] = {'http': before, 'cad': cad_before, 'agent': agent_before,
        'cad_gate': test.gates[old_cad], 'agent_host_pid_start_ticks': agent_start_ticks,
        'api_pid': test.process.pid}
    store_before = test.data_evidence('before-crash', case)
    save(test.args.output / 'before-crash.json', report['before_crash'])
    killed_pid = test.process.pid
    test.process.kill()  # SIGKILL the API process only; no docker kill here.
    test.process.wait(timeout=10)
    assert test.process.returncode == -9
    report['api_sigkill'] = {'pid': killed_pid, 'returncode': -9, 'time_ns': time.time_ns()}
    after_kill_cad = test.inspect(old_cad)
    assert after_kill_cad and after_kill_cad['state']['Running']
    report['after_api_kill'] = {'cad': after_kill_cad,
        'agent': test.inspect(agent_before['id']), 'canary': test.canary()}
    dead_store = test.data_evidence('api-dead', case)
    assert dead_store['session']['current_attempt_id'] == old['id']
    assert dead_store['session']['input_revision'] == old['input_revision']
    test.relaunch()
    wait('startup cleans old CAD', lambda: test.inspect(old_cad) is None, 10)
    wait('startup cleans old coordinator', lambda: test.inspect(agent_before['id']) is None, 10)
    wait('old CAD host PID gone', lambda: process_start(cad_before['state']['Pid']) != test.gates[old_cad]['host_pid_start'], 5)
    wait('old Agent host PID gone', lambda: process_start(agent_before['state']['Pid']) != agent_start_ticks, 5)
    report['old_host_processes_gone'] = {'cad_pid': cad_before['state']['Pid'],
        'cad_start_ticks': test.gates[old_cad]['host_pid_start'],
        'agent_pid': agent_before['state']['Pid'], 'agent_start_ticks': agent_start_ticks}
    test.canary_unchanged()
    base_assets_after = test.assets(case['base'])
    assert base_assets_after == case['old_assets']
    historical_after = {
        pid: base_assets_after if pid == case['base']['id'] else test.assets(test.get('/v1/previews/' + pid))
        for pid in case['seed_preview_ids']
    }
    assert historical_after == historical_assets
    report['historical_archive_hashes_after'] = historical_after
    report['historical_assets_unchanged'] = True
    assert test.get('/v1/previews/' + case['base']['id'] + '/source-version') == before['source']
    report['old_containers_removed_on_startup'] = True

    if test.args.mode == 'baseline':
        after = {'session': test.get(root), 'attempt': test.attempt(old['id']),
                 'events': test.get(root + '/events'), 'previews': test.get(root + '/previews')}
        for key in ('state', 'current_attempt_id', 'current_preview_id', 'input_revision'):
            assert after['session'][key] == before['session'][key]
        assert after['session']['state'] == after['attempt']['state'] == 'running'
        assert after['attempt'] == before['attempt']
        assert after['events'] == before['events'] and after['previews'] == before['previews']
        rejection = test.request('POST', '/v1/attempts/' + old['id'] + '/replace-agent',
            {'input_revision': old['input_revision']}, expected=409)
        assert rejection == {'error': {'code': 'agent_not_managed',
                                      'message': 'No managed Agent owns this session'}}
        assert test.get(root + '/events') == before['events']
        assert test.get(root)['input_revision'] == old['input_revision']
        assert test.owned() == [], 'Baseline must not silently start a replacement'
        report['after_restart'] = after
        report['replace_agent_rejection'] = rejection
        report['managed_map_boundary'] = '409 agent_not_managed proves this persisted session has no managed owner; map itself is not exposed'
        report['result'] = 'baseline_state_gap'
    else:
        after = {'session': test.get(root), 'attempt': test.attempt(old['id']),
                 'events': test.get(root + '/events'), 'previews': test.get(root + '/previews')}
        assert after['attempt']['state'] == 'failed' and after['session']['state'] == 'idle'
        for key in ('current_attempt_id', 'current_preview_id', 'input_revision'):
            assert after['session'][key] == before['session'][key]
        for key in ('id', 'input_revision', 'base_preview_id', 'goal', 'checkpoint', 'workspace_path'):
            assert after['attempt'][key] == before['attempt'][key]
        assert after['previews'] == before['previews']
        assert after['events'][:-1] == before['events']
        finish = after['events'][-1]
        assert finish['attempt_id'] == old['id'] and finish['kind'] == 'attempt_finished'
        assert finish['payload']['outcome'] == 'failed'
        report['startup_failure_event'] = finish
        assert test.owned() == [], 'Safe startup must not launch a new worker'
        report['after_restart'] = after
        report['result'] = 'fixed_safe_failure_passed'
    late_body = {'input_revision': old['input_revision'],
                 'message': 'Synthetic late event after API restart', 'preview_id': None}
    late = test.request('POST', '/v1/attempts/' + old['id'] + '/events', late_body,
                        expected=201 if test.args.mode == 'baseline' else 409)
    report['late_event_probe'] = {'request': late_body, 'response': late}
    if test.args.mode == 'fixed':
        assert late['error']['code'] == 'stale_attempt'
        assert test.get(root + '/events') == report['after_restart']['events']
    else:
        events_after_late = test.get(root + '/events')
        assert len(events_after_late) == len(before['events']) + 1
        report['events_after_late'] = events_after_late
    assert test.get(root + '/previews') == before['previews']
    assert test.attempt(old['id'])['checkpoint'] == case['checkpoint']
    assert test.get(root)['input_revision'] == old['input_revision']
    report['new_candidates'] = 0
    def destroyed_events():
        found = {row['id']: row for row in test.events if row.get('action') == 'destroy'
                 and row.get('id') in (old_cad, agent_before['id'])}
        return found if len(found) == 2 else None
    report['startup_destroy_events'] = wait('startup destroy events on continuous collector', destroyed_events, 5)
    assert all(row['time_nano'] < report['restart']['ready_time_ns']
               for row in report['startup_destroy_events'].values())
    cad_lifecycle = [row for row in test.events if row.get('action') in ('create', 'start')
                     and (row.get('name') or '').startswith('marker-cad-source-')]
    assert {row['id'] for row in cad_lifecycle} == {old_cad}
    assert {row['action'] for row in cad_lifecycle} == {'create', 'start'}
    assert all(row['time_nano'] < report['api_sigkill']['time_ns'] for row in cad_lifecycle)
    report['cad_create_start_events'] = cad_lifecycle
    report['new_cad_workers'] = 0  # Proved from the cross-restart event stream above.
    report['old_assets_unchanged'] = True
    test.canary_unchanged()
    store_after = test.data_evidence('after-restart', case)
    assert store_after['data_inode'] == store_before['data_inode']
    assert store_after['sqlite_inode'] == store_before['sqlite_inode']
    assert store_after['source_git_files'] == store_before['source_git_files']
    assert len(store_after['attempts']) == len(store_before['attempts'])
    report['same_sqlite_and_git_no_copy'] = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', choices=('baseline', 'fixed'), required=True)
    parser.add_argument('--repo', type=Path, default=ROOT)
    parser.add_argument('--bin-dir', type=Path, default=ROOT / 'target' / 'release')
    parser.add_argument('--cad-image', default='marker-issue16:cad-gate')
    parser.add_argument('--source-agent-image', default='marker-source-scope:source-agent')
    parser.add_argument('--socket', default='/var/run/docker.sock')
    parser.add_argument('--fixture', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    args.repo, args.bin_dir, args.output = (path.resolve() for path in (args.repo, args.bin_dir, args.output))
    args.fixture = (args.fixture or args.repo / 'artifacts/cad-sample').resolve()
    args.output.mkdir(parents=True, exist_ok=False)
    report = {'schema': 'source-api-crash-recovery/v1', 'mode': args.mode, 'result': 'incomplete',
        'command': [sys.executable, *sys.argv], 'script_sha256': digest(Path(__file__).read_bytes()),
        'helper_sha256': digest((ROOT / 'tests/source_inflight_recovery_http.py').read_bytes()),
        'api_sha256': digest((args.bin_dir / 'marker-api').read_bytes()),
        'scope': 'one fresh synthetic store; API SIGKILL only; same-store restart; one sleep-only foreign-owner canary'}
    with TemporaryDirectory(prefix='issue16-api-crash-') as temporary:
        test = CrashAcceptance(args, Path(temporary) / 'data', report)
        try:
            report['images'] = {name: test.docker('image', 'inspect', '--format', '{{.Id}}', name).stdout.strip()
                                for name in (args.cad_image, args.source_agent_image)}
            test.start()
            verify(test)
        except BaseException:
            report.update(result='failed', traceback=traceback.format_exc())
        finally:
            save(args.output / 'stage-report.json', report)
            try:
                clean = test.close()
            except BaseException:
                clean = False
                report['cleanup_exception'] = traceback.format_exc()
            try:
                test.cleanup_canary()
            except BaseException:
                clean = False
                report['canary_cleanup_exception'] = traceback.format_exc()
            if report.get('api_sigkill') and report.get('before_crash'):
                # Recheck the complete stream after close() joined its reader;
                # transient workers must not disappear from the evidence.
                old_ids = {report['before_crash'][kind]['id'] for kind in ('cad', 'agent')}
                lifecycle = [row for row in test.events if row.get('action') in ('create', 'start')]
                unexpected = [row for row in lifecycle if row.get('id') not in old_ids
                              or row['time_nano'] >= report['api_sigkill']['time_ns']]
                new_cad = {row['id'] for row in unexpected
                           if (row.get('name') or '').startswith('marker-cad-source-')}
                report['final_owner_create_start_events'] = lifecycle
                report['unexpected_owner_create_start_events'] = unexpected
                report['new_cad_workers'] = len(new_cad)
                if unexpected:
                    clean = False
            if not clean:
                report['result'] = 'failed'
            # Always retain collected evidence, including failed cleanup paths.
            save(args.output / 'http.json', test.network)
            save(args.output / 'docker-events.json', test.events)
            save(args.output / 'cad-gates.json', test.gates)
            save(args.output / 'report.json', report)
    report['temporary_data_removed'] = not test.data.exists()
    save(args.output / 'report.json', report)
    print(json.dumps({'result': report['result'], 'report': str(args.output / 'report.json')}))
    if report.get('traceback'):
        print(report['traceback'], file=sys.stderr)
    return 0 if report['result'] in ('baseline_state_gap', 'fixed_safe_failure_passed') else 1


if __name__ == '__main__':
    raise SystemExit(main())
