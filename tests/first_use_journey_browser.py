#!/usr/bin/env python3
"""Trace one empty-session first-use journey in real Chromium.

Uses the existing offline initial decision and isolated real CAD. Stops at the
actual parameter declaration boundary; never fabricates a second version. An
optional local review gate permits a Web-only fix/reload on the same archive.
"""
import argparse
import sys
import base64
from hashlib import sha256
import json
import math
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import traceback
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from fixtures.initial_project_decision import INCOMPLETE, FOLLOWUP
from message_source_dialogue_browser import (
    MessageWorkbench, ContainerObserver, api, cad, composer_send,
    download_archive, state, wait_attempt, write,
)
from mvp_initial_source_messages_http import Lifecycle
from message_source_scope import wait_cleanup
from single_host_deployment import record_web_crypto, secure_model
from multipart_diff_consumer_browser import ordinary_tab

ROOT = Path(__file__).resolve().parents[1]


class FirstUseWorkbench(MessageWorkbench):
    def __init__(self, data, output, args):
        super().__init__(data, output, args)
        self.command.extend(['--initial-project-decision', args.initial_project_decision])


def observe(page, rows):
    def received(response):
        path = urlsplit(response.url).path
        if not path.startswith('/v1/'):
            return
        row = {'method': response.request.method, 'path': path, 'status': response.status}
        if response.request.method == 'POST':
            row['request'] = response.request.post_data_json
            row['response'] = response.json()
        elif path.endswith('/editable-parameters'):
            row['response'] = response.json()
        rows.append(row)
    page.on('response', received)


def conversation_snapshot(page):
    return {'user_rows': page.locator('.conversation .conversation-user').all_text_contents(),
            'replies': page.locator('.conversation .conversation-reply').all_text_contents(),
            'preview_cards': page.locator('.conversation .preview-card').count(),
            'sent_messages': page.get_by_role('article', name='已发送消息', exact=True).count()}


def parameter_panel(page):
    panel = page.get_by_role('region', name='参数', exact=True)
    if not panel.count():
        cad.choose(page, '添加控件', '参数')
    expect(panel.get_by_text('此版本没有可编辑参数', exact=True)).to_be_visible()
    assert panel.get_by_role('textbox').count() == 0
    assert panel.get_by_role('button', name='打开参数草稿', exact=True).count() == 0
    return panel


