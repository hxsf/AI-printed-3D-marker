#!/usr/bin/env python3
"""One API instance: ordinary initial-project and version-bound source messages.

Uses the public offline decision executable, not a model API. Imports the public
fan-seat A/B archives; generates only a clarified Ø4 root and one scoped B child.
This HTTP test submits one of two saved annotations; it does not claim browser
checkbox/picking coverage. Native review reads the frozen resulting BREPs.
"""
import argparse
import base64
import json
import math
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time
import traceback
from uuid import uuid4

from cad_snapshot_contract import bundle
from fixtures.initial_project_decision import INCOMPLETE, FOLLOWUP
from message_source_scope import (
    ScopeDeployment, HTTPOnly, send_turn, frozen_goal, wait_cleanup,
)
from message_source_dialogue_browser import (
    ContainerObserver, api, attempt_events, download_archive, file_hash,
    retry_saved_message, state, wait_attempt, write,
)


ROOT = Path(__file__).resolve().parents[1]
CAD_PYTHON = Path(sys.executable)
B_ASK = '通孔半径改为 1.9 mm'
B_ANSWER = '四个都改，通孔半径改为 1.9 mm'


class IntegratedDeployment(ScopeDeployment):
    def __init__(self, data, output, args):
        super().__init__(data, output, args)
        self.command.extend(['--initial-project-decision', args.initial_project_decision])
        self.startup_count = 0

    def start(self, label):
        self.startup_count += 1
        assert self.startup_count == 1, 'This acceptance must use one API startup'
        return super().start(label)


