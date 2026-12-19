#!/usr/bin/env python3
"""One new parameter candidate with an archived exact Diff in real Chromium.

Copy the previously stopped, public synthetic session without changing its two
archives, then use the existing parameter panel once: root diameter 4 -> 4.8.
This does not regenerate the initial project, import fabricated Diff assets, or
call a model. The legacy paired-section UI uses the same verified Diff pair and
XZ/Y=0 cut to query BOTH WHOLE MODELS. It does not query the region BREP through
comparison_section. A separate read-only inspection of the downloaded region
checks its actual kernel volume, never claiming that this is a public UI query.

The output/data directory and each run's receipts, logs and screenshots survive
failure. --resume accepts saved receipts; a pending POST is never blindly sent
again. No images, dependencies, slices or printer operations are created here.
"""
import argparse
import sys
import base64
import fcntl
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import struct
import subprocess
import traceback
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from first_project_parameters_browser import (
    atomic_json, archive, declaration, history_panel, open_history,
)
from message_source_dialogue_browser import (
    MessageWorkbench, ContainerObserver, api, cad, download_archive, state, wait_attempt,
)
from message_source_scope import wait_cleanup
from mvp_initial_source_messages_http import Lifecycle
from single_host_deployment import record_web_crypto

ROOT = Path(__file__).resolve().parents[1]
SID = 'bb6831b3-9ab9-4bd8-8489-2021bd5cb3dd'
ROOT_ID = '1317bc13-f122-4b0e-bea4-edd78e6772b1'
OLD_ID = '63668c2c-c1e8-415f-8b7c-de3f5ffbbed8'
ROOT_COMMIT = '2f5067b59183ac80c3627cfc8f56cdb4c9b585a7'
OLD_COMMIT = 'f302ea312287eb043d8063f64981a5e5bd54a935'
PARAMETER = 'hole_diameter_mm'
EXPECTED_REMOVED = math.pi * (2.4 ** 2 - 2 ** 2) * 4
SCHEMA = 'parameter-archive-diff-browser/v1'
PASSED = 'passed_new_parameter_archive_diff_and_legacy_paired_sections'
CAD_PYTHON = Path(sys.executable)


def file_manifest(directory):
    records = {}
    for path in sorted(directory.rglob('*')):
        assert not path.is_symlink(), ('Unexpected symlink in synthetic data', path)
        if path.is_file():
            records[str(path.relative_to(directory))] = {
                'bytes': path.stat().st_size, 'sha256': sha256(path.read_bytes()).hexdigest()}
        else:
            assert path.is_dir(), ('Unexpected socket or special file in stopped data', path)
    return records


class Evidence:
    def __init__(self, args):
        self.args = args
        self.path = args.output / 'checkpoint.json'
        if args.resume:
            self.report = json.loads(self.path.read_text())
            assert self.report['schema'] == SCHEMA
            assert self.report['source_data'] == str(args.source_data)
            assert self.report['owned_data'] == str(args.output / 'data')
            assert not self.report.get('pending_operation'), (
                'Previous POST has no saved receipt; inspect network/data before continuing.',
                self.report.get('pending_operation'))
        else:
            self.report = {'schema': SCHEMA, 'source_data': str(args.source_data),
                'owned_data': str(args.output / 'data'), 'session_id': SID,
                'runs': [], 'startup_count': 0,
                'decision': 'declared parameter edit through existing scripted source Agent; no model API',
                'scope': 'one new candidate; saved root and old candidate are never rebuilt or backfilled',
                'paired_section_contract': 'legacy same frozen pair and same cut; two whole-model sections, not region BREP query'}
        self.run = {'number': len(self.report['runs']) + 1, 'resume': args.resume,
            'network': [], 'browser_errors': [], 'external_requests': [], 'cleanup_errors': []}
        self.directory = args.output / f"run-{self.run['number']:02d}"
        self.directory.mkdir()
        self.report['runs'].append(self.run)
        self.save('prepared')

    def save(self, stage=None):
        if stage:
            self.report['stage'] = stage
        atomic_json(self.path, self.report)
        atomic_json(self.directory / 'report.json', self.report)

    def begin(self, name):
        assert not self.report.get('pending_operation')
        self.report['pending_operation'] = name
        self.save(name + '_before_submit')

    def received(self, name, request, response):
        self.report[name] = {'request': request, 'receipt': response}
        self.report.pop('pending_operation', None)
        self.save(name + '_receipt_saved')


