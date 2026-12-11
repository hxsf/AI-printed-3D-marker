#!/usr/bin/env python3
"""Two real source CAD workers; kill only A's managed source coordinator.

Imports the public A then B archives into each of two new sessions; it never
regenerates the bases. The acceptance image pauses after real BREP + STEP export,
before meshing. This is a live CAD process pause, not a claim that the kernel is
actively computing while gated. baseline captures orphan/overlap evidence;
fixed requires old CAD destruction before the replacement coordinator starts.

Build the COPY-only test image from an already-present release image, from the
repository root (verify the chosen local CAD_IMAGE digest before building):
  docker build --pull=false --network=none \
    --build-arg CAD_IMAGE=marker-narrow-a:release \
    -f tests/Dockerfile.source_inflight_recovery -t marker-issue16:cad-gate .

Run with explicit existing binaries/images as needed; output must not exist:
  python3 tests/source_inflight_recovery_http.py --mode fixed \
    --bin-dir target/release --cad-image marker-issue16:cad-gate \
    --source-agent-image marker-source-scope:source-agent --output /tmp/issue16-fixed

No browser, slicer, external model, or regenerated base fixture is involved.
The API uses a fresh temporary store and an ephemeral loopback port. Only its
exact owner-labeled containers are inspected/released/removed. Docker limits
are recorded separately; this test does not prove per-container resource quotas.
"""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import selectors
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
import traceback
from urllib.error import HTTPError
from urllib.request import Request, ProxyHandler, build_opener


DEFAULT_REPO = Path(__file__).resolve().parents[1]
SOURCE_IMAGE = 'marker-source-scope:source-agent'


def digest(data):
    return sha256(data).hexdigest()


