#!/usr/bin/env python3
"""Audit annotation messages separately from the existing explicit offline Agent action.

Only stored public A/B CAD is imported. Ordinary messages must stop at the API;
the separately clicked sample action must reach managed cad-agent and Ask(depth).
"""
import argparse
from hashlib import sha256
from importlib import import_module
import json
import math
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from multipart_diff_consumer_browser import ConsumerWorkbench, cad, file_hash, seed, write
from single_host_deployment import wait_for
from workbench_clarification_browser import QuestionCleanup

ROOT = Path(__file__).resolve().parents[1]
m2 = import_module("check-m2-workbench")
review = import_module("check-review")
measure = import_module("check-measurement-toolbar")
PROMPT = "请把孔加深"
KEPT = "B 版孔壁 · 保留引用"
CANCELED = "B 版顶面 · 取消附带"


class BoundaryWorkbench(ConsumerWorkbench):
    def __init__(self, data, output, args):
        super().__init__(data, output, args)
        self.command.extend(["--docker-socket", args.socket, "--agent-image", args.image, "--scripted-replay"])
        self.socket = args.socket
        self.docker_env = dict(os.environ)
        for key in ("OPENAI_API_KEY", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_TLS", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH"):
            self.docker_env.pop(key, None)
        self.owner = "io.marker.api-owner=" + sha256(str(data.resolve()).encode()).hexdigest()

    def docker(self, *args, check=True):
        return subprocess.run(["docker", "--host", "unix://" + self.socket, *args], env=self.docker_env,
                              check=check, text=True, capture_output=True, timeout=30)

    def cleanup_owned(self):
        before = self.docker("ps", "-aq", "--filter", "label=" + self.owner).stdout.split()
        if before:
            self.docker("rm", "-f", *before)
        after = self.docker("ps", "-aq", "--filter", "label=" + self.owner).stdout.split()
        assert not after
        return {"owner_label": self.owner, "left_before_final_cleanup": before, "left_after_cleanup": after}


def api(page, path, body=None, expected=200):
    response = page.request.get(path) if body is None else page.request.post(path, data=body)
    assert response.status == expected, (path, response.status, response.text())
    return response.json()


def seed_pair(deploy, url, fixture):
    sid, a = seed.archive(url, seed.prepare(fixture / "a-countersink", fixture / "source"))
    _, b = seed.archive(url, seed.prepare(fixture / "b-counterbore", fixture / "source"), sid, a["id"])
    write(deploy.data / "workbench-sessions.json", {"project": "公开标注到 Agent 边界验收",
          "sessions": [{"id": sid, "name": "A/B 标注边界", "fixtureReplay": True}]})
    return sid, a, b


def listen(page, events):
    def received(response):
        path = urlsplit(response.url).path
        if not path.startswith('/v1/'):
            return
        record = {"method": response.request.method, "path": path, "status": response.status}
        if response.request.method == 'POST':
            record['request'] = response.request.post_data_json
            record['response'] = response.json()
        events.append(record)
    page.on('response', received)


def raw_pick_audit(page, base):
    draft = page.get_by_label('标注附件', exact=True)
    cad.choose(page, '选择', '表面')
    m2.click_counterbore_wall(page)
    canvas = cad.focused(page).locator('.model-canvas')
    wall_pick = canvas.get_attribute('data-pick-reference')
    cad.button(cad.focused(page), '顶视图').click()
    cad.click_cad(page, 10, 10)
    other_pick = canvas.get_attribute('data-pick-reference')
    assert wall_pick == base['sample_recess_wall'] and other_pick and other_pick != wall_pick
    expect(draft).to_have_count(0)
    assert api(page, f"/v1/previews/{base['id']}/annotations") == []
    return {'picked_entities': [wall_pick, other_pick], 'draft_tag_count': 0,
            'plain_selection_does_not_create_annotations': True}


