#!/usr/bin/env python3
"""One ordinary annotated message -> candidate -> approval -> local print queue.

Uses public frozen A/B inputs and exactly one managed source CAD build. With no
Bambu options, verifies approval/rebinding rejection/slicer_disabled only. With
both real Bambu options, performs exactly one one-plate H2C/PETG slice. No fake
slicer, browser, printer connection, model API, or other CAD acceptance suite.
"""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import shlex
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import traceback
from urllib.error import HTTPError
from urllib.request import Request

from message_source_scope import (
    GLOBAL, HTTPOnly, LocalHTTP, ScopeDeployment, frozen_goal, send_turn,
)
from message_source_dialogue_browser import (
    ContainerObserver, api, attempt_events, download_archive, file_hash,
    retry_saved_message, seed_pair, state, wait_attempt, write,
)
from m3_slice_http import SlicingHTTP
from m4_queue_http import QueueHTTP

ROOT = Path(__file__).resolve().parents[1]
PLAN = {'plates': [{'center_mm': [100, 110], 'orientation': 'upright'}],
        'enable_support': False}


class RecordedReply:
    def __init__(self, response):
        self.status, self.content = response.status, response.read()
        self.headers = dict(response.headers.items())
        self.ok = 200 <= self.status < 300

    def body(self): return self.content
    def text(self): return self.content.decode('utf-8')
    def json(self): return json.loads(self.content)


class RecordedHTTP(LocalHTTP):
    def call(self, method, path, data=None):
        assert path.startswith('/v1/') and '://' not in path
        body = None if data is None else json.dumps(data).encode()
        request = Request(self.url + path, data=body, method=method,
                          headers={'Content-Type': 'application/json'} if body is not None else {})
        try:
            response = self.opener.open(request, timeout=90)
        except HTTPError as error:
            response = error
        with response:
            reply = RecordedReply(response)
        row = {'method': method, 'path': path, 'status': reply.status,
               'response_bytes': len(reply.content),
               'response_sha256': sha256(reply.content).hexdigest()}
        if data is not None:
            row.update(request=data, response=reply.json())
        if '/artifacts/' in path:
            row['headers'] = {key: value for key, value in reply.headers.items()
                              if key.lower() in ('etag', 'cache-control', 'content-type')}
        self.network.append(row)
        return reply


class PrintDeployment(ScopeDeployment):
    def __init__(self, data, output, args):
        super().__init__(data, output, args)
        if args.bambu_studio is not None:
            self.command.extend(['--bambu-studio', args.bambu_studio,
                                 '--bambu-profiles', args.bambu_profiles])


class SliceChecks(SlicingHTTP):
    """Reuse M3 archive assertions without its setup or multi-slice test method."""
    def __init__(self, client):
        super().__init__('runTest')
        self.client = client

    def request(self, method, path, body=None, expected=200, raw=False, media_type=None):
        reply = self.client.request.call(method, path, body)
        assert reply.status == expected, (path, reply.status, reply.body()[:2000])
        return reply.body() if raw else reply.json()


def progress(stage):
    print(json.dumps({'stage': stage}), flush=True)


def slice_count(deploy):
    # Only this run's newly-created temporary DB. There is no list-slices API.
    uri = (deploy.data / 'state.sqlite3').as_uri() + '?mode=ro'
    with sqlite3.connect(uri, uri=True) as connection:
        return connection.execute('SELECT COUNT(*) FROM slice_jobs').fetchone()[0]


def reject(client, path, body, status, code):
    reply = client.request.post(path, data=body)
    assert reply.status == status and reply.json()['error']['code'] == code, reply.text()
    return {'request': body, 'status': reply.status, 'response': reply.json()}


def check_approval(preview, approval, stl):
    assert approval['preview_id'] == preview['id']
    assert approval['manifest_sha256'] == preview['snapshot']['manifest_sha256']
    assert approval['model_stl_sha256'] == sha256(stl).hexdigest()
    assert preview['artifact']['sha256'] == approval['model_stl_sha256']