def save(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')


def wait(description, probe, seconds=30):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = probe()
        if value:
            return value
        time.sleep(.1)
    raise AssertionError('Timeout: ' + description)


def process_start(pid):
    try:
        fields=(Path('/proc')/str(pid)/'stat').read_text().rpartition(')')[2].split()
        return int(fields[19])
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return None


def clean_env():
    # Remove keys only; never inspect/log credential values or inherited env.
    removed = {'OPENAI_API_KEY', 'DOCKER_HOST', 'DOCKER_CONTEXT', 'DOCKER_TLS',
               'DOCKER_TLS_VERIFY', 'DOCKER_CERT_PATH'}
    return {key: value for key, value in os.environ.items() if key not in removed}


class Acceptance:
    def __init__(self, args, data, report):
        self.args, self.data, self.report = args, data, report
        self.env = clean_env()
        self.owner = 'io.marker.api-owner=' + digest(str(data.resolve()).encode())
        self.process = self.events_process = None
        self.events_thread = None
        self.events = []
        self.network = []
        self.gates = {}
        self.opener = build_opener(ProxyHandler({}))
        self.log = (args.output / 'api.stderr.log').open('w')

    def docker(self, *args, check=True):
        return subprocess.run(['docker', '--host', 'unix://' + self.args.socket, *args],
                              env=self.env, capture_output=True, text=True,
                              timeout=20, check=check)

    def inspect(self, target):
        # Explicit safe fields: do not retrieve Config.Env or host credentials.
        fmt = ('{"id":{{json .Id}},"name":{{json .Name}},"image":{{json .Image}},'
               '"created":{{json .Created}},"state":{{json .State}},'
               '"labels":{{json .Config.Labels}},"mounts":{{json .Mounts}},'
               '"network":{{json .HostConfig.NetworkMode}},'
               '"readonly":{{json .HostConfig.ReadonlyRootfs}},'
               '"user":{{json .Config.User}},"cap_drop":{{json .HostConfig.CapDrop}}}')
        result = self.docker('inspect', '--format', fmt, target, check=False)
        if result.returncode:
            assert any(text in result.stderr.lower() for text in ('no such object', 'no such container')), result.stderr
            return None
        row = json.loads(result.stdout)
        key, value = self.owner.split('=', 1)
        assert row['labels'].get(key) == value, 'Refuse foreign container'
        return row

    def owned(self):
        return self.docker('ps', '-aq', '--filter', 'label=' + self.owner).stdout.split()

    def request(self, method, path, body=None, expected=200, raw=False):
        assert path.startswith('/v1/')
        request = Request(self.url + path, method=method,
                          data=None if body is None else json.dumps(body).encode(),
                          headers={} if body is None else {'Content-Type': 'application/json'})
        try:
            response = self.opener.open(request, timeout=20)
        except HTTPError as error:
            response = error
        with response:
            content, status = response.read(), response.status
        record = {'method': method, 'path': path, 'status': status,
                  'byte_length': len(content), 'sha256': digest(content)}
        if body is not None:
            record['request'] = body
        if not raw:
            record['response'] = json.loads(content)
        self.network.append(record)
        assert status == expected, {'method':method,'path':path,'status':status,'response':record.get('response')}
        return content if raw else record['response']

    def get(self, path):
        return self.request('GET', path)

    def start(self):
        command = [str(self.args.bin_dir / 'marker-api'), '--data-dir', str(self.data),
                   '--bind', '127.0.0.1:0', '--docker-socket', self.args.socket,
                   '--agent-image', self.args.cad_image, '--scripted-replay', '--cad-python', sys.executable,
                   '--source-agent-image', self.args.source_agent_image]
        self.report['api_command'] = command
        self.report['owner'] = self.owner
        self.events_process = subprocess.Popen(
            ['docker', '--host', 'unix://' + self.args.socket, 'events', '--since', str(int(time.time())),
             '--filter', 'type=container', '--filter', 'label=' + self.owner,
             '--format', '{{json .}}'], env=self.env, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True)

        def collect():
            for line in self.events_process.stdout:
                try:
                    row = json.loads(line)
                    actor = row.get('Actor', {})
                    attrs = actor.get('Attributes', {})
                    self.events.append({'action': row.get('Action', row.get('status')),
                        'id': actor.get('ID', row.get('id')), 'time_nano': row.get('timeNano'),
                        'name': attrs.get('name'), 'image': attrs.get('image'),
                        'owner': attrs.get('io.marker.api-owner'),
                        'attempt': attrs.get('io.marker.attempt')})
                except Exception as error:
                    self.events.append({'parse_error': str(error)})
        self.events_thread = threading.Thread(target=collect, daemon=True)
        self.events_thread.start()
        self.process = subprocess.Popen(command, cwd=self.args.repo, env=self.env,
                                        stdout=subprocess.PIPE, stderr=self.log, text=True)
        with selectors.DefaultSelector() as selector:
            selector.register(self.process.stdout, selectors.EVENT_READ)
            assert selector.select(30), 'API startup timed out'
            line = self.process.stdout.readline().strip()
        assert line.startswith('LISTENING http://127.0.0.1:'), line
        self.url = line.removeprefix('LISTENING ')

    def assets(self, preview):
        result = {}
        for item in preview['snapshot']['artifacts']:
            raw = self.request('GET', item['download_url'], raw=True)
            assert digest(raw) == item['sha256'] and len(raw) == item['byte_length']
            result[item['name']] = {'sha256': digest(raw), 'byte_length': len(raw)}
            target=self.args.output/'downloads'/preview['id']/item['name']
            target.parent.mkdir(parents=True,exist_ok=True)
            target.write_bytes(raw)
        return result

    def seed(self):
        from cad_snapshot_contract import bundle
        session = self.request('POST', '/v1/sessions', {}, expected=201)
        root = '/v1/sessions/' + session['id']
        preview=None
        for revision,variant in enumerate(('v1','v2')):
            attempt = self.request('POST', root + '/attempts', {
                'expected_input_revision': revision, 'base_preview_id': preview['id'] if preview else None,
                'goal': 'Import existing public archive; no CAD execution'}, expected=201)
            preview = self.request('POST', '/v1/attempts/' + attempt['id'] + '/previews', {
                'input_revision': attempt['input_revision'],
                'snapshot': bundle(variant, sample_root=self.args.fixture)}, expected=201)
            self.request('POST', '/v1/attempts/' + attempt['id'] + '/finish', {
                'input_revision': attempt['input_revision'], 'outcome': 'completed'})
        return {'session_id': session['id'], 'base': preview, 'old_assets': self.assets(preview),
                'seed_preview_ids':[row['id'] for row in self.get(root+'/previews')]}

    def begin(self, case, radius):
        root = '/v1/sessions/' + case['session_id']
        body = {'expected_input_revision': self.get(root)['input_revision'],
                'base_preview_id': case['base']['id'], 'text': f'开口半径改为 {radius} mm'}
        case['request'] = body
        case['attempt'] = self.request('POST', root + '/source-dialogues', body, expected=201)
        return case['attempt']

    def attempt(self, aid):
        return self.get('/v1/attempts/' + aid)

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
        radius = 12 if case['request']['text'] == '开口半径改为 12 mm' else 11
        old_literal = b'"fan_opening_radius": 13.0,'
        assert original.count(old_literal) == 1
        expected = original.replace(old_literal, f'"fan_opening_radius": {radius}.0,'.encode(), 1)
        assert saved['files']['model.py'].encode() == expected
        case['checkpoint'] = saved
        return saved

    def scan_gates(self):
        # Workers have no attempt label in baseline. Match exact public source
        # bytes; both imported B archives intentionally share CAD base_identity.
        read = ("import json,os;from pathlib import Path; p=Path('/tmp/cad-gate.json'); "
                "g=json.loads(p.read_text()) if p.is_file() else None; "
                "os.kill(g['namespace_pid'],0) if g else None; "
                "g.update(live_pid_namespace=os.readlink('/proc/self/ns/pid'),live_cad_cmdline=Path('/proc/'+str(g['namespace_pid'])+'/cmdline').read_bytes().decode().replace('\\x00',' ')) if g else None; print(json.dumps(g))")
        for cid in self.owned():
            info = self.inspect(cid)
            if not info or not info['name'].startswith('/marker-cad-source-') or not info['state']['Running']:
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
                                              'host_pid_start':process_start(info['state']['Pid'])})

    def gate_for(self, case, excluded=()):
        self.scan_gates()
        expected = {name: {'sha256': digest(text.encode()), 'byte_length': len(text.encode())}
                    for name, text in case['checkpoint']['files'].items()}
        found = [(cid, row) for cid, row in self.gates.items() if cid not in excluded
                 and all(row['gate']['job_files'].get(name) == value for name, value in expected.items())]
        assert len(found) <= 1, 'Ambiguous same-source worker identification'
        if not found:
            return None
        cid, row = found[0]
        assert row['gate']['base_identity'] == case['base']['cad_identity']
        all_files = {name.removeprefix('source/'): value for name, value in case['old_assets'].items()
                     if name.startswith('source/') and name != 'source/inventory.json'}
        all_files.update(expected)
        assert row['gate']['job_files'] == all_files
        return cid

    def release(self, cid):
        assert self.inspect(cid)['state']['Running']
        self.docker('exec', cid, '/usr/local/bin/python', '-I', '-c',
                    "from pathlib import Path; Path('/tmp/release-cad').touch(exist_ok=False)")

    def completed(self, aid):
        row = self.attempt(aid)
        assert row['state'] in ('running', 'completed'), row
        return row if row['state'] == 'completed' else None

    def finish_case(self, case, attempt, radius):
        final = wait('completed ' + attempt['id'], lambda: self.completed(attempt['id']), 45)
        root = '/v1/sessions/' + case['session_id']
        state = self.get(root)
        previews = self.get(root + '/previews')
        candidates = [row for row in previews if row['id'] not in case['seed_preview_ids']]
        assert len(candidates) == 1
        candidate = self.get('/v1/previews/' + candidates[0]['id'])
        assert candidate['id'] == state['current_preview_id']
        assert candidate['attempt_id'] == attempt['id']
        assert candidate['base_preview_id'] == case['base']['id']
        assert candidate['parameters']['fan_opening_radius'] == radius
        binding = self.get('/v1/previews/' + candidate['id'] + '/source-version')
        assert binding['source']['parent_commit_id'] == case['base']['source_commit_id']
        source = self.request('GET', '/v1/previews/' + candidate['id'] + '/artifacts/source/model.py', raw=True)
        assert source == case['checkpoint']['files']['model.py'].encode()
        assert self.assets(case['base']) == case['old_assets']
        events = self.get(root + '/events')
        assert len([row for row in events if row['kind'] == 'preview'
                    and row['preview_id'] == candidate['id']]) == 1
        case.update(final_attempt=final, final_session=state, candidate=candidate,
                    candidate_assets=self.assets(candidate), candidate_source=binding,
                    final_events=events, old_assets_unchanged=True)

    def close(self):
        cleanup = {'owner': self.owner, 'removed': [], 'errors': []}
        # Evidence of any orphan is captured before cleanup; cleanup never makes
        # the baseline lifecycle result look successful.
        try:
            cleanup['before'] = [row for cid in self.owned() if (row := self.inspect(cid))]
            for row in cleanup['before']:
                result = self.docker('rm', '-f', row['id'], check=False)
                cleanup['removed'].append({'id': row['id'], 'returncode': result.returncode})
        except Exception:
            cleanup['errors'].append(traceback.format_exc())
        if self.process is not None:
            if self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(timeout=75)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=10)
            cleanup['api_exit_code'] = self.process.returncode
            self.process.stdout.close()
        try:
            # Cover a supervisor replacement racing the first removal pass.
            for cid in self.owned():
                row = self.inspect(cid)
                if row:
                    self.docker('rm', '-f', row['id'], check=False)
            cleanup['remaining'] = self.owned()
        except Exception:
            cleanup['errors'].append(traceback.format_exc())
        if self.events_process is not None:
            self.events_process.terminate()
            self.events_process.wait(timeout=10)
            self.events_thread.join(timeout=2)
            self.events_process.stdout.close()
        self.log.close()
        self.report['cleanup'] = cleanup
        save(self.args.output / 'http.json', self.network)
        save(self.args.output / 'docker-events.json', self.events)
        save(self.args.output / 'cad-gates.json', self.gates)
        return not cleanup['errors'] and cleanup.get('remaining') == []