def mark_two(page, base):
    toolbar=page.get_by_role('toolbar',name='公共工具栏',exact=True)
    cad.button(cad.focused(page),'适合窗口').click()
    cad.button(toolbar,'标注').click()
    back=(0.32,0.86,1.24)
    nx,ny,nz=(axis/math.hypot(*back) for axis in back)
    side=math.hypot(nx,nz)
    wall_point=(18-3.5*nx/side,18+3.5*nz/side,5.1)
    canvas=cad.focused(page).locator('.model-canvas')
    hover=[]
    for step in range(6):
        screen=measure.project(page,wall_point)
        page.mouse.move(*screen)
        try:
            expect(canvas).to_have_attribute('data-hover-reference',base['sample_recess_wall'],timeout=1000)
            exact=True
        except AssertionError:
            exact=False
        pose=measure.pose(page)
        hover.append({'screen':screen,'pose':pose,'reference':canvas.get_attribute('data-hover-reference'),
                      'kind':canvas.get_attribute('data-hover-kind')})
        if exact:break
        if step<5:
            page.mouse.wheel(0,-900)
            page.wait_for_function("previous => Object.values(JSON.parse(localStorage.getItem('marker-workbench/views-v1'))).some(v => v.pose && v.pose.zoom > previous)",arg=pose['zoom'])
    assert exact, 'Auto did not expose the wall after real pointer zoom; do not replace automatic clicks with manual saves'
    with page.expect_response(lambda response:response.request.method=='POST' and response.url.endswith('/annotations')) as first:
        page.mouse.click(*measure.project(page,wall_point))
    assert first.value.status==201,first.value.text()
    kept=first.value.json()
    audit={'first_auto_annotation':kept,'first_auto_point_mm':wall_point,'retained_wall_used_manual_save':False,
           'wall_hover_and_real_mouse_zoom':hover}
    assert kept['reference'] == {'preview_id':base['id'],'kind':'face','entity_id':base['sample_recess_wall']}
    cad.button(cad.focused(page), '适合窗口').click()
    cad.button(cad.focused(page), '顶视图').click()
    cad.button(toolbar,'标注').click()
    with page.expect_response(lambda response:response.request.method=='POST' and response.url.endswith('/annotations')) as second:
        page.mouse.click(*measure.project(page,(10,10,6)))
    assert second.value.status==201,second.value.text()
    canceled=second.value.json()
    audit['second_auto_annotation']=canceled
    assert canceled['reference']['preview_id'] == base['id'] and canceled['reference'] != kept['reference']
    draft = page.get_by_label('标注附件', exact=True)
    expect(draft.get_by_role('checkbox', checked=True)).to_have_count(2)
    draft.get_by_role('checkbox', name='附带标注 ' + canceled['text'], exact=True).uncheck()
    expect(draft.get_by_role('checkbox')).to_have_count(2)
    expect(draft.get_by_role('checkbox', checked=True)).to_have_count(1)
    return kept, canceled, audit


def normal_send(page, sid, base, kept, canceled, output, network):
    root = f'/v1/sessions/{sid}'
    before = {name: api(page, root + suffix) for name,suffix in
              [('session',''),('events','/events'),('previews','/previews')]}
    post_index = len(network)
    page.get_by_role('textbox', name='对话草稿', exact=True).fill(PROMPT)
    page.screenshot(path=output/'two-tags-one-canceled.png',animations='disabled')
    with page.expect_response(lambda response: urlsplit(response.url).path == root + '/messages'
                              and response.request.method == 'POST') as pending:
        cad.button(page,'发送消息').click()
    response = pending.value
    assert response.status == 201, response.text()
    payload, message = response.request.post_data_json, response.json()
    assert len(payload['attachments']) == len(message['attachments']) == 1
    assert payload['attachments'][0]['source']['annotation_id'] == kept['id']
    assert message['attachments'][0]['source']['annotation'] == {key: kept[key] for key in ('id','reference','text')}
    assert payload['attachments'][0]['preview_id'] == base['id']
    view=payload['attachments'][0]['source']['view']
    assert len(view['point'])==3 and all(math.isfinite(x) for x in view['point'])
    assert set(view['pose'])=={'position','target','zoom'}
    assert message['attachments'][0]['source']['view']==view
    assert canceled['id'] not in json.dumps(payload) and canceled['id'] not in json.dumps(message)
    after = {name: api(page, root + suffix) for name,suffix in
             [('session',''),('events','/events'),('previews','/previews')]}
    assert after == before, 'Ordinary send unexpectedly changed attempt, revision, events or preview state'
    assert [row['path'] for row in network[post_index:] if row['method']=='POST'] == [root + '/messages']
    sent = page.get_by_role('article', name='已发送消息').filter(has_text=PROMPT)
    expect(sent.get_by_label('已发送附件',exact=True).get_by_role('button')).to_have_count(1)
    expect(page.get_by_label('标注附件',exact=True).get_by_role('checkbox',name='附带标注 '+canceled['text'],exact=True)).not_to_be_checked()
    page.screenshot(path=output/'ordinary-send-api-only.png',animations='disabled')
    write(output/'ordinary-message.json',{'request':payload,'receipt':message,'before':before,'after':after,
          'normal_message_dispatches_agent':False,'boundary':'Saved at /messages; no managed attempt started'})
    return message, sent, before