def candidate_from_message(client, deploy, args, report):
    sid, old_a, base = seed_pair(deploy, deploy.url, args.fixture)
    baseline = state(client, sid)
    a_assets, _ = download_archive(client, old_a)
    old_assets, old_bytes = download_archive(client, base, args.output / 'before')
    checker = SliceChecks(client)
    old_approval = checker.approve(base)
    check_approval(base, old_approval, old_bytes['model.stl'])
    reference = {'preview_id': base['id'], 'kind': 'face', 'entity_id': 'fan-seat/face-0011'}
    assert base['sample_recess_wall'] == reference['entity_id']
    annotation = api(client, f"/v1/previews/{base['id']}/annotations",
                     {'reference': reference, 'text': '公开 B 孔壁，四孔共同修改'}, expected=201)
    body, receipt, aid = send_turn(client, sid, base, annotation, GLOBAL)
    report['message'] = {'request': body, 'receipt': receipt, 'annotation': annotation,
                         'base_preview': base, 'old_approval': old_approval}
    write(args.output / 'message-accepted.json', report['message'])
    progress('ordinary_message_accepted_waiting_for_one_candidate')
    attempt = wait_attempt(client, aid, 'completed')
    goal = frozen_goal(attempt, receipt, GLOBAL, base, annotation)
    events = attempt_events(client, sid, aid)
    tools = [event['payload']['source_tool'] for event in events
             if event['payload'].get('stage') == 'source_tool']
    assert [tool['tool'] for tool in tools] == ['list_source', 'read_source', 'patch_source']
    assert sum(event['payload'].get('stage') == 'cad_build' for event in events) == 1
    assert sum(event['kind'] == 'preview' for event in events) == 1
    previews = api(client, f'/v1/sessions/{sid}/previews')
    assert len(previews) == len(baseline['previews']) + 1
    winners = [preview for preview in previews if preview['attempt_id'] == aid]
    assert len(winners) == 1
    candidate = winners[0]
    assert candidate['base_preview_id'] == base['id'] and candidate['parameters']['hole_radius'] == 1.9
    binding = api(client, f"/v1/previews/{candidate['id']}/source-version")['source']
    assert binding['parent_commit_id'] == base['source_commit_id']
    new_assets, new_bytes = download_archive(client, candidate, args.output / 'candidate')
    expected = old_bytes['source/model.py'].replace(b'"hole_radius": 1.7,', b'"hole_radius": 1.9,', 1)
    assert expected != old_bytes['source/model.py'] and new_bytes['source/model.py'] == expected
    for name in old_bytes:
        if name.startswith('source/') and name.endswith('.py') and name != 'source/model.py':
            assert new_bytes[name] == old_bytes[name]
    assert tools[1]['sha256'] == sha256(old_bytes['source/model.py']).hexdigest()
    assert tools[2]['sha256'] == sha256(expected).hexdigest()
    retry = retry_saved_message(client, sid, body, receipt)
    assert download_archive(client, old_a)[0] == a_assets
    assert download_archive(client, base)[0] == old_assets
    assert api(client, f'/v1/sessions/{sid}')['current_preview_id'] == candidate['id']
    completion = {'attempt': attempt, 'goal': goal, 'events': events, 'candidate': candidate,
                  'source_version': binding, 'retry': retry, 'old_a_assets': a_assets,
                  'old_b_assets': old_assets, 'candidate_assets': new_assets,
                  'one_candidate_one_cad_build': True, 'old_archives_unchanged': True}
    write(args.output / 'completion.json', completion)
    report['completion'] = completion
    progress('one_candidate_completed_old_archives_unchanged')
    return sid, base, candidate, old_approval, new_bytes['model.stl'], old_assets, old_a, a_assets