class Lifecycle:
    """Exact test-owner events catch short Ask coordinators without pausing them."""
    def __init__(self, deploy):
        self.rows = []
        self.process = subprocess.Popen(
            ['docker', '--host', 'unix://' + deploy.socket, 'events', '--since', str(int(time.time())),
             '--filter', 'type=container', '--filter', 'label=' + deploy.owner, '--format', '{{json .}}'],
            env=deploy.docker_env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        def collect():
            for line in self.process.stdout:
                event = json.loads(line)
                actor = event.get('Actor', {})
                attrs = actor.get('Attributes', {})
                self.rows.append({'id': actor.get('ID'), 'action': event.get('Action'),
                    'time_nano': event.get('timeNano'), 'name': attrs.get('name'), 'image': attrs.get('image'),
                    'owner': attrs.get('io.marker.api-owner'), 'session': attrs.get('io.marker.session'),
                    'attempt': attrs.get('io.marker.attempt')})
        self.thread = Thread(target=collect, daemon=True)
        self.thread.start()

    def stop(self):
        self.process.terminate()
        self.process.wait(timeout=10)
        self.thread.join(timeout=5)
        assert not self.thread.is_alive()
        self.process.stdout.close()
        return self.rows


def seed_public_pair(client, fixture):
    session = api(client, '/v1/sessions', {}, expected=201)
    sid, preview = session['id'], None
    previews = []
    for revision, variant in enumerate(('v1', 'v2')):
        attempt = api(client, f'/v1/sessions/{sid}/attempts', {
            'expected_input_revision': revision, 'base_preview_id': preview['id'] if preview else None,
            'goal': 'Import existing public fixture bytes; no CAD generation'}, expected=201)
        preview = api(client, f"/v1/attempts/{attempt['id']}/previews", {
            'input_revision': attempt['input_revision'], 'snapshot': bundle(variant, sample_root=fixture)}, expected=201)
        api(client, f"/v1/attempts/{attempt['id']}/finish", {
            'input_revision': attempt['input_revision'], 'outcome': 'completed'})
        previews.append(preview)
    return sid, previews


def initial_turn(client, sid, text):
    context = {'base_preview_id': None, 'source_commit_id': None,
               'expected_input_revision': api(client, f'/v1/sessions/{sid}')['input_revision']}
    body = {'submission_id': str(uuid4()), 'text': text, 'attachments': [], 'source_context': context}
    receipt = api(client, f'/v1/sessions/{sid}/messages', body, expected=201)
    assert receipt['source_context'] == context and receipt['attachments'] == []
    dispatch = receipt['source_dispatch']
    assert dispatch['status'] == 'accepted'
    assert dispatch['base_preview_id'] is None and dispatch['source_commit_id'] is None
    assert dispatch['attempt_id']
    return body, receipt, dispatch['attempt_id']


def initial_goal(attempt, receipt, previous=None):
    goal = json.loads(attempt['goal'])
    assert goal == {'command': 'plan_initial_source_project', 'message_id': receipt['id'],
                    'clarification_of': previous}
    assert attempt['base_preview_id'] is None
    return goal


def no_cad_ask(client, sid, aid, kind, need):
    attempt = wait_attempt(client, aid, 'awaiting_input', timeout=60)
    clarification = attempt[kind]['clarification']
    assert clarification['need'] == need
    events = attempt_events(client, sid, aid)
    assert [row['kind'] for row in events] == ['attempt_started', 'progress', 'attempt_finished']
    assert events[1]['payload']['stage'] == 'scripted_reply'
    assert not any(row['payload'].get('source_tool') or row['payload'].get('stage') == 'cad_build'
                   or row['kind'] == 'preview' for row in events)
    return attempt, {'attempt': attempt, 'events': events, 'clarification': clarification,
                     'no_source_tools_or_cad_build': True}


def section(client, preview, label, expected_circles, output):
    request = {'operation': 'section', 'section_id': label, 'revision': 0,
               'origin_mm': [0, 0, 2], 'normal': [0, 0, 1]}
    response = api(client, f"/v1/previews/{preview['id']}/cad-review", request)
    cut = response['result']
    assert response['preview_id'] == preview['id']
    assert response['cad_identity'] == cut['identity'] == preview['cad_identity']
    assert cut['schema'] == 'cad-plane-section/v1' and cut['status'] == 'intersected'
    assert cut['section_id'] == label and cut['revision'] == 0
    assert cut['plane']['origin'] == [0, 0, 2] and cut['plane']['normal'] == [0, 0, 1]
    circles = [edge for edge in cut['edges'] if edge['geometry_type'] == 'CIRCLE']
    assert len(circles) == len(expected_circles)
    measured = []
    for centre, radius in expected_circles:
        matches = [edge for edge in circles if math.dist(edge['centre_mm'], centre) < 1e-7]
        assert len(matches) == 1 and math.isclose(matches[0]['radius_mm'], radius, abs_tol=1e-7)
        assert matches[0]['closed']
        measured.append({'centre_mm': matches[0]['centre_mm'], 'radius_mm': matches[0]['radius_mm']})
    raw = base64.b64decode(cut['brep']['data_base64'], validate=True)
    assert len(raw) == cut['brep']['byte_length']
    from hashlib import sha256
    assert sha256(raw).hexdigest() == cut['brep']['sha256']
    output.mkdir()
    (output / 'section.brep').write_bytes(raw)
    write(output / 'response.json', response)
    return {'request': request, 'preview_id': preview['id'], 'cad_identity': preview['cad_identity'],
            'circles': measured, 'section_brep_sha256': cut['brep']['sha256']}


def verify(client, deploy, args, report, lifecycle):
    first = api(client, '/v1/sessions', {}, expected=201)
    a_sid = first['id']
    b_sid, old_previews = seed_public_pair(client, args.fixture)
    base = old_previews[1]
    assert a_sid != b_sid
    archives = {preview['id']: download_archive(client, preview, args.output / 'old' / preview['id'])
                for preview in old_previews}
    keep = api(client, f"/v1/previews/{base['id']}/annotations", {
        'reference': {'preview_id': base['id'], 'kind': 'face', 'entity_id': 'fan-seat/face-0011'},
        'text': '选中 B 孔壁；本轮唯一附带标注'}, expected=201)
    omit = api(client, f"/v1/previews/{base['id']}/annotations", {
        'reference': {'preview_id': base['id'], 'kind': 'face', 'entity_id': 'fan-seat/face-0001'},
        'text': '另一个已保存标注；本轮不附带'}, expected=201)
    assert keep['id'] != omit['id'] and base['sample_recess_wall'] == 'fan-seat/face-0011'
    before_b = state(client, b_sid)
    report['sessions'] = {'initial': a_sid, 'edit': b_sid}
    report['selection'] = {'saved': [keep, omit], 'submitted_annotation_ids': [keep['id']],
                           'scope': 'HTTP attachment selection only; no browser checkbox claim'}
    report['old_archive_hashes'] = {pid: record[0] for pid, record in archives.items()}

    # Interleaved sessions, one API process. Both Ask states must finish before
    # either answer is allowed to begin a real CAD build.
    a_body, a_receipt, a_ask_id = initial_turn(client, a_sid, INCOMPLETE)
    b_body, b_receipt, b_ask_id = send_turn(client, b_sid, base, keep, B_ASK)
    a_ask, a_evidence = no_cad_ask(client, a_sid, a_ask_id, 'initial_project', 'initial_project_dimensions')
    b_ask, b_evidence = no_cad_ask(client, b_sid, b_ask_id, 'source_dialogue', 'source_bore_scope')
    a_evidence.update(request=a_body, receipt=a_receipt, goal=initial_goal(a_ask, a_receipt))
    b_evidence.update(request=b_body, receipt=b_receipt, goal=frozen_goal(b_ask, b_receipt, B_ASK, base, keep))
    assert all(phrase in b_evidence['clarification']['message']
               for phrase in ('四个通孔', '三个锥形孔口', '不能可靠地只改这个孔'))
    assert api(client, f'/v1/sessions/{a_sid}/previews') == []
    assert state(client, b_sid)['previews'] == before_b['previews']
    assert not any((row.get('name') or '').startswith('marker-cad-source-') for row in lifecycle.rows)
    report['asks'] = {'initial': a_evidence, 'edit': b_evidence}
    write(args.output / 'asks.json', report['asks'])
    wait_cleanup(deploy, a_ask_id)
    wait_cleanup(deploy, b_ask_id)

    a_answer_body, a_answer_receipt, a_done_id = initial_turn(client, a_sid, FOLLOWUP)
    b_answer_body, b_answer_receipt, b_done_id = send_turn(client, b_sid, base, keep, B_ANSWER, b_ask_id)
    report['attempt_ids'] = {'initial_ask': a_ask_id, 'initial_build': a_done_id,
                             'edit_ask': b_ask_id, 'edit_build': b_done_id}
    a_done = wait_attempt(client, a_done_id, 'completed', timeout=150)
    b_done = wait_attempt(client, b_done_id, 'completed', timeout=150)
    a_goal = initial_goal(a_done, a_answer_receipt, a_ask_id)
    b_goal = frozen_goal(b_done, b_answer_receipt, B_ANSWER, base, keep)
    clarification = b_goal['message']['clarification']
    assert clarification == {'attempt_id': b_ask_id, 'need': 'source_bore_scope', 'text': B_ASK}
    assert len(b_goal['message']['attachments']) == 1
    assert b_goal['message']['attachments'][0]['attachment']['id'] == keep['id']
    assert omit['id'] not in [row['attachment']['id'] for row in b_goal['message']['attachments']]
    a_previews = api(client, f'/v1/sessions/{a_sid}/previews')
    b_previews = api(client, f'/v1/sessions/{b_sid}/previews')
    assert len(a_previews) == 1 and len(b_previews) == 3
    root = a_previews[0]
    children = [preview for preview in b_previews if preview['id'] not in archives]
    assert len(children) == 1
    child = children[0]
    assert root['attempt_id'] == a_done_id and child['attempt_id'] == b_done_id
    assert root['session_id'] == a_sid and child['session_id'] == b_sid
    assert root['base_preview_id'] is None and child['base_preview_id'] == base['id']
    assert root['model_uid'] != child['model_uid']
    assert root['parameters']['hole_diameter_mm'] == 4 and child['parameters']['hole_radius'] == 1.9
    assert api(client, f'/v1/sessions/{a_sid}')['current_preview_id'] == root['id']
    assert api(client, f'/v1/sessions/{b_sid}')['current_preview_id'] == child['id']
    rootsource = api(client, f"/v1/previews/{root['id']}/source-version")['source']
    childsource = api(client, f"/v1/previews/{child['id']}/source-version")['source']
    assert rootsource['parent_commit_id'] is None
    assert childsource['parent_commit_id'] == base['source_commit_id']
    assert rootsource['source_commit_id'] == root['source_commit_id']
    assert childsource['source_commit_id'] == child['source_commit_id']
    root_assets, root_bytes = download_archive(client, root, args.output / 'root')
    child_assets, child_bytes = download_archive(client, child, args.output / 'child')
    old_source = archives[base['id']][1]['source/model.py']
    expected = old_source.replace(b'"hole_radius": 1.7,', b'"hole_radius": 1.9,', 1)
    assert expected != old_source and child_bytes['source/model.py'] == expected
    for name, content in archives[base['id']][1].items():
        if name.startswith('source/') and name.endswith('.py') and name != 'source/model.py':
            assert child_bytes[name] == content
    for preview in old_previews:
        assert download_archive(client, preview)[0] == archives[preview['id']][0]
    a_events = attempt_events(client, a_sid, a_done_id)
    b_events = attempt_events(client, b_sid, b_done_id)
    for events in (a_events, b_events):
        assert sum(row['payload'].get('stage') == 'cad_build' for row in events) == 1
        assert sum(row['kind'] == 'preview' for row in events) == 1
    from hashlib import sha256
    a_tools = [row['payload']['source_tool'] for row in a_events if row['payload'].get('source_tool')]
    assert a_tools == [{'tool': 'create_source_file', 'path': name,
                       'sha256': sha256(root_bytes['source/' + name]).hexdigest(),
                       'byte_length': len(root_bytes['source/' + name])}
                      for name in ('dimensions.py', 'editable_parameters.py', 'model.py')]
    b_tools = [row['payload']['source_tool'] for row in b_events if row['payload'].get('source_tool')]
    assert [tool['tool'] for tool in b_tools] == ['list_source', 'read_source', 'patch_source']
    assert b_tools[0]['source_commit_id'] == base['source_commit_id']
    assert b_tools[1]['sha256'] == sha256(old_source).hexdigest()
    assert b_tools[2]['sha256'] == sha256(expected).hexdigest()
    report['completion'] = {
        'initial': {'request': a_answer_body, 'receipt': a_answer_receipt, 'attempt': a_done,
                    'goal': a_goal, 'preview': root, 'source': rootsource, 'assets': root_assets, 'events': a_events},
        'edit': {'request': b_answer_body, 'receipt': b_answer_receipt, 'attempt': b_done,
                 'goal': b_goal, 'preview': child, 'source': childsource, 'assets': child_assets, 'events': b_events},
        'old_archives_unchanged': True, 'session_lineage_isolated': True}
    report['retries'] = [retry_saved_message(client, sid, body, receipt) for sid, body, receipt in (
        (a_sid, a_body, a_receipt), (b_sid, b_body, b_receipt),
        (a_sid, a_answer_body, a_answer_receipt), (b_sid, b_answer_body, b_answer_receipt))]
    write(args.output / 'completion.json', report['completion'])

    centres = [[x, y, 2] for x in (-18, 18) for y in (-18, 18)]
    report['sections'] = {
        'initial': section(client, root, 'initial-d4-z2', [([0, 0, 2], 2)], args.output / 'section-initial'),
        'edit_before': section(client, base, 'edit-before-z2', [(c, 1.7) for c in centres] + [([0, 0, 2], 13)], args.output / 'section-edit-before'),
        'edit_after': section(client, child, 'edit-after-z2', [(c, 1.9) for c in centres] + [([0, 0, 2], 13)], args.output / 'section-edit-after'),
    }
    native_input = {'before_path': str(args.output / 'old' / base['id'] / 'model.brep'),
                    'after_path': str(args.output / 'child/model.brep'), 'base': base, 'candidate': child,
                    'output': str(args.output / 'native-scope')}
    write(args.output / 'native-input.json', native_input)
    code = ("import json,sys;from pathlib import Path;from message_source_scope import native_scope;"
            "j=json.loads(Path(sys.argv[1]).read_text());"
            "native_scope(Path(j['before_path']),Path(j['after_path']),j['base'],j['candidate'],Path(j['output']))")
    native_env = dict(deploy.env)
    native_env.pop('OPENAI_API_KEY', None)
    native_env['PYTHONPATH'] = str(ROOT / 'tests') + os.pathsep + str(ROOT)
    result = subprocess.run([str(args.cad_python), '-B', '-c', code, str(args.output / 'native-input.json')],
        env=native_env, cwd=ROOT, capture_output=True, text=True, timeout=90)
    (args.output / 'native-scope.stdout.log').write_text(result.stdout)
    (args.output / 'native-scope.stderr.log').write_text(result.stderr)
    assert result.returncode == 0, result.stderr[-4000:]
    report['native_scope'] = json.loads((args.output / 'native-scope/scope.json').read_text())
    assert report['native_scope']['removed_solid_count'] == 4
    report['counts'] = {'managed_candidate_builds': 2, 'readonly_api_sections': 3,
                        'readonly_native_scope_checks': 1, 'new_root_previews': 1, 'new_child_previews': 1}
    assert deploy.process.pid == report['api_pid'] and deploy.process.poll() is None and deploy.startup_count == 1


def validate_runtime(report, deploy, args):
    observed = report['container_observation']
    assert not observed['errors'], observed['errors']
    rows = [item['first'] for item in observed['containers']]
    workers = [row for row in rows if row['Name'].startswith('/marker-cad-source-')]
    agents = [row for row in rows if row['Name'].startswith('/marker-agent-')]
    assert len(workers) == 2 and agents
    source_image = deploy.docker('image', 'inspect', '--format', '{{.Id}}', args.source_agent_image).stdout.strip()
    cad_image = deploy.docker('image', 'inspect', '--format', '{{.Id}}', args.image).stdout.strip()
    assert all(row['Image'] == cad_image and row['Mounts'] == [] for row in workers)
    assert all(row['Image'] == source_image for row in agents)
    assert all(row['NetworkMode'] == 'none' and row['ReadonlyRootfs'] and row['CapDrop'] == ['ALL'] for row in rows)
    starts = [row for row in report['docker_events'] if row['action'] == 'start']
    worker_starts = [row for row in starts if (row['name'] or '').startswith('marker-cad-source-')]
    agent_starts = [row for row in starts if (row['name'] or '').startswith('marker-agent-')]
    expected_attempts = set(report['attempt_ids'].values())
    assert len(agent_starts) == 4 and {row['attempt'] for row in agent_starts} == expected_attempts
    assert len(worker_starts) == 2
    expected_builds = {report['attempt_ids'][key] for key in ('initial_build', 'edit_build')}
    assert {row['attempt'] for row in worker_starts} == expected_builds
    expected_sessions = {report['sessions']['initial'], report['sessions']['edit']}
    assert {row['session'] for row in worker_starts} == expected_sessions
    assert {row['id'] for row in worker_starts} == {row['Id'] for row in workers}
    owner_by_attempt = {aid: report['sessions']['initial' if name.startswith('initial_') else 'edit']
                        for name, aid in report['attempt_ids'].items()}
    assert all(row['session'] == owner_by_attempt[row['attempt']] for row in agent_starts + worker_starts)
    for row in agents:
        mounts = {mount['Destination']: mount for mount in row['Mounts']}
        expected_mounts = {'/work', '/run/marker-agent.sock'}
        if row['Labels']['io.marker.session'] == report['sessions']['initial']:
            expected_mounts.add('/run/initial-project-decision')
            assert not mounts['/run/initial-project-decision']['RW']
        assert set(mounts) == expected_mounts
        assert mounts['/work']['RW'] and not mounts['/run/marker-agent.sock']['RW']
    report['runtime'] = {'source_agent_image': source_image, 'cad_image': cad_image,
        'worker_cids': [row['Id'] for row in workers], 'agent_cids': [row['id'] for row in agent_starts],
        'observed_agent_inspects': len(agents), 'all_four_agent_starts_recorded': True,
        'cad_workers_mount_free': True, 'network_none': True}


def main():
    os.environ.pop('OPENAI_API_KEY', None)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bin-dir', type=Path, default=ROOT / 'target/release')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--source-agent-image', required=True)
    parser.add_argument('--cad-image', dest='image', default='marker-narrow-b:release')
    parser.add_argument('--socket', default='/var/run/docker.sock')
    parser.add_argument('--fixture', type=Path, default=ROOT / 'artifacts/cad-sample')
    parser.add_argument('--initial-project-decision', type=Path, default=ROOT / 'tests/fixtures/initial_project_decision.py')
    parser.add_argument('--cad-python', type=Path, default=CAD_PYTHON)
    args = parser.parse_args()
    for name in ('bin_dir', 'output', 'fixture', 'initial_project_decision', 'cad_python'):
        setattr(args, name, getattr(args, name).resolve())
    args.web_dir = ROOT / 'web/dist'  # Reused constructor field; no Web server starts.
    args.output.mkdir(parents=True, exist_ok=False)
    report = {'schema': 'mvp-initial-source-messages/v1', 'status': 'running',
        'command': [sys.executable, *sys.argv], 'offline_initial_decision_substitute': True,
        'initial_fixture_sha256': file_hash(args.initial_project_decision),
        'harness_sha256': file_hash(Path(__file__)), 'api_sha256': file_hash(args.bin_dir / 'marker-api'),
        'not_verified': ['browser interaction', 'external model decisions', 'slicing', 'printer delivery',
                         'general source editing of the newly generated square-washer']}
    network, deploy, observer, lifecycle = [], None, None, None
    scratch = None
    try:
        with TemporaryDirectory(prefix='mvp-initial-source-') as temporary:
            scratch = Path(temporary)
            deploy = IntegratedDeployment(scratch / 'data', args.output, args)
            try:
                lifecycle = Lifecycle(deploy)
                url = deploy.start('api')
                report.update(api_pid=deploy.process.pid, startup_count=deploy.startup_count,
                              api_command=[str(value) for value in deploy.command], owner=deploy.owner)
                observer = ContainerObserver(deploy)
                observer.start()
                client = HTTPOnly(url, network)
                verify(client, deploy, args, report, lifecycle)
                report['status'] = 'business_passed'
            finally:
                write(args.output / 'stage-report.json', report)
                cleanup_errors = []
                actions = [('stop', deploy.stop)]
                if observer:
                    actions.append(('container_observation', observer.stop))
                actions.append(('container_cleanup', deploy.cleanup_owned))
                if lifecycle:
                    actions.append(('docker_events', lifecycle.stop))
                for label, action in actions:
                    try:
                        value = action()
                        if label != 'stop':
                            report[label] = value
                    except BaseException:
                        cleanup_errors.append({'step': label, 'traceback': traceback.format_exc()})
                report['cleanup_errors'] = cleanup_errors
                write(args.output / 'network.json', network)
                write(args.output / 'container-observation.json', report.get('container_observation', {}))
                write(args.output / 'docker-events.json', report.get('docker_events', []))
                write(args.output / 'stage-report.json', report)
                assert not cleanup_errors, cleanup_errors
            if report['status'] == 'business_passed':
                validate_runtime(report, deploy, args)
                report['status'] = 'passed'
    except BaseException:
        report.update(status='failed', traceback=traceback.format_exc())
        (args.output / 'traceback.txt').write_text(report['traceback'])
    finally:
        report['all_test_services_stopped'] = deploy is None or deploy.stopped
        report['temporary_data_removed'] = scratch is None or not scratch.exists()
        write(args.output / 'network.json', network)
        write(args.output / 'report.json', report)
    print(json.dumps({'status': report['status'], 'report': str(args.output / 'report.json')}))
    return 0 if report['status'] == 'passed' else 1


if __name__ == '__main__':
    raise SystemExit(main())