def explicit_agent(page, deploy, cleanup, sid, base, kept, canceled, message, sent, before, output):
    sent.get_by_text('样件演示 · 修改孔深',exact=True).click()
    expect(sent.get_by_role('spinbutton',name='孔深（mm）')).to_have_value('')
    with page.expect_response(lambda response: response.request.method=='POST' and response.url.endswith('/sample-recess-edits')) as pending:
        cad.button(sent,'构建候选').click()
    response=pending.value
    assert response.status==201,response.text()
    attempt=response.json()
    goal=json.loads(attempt['goal'])
    assert goal['dialogue']=={'text':PROMPT,'reference':kept['reference']}
    assert goal['annotation_id']==kept['id'] and goal['demo']=={'message_id':message['id'],'attachment_id':message['attachments'][0]['id']}
    assert canceled['id'] not in json.dumps(goal)
    assert attempt['base_preview_id']==base['id']
    expect(sent.get_by_text('已标注孔壁的目标孔深是多少？请用毫米给出绝对值，例如「2.4 mm」。',exact=True)).to_be_visible(timeout=60_000)
    questioned=api(page,f"/v1/attempts/{attempt['id']}")
    assert questioned['state']=='awaiting_input'
    assert questioned['sample_recess_edit']['clarification']['need']=='depth'
    assert api(page,f'/v1/sessions/{sid}/previews')==before['previews']
    assert api(page,f'/v1/sessions/{sid}')['current_preview_id']==base['id']
    observed=wait_for('Agent cleanup did not reach the existing test gate',lambda:cleanup.reached.read_text() if cleanup.reached.is_file() else None,timeout=15)
    assert observed=='marker-agent-'+attempt['id']
    raw=json.loads(deploy.docker('inspect',observed).stdout)[0]
    assert raw['State']['Status']=='exited' and raw['State']['ExitCode']==0
    assert raw['HostConfig']['NetworkMode']=='none' and raw['HostConfig']['ReadonlyRootfs']
    inspection={key:raw[key] for key in ('Id','Image','State')}
    inspection['config']={key:raw['Config'].get(key) for key in ('Image','Entrypoint','Cmd','Labels','User')}
    inspection['isolation']={key:raw['HostConfig'].get(key) for key in ('NetworkMode','ReadonlyRootfs','CapDrop')}
    inspection['mounts']=[{key:mount.get(key) for key in ('Source','Destination','RW')} for mount in raw['Mounts']]
    logs=deploy.docker('logs',observed).stdout
    (output/'agent.log').write_text(logs)
    events=[event for event in api(page,f'/v1/sessions/{sid}/events') if event['attempt_id']==attempt['id']]
    replies=[event for event in events if event['payload'].get('stage')=='scripted_reply']
    assert len(replies)==1 and replies[0]['payload'].get('clarification')=={'need':'depth'}
    assert not any(event['kind']=='preview' or event['payload'].get('stage')=='cad_build' for event in events)
    workspace=Path(attempt['workspace_path'])
    assert not (workspace/'candidate').exists() and not (workspace/'cad-gate.json').exists()
    page.screenshot(path=output/'explicit-agent-asks-depth.png',animations='disabled')
    result={'request':response.request.post_data_json,'attempt':questioned,'immutable_goal':goal,
            'agent_events':events,'container':inspection,'no_cad_build_or_new_preview':True,
            'separate_user_action':'Existing sample demonstration → 构建候选, after the normal message was saved',
            'decision_input_evidence':'Accepted immutable RecessGoal.dialogue plus real managed cad-agent Ask(depth); no external model'}
    write(output/'explicit-agent.json',result)
    cleanup.release.touch()
    return result