def verify_slice_and_queue(client, deploy, args, report, candidate, approval):
    checker = SliceChecks(client)
    accepted = checker.request('POST', f"/v1/model-approvals/{approval['id']}/slices", PLAN, expected=202)
    assert accepted['state'] == 'running' and accepted['job']['approval'] == approval
    assert accepted['job']['plan'] == PLAN and slice_count(deploy) == 1
    path = checker.slice_url(accepted)
    report['slice'] = {'accepted': accepted, 'path': path}
    write(args.output / 'slice-accepted.json', report['slice'])
    progress('one_real_h2c_petg_plate_slicing')
    ready = checker.settle(path)
    write(args.output / 'slice-ready.json', ready)
    # Reuse M3 assertions: the first M3 plate is exactly our [100,110]/upright
    # plate. Assert one here so the old two-plate test is never run implicitly.
    assert len(ready['result']['slicer_observations']['plates']) == 1
    assert len(ready['confirm_with']['plate_gcode_sha256']) == 1
    archive = checker.check_archive(path, ready, candidate, approval)
    archive['receipt.json'] = checker.raw_artifact(path, 'receipt.json')
    sliced_dir = args.output / 'slice-archive'
    sliced_dir.mkdir()
    for name, data in archive.items():
        assert Path(name).name == name
        (sliced_dir / name).write_bytes(data)
    assert json.loads(archive['process.json'])['curr_bed_type'] == 'Textured PEI Plate'
    assert json.loads(archive['plate_1-input.json'])['approval'] == approval
    before_confirmation = reject(client, '/v1/print-queue',
        QueueHTTP.selection(ready, 'not-confirmed'), 409, 'queue_slice_unconfirmed')
    assert api(client, '/v1/print-queue') == {'items': [], 'next_after': None}
    confirmation = api(client, path + '/confirm', ready['confirm_with'])
    assert confirmation['slice_id'] == accepted['job']['slice_id']
    assert confirmation['receipt_sha256'] == ready['receipt']['sha256']
    selection = QueueHTTP.selection(ready, confirmation['id'])
    item = api(client, '/v1/print-queue', selection, expected=201)
    assert api(client, '/v1/print-queue', selection) == item
    assert api(client, '/v1/print-queue') == {'items': [item], 'next_after': None}
    assert api(client, f"/v1/print-queue/{item['id']}") == item
    binding = item['binding']
    assert item['state'] == 'pending' and item['printable']
    assert item['archive'] == {'status': 'verified', 'error': None}
    assert binding['selection'] == selection and binding['approval'] == approval
    assert binding['session_id'] == candidate['session_id']
    assert binding['model_uid'] == candidate['model_uid'] and binding['cad_identity'] == candidate['cad_identity']
    assert binding['effective_config_sha256'] == ready['result']['artifacts']['effective-config.json']['sha256']
    assert binding['artifacts']['sliced.3mf']['sha256'] == ready['confirm_with']['sliced_3mf_sha256']
    assert [binding['artifacts']['plate_1.gcode']['sha256']] == ready['confirm_with']['plate_gcode_sha256']
    assert set(binding['artifacts']) == set(archive)
    assert item['artifact_base_url'] == f"/v1/print-queue/{item['id']}/artifacts/"
    downloads = {}
    download_dir = args.output / 'queue-downloads'
    download_dir.mkdir()
    for name, expected in archive.items():
        response = client.request.get(item['artifact_base_url'] + name)
        assert response.status == 200 and response.body() == expected
        digest = sha256(expected).hexdigest()
        headers = {key.lower(): value for key, value in response.headers.items()}
        assert headers['etag'] == '"' + digest + '"' and headers['cache-control'] == 'no-store'
        metadata = {'sha256': digest, 'byte_length': len(expected)}
        assert binding['artifacts'][name] == metadata
        (download_dir / name).write_bytes(response.body())
        downloads[name] = metadata
    assert slice_count(deploy) == 1
    report['slice'].update(ready=ready, actual_slice_count=1, actual_plate_count=1,
                           before_confirmation_rejected=before_confirmation)
    report['queue'] = {'confirmation': confirmation, 'selection': selection, 'item': item,
                       'downloads': downloads, 'repeat_enqueue_same_item': True,
                       'all_download_bytes_match_slice_archive': True,
                       'local_pending_only_no_printer_contact': True}
    write(args.output / 'queue.json', report['queue'])
    progress('same_candidate_slice_confirmed_pending_queue_downloads_verified')


def verify(client, deploy, args, report):
    sid, base, candidate, old_approval, stl, old_assets, old_a, a_assets = candidate_from_message(client, deploy, args, report)
    assert slice_count(deploy) == 0
    wrong_manifest = reject(client, f"/v1/previews/{candidate['id']}/approve",
                            {'manifest_sha256': base['snapshot']['manifest_sha256']}, 409, 'preview_mismatch')
    retarget = reject(client, f"/v1/model-approvals/{old_approval['id']}/slices",
                      {**PLAN, 'preview_id': candidate['id'], 'model_stl_sha256': sha256(stl).hexdigest()},
                      422, 'bad_input')
    assert slice_count(deploy) == 0
    checker = SliceChecks(client)
    assert checker.approve(base) == old_approval
    approval = checker.approve(candidate)
    check_approval(candidate, approval, stl)
    assert approval['model_stl_sha256'] != old_approval['model_stl_sha256']
    assert checker.approve(candidate) == approval
    report['approval'] = {'old': old_approval, 'candidate': approval,
        'wrong_manifest_rejected': wrong_manifest, 'retarget_rejected': retarget,
        'slice_jobs_after_rejections': 0,
        'boundary': 'Old approval remains valid only for its own frozen old STL; no retarget field is accepted.'}
    write(args.output / 'approvals.json', report['approval'])
    write(args.output / 'approved-input.json', {'approval': approval, 'plan': PLAN,
        'candidate_preview_id': candidate['id'], 'source_commit_id': candidate['source_commit_id'],
        'frozen_download': 'candidate/model.stl', 'sha256': sha256(stl).hexdigest(),
        'boundary': 'Approved downloadable STL and intended plan; not evidence of an actual slicing input.'})
    if args.bambu_studio is None:
        disabled = reject(client, f"/v1/model-approvals/{approval['id']}/slices", PLAN, 503, 'slicer_disabled')
        assert slice_count(deploy) == 0
        assert api(client, '/v1/print-queue') == {'items': [], 'next_after': None}
        report['slice'] = {'status': 'not_run_no_runtime', 'disabled_response': disabled,
                           'actual_slice_count': 0, 'actual_plate_count': 0}
        report['queue'] = {'status': 'not_run_no_slice', 'items': []}
        progress('approval_only_complete_real_slicing_and_queue_not_verified')
    else:
        verify_slice_and_queue(client, deploy, args, report, candidate, approval)
    assert download_archive(client, base)[0] == old_assets
    assert download_archive(client, old_a)[0] == a_assets
    assert api(client, f'/v1/sessions/{sid}')['current_preview_id'] == candidate['id']
    assert len(api(client, f'/v1/sessions/{sid}/previews')) == 3
    report['old_archives_unchanged_after_print_flow'] = True