def journey(page, deploy, args, report, lifecycle):
    session = api(page, '/v1/sessions', {}, expected=201)
    sid = session['id']
    # Existing workbench selects catalogued sessions; setup creates no model,
    # messages or attempts and is not claimed as a project-creation UI.
    write(deploy.data / 'workbench-sessions.json', {'project': '首件上手公开验收',
          'sessions': [{'id': sid, 'name': '空项目首件'}]})
    report.update(session_id=sid, setup={'empty_session_created_by': 'existing POST /v1/sessions',
                  'catalog_only': True, 'no_seeded_previews': True})
    assert state(page, sid)['previews'] == []
    page.goto('/?session=' + sid)
    expect(page.get_by_role('textbox', name='对话草稿', exact=True)).to_be_enabled()
    page.screenshot(path=args.output/'01-empty-project.png', animations='disabled')
    ask_body, ask_receipt = composer_send(page, sid, INCOMPLETE)
    assert ask_body['source_context'] == {'base_preview_id': None, 'source_commit_id': None,
                                         'expected_input_revision': 0}
    aid = ask_receipt['source_dispatch']['attempt_id']
    ask = wait_attempt(page, aid, 'awaiting_input', timeout=60)
    question = ask['initial_project']['clarification']
    assert question['need'] == 'initial_project_dimensions'
    ask_card = page.get_by_role('article', name='已发送消息', exact=True).filter(has_text=INCOMPLETE)
    expect(ask_card.locator('.conversation-reply')).to_have_text(question['message'])
    assert api(page, f'/v1/sessions/{sid}/previews') == []
    assert not any((r.get('name') or '').startswith('marker-cad-source-') for r in lifecycle.rows)
    page.screenshot(path=args.output/'02-clarification.png', animations='disabled')
    report['ask'] = {'request': ask_body, 'receipt': ask_receipt, 'attempt': ask,
                     'no_CAD_or_preview': True, 'conversation': conversation_snapshot(page)}
    wait_cleanup(deploy, aid)
    body, receipt = composer_send(page, sid, FOLLOWUP)
    done_id = receipt['source_dispatch']['attempt_id']
    done = wait_attempt(page, done_id, 'completed', timeout=150)
    previews = api(page, f'/v1/sessions/{sid}/previews')
    assert len(previews) == 1
    preview = previews[0]
    assert preview['attempt_id'] == done_id and preview['session_id'] == sid
    assert preview['base_preview_id'] is None and preview['parameters']['hole_diameter_mm'] == 4
    source = api(page, f"/v1/previews/{preview['id']}/source-version")['source']
    assert source['parent_commit_id'] is None
    answer_card = page.get_by_role('article', name='已发送消息', exact=True).filter(has_text=FOLLOWUP)
    expect(answer_card.get_by_role('button', name='打开预览 v1', exact=True)).to_be_visible(timeout=20000)
    report['conversation_before'] = conversation_snapshot(page)
    answer_card.get_by_role('button', name='打开预览 v1', exact=True).click()
    model = cad.focused(page)
    glb = next(a for a in preview['snapshot']['artifacts'] if a['name'] == 'model.glb')
    secure_model(page, model, preview['id'], glb['sha256'])
    cad.button(model, '适合窗口').click()
    page.screenshot(path=args.output/'03-created-model.png', animations='disabled')
    hashes, _ = download_archive(page, preview, args.output/'root-archive')
    report['root'] = {'request': body, 'receipt': receipt, 'attempt': done,
                      'preview': preview, 'source': source, 'archive_hashes': hashes,
                      'GLB_verified_and_rendered': True}
    cad.choose(page, '剖面', '新建切面')
    editor = page.get_by_label('坐标与角度', exact=True)
    cad.button(editor, 'XY').click()
    editor.get_by_role('spinbutton', name='锚点 Z（mm）', exact=True).fill('2')
    cad.button(editor, '完成').click()
    with page.expect_response(lambda r: urlsplit(r.url).path == f"/v1/previews/{preview['id']}/cad-review"
          and r.request.method == 'POST' and r.request.post_data_json.get('operation') == 'section') as pending:
        cad.choose(page, '剖面', '打开剖面')
    response = pending.value
    assert response.ok, response.text()
    section = response.json()
    cut = section['result']
    assert section['preview_id'] == preview['id'] and cut['identity'] == preview['cad_identity']
    assert cut['status'] == 'intersected' and cut['plane']['origin'] == [0, 0, 2]
    circles = [edge for edge in cut['edges'] if edge['geometry_type'] == 'CIRCLE']
    assert len(circles) == 1 and math.isclose(circles[0]['radius_mm'], 2, abs_tol=1e-7)
    drawing = cad.drawing(cad.focused(page))
    expect(drawing).to_have_attribute('data-section-digest', cut['brep']['sha256'])
    assert drawing.get_attribute('data-comparison-id') is None
    raw = base64.b64decode(cut['brep']['data_base64']);assert sha256(raw).hexdigest() == cut['brep']['sha256']
    (args.output/'section.brep').write_bytes(raw)
    write(args.output/'section.json', section)
    report['section'] = {'request': response.request.post_data_json, 'identity': cut['identity'],
                         'radius_mm': circles[0]['radius_mm'], 'brep_sha256': cut['brep']['sha256'],
                         'visible_section_bound_to_root': True}
    page.screenshot(path=args.output/'04-real-section.png', animations='disabled')
    ordinary_tab(page, preview).click()
    secure_model(page, cad.focused(page), preview['id'], glb['sha256'])
    panel = parameter_panel(page)
    declaration = api(page, f"/v1/previews/{preview['id']}/editable-parameters")
    assert declaration == {'preview_id': preview['id'], 'profile': None, 'parameters': [],
                           'manual_rebuild_available': False}
    report['parameter_block'] = {'declaration': declaration, 'visible_text': panel.inner_text(),
          'editable_fields': 0, 'parameter_edit_POST_sent': False,
          'reason': 'Root producer has no editable parameter declaration; current API only recognizes installed fan-seat recess profile.',
          'second_version_and_comparison_not_attempted': True}
    page.screenshot(path=args.output/'05-parameter-boundary.png', animations='disabled')
    write(args.output/'observed-before-review.json', report)
    if args.review_gate:
        write(args.output/'review-ready.json', {'api_pid': deploy.process.pid, 'session_id': sid,
              'conversation': report['conversation_before'], 'remaining': 'reload existing archive only'})
        deadline = time.monotonic() + 900
        while not (args.output/'continue-review.json').exists():
            assert time.monotonic() < deadline, 'Local review gate expired'
            page.wait_for_timeout(250)
        gate = json.loads((args.output/'continue-review.json').read_text())
        report['web_review'] = gate
    before_reload = state(page, sid)
    page.reload()
    expect(page.get_by_role('article', name='已发送消息', exact=True)).to_have_count(2)
    answer_card = page.get_by_role('article', name='已发送消息', exact=True).filter(has_text=FOLLOWUP)
    expect(answer_card.get_by_role('button', name='打开预览 v1', exact=True)).to_be_visible()
    report['conversation_after_reload'] = conversation_snapshot(page)
    if args.review_gate and gate.get('expect_single_message_render'):
        assert report['conversation_after_reload']['user_rows'] == [INCOMPLETE, FOLLOWUP]
        assert report['conversation_after_reload']['preview_cards'] == 1
    answer_card.get_by_role('button', name='打开预览 v1', exact=True).click()
    secure_model(page, cad.focused(page), preview['id'], glb['sha256'])
    parameter_panel(page)
    page.screenshot(path=args.output/'06-reloaded-root.png', animations='disabled')
    history = page.get_by_role('region', name='项目版本历史', exact=True)
    # History already has a collapsed rail control in the default layout.
    # Opening Add controls first creates a second button with the same name.
    if not history.count():cad.button(page, '项目版本历史').click()
    expect(history.locator('.history-item')).to_have_count(1)
    history.locator('.history-item summary').click()
    expect(history).to_contain_text(preview['id'])
    expect(history).to_contain_text(preview['source_commit_id'])
    history.get_by_role('button', name='打开预览 v1', exact=True).click()
    secure_model(page, cad.focused(page), preview['id'], glb['sha256'])
    report['history'] = {'item_count': 1, 'preview_id': preview['id'],
                         'source_commit_id': preview['source_commit_id'], 'reopened_same_GLB': True}
    page.screenshot(path=args.output/'07-history-binding.png', animations='disabled')
    assert state(page, sid) == before_reload
    assert download_archive(page, preview)[0] == hashes
    assert not any(r['method']=='POST' and ('parameter-edits' in r['path'] or 'correct-parameters' in r['path'])
                   for r in report['network'])
    report['refresh_unchanged'] = True
    report['complete_journey_passed'] = False
    report['status'] = 'blocked_at_editable_parameters'