def history_reference(page,sid,a,b,kept,canceled,message,output,fixture):
    page.reload()
    canceled_checkbox=page.get_by_label('标注附件',exact=True).get_by_role('checkbox',name='附带标注 '+canceled['text'],exact=True)
    expect(canceled_checkbox).not_to_be_checked()
    draft=page.get_by_label('标注附件',exact=True)
    expect(cad.button(draft,canceled['text'])).to_have_attribute('title',canceled['text']+' · '+review.B)
    cad.button(page,'打开预览 '+review.A).click()
    expect(cad.focused(page).locator('.model-canvas')).to_have_attribute('data-preview-id',a['id'])
    history=page.get_by_role('article',name='已发送消息').filter(has_text=PROMPT).get_by_label('已发送附件',exact=True)
    chip=cad.button(history,kept['text'])
    expect(chip).to_have_attribute('title',kept['text']+' · '+review.B)
    with page.expect_response(lambda response:response.request.method=='POST' and response.url.endswith('/resolve')) as pending:
        chip.click()
    resolved=pending.value
    assert resolved.ok and resolved.request.post_data_json==kept['reference']
    expect(cad.focused(page).locator('.model-canvas')).to_have_attribute('data-preview-id',b['id'])
    expect(cad.focused(page).locator('.model-canvas')).to_have_attribute('data-pick-reference',kept['reference']['entity_id'])
    messages=api(page,f'/v1/sessions/{sid}/messages')
    assert messages==[message]
    source=api(page,f"/v1/previews/{b['id']}/source-version")
    source_binding=source['source']
    preview=api(page,f"/v1/previews/{b['id']}")
    assert source_binding['source_commit_id'] and source_binding['source_commit_id']==preview['source_commit_id']
    assert source_binding['parent_commit_id']==api(page,f"/v1/previews/{a['id']}")['source_commit_id']
    source_file=next(item for item in source_binding['files'] if item['name']=='source/model.py')
    downloaded=page.request.get(f"/v1/previews/{b['id']}/artifacts/source/model.py")
    assert downloaded.ok
    source_bytes=downloaded.body()
    assert source_bytes==(fixture/'source/model.py').read_bytes()
    assert len(source_bytes)==source_file['byte_length'] and sha256(source_bytes).hexdigest()==source_file['sha256']
    native=resolved.json()['cad_reference']
    assert native['part_id']=='fan-seat' and native['element_id']=='face-0011'
    assert native['preview_id']==preview['cad_identity']['preview_id']
    page.screenshot(path=output/'history-returns-original-b.png',animations='disabled')
    result={'display_switched_to_existing_a':a['id'],'attachment_source_remained_b':b['id'],
            'resolve_request':resolved.request.post_data_json,'resolve_response':resolved.json(),
            'source_version_api_evidence':source,'message_unchanged':True,
            'source_file_api_evidence':dict(source_file,download_sha256=sha256(source_bytes).hexdigest(),public_fixture_bytes_equal=True),
            'canceled_draft_remained_unchecked_on_original_b_after_reload':True,
            'scope':'Existing A/B version switch; no newly generated C. Resolve/source-version here are API evidence, not Agent tool calls.'}
    write(output/'history-reference.json',result)
    return result