def copy_stopped_data(evidence):
    args, report = evidence.args, evidence.report
    source, target = args.source_data, args.output / 'data'
    assert source.is_dir() and source != target
    assert not source.is_relative_to(args.output) and not args.output.is_relative_to(source)
    source_files = file_manifest(source)
    if args.resume:
        assert target.is_dir() and source_files == report['source_files_before']
        return
    # Immutable reads do not create a WAL/shm beside the original database.
    # Refuse an uncheckpointed source instead of discarding pending pages.
    for suffix in ('-wal', '-journal'):
        journal = source / ('state.sqlite3' + suffix)
        assert not journal.exists() or journal.stat().st_size == 0, ('Source must be stopped and checkpointed', journal)
    # This is a read-only preflight on this explicitly supplied synthetic copy.
    with sqlite3.connect(f'file:{source / "state.sqlite3"}?mode=ro&immutable=1', uri=True) as connection:
        sessions = connection.execute('SELECT id,state FROM sessions').fetchall()
        assert sessions == [(SID, 'idle')], sessions
        assert connection.execute("SELECT count(*) FROM attempts WHERE state='running'").fetchone()[0] == 0
        existing = connection.execute('SELECT id FROM previews ORDER BY id').fetchall()
        assert existing == sorted([(ROOT_ID,), (OLD_ID,)]), existing
        commits = dict(connection.execute('SELECT preview_id,commit_id FROM preview_source_commits'))
        assert commits == {ROOT_ID: ROOT_COMMIT, OLD_ID: OLD_COMMIT}, commits
    shutil.copytree(source, target)
    copied = file_manifest(target)
    assert copied == source_files
    report.update(source_files_before=source_files,
        initial_data_copy={'byte_exact': True, 'file_count': len(source_files),
            'session_state': 'idle', 'existing_previews': [ROOT_ID, OLD_ID],
            'existing_source_commits': commits})
    evidence.save('stopped_synthetic_data_copied')


def observe(page, evidence):
    def requested(request):
        path = urlsplit(request.url).path
        if request.method == 'POST' and path.startswith('/v1/'):
            evidence.run['network'].append({'phase': 'request', 'method': 'POST',
                'path': path, 'body': request.post_data_json})
            evidence.save()

    def received(response):
        path = urlsplit(response.url).path
        if not path.startswith('/v1/'):
            return
        row = {'phase': 'response', 'path': path, 'status': response.status,
            'method': response.request.method}
        if response.request.method == 'POST':
            row['request'] = response.request.post_data_json
        if response.request.method == 'POST' or path.endswith(('/editable-parameters', '/diff/diff.json')):
            try:
                row['body'] = response.json()
            except Exception as error:
                row['body_read_error'] = str(error)
        evidence.run['network'].append(row)
        evidence.save()
    page.on('request', requested)
    page.on('response', received)


def diff_panel(page):
    panel = page.get_by_role('region', name='变更审查', exact=True)
    if not panel.count():
        rail = page.locator('.tool-rail').get_by_role('button', name='变更审查', exact=True)
        if rail.count():
            rail.click()
        else:
            cad.choose(page, '添加控件', '变更审查')
    expect(panel).to_be_visible()
    return panel


def old_pair(page, evidence):
    report = evidence.report
    page.goto('/?session=' + SID)
    expect(page.get_by_role('textbox', name='对话草稿', exact=True)).to_be_enabled()
    previews = api(page, f'/v1/sessions/{SID}/previews')
    originals = {preview['id']: preview for preview in previews if preview['id'] in (ROOT_ID, OLD_ID)}
    assert set(originals) == {ROOT_ID, OLD_ID}
    root, old = originals[ROOT_ID], originals[OLD_ID]
    assert root['source_commit_id'] == ROOT_COMMIT and old['source_commit_id'] == OLD_COMMIT
    assert root['base_preview_id'] is None and old['base_preview_id'] == root['id']
    assert root['parameters'][PARAMETER] == 4 and old['parameters'][PARAMETER] == 4.8
    assert root['session_id'] == old['session_id'] == SID
    for label, preview in [('root', root), ('old_candidate', old)]:
        assert not ({'diff/diff.json', 'comparison/parts.json'} &
                    {item['name'] for item in preview['snapshot']['artifacts']})
        if label not in report:
            archive(page, preview, evidence, label)
        else:
            assert preview == report[label]['preview']
            hashes, _ = download_archive(page, preview)
            assert hashes == report[label]['archive_hashes']
    if 'parameter' not in report:
        assert len(previews) == 2
    open_history(page, old)
    panel = diff_panel(page)
    expect(panel.get_by_text('此版本没有可核对的归档差异', exact=True)).to_be_visible()
    assert panel.get_by_role('button', name='并排精确剖面', exact=True).count() == 0
    page.screenshot(path=evidence.directory / '01-old-candidate-still-no-diff.png', animations='disabled')
    report['old_candidate_missing_diff_retained'] = True
    open_history(page, root)
    evidence.save('original_pair_verified')
    return root, old


