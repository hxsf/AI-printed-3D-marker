#!/usr/bin/env python3
"""Real Chromium source-target regression using one public B parameter candidate.

The pre-fix case imports existing public A/B bytes, creates C once with the
existing parameter panel and real managed CAD, marks C, then sends an ambiguous
opening request. The actual HTTP request/receipt must expose target B with C
evidence and stop at clarification. No D, slicing or language model is used.
Retain data and natural browser storage so the coordinated fixed-UI check can
reuse C. No localStorage values or successful service responses are fabricated.
Post-fix copies that stopped state, reuses C without parameter CAD, and creates
one real source-edit D after a C-bound ordinary ask/followup. Remaining browser
cases either ask or reject; the pending parameter request is held before sending.
"""
import argparse
import base64
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import subprocess
import shutil
import sys
import time
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from annotation_agent_boundary_browser import measure
from first_project_parameters_browser import open_history
from message_source_dialogue_browser import (
    MessageWorkbench, ContainerObserver, api, cad, composer_send, download_archive,
    seed_pair, state, wait_attempt,
)
from message_source_scope import wait_cleanup
from mvp_initial_source_messages_http import Lifecycle
from single_host_deployment import record_web_crypto

ROOT = Path(__file__).resolve().parents[1]
CAD_PYTHON = Path(sys.executable)
PROMPT = '开口半径改为'


def write(path, value):
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
    temporary.replace(path)


def files(directory):
    return {str(path.relative_to(directory)): {'bytes': path.stat().st_size,
        'sha256': sha256(path.read_bytes()).hexdigest()}
        for path in sorted(directory.rglob('*')) if path.is_file()}


def observe(page, report, save):
    def requested(request):
        path = urlsplit(request.url).path
        if path.startswith('/v1/'):
            row = {'phase': 'request', 'time': time.monotonic(), 'path': path, 'method': request.method}
            if request.method == 'POST':
                row['body'] = request.post_data_json
            report['network'].append(row)
            save()

    def received(response):
        path = urlsplit(response.url).path
        if not path.startswith('/v1/'):
            return
        row = {'phase': 'response', 'time': time.monotonic(), 'path': path,
               'method': response.request.method, 'status': response.status}
        if response.request.method == 'POST':
            row['request'] = response.request.post_data_json
            try:
                row['body'] = response.json()
            except Exception as error:
                row['body_read_error'] = str(error)
        report['network'].append(row)
        save()
    page.on('request', requested)
    page.on('response', received)
    page.on('pageerror', lambda error: report['page_errors'].append(str(error)))


def parameter_panel(page):
    panel = page.get_by_role('region', name='参数', exact=True)
    if not panel.count():
        rail = page.locator('.tool-rail').get_by_role('button', name='参数', exact=True)
        if rail.count():
            rail.click()
        else:
            cad.choose(page, '添加控件', '参数')
    expect(panel).to_be_visible()
    return panel


def select_parameter_draft(page, base, candidate):
    draft_id = 'parameters-' + base['id']
    tab = page.locator(f'[role="tab"][aria-controls="viewer-{draft_id}"]')
    tab.click()
    expect(tab).to_have_attribute('aria-selected', 'true')
    pane = cad.focused(page)
    expect(pane.locator('.model-stage')).to_have_attribute('data-state', 'ready')
    expect(pane.locator('.model-canvas')).to_have_attribute('data-preview-id', candidate['id'])
    assert page.locator(f'[role="tab"][aria-controls="viewer-model-{base["id"]}"]').count() == 1
    return draft_id, pane


def mark_candidate(page, base, candidate, output):
    draft_id, pane = select_parameter_draft(page, base, candidate)
    audit = mark_visible(page, candidate, output, 'selected-C')
    return {**audit, 'draft_id': draft_id, 'ordinary_B_tab_still_open': True}