def main():
    os.environ.pop('OPENAI_API_KEY', None)
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--review-gate', action='store_true')
    p.add_argument('--chromium', default='/usr/bin/chromium')
    p.add_argument('--bin-dir', type=Path, default=ROOT / 'target/release')
    p.add_argument('--web-dir', type=Path, default=ROOT/'web/dist')
    p.add_argument('--source-agent-image', default='marker-mvp-integration:source-agent')
    p.add_argument('--image', default='marker-narrow-b:release')
    p.add_argument('--socket', default='/var/run/docker.sock')
    p.add_argument('--cad-python', type=Path, default=Path(sys.executable))
    p.add_argument('--initial-project-decision', type=Path, default=ROOT/'tests/fixtures/initial_project_decision.py')
    args = p.parse_args();args.output=args.output.resolve();args.output.mkdir(parents=True,exist_ok=False)
    report={'schema':'first-use-journey/v1','status':'running','network':[], 'browser_errors':[],
            'decision':'existing fixed offline executable; not a real model',
            'API_SHA256':sha256((args.bin_dir/'marker-api').read_bytes()).hexdigest()}
    deploy=observer=lifecycle=browser=None; scratch=None
    try:
        with TemporaryDirectory(prefix='first-use-') as temp, sync_playwright() as pw:
            scratch=Path(temp)
            deploy=FirstUseWorkbench(scratch/'data',args.output,args)
            try:
                lifecycle=Lifecycle(deploy)
                url=deploy.start('api');report.update(api_pid=deploy.process.pid,api_command=[str(v) for v in deploy.command])
                observer=ContainerObserver(deploy);observer.start()
                browser=pw.chromium.launch(executable_path=args.chromium,args=['--use-angle=swiftshader',
                    '--enable-unsafe-swiftshader','--disable-dev-shm-usage','--no-proxy-server','--disable-background-networking'])
                report.update(browser=browser.version,browser_mode='real headless Chromium via existing Playwright helpers')
                context=browser.new_context(base_url=url,viewport={'width':1560,'height':1000})
                record_web_crypto(context)
                page=context.new_page();page.set_default_timeout(20000)
                observe(page,report['network'])
                page.on('pageerror',lambda err:report['browser_errors'].append(str(err)))
                try:
                    journey(page,deploy,args,report,lifecycle)
                    assert not report['browser_errors'],report['browser_errors']
                except BaseException:
                    page.screenshot(path=args.output/'failure.png',animations='disabled')
                    (args.output/'failure-page.txt').write_text(page.locator('body').inner_text())
                    raise
            finally:
                if browser:browser.close()
                if deploy:deploy.stop()
                if observer:report['container_observation']=observer.stop()
                if deploy:report['container_cleanup']=deploy.cleanup_owned()
                if lifecycle:report['docker_events']=lifecycle.stop()
    except BaseException:
        report.update(status='failed',traceback=traceback.format_exc())
    finally:
        report['all_test_services_stopped']=deploy is None or deploy.stopped
        report['temporary_data_removed']=scratch is None or not scratch.exists()
        write(args.output/'report.json',report)
    print(json.dumps({'status':report['status'],'report':str(args.output/'report.json')},ensure_ascii=False))
    return int(report['status']=='failed')

if __name__=='__main__':raise SystemExit(main())