def create_parameter_candidate(page, deploy, root, old, evidence):
    report = evidence.report
    if 'parameter' not in report:
        report['root']['declaration'] = declaration(page, root, 4)
        panel = page.get_by_role('region', name='参数', exact=True)
        if not panel.count():
            cad.choose(page, '添加控件', '参数')
        expect(panel.locator('.parameter-panel')).to_have_attribute('data-parameter-preview', root['id'])
        panel.get_by_role('button', name='打开参数草稿', exact=True).click()
        field = panel.get_by_role('textbox', name=PARAMETER, exact=True)
        expect(field).to_have_value('4')
        session = api(page, f'/v1/sessions/{SID}')
        endpoint = f'/v1/sessions/{SID}/parameter-edits'
        evidence.begin('parameter_edit')
        with page.expect_response(lambda response: urlsplit(response.url).path == endpoint and
                response.request.method == 'POST', timeout=30000) as pending:
            field.fill('4.8')
        response = pending.value
        receipt = response.json()
        evidence.received('parameter', response.request.post_data_json, receipt)
        assert response.status == 201, receipt
        assert report['parameter']['request'] == {'submission_id': receipt['submission_id'],
            'expected_input_revision': session['input_revision'],
            'base_preview_id': root['id'], 'parameter': {'parameter_id': PARAMETER, 'value': 4.8}}
        assert receipt['base_preview_id'] == root['id'] and receipt['session_id'] == SID
        assert receipt['parameter_edit'] == {'parameter_id': PARAMETER, 'value': 4.8,
                                             'result_preview_id': None}
    if 'candidate' not in report:
        aid = report['parameter']['receipt']['id']
        done = wait_attempt(page, aid, 'completed', timeout=180)
        previews = api(page, f'/v1/sessions/{SID}/previews')
        assert len(previews) == 3
        added = [preview for preview in previews if preview['id'] not in (ROOT_ID, OLD_ID)]
        assert len(added) == 1
        candidate = added[0]
        assert candidate['session_id'] == SID and candidate['base_preview_id'] == root['id']
        assert candidate['attempt_id'] == aid and candidate['parameters'][PARAMETER] == 4.8
        assert done['parameter_edit']['result_preview_id'] == candidate['id']
        assert candidate['cad_identity']['preview_id'] != old['cad_identity']['preview_id']
        assert candidate['source_commit_id'] not in (ROOT_COMMIT, OLD_COMMIT)
        report['parameter']['attempt'] = done
        archive(page, candidate, evidence, 'candidate')
        wait_cleanup(deploy, aid)
    candidate = report['candidate']['preview']
    declaration(page, candidate, 4.8)
    open_history(page, candidate)
    page.screenshot(path=evidence.directory / '02-new-parameter-model.png', animations='disabled')
    return candidate


def glb_identity(body):
    assert len(body) >= 20
    magic, version, length, chunk_size, chunk_type = struct.unpack_from('<4sIIII', body)
    assert magic == b'glTF' and version == 2 and length == len(body)
    assert chunk_type == 0x4e4f534a and chunk_size <= len(body) - 20
    return json.loads(body[20:20 + chunk_size])['asset']['extras']['identity']