def mark_visible(page, candidate, output, label):
    pane = cad.focused(page)
    cad.button(pane, '适合窗口').click()
    cad.button(pane, '顶视图').click()
    toolbar = page.get_by_role('toolbar', name='公共工具栏', exact=True)
    cad.button(toolbar, '标注').click()
    screen = measure.project(page, (10, 10, 6))
    page.mouse.move(*screen)
    with page.expect_response(lambda response: response.request.method == 'POST'
                              and response.url.endswith('/annotations')) as pending:
        page.mouse.click(*screen)
    response = pending.value
    assert response.status == 201, response.text()
    annotation = response.json()
    assert annotation['reference']['preview_id'] == candidate['id']
    assert annotation['reference']['kind'] == 'face'
    attachments = page.get_by_label('标注附件', exact=True)
    # Earlier rejected messages deliberately retain their draft attachments.
    # Use their existing checkboxes to submit only the just-created annotation.
    checked = attachments.get_by_role('checkbox', checked=True)
    while checked.count() > 1:
        checked.first.uncheck()
    expect(attachments.get_by_role('checkbox', checked=True)).to_have_count(1)
    page.screenshot(path=output / (label + '-annotation.png'), animations='disabled')
    return {'annotation': annotation, 'actual_mouse_coordinates': screen,
            'CAD_point_mm': [10, 10, 6],
            'active_model_preview_id': pane.locator('.model-canvas').get_attribute('data-preview-id')}


def run_pre(page, context, deploy, args, report, save):
    sid, a, base = seed_pair(deploy, deploy.url, args.fixture)
    report.update(session_id=sid, a=a, base=base)
    save('public_A_B_imported')
    original = {}
    for name, preview in [('A', a), ('B', base)]:
        hashes, _ = download_archive(page, preview, args.output / (name + '-archive'))
        original[preview['id']] = hashes
    report['original_archive_hashes'] = original
    page.goto('/?session=' + sid)
    open_history(page, base)
    panel = parameter_panel(page)
    expect(panel.get_by_text('1.80 mm', exact=True)).to_be_visible()
    panel.get_by_role('button', name='打开参数草稿', exact=True).click()
    field = panel.get_by_role('textbox', name='孔深', exact=True)
    expect(field).to_have_value('1.8')
    before = api(page, '/v1/sessions/' + sid)
    report['pending_parameter'] = {'base_preview_id': base['id'], 'expected_input_revision': before['input_revision'],
                                    'parameter': {'parameter_id': 'recess_depth_mm', 'value': 2.6}}
    save('before_one_parameter_POST')
    with page.expect_response(lambda response: response.request.method == 'POST'
                              and response.url.endswith('/parameter-edits')) as pending:
        field.fill('2.6')
        field.press('Enter')
    response = pending.value
    assert response.status == 201, response.text()
    parameter_request, receipt = response.request.post_data_json, response.json()
    assert parameter_request == dict(report.pop('pending_parameter'), submission_id=receipt['submission_id'])
    report['parameter'] = {'request': parameter_request, 'receipt': receipt}
    context.storage_state(path=args.output / 'browser-state.json')
    save('parameter_receipt')
    attempt = wait_attempt(page, receipt['id'], 'completed', timeout=180)
    candidate_id = attempt['parameter_edit']['result_preview_id']
    candidate = api(page, '/v1/previews/' + candidate_id)
    assert candidate['base_preview_id'] == base['id'] and candidate['attempt_id'] == receipt['id']
    assert candidate['session_id'] == sid and candidate['source_commit_id'] != base['source_commit_id']
    assert candidate['parameters']['edited_recess_depth_mm'] == 2.6
    hashes, bodies = download_archive(page, candidate, args.output / 'C-archive')
    assert bodies['source/model.py'].count(b'EDITED_RECESS_DEPTH_MM = 2.6') == 1
    report.update(candidate=candidate, candidate_archive_hashes=hashes, parameter_completed=attempt)
    expect(panel.locator('.parameter-panel')).to_have_attribute('data-parameter-preview', candidate_id, timeout=35_000)
    expect(field).to_have_value('2.6')
    select_parameter_draft(page, base, candidate)
    page.screenshot(path=args.output / '01-parameter-C-completed.png', animations='disabled')
    context.storage_state(path=args.output / 'browser-state.json')
    save('C_complete_no_regeneration_needed')
    wait_cleanup(deploy, receipt['id'])
    report['mark'] = mark_candidate(page, base, candidate, args.output)
    context.storage_state(path=args.output / 'browser-state.json')
    revision = api(page, '/v1/sessions/' + sid)['input_revision']
    report['pending_message'] = {'text': PROMPT, 'expected_input_revision': revision}
    save('before_ambiguous_message')
    payload, sent = composer_send(page, sid, PROMPT)
    report.pop('pending_message')
    report['message'] = {'request': payload, 'receipt': sent}
    context.storage_state(path=args.output / 'browser-state.json')
    save('actual_message_receipt')
    assert payload['source_context'] == {'base_preview_id': base['id'], 'source_commit_id': base['source_commit_id'],
                                         'expected_input_revision': revision}, payload
    assert len(payload['attachments']) == 1 and payload['attachments'][0]['preview_id'] == candidate_id
    assert payload['attachments'][0]['source']['annotation_id'] == report['mark']['annotation']['id']
    assert sent['source_context'] == payload['source_context']
    dispatch = sent['source_dispatch']
    assert dispatch['status'] == 'accepted' and dispatch['base_preview_id'] == base['id']
    question = wait_attempt(page, dispatch['attempt_id'], 'awaiting_input', timeout=90)
    assert question['base_preview_id'] == base['id']
    assert question['source_dialogue']['clarification']['need'] == 'source_opening_value'
    goal = json.loads(question['goal'])
    assert goal['source_commit_id'] == base['source_commit_id']
    assert goal['message']['attachments'][0]['source_commit_id'] == candidate['source_commit_id']
    assert len(api(page, f'/v1/sessions/{sid}/previews')) == 3
    events = api(page, f'/v1/sessions/{sid}/events')
    assert not any(event['attempt_id'] == question['id'] and
                   event['payload'].get('stage') == 'cad_build' for event in events)
    wait_cleanup(deploy, question['id'])
    report.update(question=question, frozen_goal=goal, final_state=state(page, sid),
                  observed='actual Chromium request targets B while active completed parameter model and checked annotation are C',
                  new_parameter_candidates=1, message_generated_candidates=0)
    for preview in (a, base):
        after, _ = download_archive(page, preview)
        assert after == original[preview['id']]
    after, _ = download_archive(page, candidate)
    assert after == hashes
    report['A_B_C_archives_unchanged_by_message'] = True
    page.screenshot(path=args.output / '03-wrong-B-target-clarification.png', animations='disabled')
    context.storage_state(path=args.output / 'browser-state.json')
    save('pre_reproduced_pending_cleanup')