def preserve_synthetic_store(deploy, args, report):
    """After stopping, save only this new DB and its local generated source Git."""
    assert deploy.stopped
    target = args.output / 'resume-data'
    target.mkdir()
    copied = []
    for name in ('state.sqlite3', 'state.sqlite3-wal', 'state.sqlite3-shm', 'model-sources'):
        source = deploy.data / name
        if source.is_dir():
            shutil.copytree(source, target / name)
            copied.append(name)
        elif source.is_file():
            shutil.copy2(source, target / name)
            copied.append(name)
    assert 'state.sqlite3' in copied
    saved = {'directory': str(target), 'copied': copied,
             'origin': 'Only this invocation\'s newly-created public synthetic verification data',
             'workspaces_sockets_and_credentials_not_copied': True}
    if 'approval' in report:
        approval = report['approval']['candidate']
        command = [str(args.bin_dir / 'marker-api'), '--data-dir', str(target),
                   '--bind', '127.0.0.1:0', '--bambu-studio', '/REAL/BAMBU/EXECUTABLE',
                   '--bambu-profiles', '/SAME-RELEASE/resources/profiles/BBL']
        saved.update(approval_id=approval['id'], candidate_preview_id=approval['preview_id'],
                     intended_api_command=command,
                     slice_request={'method': 'POST',
                        'path': f"/v1/model-approvals/{approval['id']}/slices", 'body': PLAN})
        (args.output / 'RESUME.md').write_text(
            '# Resume only the unverified slicing stage\n\n'
            'This offline store contains only this run\'s public synthetic session, '
            'frozen artifacts, approvals, and generated local source Git. No service is left running. '
            'Do not run seed or a new CAD attempt.\n\n'
            f"Candidate `{approval['preview_id']}`; approval `{approval['id']}`; "
            f"STL SHA-256 `{approval['model_stl_sha256']}`.\n\n"
            'After a real supported Bambu executable and its same-release BBL presets are available, '
            'replace the two placeholder paths and run:\n\n```sh\n'
            'env -u OPENAI_API_KEY ' + shlex.join(command) + '\n```\n\n'
            'Use the loopback URL printed as `LISTENING` to POST the request in `resume.json`. '
            'Poll the returned slice URL; verify the actual worker STL/input 3MF and all archive hashes. '
            'Only after a ready slice, POST its returned `confirm_with` to `/v1/slices/{id}/confirm`, '
            'then enqueue the exact slice/confirmation/receipt through `/v1/print-queue` and verify downloads. '
            'None of those real slicing or queue steps is claimed by the approval-only result. '
            'Stop the API after verification; no printer dispatch is requested.\n')
    write(args.output / 'resume.json', saved)
    return saved


def finish_observation(deploy, observer, args, report):
    observed = observer.stop()
    report['container_observation'] = observed
    write(args.output / 'container-observation.json', observed)
    assert not observed['errors'], observed['errors']
    rows = [item['first'] for item in observed['containers']]
    workers = [row for row in rows if row['Name'].startswith('/marker-cad-source-')]
    agents = [row for row in rows if row['Name'].startswith('/marker-agent-')]
    assert len(workers) == 1 and agents
    assert all(row['NetworkMode'] == 'none' and row['ReadonlyRootfs'] and row['CapDrop'] == ['ALL'] for row in rows)
    assert not workers[0]['Mounts']
    source_image = deploy.docker('image', 'inspect', '--format', '{{.Id}}', args.source_agent_image).stdout.strip()
    cad_image = deploy.docker('image', 'inspect', '--format', '{{.Id}}', args.image).stdout.strip()
    assert workers[0]['Image'] == cad_image and all(row['Image'] == source_image for row in agents)
    report['runtime'] = {'source_agent_image': source_image, 'cad_worker_image': cad_image,
        'observed_source_agents': len(agents), 'observed_cad_workers': 1,
        'network_none': True, 'cad_worker_has_no_mounts': True}