def diff_contract(page, root, old, candidate, evidence):
    hashes, bodies = download_archive(page, candidate)
    assert hashes == evidence.report['candidate']['archive_hashes']
    assert 'comparison/parts.json' not in bodies
    report = json.loads(bodies['diff/diff.json'])
    assert report['schema'] == 'cad-geometric-diff/v1' and report['units'] == 'mm'
    assert report['before'] == root['cad_identity'] and report['after'] == candidate['cad_identity']
    assert len(report['changes']) == 1
    change = report['changes'][0]
    assert change['change_id'] == 'solid-difference-1' and change['part_id'] == 'square-washer'
    assert change['type'] == 'modified' and change['location_status'] == 'confirmed-by-kernel'
    assert change['regions']['added'] is None
    removed = change['regions']['removed']
    assert math.isclose(removed['volume_mm3'], EXPECTED_REMOVED, abs_tol=1e-7)
    assert removed['solid_count'] == 1
    assert removed['glb'] == 'removed/model.glb' and removed['brep'] == 'removed/model.brep'
    assert removed['stl'] == 'removed/model.stl'
    assert set(report['artifacts']) == {'removed/model.' + suffix for suffix in ('brep', 'stl', 'glb')}
    assert {name for name in bodies if name.startswith('diff/')} == {
        'diff/diff.json', *('diff/' + name for name in report['artifacts'])}
    for name, declared in report['artifacts'].items():
        assert hashes['diff/' + name] == declared
    identity = glb_identity(bodies['diff/' + removed['glb']])
    assert identity == {'kind': 'difference-region', 'region_id': 'removed', 'part_id': 'square-washer',
        'before_preview_id': root['cad_identity']['preview_id'],
        'after_preview_id': candidate['cad_identity']['preview_id']}
    for name in ['source/model.py', 'source/dimensions.py', 'source/editable_parameters.py', 'source/inventory.json']:
        assert hashes[name] == evidence.report['old_candidate']['archive_hashes'][name]
    evidence.report['archived_diff'] = {'report': report,
        'report_sha256': hashes['diff/diff.json']['sha256'], 'GLB_identity': identity,
        'region_glb_sha256': hashes['diff/' + removed['glb']]['sha256'],
        'region_brep_sha256': hashes['diff/' + removed['brep']]['sha256'],
        'new_CAD_preview_identity_not_old_candidate': candidate['cad_identity']['preview_id'] != old['cad_identity']['preview_id'],
        'edited_python_same_as_old_4_8_candidate': True}
    atomic_json(evidence.directory / 'archived-diff.json', report)
    evidence.save('new_diff_archive_verified')
    return report, removed


def region_readback(evidence, removed):
    if 'region_BREP_readback' in evidence.report:
        return
    path = evidence.args.output / 'candidate-archive/diff' / removed['brep']
    # Read ONLY the newly archived region. This is not a second boolean or build,
    # and is deliberately not represented as a UI comparison_section query.
    code = '''import cadquery as cq,json,sys
s=cq.Shape.importBrep(sys.argv[1]);b=s.BoundingBox()
print(json.dumps({'valid':s.isValid(),'solids':len(s.Solids()),'volume_mm3':s.Volume(),
 'bbox_mm':{'min':[b.xmin,b.ymin,b.zmin],'max':[b.xmax,b.ymax,b.zmax]}}))'''
    command = [str(evidence.args.cad_python), '-B', '-c', code, str(path)]
    env = {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8', 'PYTHONDONTWRITEBYTECODE': '1',
           'OMP_NUM_THREADS': '1', 'OPENBLAS_NUM_THREADS': '1'}
    completed = subprocess.run(command, env=env, check=True, capture_output=True, text=True, timeout=40)
    measured = json.loads(completed.stdout)
    assert measured['valid'] and measured['solids'] == 1
    assert math.isclose(measured['volume_mm3'], EXPECTED_REMOVED, abs_tol=1e-7)
    for side, expected in [('min', [-2.4, -2.4, 0]), ('max', [2.4, 2.4, 4])]:
        assert all(math.isclose(a, b, abs_tol=1e-7) for a, b in zip(measured['bbox_mm'][side], expected, strict=True))
    evidence.report['region_BREP_readback'] = {'command': command, 'environment': env,
        'sha256': sha256(path.read_bytes()).hexdigest(), 'measurement': measured,
        'read_only_archived_region': True, 'model_rebuilt': False, 'boolean_recomputed': False,
        'public_UI_region_section': False}
    evidence.save('region_BREP_readback_verified')