def ask(page, deploy, sid, target, report, name):
    payload, receipt = composer_send(page, sid, PROMPT)
    assert payload['source_context']['base_preview_id'] == target['id'], payload
    assert payload['source_context']['source_commit_id'] == target['source_commit_id']
    assert receipt['source_context'] == payload['source_context']
    attempt = wait_attempt(page, receipt['source_dispatch']['attempt_id'], 'awaiting_input', timeout=90)
    assert attempt['base_preview_id'] == target['id']
    question = attempt['source_dialogue']['clarification']
    assert question['need'] == 'source_opening_value'
    expect(page.locator(f"#user-message-{sid}-{receipt['id']}").locator('.conversation-reply').filter(
        has_text=question['message'])).to_be_visible()
    wait_cleanup(deploy, attempt['id'])
    report[name] = {'request': payload, 'receipt': receipt, 'attempt': attempt}
    return payload, receipt, attempt


def rejected_target(page, sid, report, name):
    before = state(page, sid)
    messages = api(page, f'/v1/sessions/{sid}/messages')
    page.get_by_role('textbox', name='对话草稿', exact=True).fill(PROMPT)
    with page.expect_response(lambda response: response.request.method == 'POST'
                              and response.url.endswith(f'/v1/sessions/{sid}/messages')) as pending:
        cad.button(page, '发送消息').click()
    response = pending.value
    payload, body = response.request.post_data_json, response.json()
    assert response.status == 422 and body['error']['code'] == 'source_target_required', (response.status, body)
    assert payload['source_context'] == {'base_preview_id': None, 'source_commit_id': None,
                                         'expected_input_revision': before['session']['input_revision']}
    assert state(page, sid) == before and api(page, f'/v1/sessions/{sid}/messages') == messages
    report[name] = {'request': payload, 'status': response.status, 'response': body,
                    'state_and_messages_unchanged': True}