def main():
    os.environ.pop('OPENAI_API_KEY', None)
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('bin-dir', 'output'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--source-agent-image', required=True)
    parser.add_argument('--image', default='marker-narrow-a:release')
    parser.add_argument('--socket', default='/var/run/docker.sock')
    parser.add_argument('--fixture', type=Path, default=ROOT / 'artifacts/cad-sample')
    parser.add_argument('--cad-python', type=Path, default=Path(sys.executable))
    parser.add_argument('--bambu-studio', type=Path)
    parser.add_argument('--bambu-profiles', type=Path)
    args = parser.parse_args()
    if (args.bambu_studio is None) != (args.bambu_profiles is None):
        parser.error('Supply both real --bambu-studio and --bambu-profiles, or neither for approval-only mode')
    for name in ('bin_dir', 'output', 'fixture', 'cad_python', 'bambu_studio', 'bambu_profiles'):
        value = getattr(args, name)
        if value is not None:
            setattr(args, name, value.resolve())
    args.web_dir = ROOT / 'web/dist'  # Helper attribute only; no Web server.
    if args.bambu_studio is not None:
        assert args.bambu_studio.is_file() and os.access(args.bambu_studio, os.X_OK)
        assert args.bambu_profiles.is_dir()
    args.output.mkdir(parents=True, exist_ok=False)
    report = {'status': 'running', 'mode': 'real_slice' if args.bambu_studio else 'approval_only',
              'scope': 'HTTP-only ordinary annotated message to one candidate and local pending print queue',
              'command': [sys.executable, *sys.argv], 'single_plate_plan': PLAN,
              'bambu_studio': str(args.bambu_studio) if args.bambu_studio else None,
              'bambu_studio_file_sha256': file_hash(args.bambu_studio) if args.bambu_studio else None,
              'bambu_profiles': str(args.bambu_profiles) if args.bambu_profiles else None,
              'not_run': ['browser', 'Ask regressions', 'native geometry acceptance', 'other CAD suites', 'printer dispatch']}
    network = []
    deploy = observer = None
    try:
        with TemporaryDirectory(prefix='marker-message-queue-') as directory:
            scratch = Path(directory)
            deploy = PrintDeployment(scratch / 'data', args.output, args)
            report['api_command'] = [str(value) for value in deploy.command]
            try:
                url = deploy.start('api')
                observer = ContainerObserver(deploy)
                observer.start()
                client = HTTPOnly(url, network)
                client.request = RecordedHTTP(url, network)
                verify(client, deploy, args, report)
                report['business_assertions_completed'] = True
            finally:
                # Persist business evidence before cleanup; never reconstruct a
                # successful report if cleanup or a later assertion fails.
                write(args.output / 'network.json', network)
                write(args.output / 'stage-report.json', report)
                try:
                    deploy.stop()
                finally:
                    try:
                        if observer:
                            finish_observation(deploy, observer, args, report)
                    finally:
                        report['container_cleanup'] = deploy.cleanup_owned()
                        if (deploy.data / 'state.sqlite3').is_file():
                            report['saved_synthetic_store'] = preserve_synthetic_store(deploy, args, report)
                        write(args.output / 'stage-report.json', report)
            report['status'] = 'passed' if args.bambu_studio else 'passed_approval_only_slice_and_queue_unverified'
    except BaseException as error:
        report.update(status='failed', error=repr(error))
        (args.output / 'traceback.txt').write_text(traceback.format_exc())
        raise
    finally:
        report.update(all_test_services_stopped=deploy is None or deploy.stopped,
            temporary_database_removed='scratch' not in locals() or not scratch.exists(),
            git_head=subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip(),
            git_tree=subprocess.check_output(['git', 'rev-parse', 'HEAD^{tree}'], cwd=ROOT, text=True).strip(),
            harness_sha256=file_hash(Path(__file__)), api_binary_sha256=file_hash(args.bin_dir / 'marker-api'))
        write(args.output / 'network.json', network)
        write(args.output / 'report.json', report)
    print(json.dumps({'status': report['status'], 'report': str(args.output / 'report.json')}))


if __name__ == '__main__':
    main()