def inspect_shared_section(response, request, preview, radius, evidence, label):
    assert response['preview_id'] == preview['id']
    result = response['result']
    assert result['identity'] == preview['cad_identity']
    assert result['schema'] == 'cad-plane-section/v1' and result['status'] == 'intersected'
    assert result['section_id'] == request['section_id'] and result['revision'] == request['revision']
    assert result['plane']['origin'] == request['origin_mm'] == [0, 0, 0]
    assert result['plane']['normal'] == request['normal'] == [0, -1, 0]
    assert 'comparison' not in result
    edges = result['edges']
    assert edges and all(edge['geometry_type'] == 'LINE' for edge in edges)
    endpoints = [point for edge in edges for point in (edge['start_mm'], edge['end_mm'])]
    assert all(abs(point[1]) < 1e-7 for point in endpoints)
    assert math.isclose(min(point[0] for point in endpoints), -20, abs_tol=1e-7)
    assert math.isclose(max(point[0] for point in endpoints), 20, abs_tol=1e-7)
    assert math.isclose(min(point[2] for point in endpoints), 0, abs_tol=1e-7)
    assert math.isclose(max(point[2] for point in endpoints), 4, abs_tol=1e-7)
    vertical = sorted({round(edge['start_mm'][0], 8) for edge in edges
        if math.isclose(edge['start_mm'][0], edge['end_mm'][0], abs_tol=1e-7)
        and math.isclose(abs(edge['start_mm'][2] - edge['end_mm'][2]), 4, abs_tol=1e-7)})
    assert vertical == [-20, -radius, radius, 20], vertical
    raw = base64.b64decode(result['brep']['data_base64'], validate=True)
    assert sha256(raw).hexdigest() == result['brep']['sha256']
    assert len(raw) == result['brep']['byte_length']
    (evidence.directory / (label + '.brep')).write_bytes(raw)
    atomic_json(evidence.directory / (label + '.json'), {'request': request, 'response': response})
    return {'preview_id': preview['id'], 'CAD_identity': result['identity'],
        'plane_origin_mm': request['origin_mm'], 'plane_normal': request['normal'],
        'hole_wall_x_mm': [-radius, radius], 'whole_section_vertical_x_mm': vertical,
        'z_extent_mm': [0, 4], 'brep_sha256': result['brep']['sha256']}


def browser_diff(page, root, old, candidate, evidence, diff, removed):
    open_history(page, candidate)
    panel = diff_panel(page)
    expect(panel.locator('.diff-change strong')).to_have_text(['修改 · square-washer'])
    expect(panel.get_by_role('button', name=re.compile('新增'))).to_have_count(0)
    button = panel.get_by_role('button', name=re.compile(r'删除\s*22\.117 mm³'))
    expect(button).to_be_visible()
    overlay = f"/v1/previews/{candidate['id']}/artifacts/diff/{removed['glb']}"
    with page.expect_response(lambda response: urlsplit(response.url).path == overlay and response.ok):
        button.click()
    canvas = cad.focused(page).locator('.model-canvas')
    expect(canvas).to_have_attribute('data-preview-id', root['id'])
    expect(canvas).to_have_attribute('data-diff-side', 'removed')
    assert int(canvas.get_attribute('data-diff-meshes')) > 0
    expected_hashes = [evidence.report['archived_diff']['report_sha256'],
                       evidence.report['archived_diff']['region_glb_sha256']]
    page.wait_for_function('hashes => hashes.every(hash => window.archiveDigests.includes(hash))', arg=expected_hashes)
    page.screenshot(path=evidence.directory / '03-actual-removed-region.png', animations='disabled')
    evidence.report['browser_3D'] = {'removed_volume_label': button.inner_text(),
        'base_preview_id': root['id'], 'candidate_preview_id': candidate['id'],
        'GLB_url': overlay, 'verified_hashes': expected_hashes,
        'removed_mesh_count': int(canvas.get_attribute('data-diff-meshes'))}
    start = len(evidence.run['network'])
    panel.get_by_role('button', name='并排精确剖面', exact=True).click()
    scopes = [page.get_by_role('region', name=name, exact=True) for name in ('基准剖面', '候选剖面')]
    drawings = [cad.drawing(scope) for scope in scopes]
    for drawing in drawings:
        expect(drawing).to_be_visible()
        assert drawing.get_attribute('data-comparison-id') is None
        assert drawing.get_attribute('data-comparison-region-digest') is None
    rows = [row for row in evidence.run['network'][start:] if row['phase'] == 'response'
        and row['method'] == 'POST' and row['path'].endswith('/cad-review') and row.get('status') == 200]
    assert len(rows) == 2, rows
    assert all(row['request']['operation'] == 'section' for row in rows)
    assert rows[0]['request'] == rows[1]['request']
    request = rows[0]['request']
    assert request['section_id'].startswith('diff-section-' + candidate['id'] + '-')
    result_by_id = {row['body']['preview_id']: row for row in rows}
    assert set(result_by_id) == {root['id'], candidate['id']}
    sections = []
    for preview, radius, label, drawing in [(root, 2.0, 'shared-base-section', drawings[0]),
                                           (candidate, 2.4, 'shared-candidate-section', drawings[1])]:
        row = result_by_id[preview['id']]
        measured = inspect_shared_section(row['body'], row['request'], preview, radius, evidence, label)
        expect(drawing).to_have_attribute('data-section-digest', measured['brep_sha256'])
        sections.append(measured)
    assert drawings[0].get_attribute('viewBox') == drawings[1].get_attribute('viewBox')
    page.screenshot(path=evidence.directory / '04-legacy-paired-exact-sections.png', animations='disabled')
    evidence.report['legacy_paired_sections'] = {'same_verified_Diff_report_sha256': expected_hashes[0],
        'same_base_candidate_pair': [root['id'], candidate['id']], 'shared_request': request,
        'sections': sections, 'shared_viewBox': drawings[0].get_attribute('viewBox'),
        'actual_browser_and_kernel_sections': True, 'region_BREP_read_by_UI': False,
        'comparison_section_requested': False,
        'scope': 'Existing legacy paired view: same pair, XZ/Y=0 cut and view; two whole-model sections'}
    open_history(page, old)
    expect(panel.get_by_text('此版本没有可核对的归档差异', exact=True)).to_be_visible()
    assert panel.get_by_role('button', name='并排精确剖面', exact=True).count() == 0
    assert cad.focused(page).locator('.model-canvas').get_attribute('data-diff-side') is None
    open_history(page, root)
    expect(panel.get_by_text('此版本没有基准预览', exact=True)).to_be_visible()
    assert cad.focused(page).locator('.model-canvas').get_attribute('data-diff-side') is None
    open_history(page, candidate)
    expect(panel.get_by_role('button', name=re.compile(r'删除\s*22\.117 mm³'))).to_be_visible()
    evidence.save('browser_Diff_and_legacy_shared_sections_verified')