def geometry(page, preview, output):
    results = {}
    for label, origin, normal in [('recess', [0, 18, 0], [0, -1, 0]), ('opening', [0, 0, 2], [0, 0, 1])]:
        request = {'operation': 'section', 'section_id': 'focused-target-D-' + label,
                   'revision': 0, 'origin_mm': origin, 'normal': normal}
        response = api(page, f"/v1/previews/{preview['id']}/cad-review", request)
        result = response['result']
        assert response['preview_id'] == preview['id'] and response['cad_identity'] == result['identity'] == preview['cad_identity']
        assert result['section_id'] == request['section_id'] and result['status'] == 'intersected'
        assert result['plane']['origin'] == origin and result['plane']['normal'] == normal
        if label == 'recess':
            walls = [edge for edge in result['edges'] if edge['geometry_type'] == 'LINE' and all(
                math.isclose(point[0], 21.5, abs_tol=1e-7) and math.isclose(point[1], 18, abs_tol=1e-7)
                for point in (edge['start_mm'], edge['end_mm']))]
            assert len(walls) == 1 and math.isclose(walls[0]['length_mm'], 2.6, abs_tol=1e-7)
            measured = {'north_east_recess_depth_mm': walls[0]['length_mm']}
        else:
            circles = [edge for edge in result['edges'] if edge['geometry_type'] == 'CIRCLE'
                       and math.dist(edge['centre_mm'], [0, 0, 2]) < 1e-7]
            assert len(circles) == 1 and math.isclose(circles[0]['radius_mm'], 12, abs_tol=1e-7)
            measured = {'central_opening_radius_mm': circles[0]['radius_mm']}
        raw = base64.b64decode(result['brep']['data_base64'], validate=True)
        assert sha256(raw).hexdigest() == result['brep']['sha256']
        (output / (label + '-section.brep')).write_bytes(raw)
        write(output / (label + '-section.json'), {'request': request, 'response': response})
        results[label] = {'request': request, **measured, 'brep_sha256': result['brep']['sha256']}
    return {'scope': 'Direct real API/kernel reads of frozen D; not browser section interaction', **results}


def close_tab(page, view_id):
    tab = page.locator(f'[role="tab"][aria-controls="viewer-{view_id}"]')
    tab.locator('xpath=..').get_by_role('button', name=re.compile('关闭标签')).click()
    expect(tab).to_have_count(0)