def verify(test):
    report = test.report
    a, b = test.seed(), test.seed()
    report['cases'] = {'A': a, 'B': b}
    old = test.begin(a, 12)
    independent = test.begin(b, 11)
    wait('A checkpoint', lambda: test.checkpoint(a))
    wait('B checkpoint', lambda: test.checkpoint(b))
    old_cad = wait('A real BREP/STEP gate', lambda: test.gate_for(a))
    b_cad = wait('B real BREP/STEP gate', lambda: test.gate_for(b))
    assert old_cad != b_cad
    both = {cid: test.inspect(cid) for cid in (old_cad, b_cad)}
    assert all(row and row['state']['Running'] for row in both.values())
    old_name = 'marker-agent-' + old['id']
    old_coordinator = test.inspect(old_name)
    b_coordinator = test.inspect('marker-agent-' + independent['id'])
    assert old_coordinator and b_coordinator
    assert test.gates[old_cad]['gate']['live_pid_namespace'] != test.gates[b_cad]['gate']['live_pid_namespace']
    for case, coordinator in ((a,old_coordinator),(b,b_coordinator)):
        mounts={m['Destination']:m for m in coordinator['mounts']}
        assert set(mounts)=={'/work','/run/marker-agent.sock'}
        assert mounts['/work']['Source']==case['attempt']['workspace_path'] and mounts['/work']['RW']
        assert not mounts['/run/marker-agent.sock']['RW']
    assert a['attempt']['workspace_path'] != b['attempt']['workspace_path']
    old_host_pid=both[old_cad]['state']['Pid']
    old_start=test.gates[old_cad]['host_pid_start']
    assert old_start is not None
    report['before_kill'] = {'workers': both, 'A_coordinator': old_coordinator,
                             'B_coordinator': b_coordinator,
                             'A_cad': old_cad, 'B_cad': b_cad}
    save(test.args.output / 'checkpoint-before-kill.json', report)
    report['kill'] = {'signal': 'KILL', 'target': old_coordinator['id'], 'time_ns': time.time_ns()}
    test.docker('kill', '--signal', 'KILL', old_coordinator['id'])

    def replacement():
        active = test.get('/v1/sessions/' + a['session_id'])['current_attempt_id']
        return test.attempt(active) if active and active != old['id'] else None
    new = wait('A replacement attempt', replacement)
    report['replacement'] = new
    assert new['input_revision'] == old['input_revision'] + 1
    assert test.attempt(old['id'])['state'] == 'superseded'
    assert new['checkpoint'] == a['checkpoint'] and new['goal'] == old['goal']
    assert new['base_preview_id'] == a['base']['id']
    assert new['workspace_path'] != old['workspace_path']
    replacement_cad = wait('A replacement real CAD gate', lambda: test.gate_for(a, {old_cad}))
    report['replacement_cad'] = replacement_cad
    assert test.gates[replacement_cad]['gate']['gate_id'] != test.gates[old_cad]['gate']['gate_id']
    assert test.gates[replacement_cad]['gate']['job_files'] == test.gates[old_cad]['gate']['job_files']
    old_after = test.inspect(old_cad)
    report['old_cad_at_replacement_gate'] = old_after
    assert test.attempt(independent['id'])['checkpoint'] == b['checkpoint']
    same_b = test.inspect('marker-agent-' + independent['id'])
    assert same_b['id'] == b_coordinator['id'] and same_b['state']['Pid'] == b_coordinator['state']['Pid']
    assert test.inspect(b_cad)['id'] == b_cad

    def timestamps():
        deaths = [row['time_nano'] for row in test.events
                  if row.get('id') == old_cad and row.get('action') == 'destroy']
        starts = [row['time_nano'] for row in test.events
                  if row.get('name') == 'marker-agent-' + new['id'] and row.get('action') == 'start']
        return (min(deaths) if deaths else None, min(starts) if starts else None)
    # Docker event delivery is asynchronous; allow it to catch up to observed
    # start. Do not wait for an orphan to reach its 45-second gate deadline.
    wait('replacement start Docker event', lambda: timestamps()[1], 5)
    destroyed, started = timestamps()
    ordered = destroyed is not None and destroyed < started and old_after is None
    report['recovery_order'] = {'old_cad_destroy_ns': destroyed,
        'replacement_coordinator_start_ns': started, 'old_destroyed_before_replacement': ordered,
        'baseline_overlap_observed': old_after is not None and old_after['state']['Running']}
    if test.args.mode == 'fixed':
        assert ordered, report['recovery_order']
        wait('old CAD host PID gone',lambda:process_start(old_host_pid)!=old_start,5)
        report['old_cad_host_process_gone']=True
    test.release(b_cad)
    test.release(replacement_cad)
    test.finish_case(b, independent, 11)
    test.finish_case(a, new, 12)
    assert test.attempt(new['id'])['checkpoint'] == a['checkpoint']
    resumed_events = [event for event in a['final_events'] if event['attempt_id'] == new['id']]
    assert resumed_events[0]['kind'] == 'attempt_resumed'
    assert resumed_events[0]['payload']['previous_attempt_id'] == old['id']
    assert not any(event['payload'].get('source_tool') for event in resumed_events)
    assert test.attempt(old['id'])['checkpoint'] == a['checkpoint']
    report['checkpoint_frozen'] = True
    report['other_session_unaffected'] = True
    report['result'] = 'fixed_passed' if test.args.mode == 'fixed' else 'baseline_captured'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', choices=('baseline', 'fixed'), required=True)
    parser.add_argument('--repo', type=Path, default=DEFAULT_REPO)
    parser.add_argument('--bin-dir', type=Path, default=DEFAULT_REPO / 'target' / 'release')
    parser.add_argument('--cad-image', default='marker-issue16:cad-gate')
    parser.add_argument('--source-agent-image', default=SOURCE_IMAGE)
    parser.add_argument('--socket', default='/var/run/docker.sock')
    parser.add_argument('--fixture', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    args.repo, args.bin_dir, args.output = (path.resolve() for path in (args.repo, args.bin_dir, args.output))
    args.fixture = (args.fixture or args.repo / 'artifacts/cad-sample').resolve()
    args.output.mkdir(parents=True, exist_ok=False)
    sys.path.insert(0, str(args.repo / 'tests'))
    report = {'schema': 'source-inflight-cad-recovery/v1', 'mode': args.mode,
        'result': 'incomplete', 'command': [sys.executable, *sys.argv],
        'script_sha256': digest(Path(__file__).read_bytes()),
        'api_sha256': digest((args.bin_dir / 'marker-api').read_bytes()),
        'cad_image': args.cad_image, 'source_agent_image': args.source_agent_image,
        'scope': 'two public imported B bases; two source dialogue edits; one coordinator kill; no slice/browser/model API'}
    failure = None
    with TemporaryDirectory(prefix='issue16-inflight-') as temporary:
        test = Acceptance(args, Path(temporary) / 'data', report)
        try:
            report['images'] = {name: test.docker('image', 'inspect', '--format', '{{.Id}}', name).stdout.strip()
                                for name in (args.cad_image, args.source_agent_image)}
            test.start()
            verify(test)
        except BaseException:
            failure = traceback.format_exc()
            report.update(result='failed', traceback=failure)
        finally:
            # Persist business evidence before teardown; final report always
            # distinguishes lifecycle assertions from test-owned cleanup.
            save(args.output / 'stage-report.json', report)
            try:
                clean = test.close()
            except BaseException:
                clean = False
                report['cleanup_exception'] = traceback.format_exc()
                save(args.output / 'http.json', test.network)
                save(args.output / 'docker-events.json', test.events)
                save(args.output / 'cad-gates.json', test.gates)
            if not clean:
                report['result'] = 'failed'
            report['temporary_data_removed_on_exit'] = True
            save(args.output / 'report.json', report)
    print(json.dumps({'result': report['result'], 'report': str(args.output / 'report.json')}))
    if failure:
        print(failure, file=sys.stderr)
    return 0 if report['result'] in ('fixed_passed', 'baseline_captured') else 1


if __name__ == '__main__':
    raise SystemExit(main())