def verify_git(deploy, evidence):
    report = evidence.report
    sources = {label: report[label]['source'] for label in ('root', 'old_candidate', 'candidate')}
    root, old, new = (sources[label] for label in ('root', 'old_candidate', 'candidate'))
    assert root['source_commit_id'] == ROOT_COMMIT and old['source_commit_id'] == OLD_COMMIT
    assert root['parent_commit_id'] is None
    assert old['parent_commit_id'] == new['parent_commit_id'] == ROOT_COMMIT
    assert len({source['model_uid'] for source in sources.values()}) == 1
    repository = deploy.data / 'model-sources' / (root['model_uid'] + '.git')
    def git(*args):
        return subprocess.check_output(['git', '--git-dir', str(repository), *args], env=deploy.env, timeout=20)
    records = {}
    for label, source in sources.items():
        commit = source['source_commit_id']
        parents = git('rev-list', '--parents', '-1', commit).decode().strip().split()
        assert parents == [commit] + ([] if label == 'root' else [ROOT_COMMIT])
        files = {}
        for entry in source['files']:
            body = git('show', commit + ':' + entry['name'])
            assert sha256(body).hexdigest() == entry['sha256'] and len(body) == entry['byte_length']
            files[entry['name']] = entry['sha256']
        records[label] = {'commit': commit, 'parents': parents[1:], 'files': files}
    assert git('rev-list', '--all', '--count').decode().strip() == '3'
    assert git('rev-list', '--count', new['source_commit_id']).decode().strip() == '2'
    for entry in new['files']:
        if entry['name'].startswith('source/'):
            assert git('show', new['source_commit_id'] + ':' + entry['name']) == git('show', OLD_COMMIT + ':' + entry['name'])
    before = git('show', ROOT_COMMIT + ':source/dimensions.py').decode()
    after = git('show', new['source_commit_id'] + ':source/dimensions.py').decode()
    expected, count = re.subn(r'(?m)^(HOLE_DIAMETER_MM[ \t]*=[ \t]*)4(?:\.0)?(?=[ \t]*$)', r'\g<1>4.8', before)
    assert count == 1 and expected == after
    report['git'] = {'repository': str(repository), 'all_reachable_commits': 3,
        'new_candidate_ancestry_commits': 2, 'records': records,
        'new_candidate_parent_is_selected_root': True, 'new_python_equals_old_4_8_python': True}
    evidence.save('three_commits_verified')