def run_post(page, context, deploy, args, report, save):
    pre = json.loads((args.pre_output / 'report.json').read_text())
    sid, base, candidate = pre['session_id'], pre['base'], pre['candidate']
    report.update(session_id=sid, base=base, candidate=candidate)
    originals = {preview['id']: download_archive(page, preview)[0] for preview in (pre['a'], base, candidate)}
    assert originals[base['id']] == pre['original_archive_hashes'][base['id']]
    assert originals[candidate['id']] == pre['candidate_archive_hashes']
    assert len(api(page, f'/v1/sessions/{sid}/previews')) == 3
    page.goto('/?session=' + sid)
    report['mark_C'] = mark_candidate(page, base, candidate, args.output)
    first_payload, _, question = ask(page, deploy, sid, candidate, report, 'settled_C_ask')
    assert len(first_payload['attachments']) == 1 and first_payload['attachments'][0]['preview_id'] == candidate['id']
    save('settled_C_target_verified')
    payload, receipt = composer_send(page, sid, '开口半径改为 12 mm')
    assert payload['source_context'] == {'base_preview_id': candidate['id'], 'source_commit_id': candidate['source_commit_id'],
        'expected_input_revision': question['input_revision'], 'clarification_of': question['id']}
    report['D_message'] = {'request': payload, 'receipt': receipt}
    save('D_receipt_no_duplicate_submit')
    completed = wait_attempt(page, receipt['source_dispatch']['attempt_id'], 'completed', timeout=180)
    previews = api(page, f'/v1/sessions/{sid}/previews')
    assert len(previews) == 4
    derived, = [preview for preview in previews if preview['attempt_id'] == completed['id']]
    assert derived['base_preview_id'] == candidate['id']
    hashes, bodies = download_archive(page, derived, args.output / 'D-archive')
    _, candidate_bytes = download_archive(page, candidate)
    expected = candidate_bytes['source/model.py'].replace(b'"fan_opening_radius": 13.0,', b'"fan_opening_radius": 12.0,', 1)
    assert expected != candidate_bytes['source/model.py'] and bodies['source/model.py'] == expected
    assert bodies['source/model.py'].count(b'EDITED_RECESS_DEPTH_MM = 2.6') == 1
    source = api(page, f"/v1/previews/{derived['id']}/source-version")['source']
    assert source['parent_commit_id'] == candidate['source_commit_id'] and source['source_commit_id'] == derived['source_commit_id']
    report.update(derived=derived, derived_archive_hashes=hashes, derived_source=source, completed_D=completed)
    wait_cleanup(deploy, completed['id'])
    report['D_exact_geometry'] = geometry(page, derived, args.output)
    page.screenshot(path=args.output / '04-C-followup-produced-D.png', animations='disabled')
    save('unique_D_from_C_real_CAD_verified')

    # Pending/error inputs may still draw C, but must not authorize C or B.
    report['negative_mark_C'] = mark_candidate(page, base, candidate, args.output)
    panel = parameter_panel(page)
    field = panel.get_by_role('textbox', name='孔深', exact=True)
    field.fill('invalid')
    expect(field).to_have_attribute('aria-invalid', 'true')
    rejected_target(page, sid, report, 'invalid_input_blocks_target')
    field.fill('2.6')
    expect(field).not_to_have_attribute('aria-invalid', 'true')
    held = {}
    def hold_parameter(route):
        held.update(route=route, request=route.request.post_data_json)
    pattern = f'**/v1/sessions/{sid}/parameter-edits'
    page.route(pattern, hold_parameter)
    with page.expect_request(lambda request: request.method == 'POST' and request.url.endswith('/parameter-edits')):
        field.fill('2.7'); field.press('Enter')
    expect(panel.get_by_text('正在提交 CAD 重建…', exact=True)).to_be_visible()
    assert held['request']['base_preview_id'] == candidate['id'] and held['request']['parameter']['value'] == 2.7
    rejected_target(page, sid, report, 'pending_input_blocks_target')
    report['pending_input_blocks_target']['transport'] = {'parameter_request': held['request'],
        'held_before_forwarding': True, 'no_CAD_started_for_pending_case': True}
    page.screenshot(path=args.output / '05-pending-input-null-target.png', animations='disabled')
    held['route'].abort('failed')
    page.unroute(pattern, hold_parameter)
    expect(panel.get_by_role('button', name='重试重建', exact=True)).to_be_visible()
    field.fill('2.6')  # Existing same-value held state, no extra parameter POST.
    expect(panel.get_by_role('button', name='重试重建', exact=True)).to_have_count(0)
    save('pending_and_invalid_inputs_blocked_without_extra_CAD')

    open_history(page, base)
    b_payload, _, _ = ask(page, deploy, sid, base, report, 'explicit_B_with_C_reference')
    assert len(b_payload['attachments']) == 1 and b_payload['attachments'][0]['preview_id'] == candidate['id']
    # A B tag may be viewed while C remains the explicit edit target.
    report['mark_B'] = mark_visible(page, base, args.output, 'B-reference')
    select_parameter_draft(page, base, candidate)
    attachments = page.get_by_label('标注附件', exact=True)
    chip = attachments.get_by_role('button', name=report['mark_B']['annotation']['text'], exact=True)
    chip.click()
    expect(cad.focused(page).locator('.model-canvas')).to_have_attribute('data-preview-id', base['id'])
    evidence_payload, _, _ = ask(page, deploy, sid, candidate, report, 'B_reference_reveal_preserves_C_target')
    assert len(evidence_payload['attachments']) == 1 and evidence_payload['attachments'][0]['preview_id'] == base['id']
    save('explicit_B_and_evidence_only_B_checked')

    # Remove the draft tab so closing explicitly selected ordinary C leaves B as
    # the automatic neighboring model. That fallback must not select a target.
    open_history(page, candidate)
    report['close_mark_C'] = mark_visible(page, candidate, args.output, 'close-C')
    close_tab(page, 'parameters-' + base['id'])
    page.locator(f'[role="tab"][aria-controls="viewer-model-{candidate["id"]}"]').click()
    close_tab(page, 'model-' + candidate['id'])
    expect(cad.focused(page).locator('.model-canvas')).to_have_attribute('data-preview-id', base['id'])
    rejected_target(page, sid, report, 'close_selected_C_does_not_select_B')
    page.screenshot(path=args.output / '06-close-C-no-implicit-B-target.png', animations='disabled')
    for preview in (pre['a'], base, candidate):
        after, _ = download_archive(page, preview)
        assert after == originals[preview['id']]
    after, _ = download_archive(page, derived)
    assert after == hashes
    assert len(api(page, f'/v1/sessions/{sid}/previews')) == 4
    report.update(A_B_C_archives_unchanged=True, D_archive_unchanged=True, parameter_C_rebuilt=False,
                  unique_D=True, final_state=state(page, sid))
    context.storage_state(path=args.output / 'browser-state.json')
    save('post_verified_pending_cleanup')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('output', 'data', 'bin-dir', 'web-dir'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--mode', choices=('pre', 'post'), default='pre')
    parser.add_argument('--pre-output', type=Path)
    parser.add_argument('--fixture', type=Path, default=ROOT / 'artifacts/cad-sample')
    parser.add_argument('--cad-python', type=Path, default=CAD_PYTHON)
    parser.add_argument('--image', required=True)
    parser.add_argument('--source-agent-image', required=True)
    parser.add_argument('--socket', default='/var/run/docker.sock')
    args = parser.parse_args()
    for name, value in vars(args).items():
        if isinstance(value, Path):
            setattr(args, name, value.resolve())
    assert not args.output.exists() and not args.data.exists(), 'Use fresh owned paths; preserve every failed receipt'
    assert not args.output.is_relative_to(args.data) and not args.data.is_relative_to(args.output)
    assert len(str(args.data)) < 42, 'Use a short fresh data path for the managed Agent Unix socket'
    assert (args.bin_dir / 'marker-api').is_file() and (args.web_dir / 'index.html').is_file()
    pre = pre_files = pre_data = None
    if args.mode == 'post':
        assert args.pre_output and args.pre_output.is_dir()
        pre = json.loads((args.pre_output / 'report.json').read_text())
        assert pre['status'] == 'pre_reproduced' and pre['API_proxy_stopped'] and pre['browser_closed']
        pre_data = Path(pre['data']).resolve()
        assert pre_data.is_dir() and args.data != pre_data
        for destination in (args.output, args.data):
            assert not destination.is_relative_to(pre_data) and not pre_data.is_relative_to(destination)
            assert not destination.is_relative_to(args.pre_output) and not args.pre_output.is_relative_to(destination)
        pre_files = files(pre_data)
    args.output.mkdir(parents=True)
    clean_env = {'PATH': '/usr/local/bin:/usr/bin:/bin', 'LANG': 'C.UTF-8', 'LC_ALL': 'C.UTF-8',
                 'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONPATH': str(ROOT),
                 'OMP_NUM_THREADS': '1', 'OPENBLAS_NUM_THREADS': '1'}
    os.environ.clear(); os.environ.update(clean_env)
    sys.dont_write_bytecode = True
    report = {'schema': 'focused-source-target-browser/v1', 'status': 'prepared', 'mode': args.mode,
              'scope': ('Actual Chromium + one real managed parameter CAD; offline ambiguous source decision; no model service/slicing'
                  if args.mode == 'pre' else 'Actual Chromium; copied C, no parameter CAD; one real source-edit D; local offline decisions; no model service/slicing'),
              'data': str(args.data), 'network': [], 'page_errors': [], 'external_requests': [], 'cleanup_errors': [],
              'git_head': subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip(),
              'script_sha256': sha256(Path(__file__).read_bytes()).hexdigest(),
              'api_sha256': sha256((args.bin_dir / 'marker-api').read_bytes()).hexdigest(), 'web_files': files(args.web_dir)}
    def save(stage=None):
        if stage:
            report['stage'] = stage
        write(args.output / 'report.json', report)
    deploy = browser = context = page = observer = lifecycle = None
    expect.set_options(timeout=30_000)
    try:
        if pre is not None:
            shutil.copytree(pre_data, args.data)
            assert files(args.data) == pre_files
            report.update(pre_output=str(args.pre_output), source_data=str(pre_data), source_files_before=pre_files,
                          copied_byte_exact=True, candidate=pre['candidate'])
        deploy = MessageWorkbench(args.data, args.output, args)
        deploy.env = clean_env.copy(); deploy.docker_env = clean_env.copy()
        report['API_command'] = list(map(str, deploy.command))
        url = deploy.start('api')
        report['url'] = url
        observer = ContainerObserver(deploy); observer.start()
        lifecycle = Lifecycle(deploy)
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path='/usr/bin/chromium', env=clean_env, args=[
                '--use-angle=swiftshader', '--enable-unsafe-swiftshader', '--disable-dev-shm-usage',
                '--no-proxy-server', '--disable-background-networking', '--disable-component-update', '--disable-sync'])
            report['chromium_version'] = browser.version
            options = {}
            if pre is not None:
                storage_path = args.pre_output / 'browser-state.json'
                storage = json.loads(storage_path.read_text())
                assert not storage['cookies'] and len(storage['origins']) == 1
                assert storage['origins'][0]['origin'] == pre['url']
                storage['origins'][0]['origin'] = url
                options['storage_state'] = storage
                report['restored_natural_browser_state'] = {'sha256': sha256(storage_path.read_bytes()).hexdigest(),
                    'from_origin': pre['url'], 'to_origin': url, 'localStorage_values_unchanged': True}
            context = browser.new_context(base_url=url, viewport={'width': 1700, 'height': 1000}, **options)
            record_web_crypto(context)
            def local_only(route):
                if urlsplit(route.request.url).netloc != urlsplit(url).netloc:
                    report['external_requests'].append(route.request.url); route.abort()
                elif args.mode == 'post' and route.request.method == 'POST' and route.request.url.endswith('/messages') and (
                        body := route.request.post_data_json).get('text') == '开口半径改为 12 mm' and (
                        body.get('source_context', {}).get('base_preview_id') != pre['candidate']['id'] or
                        body.get('source_context', {}).get('source_commit_id') != pre['candidate']['source_commit_id']):
                    report['unsafe_D_request_blocked_before_forward'] = body
                    route.abort()
                else:
                    route.continue_()
            context.route('**/*', local_only)
            page = context.new_page(); page.set_default_timeout(30_000)
            observe(page, report, save)
            if args.mode == 'pre':
                run_pre(page, context, deploy, args, report, save)
            else:
                run_post(page, context, deploy, args, report, save)
            assert not report['page_errors'] and not report['external_requests']
            report['status'] = args.mode + '_verified_pending_cleanup'
            context.close(); context = None
            browser.close(); report['browser_closed'] = not browser.is_connected(); browser = None
    except BaseException as error:
        report.update(status='failed', error=repr(error))
        if page is not None and not page.is_closed():
            try:
                page.screenshot(path=args.output / 'failure.png', animations='disabled')
                (args.output / 'failure.html').write_text(page.content())
            except Exception as capture_error:
                report['failure_capture_error'] = str(capture_error)
        raise
    finally:
        for component, action in [('context', context.close if context is not None else None),
                                  ('browser', browser.close if browser is not None else None),
                                  ('API/proxy', deploy.stop if deploy is not None else None)]:
            if action:
                try: action()
                except Exception as error: report['cleanup_errors'].append({'component': component, 'error': str(error)})
        if deploy is not None:
            report['API_proxy_stopped'] = deploy.stopped
            try: report['container_cleanup'] = deploy.cleanup_owned()
            except Exception as error: report['cleanup_errors'].append({'component': 'owned containers', 'error': str(error)})
        for component, item in [('observer', observer), ('lifecycle', lifecycle)]:
            if item:
                try: report[component] = item.stop()
                except Exception as error: report['cleanup_errors'].append({'component': component, 'error': str(error)})
        if pre_data is not None:
            report['pre_data_unchanged'] = files(pre_data) == pre_files
        if report['cleanup_errors'] or not report.get('API_proxy_stopped') or report.get('pre_data_unchanged') is False:
            report['status'] = 'failed_cleanup'
        elif report['status'] == args.mode + '_verified_pending_cleanup' and report.get('browser_closed'):
            report['status'] = 'pre_reproduced' if args.mode == 'pre' else 'post_passed'
        report['owned_data_retained'] = args.data.is_dir()
        save()
        print(json.dumps({'status': report['status'], 'report': str(args.output / 'report.json'),
                          'data': str(args.data)}, ensure_ascii=False))
    assert report['status'] == ('pre_reproduced' if args.mode == 'pre' else 'post_passed'), report


if __name__ == '__main__':
    main()