def main():
    os.environ.pop('OPENAI_API_KEY',None)
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ('bin-dir','web-dir','output','image'):
        parser.add_argument('--'+name,type=str if name=='image' else Path,required=True)
    parser.add_argument('--fixture',type=Path,default=ROOT/'artifacts/cad-sample')
    parser.add_argument('--socket',default='/var/run/docker.sock')
    parser.add_argument('--cad-python',type=Path,default=Path(sys.executable))
    args=parser.parse_args()
    for name in ('bin_dir','web_dir','output','fixture','cad_python'):
        setattr(args,name,getattr(args,name).resolve())
    args.output.mkdir(parents=True,exist_ok=False)
    expect.set_options(timeout=25_000)
    report={'status':'running','scope':'Existing annotation/message path and separately invoked offline managed sample action'}
    network,errors,external=[],[],[]
    deploy=browser=context=page=cleanup=None
    try:
        with TemporaryDirectory(prefix='marker-annotation-boundary-') as directory,sync_playwright() as pw:
            scratch=Path(directory)
            deploy=BoundaryWorkbench(scratch/'data',args.output,args)
            cleanup=QuestionCleanup(deploy,scratch)
            try:
                url=deploy.start('api')
                sid,a,b=seed_pair(deploy,url,args.fixture)
                browser=pw.chromium.launch(executable_path='/usr/bin/chromium',env=dict(os.environ),args=[
                    '--use-angle=swiftshader','--enable-unsafe-swiftshader','--disable-dev-shm-usage',
                    '--no-proxy-server','--disable-background-networking','--disable-component-update','--disable-sync'])
                context=browser.new_context(base_url=url,viewport={'width':1560,'height':990})
                def local_only(route):
                    if urlsplit(route.request.url).netloc!=urlsplit(url).netloc:
                        external.append(route.request.url);route.abort()
                    else:route.continue_()
                context.route('**/*',local_only)
                page=context.new_page()
                page.on('pageerror',lambda error:errors.append(str(error)))
                listen(page,network)
                page.goto(f'/?session={sid}')
                cad.button(page,'打开预览 '+review.B).click()
                expect(cad.focused(page).locator('.model-stage')).to_have_attribute('data-state','ready')
                report['plain_pick_audit']=raw_pick_audit(page,b)
                kept,canceled,mark_audit=mark_two(page,b)
                report['mark_audit']=mark_audit
                message,sent,before=normal_send(page,sid,b,kept,canceled,args.output,network)
                report['ordinary_send']={'saved_attachment_id':kept['id'],'canceled_annotation_id':canceled['id'],
                                         'normal_message_dispatches_agent':False,'session_attempt_events_unchanged':True}
                report['explicit_agent']=explicit_agent(page,deploy,cleanup,sid,b,kept,canceled,message,sent,before,args.output)
                report['history_reference']=history_reference(page,sid,a,b,kept,canceled,message,args.output,args.fixture)
                assert not errors and not external
                report.update(status='passed',chromium=browser.version,session_id=sid,base_preview_id=b['id'],
                              base_source_commit_id=b.get('source_commit_id'))
            except BaseException:
                if page is not None:
                    page.screenshot(path=args.output/'failure.png',animations='disabled')
                    (args.output/'failure.html').write_text(page.content())
                raise
            finally:
                cleanup.release.touch()
                try:
                    if context is not None:context.close()
                    if browser is not None:browser.close()
                finally:
                    deploy.stop()
                    report['container_cleanup']=deploy.cleanup_owned()
    except BaseException as error:
        report.update(status='failed',error=repr(error))
        raise
    finally:
        report.update(all_test_services_stopped=deploy is None or deploy.stopped,
                      chromium_closed=browser is None or not browser.is_connected(),
                      temporary_database_removed='scratch' not in locals() or not scratch.exists(),
                      page_errors=errors,external_requests_blocked=external,
                      git_head=subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip(),
                      harness_sha256=file_hash(Path(__file__)),api_binary_sha256=file_hash(args.bin_dir/'marker-api'))
        write(args.output/'network.json',network)
        write(args.output/'report.json',report)
    print(json.dumps({'status':report['status'],'report':str(args.output/'report.json')}))


if __name__=='__main__':main()