def readback(page, deploy, root, old, candidate, evidence):
    before = state(page, SID)
    assert {preview['id'] for preview in before['previews']} == {root['id'], old['id'], candidate['id']}
    for label, preview in [('root', root), ('old_candidate', old), ('candidate', candidate)]:
        current = api(page, f"/v1/previews/{preview['id']}")
        assert current == preview
        hashes, _ = download_archive(page, preview)
        assert hashes == evidence.report[label]['archive_hashes']
        source = api(page, f"/v1/previews/{preview['id']}/source-version")['source']
        assert source == evidence.report[label]['source']
    if 'repeat_parameter' not in evidence.report:
        response = page.request.post(f'/v1/sessions/{SID}/parameter-edits', data=evidence.report['parameter']['request'])
        assert response.status == 200 and response.json() == evidence.report['parameter']['receipt']
        legacy = {k: v for k, v in evidence.report['parameter']['request'].items() if k != 'submission_id'}
        response = page.request.post(f'/v1/sessions/{SID}/parameter-edits', data=legacy)
        assert response.status == 409, response.text()
        rejection = response.json()
        assert rejection['error']['code'] == 'revision_conflict'
        assert state(page, SID) == before
        evidence.report['repeat_parameter'] = {'status': 200, 'response': evidence.report['parameter']['receipt'],
            'original_payload': evidence.report['parameter']['request'], 'state_unchanged': True,
            'legacy_rejection': rejection}
        evidence.save('repeat_parameter_replayed')
    verify_git(deploy, evidence)
    expect(history_panel(page).locator('.history-item')).to_have_count(3)
    page.reload()
    expect(history_panel(page).locator('.history-item')).to_have_count(3)
    for preview in (root, old, candidate):
        open_history(page, preview)
    panel = diff_panel(page)
    expect(panel.get_by_role('button', name=re.compile(r'删除\s*22\.117 mm³'))).to_be_visible()
    assert state(page, SID) == before
    page.screenshot(path=evidence.directory / '05-three-versions-after-refresh.png', animations='disabled')
    evidence.report.update(old_twenty_assets_unchanged=True,
        historical_source_commits_unchanged=True, final_state=before,
        history={'preview_ids': [root['id'], old['id'], candidate['id']],
                 'source_commits': [preview['source_commit_id'] for preview in (root, old, candidate)],
                 'count_after_refresh': 3})
    evidence.save('immutable_old_pair_and_new_candidate_verified')


def journey(page, deploy, evidence):
    root, old = old_pair(page, evidence)
    candidate = create_parameter_candidate(page, deploy, root, old, evidence)
    diff, removed = diff_contract(page, root, old, candidate, evidence)
    region_readback(evidence, removed)
    browser_diff(page, root, old, candidate, evidence, diff, removed)
    readback(page, deploy, root, old, candidate, evidence)
    assert not evidence.run['browser_errors'], evidence.run['browser_errors']
    assert not evidence.run['external_requests'], evidence.run['external_requests']
    assert not [row for row in evidence.run['network'] if row.get('status') == 503]
    assert not [row for row in evidence.run['network'] if row.get('phase') == 'request'
        and row.get('body', {}).get('operation') == 'comparison_section']
    evidence.report['status'] = PASSED
    evidence.save('journey_complete')


def main():
    os.environ.pop('OPENAI_API_KEY', None)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True, help='Fresh short path; owned data is OUTPUT/data')
    parser.add_argument('--source-data', type=Path, required=True, help='Explicit stopped synthetic data from the saved Ø4/Ø4.8 journey')
    parser.add_argument('--resume', action='store_true')
    parser.add_argument('--bin-dir', type=Path, required=True)
    parser.add_argument('--web-dir', type=Path, required=True)
    parser.add_argument('--source-agent-image', required=True)
    parser.add_argument('--image', required=True, help='Explicit authorized real CAD image; this script never builds images')
    parser.add_argument('--socket', default='/var/run/docker.sock')
    parser.add_argument('--cad-python', type=Path, default=CAD_PYTHON)
    parser.add_argument('--chromium', default='/usr/bin/chromium')
    args = parser.parse_args()
    for name in ('output', 'source_data', 'bin_dir', 'web_dir', 'cad_python'):
        setattr(args, name, getattr(args, name).resolve())
    socket_example = args.output / 'data/agent-sockets/00000000-0000-0000-0000-000000000000.sock'
    assert len(os.fsencode(socket_example)) < 108, 'Use a shorter --output path for the Unix Agent socket'
    args.output.mkdir(parents=True, exist_ok=args.resume)
    with (args.output / '.acceptance.lock').open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        evidence = Evidence(args)
        deploy = observer = lifecycle = browser = page = None
        try:
            copy_stopped_data(evidence)
            deploy = MessageWorkbench(args.output / 'data', evidence.directory, args)
            evidence.run.update(script_sha256=sha256(Path(__file__).read_bytes()).hexdigest(),
                api_sha256=sha256((args.bin_dir / 'marker-api').read_bytes()).hexdigest(),
                command=[str(arg) for arg in deploy.command], source_image=args.source_agent_image,
                CAD_image=args.image)
            lifecycle = Lifecycle(deploy)
            url = deploy.start('api')
            evidence.report['startup_count'] += 1
            evidence.run['api_pid'] = deploy.process.pid
            observer = ContainerObserver(deploy)
            observer.start()
            evidence.save('API_started')
            with sync_playwright() as playwright:
                try:
                    browser = playwright.chromium.launch(executable_path=args.chromium, env=deploy.env,
                        args=['--use-angle=swiftshader', '--enable-unsafe-swiftshader', '--disable-dev-shm-usage',
                              '--no-proxy-server', '--disable-background-networking', '--disable-component-update', '--disable-sync'])
                    context = browser.new_context(base_url=url, viewport={'width': 1560, 'height': 1000})
                    origin = urlsplit(url).netloc
                    def local_only(route):
                        target = urlsplit(route.request.url)
                        if target.scheme in ('http', 'https') and target.netloc != origin:
                            evidence.run['external_requests'].append(route.request.url)
                            route.abort()
                        else:
                            route.continue_()
                    context.route('**/*', local_only)
                    record_web_crypto(context)
                    page = context.new_page()
                    page.set_default_timeout(25000)
                    observe(page, evidence)
                    page.on('pageerror', lambda error: evidence.run['browser_errors'].append(str(error)))
                    evidence.run['browser_version'] = browser.version
                    journey(page, deploy, evidence)
                except BaseException:
                    evidence.report['status'] = 'failed'
                    evidence.run['traceback'] = traceback.format_exc()
                    evidence.save('failed_data_preserved')
                    if page:
                        try:
                            page.screenshot(path=evidence.directory / 'failure.png', animations='disabled')
                            (evidence.directory / 'failure-page.txt').write_text(page.locator('body').inner_text())
                        except Exception as error:
                            evidence.run['failure_capture_error'] = str(error)
                    raise
                finally:
                    if browser:
                        try:
                            browser.close()
                        except BaseException:
                            evidence.run['cleanup_errors'].append({'operation': 'close_browser', 'traceback': traceback.format_exc()})
                        browser = None
        except BaseException:
            evidence.report['status'] = 'failed'
            evidence.run.setdefault('traceback', traceback.format_exc())
            evidence.save('failed_data_preserved')
        finally:
            for label, action in [('stop_API_and_proxy', deploy.stop if deploy else None),
                ('container_observation', observer.stop if observer else None),
                ('container_cleanup', deploy.cleanup_owned if deploy else None),
                ('docker_events', lifecycle.stop if lifecycle else None)]:
                if action:
                    try:
                        evidence.run[label] = action()
                    except BaseException:
                        evidence.run['cleanup_errors'].append({'operation': label, 'traceback': traceback.format_exc()})
            evidence.run['all_test_services_stopped'] = deploy is None or deploy.stopped
            evidence.run['owned_data_preserved'] = (args.output / 'data').is_dir()
            try:
                if 'source_files_before' in evidence.report:
                    assert file_manifest(args.source_data) == evidence.report['source_files_before']
                    evidence.report['original_source_data_bytes_unchanged'] = True
            except BaseException:
                evidence.run['cleanup_errors'].append({'operation': 'verify_original_source_data', 'traceback': traceback.format_exc()})
            if evidence.report.get('status') == PASSED:
                starts = {row['id'] for run in evidence.report['runs'] for row in run.get('docker_events', [])
                    if row['action'] == 'start' and (row.get('name') or '').startswith('marker-cad-source-')}
                evidence.report['real_CAD_start_cids'] = sorted(starts)
                if len(starts) != 1:
                    evidence.run['cleanup_errors'].append({'operation': 'verify_one_new_CAD_start', 'actual': sorted(starts)})
            if evidence.run['cleanup_errors']:
                evidence.report['status'] = 'failed'
            evidence.save()
        print(json.dumps({'status': evidence.report.get('status'), 'report': str(evidence.directory / 'report.json'),
            'data': str(args.output / 'data'), 'startup_count': evidence.report['startup_count']}, ensure_ascii=False))
        return int(evidence.report.get('status') != PASSED)


if __name__ == '__main__':
    raise SystemExit(main())
