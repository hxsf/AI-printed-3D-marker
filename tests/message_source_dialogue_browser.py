#!/usr/bin/env python3
"""Exercise ordinary messages through the managed offline source dialogue.

Imports the public A/B archives, submits both turns with the existing composer,
and permits exactly one source CAD build. No explicit sample/edit endpoint is
used. The optional HTTP boundary checks never invoke CAD or an external model.
"""
import argparse
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
from urllib.parse import urlsplit
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

from annotation_agent_boundary_browser import (
    BoundaryWorkbench, api, cad, file_hash, listen, mark_two, review, seed_pair, write,
)
from workbench_clarification_browser import QuestionCleanup

ROOT = Path(__file__).resolve().parents[1]
PROMPT = '通孔半径改为'
ANSWER = '四个都改，通孔半径改为 1.9 mm'
NEED = 'source_bore_scope'


class MessageWorkbench(BoundaryWorkbench):
    def __init__(self, data, output, args, *, enabled=True):
        super().__init__(data, output, args)
        if not enabled:
            self.command.remove('--scripted-replay')
        else:
            self.command.extend(['--source-agent-image', args.source_agent_image])


class ContainerObserver:
    """Read only this test's labelled containers, omitting Config.Env entirely."""
    FORMAT = json.dumps({
        'Id': '__ID__', 'Name': '__NAME__', 'Image': '__IMAGE__', 'State': '__STATE__',
        'Entrypoint': '__ENTRY__', 'Cmd': '__CMD__', 'User': '__USER__',
        'Labels': '__LABELS__', 'NetworkMode': '__NETWORK__', 'ReadonlyRootfs': '__RO__',
        'CapDrop': '__CAPS__', 'Mounts': '__MOUNTS__',
    })
    for key, field in [('ID','.Id'),('NAME','.Name'),('IMAGE','.Image'),('STATE','.State'),
                       ('ENTRY','.Config.Entrypoint'),('CMD','.Config.Cmd'),('USER','.Config.User'),
                       ('LABELS','.Config.Labels'),('NETWORK','.HostConfig.NetworkMode'),
                       ('RO','.HostConfig.ReadonlyRootfs'),('CAPS','.HostConfig.CapDrop'),('MOUNTS','.Mounts')]:
        FORMAT = FORMAT.replace('"__'+key+'__"', '{{json '+field+'}}')

    def __init__(self, deploy):
        self.deploy, self.stop_event, self.rows, self.errors = deploy, Event(), {}, []
        self.thread = Thread(target=self.watch, daemon=True)

    def start(self):
        self.thread.start()

    def watch(self):
        while not self.stop_event.is_set():
            try:
                ids = self.deploy.docker('ps','-aq','--filter','label='+self.deploy.owner).stdout.split()
                for cid in ids:
                    result = self.deploy.docker('inspect','--format',self.FORMAT,cid,check=False)
                    if result.returncode:
                        continue  # Normal removal can race this observation.
                    row = json.loads(result.stdout)
                    assert row['Labels']['io.marker.api-owner'] == self.deploy.owner.split('=',1)[1]
                    previous = self.rows.setdefault(row['Id'], {'first': row, 'states': []})
                    previous['last'] = row
                    status = row['State']['Status']
                    if status not in previous['states']:
                        previous['states'].append(status)
            except BaseException as error:
                self.errors.append(repr(error))
            self.stop_event.wait(.15)

    def stop(self):
        self.stop_event.set()
        self.thread.join(timeout=40)
        assert not self.thread.is_alive(), 'Container observation thread did not stop'
        return {'containers': list(self.rows.values()), 'errors': self.errors}


def state(page, sid):
    root = '/v1/sessions/' + sid
    return {name: api(page, root + suffix) for name, suffix in
            [('session',''), ('events','/events'), ('previews','/previews')]}


def attempt_events(page, sid, aid):
    return [row for row in api(page, f'/v1/sessions/{sid}/events') if row['attempt_id'] == aid]


def wait_attempt(page, aid, wanted, *, timeout=150):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        row = api(page, '/v1/attempts/' + aid)
        assert row['state'] in ('running', wanted), row
        if row['state'] == wanted:
            return row
        page.wait_for_timeout(150)
    raise AssertionError(f'Attempt {aid} did not reach {wanted}')


def source_context(base, revision, clarification=None):
    result = {'base_preview_id':base['id'], 'source_commit_id':base['source_commit_id'],
              'expected_input_revision':revision}
    if clarification:
        result['clarification_of'] = clarification
    return result


def composer_send(page, sid, text):
    page.get_by_role('textbox',name='对话草稿',exact=True).fill(text)
    endpoint = f'/v1/sessions/{sid}/messages'
    with page.expect_response(lambda r: urlsplit(r.url).path == endpoint and r.request.method == 'POST') as pending:
        cad.button(page,'发送消息').click()
    response = pending.value
    assert response.status == 201, response.text()
    return response.request.post_data_json, response.json()


def assert_dispatch(receipt, base):
    dispatch = receipt['source_dispatch']
    assert dispatch['status'] == 'accepted', dispatch
    assert dispatch['base_preview_id'] == base['id']
    assert dispatch['source_commit_id'] == base['source_commit_id']
    assert dispatch['attempt_id']
    return dispatch['attempt_id']


def retry_saved_message(page, sid, payload, receipt):
    before = state(page,sid)
    messages = api(page,f'/v1/sessions/{sid}/messages')
    repeated = api(page, f'/v1/sessions/{sid}/messages',payload,expected=200)
    assert repeated == receipt
    assert state(page,sid) == before
    assert api(page,f'/v1/sessions/{sid}/messages')==messages
    return {'submission_id':payload['submission_id'],'same_receipt':True,'state_events_previews_unchanged':True}


def download_archive(page, preview, output=None):
    records, bodies = {}, {}
    for entry in preview['snapshot']['artifacts']:
        response = page.request.get(entry['download_url'])
        assert response.ok, (entry['name'], response.status)
        body = response.body()
        assert len(body)==entry['byte_length'] and sha256(body).hexdigest()==entry['sha256']
        records[entry['name']] = {'bytes':len(body),'sha256':sha256(body).hexdigest()}
        bodies[entry['name']] = body
        if output is not None:
            destination = output / entry['name']
            destination.parent.mkdir(parents=True,exist_ok=True)
            destination.write_bytes(body)
    manifest = page.request.get(preview['snapshot']['manifest_url'])
    assert manifest.ok and sha256(manifest.body()).hexdigest()==preview['snapshot']['manifest_sha256']
    records['manifest.json'] = {'bytes':len(manifest.body()),'sha256':sha256(manifest.body()).hexdigest()}
    return records,bodies


def lightweight_boundaries(page, sid, base, *, enabled):
    before = state(page,sid)
    endpoint = f'/v1/sessions/{sid}/messages'
    plain = {'submission_id':str(uuid4()),'text':'这是一条不发起源码执行的记录。','attachments':[],
             'source_context':source_context(base,before['session']['input_revision'])}
    saved = api(page,endpoint,plain,expected=201)
    assert saved['source_dispatch']['status'] in ('disabled','no_action')
    assert state(page,sid)==before
    result = {'plain_message':saved,'no_attempt_for_plain_message':True}
    legacy={key:value for key,value in plain.items() if key!='source_context'}
    legacy['submission_id']=str(uuid4())
    legacy_saved=api(page,endpoint,legacy,expected=201)
    assert 'source_dispatch' not in legacy_saved and 'source_context' not in legacy_saved
    assert state(page,sid)==before
    result['legacy_message_without_context']=legacy_saved
    if not enabled:
        ref = {'preview_id':base['id'],'kind':'face','entity_id':base['sample_recess_wall']}
        annotation = api(page,f"/v1/previews/{base['id']}/annotations",{'reference':ref,'text':'默认关闭入口'},expected=201)
        request = {'submission_id':str(uuid4()),'text':PROMPT,
                   'attachments':[{'id':annotation['id'],'preview_id':base['id'],
                       'source':{'kind':'annotation','annotation_id':annotation['id']}}],
                   'source_context':source_context(base,before['session']['input_revision'])}
        saved = api(page,endpoint,request,expected=201)
        assert saved['source_dispatch']['status']=='disabled'
        assert state(page,sid)==before
        result['default_disabled_with_attachment'] = {'request':request,'receipt':saved}
    else:
        messages_before=api(page,endpoint)
        missing = {'submission_id':str(uuid4()),'text':PROMPT,'attachments':[],
                   'source_context':{'base_preview_id':None,'source_commit_id':None,
                                     'expected_input_revision':before['session']['input_revision']}}
        response=page.request.post(endpoint,data=missing)
        assert response.status==422 and response.json()['error']['code']=='source_target_required'
        assert state(page,sid)==before
        assert api(page,endpoint)==messages_before
        result['missing_target']={'request':missing,'status':response.status,'error':response.json()}
        bad = {'submission_id':str(uuid4()),'text':PROMPT,'attachments':[],
               'source_context':{**source_context(base,before['session']['input_revision']),'base_preview_id':str(uuid4())}}
        response = page.request.post(endpoint,data=bad)
        assert response.status==422,(response.status,response.text())
        assert state(page,sid)==before
        assert api(page,endpoint)==messages_before
        result['invalid_base'] = {'request':bad,'status':response.status,'error':response.json()}
    return result


def old_reference_message(page,sid,a,base):
    reference={'preview_id':a['id'],'kind':'face','entity_id':'fan-seat/face-0003'}
    assert {key:reference[key] for key in ('kind','entity_id')} in a['geometry_refs']
    annotation=api(page,f"/v1/previews/{a['id']}/annotations",{'reference':reference,'text':'历史 A 参考面'},expected=201)
    body={'submission_id':str(uuid4()),'text':'记录旧版参考，暂不修改。',
          'attachments':[{'id':annotation['id'],'preview_id':a['id'],
                          'source':{'kind':'annotation','annotation_id':annotation['id']}}],
          'source_context':source_context(base,api(page,f'/v1/sessions/{sid}')['input_revision'])}
    before=state(page,sid)
    receipt=api(page,f'/v1/sessions/{sid}/messages',body,expected=201)
    assert receipt['source_dispatch']=={'status':'no_action'} and state(page,sid)==before
    assert receipt['attachments'][0]['preview_id']==a['id']
    return annotation,receipt


def scenario(page, deploy, cleanup, sid, a, base, output):
    old_annotation,old_message=old_reference_message(page,sid,a,base)
    page.goto('/?session='+sid)
    cad.button(page,'打开预览 '+review.B).click()
    expect(cad.focused(page).locator('.model-stage')).to_have_attribute('data-state','ready')
    baseline = state(page,sid)
    old_assets, old_bytes = download_archive(page,base)
    old_a_assets,_ = download_archive(page,a)
    assert base['parameters']['hole_radius']==1.7
    assert old_bytes['source/model.py'].count(b'"hole_radius": 1.7,')==1
    kept,canceled,mark_audit = mark_two(page,base)
    historical=page.locator(f"#user-message-{sid}-{old_message['id']}")
    with page.expect_response(lambda response:response.request.method=='POST' and response.url.endswith('/resolve')) as located:
        cad.button(historical,old_annotation['text']).click()
    assert located.value.ok and located.value.request.post_data_json==old_annotation['reference']
    expect(cad.focused(page).locator('.model-canvas')).to_have_attribute('data-preview-id',a['id'])
    page.get_by_role('textbox',name='对话草稿',exact=True).fill(PROMPT)
    page.screenshot(path=output/'two-tags-one-canceled.png',animations='disabled')
    first_payload,first = composer_send(page,sid,PROMPT)
    context = source_context(base,baseline['session']['input_revision'])
    assert first_payload['source_context']==context and first['source_context']==context
    assert len(first_payload['attachments'])==len(first['attachments'])==1
    assert first_payload['attachments'][0]['source']['annotation_id']==kept['id']
    assert first['attachments'][0]['source']['annotation']=={k:kept[k] for k in ('id','reference','text')}
    view=first_payload['attachments'][0]['source']['view']
    assert len(view['point'])==3 and set(view['pose'])=={'position','target','zoom'}
    assert first['attachments'][0]['source']['view']==view
    assert canceled['id'] not in json.dumps(first_payload) and canceled['id'] not in json.dumps(first)
    asking_id=assert_dispatch(first,base)
    asking=wait_attempt(page,asking_id,'awaiting_input',timeout=60)
    assert asking['source_dialogue']['message_id']==first['id']
    clarification=asking['source_dialogue']['clarification']
    assert clarification['need']==NEED
    expect(page.locator(f"#user-message-{sid}-{first['id']}").locator('.conversation-reply').filter(has_text=clarification['message'])).to_be_visible()
    asked_events=attempt_events(page,sid,asking_id)
    assert [e['kind'] for e in asked_events]==['attempt_started','progress','attempt_finished']
    assert asked_events[1]['payload']['clarification']=={'need':NEED}
    assert not any(e['payload'].get('stage')=='cad_build' for e in asked_events)
    assert api(page,f'/v1/sessions/{sid}/previews')==baseline['previews']
    assert not (Path(asking['workspace_path'])/'source-edits').exists()
    first_goal=json.loads(asking['goal'])
    assert first_goal['message']=={'message_id':first['id'],'attachments':[
        {'attachment':first['attachments'][0],'source_commit_id':base['source_commit_id'],'cad_identity':base['cad_identity']}]}
    assert first_goal['text']==PROMPT and first_goal['source_commit_id']==base['source_commit_id']
    assert canceled['id'] not in json.dumps(first_goal)
    retry_before_answer=retry_saved_message(page,sid,first_payload,first)
    page.screenshot(path=output/'ordinary-message-asks.png',animations='disabled')
    # Let the production supervisor finish removing its first, exited Agent.
    cleanup.release.touch()
    write(output/'ask.json',{'request':first_payload,'receipt':first,'attempt':asking,'goal':first_goal,
          'events':asked_events,'retry':retry_before_answer,'mark_audit':mark_audit,'no_cad':True,
          'old_reference':{'message':old_message,'resolve':located.value.json(),
                           'displayed_preview_after_click':a['id'],'source_target_remained_b':base['id']}})
    deadline=time.monotonic()+30
    while deploy.docker('ps','-aq','--filter','label=io.marker.attempt='+asking_id).stdout.strip():
        assert time.monotonic()<deadline,'Question Agent cleanup did not finish'
        page.wait_for_timeout(150)
    page.wait_for_timeout(250)

    second_payload,second=composer_send(page,sid,ANSWER)
    expected=source_context(base,asking['input_revision'],asking_id)
    assert second_payload['source_context']==expected and second['source_context']==expected
    assert second_payload['attachments']==second['attachments']==[]
    editing_id=assert_dispatch(second,base)
    assert editing_id!=asking_id
    finished=wait_attempt(page,editing_id,'completed')
    assert finished['source_dialogue']['message_id']==second['id']
    assert finished['source_dialogue']['clarification_of']==asking_id
    goal=json.loads(finished['goal'])
    assert goal['message']['attachments']==[]
    assert goal['message']['message_id']==second['id']
    assert goal['message']['clarification']=={'attempt_id':asking_id,'need':NEED,'text':PROMPT}
    assert goal['text']==ANSWER
    events=attempt_events(page,sid,editing_id)
    tools=[e['payload']['source_tool'] for e in events if e['payload'].get('stage')=='source_tool']
    assert [tool['tool'] for tool in tools]==['list_source','read_source','patch_source']
    assert tools[0]['source_commit_id']==base['source_commit_id']
    assert tools[1]['path']==tools[2]['path']=='model.py'
    assert sum(e['kind']=='preview' for e in events)==1
    assert sum(e['payload'].get('stage')=='cad_build' for e in events)==1
    previews=api(page,f'/v1/sessions/{sid}/previews')
    assert len(previews)==len(baseline['previews'])+1
    candidate=next(p for p in previews if p['attempt_id']==editing_id)
    assert candidate['base_preview_id']==base['id'] and candidate['parameters']['hole_radius']==1.9
    assert api(page,f'/v1/sessions/{sid}')['current_preview_id']==candidate['id']
    binding=api(page,f"/v1/previews/{candidate['id']}/source-version")['source']
    assert binding['parent_commit_id']==base['source_commit_id']
    new_assets,new_bytes=download_archive(page,candidate,output/'candidate')
    assert all(new_bytes[name]!=old_bytes[name] for name in ('model.glb','model.stl','model.brep'))
    expected_source=old_bytes['source/model.py'].replace(b'"hole_radius": 1.7,',b'"hole_radius": 1.9,',1)
    assert new_bytes['source/model.py']==expected_source
    source_files=[name for name in old_bytes if name.startswith('source/') and name.endswith('.py')]
    for name in source_files:
        assert new_bytes[name]==(expected_source if name=='source/model.py' else old_bytes[name])
    assert tools[1]['sha256']==sha256(old_bytes['source/model.py']).hexdigest()
    assert tools[2]['sha256']==sha256(expected_source).hexdigest()
    checkpoints=[e for e in events if e['kind']=='checkpoint']
    assert len(checkpoints)==1 and checkpoints[0]['payload']['accepted_patches']==1
    assert download_archive(page,base)[0]==old_assets and download_archive(page,a)[0]==old_a_assets
    retries={'ask_after_candidate':retry_saved_message(page,sid,first_payload,first),
             'completed_message':retry_saved_message(page,sid,second_payload,second)}
    saved_messages=api(page,f'/v1/sessions/{sid}/messages')
    assert next(m for m in saved_messages if m['id']==old_message['id'])==old_message
    candidate_card=page.locator(f"#user-message-{sid}-{second['id']}")
    candidate_button=cad.button(candidate_card,'打开预览 '+review.B)
    expect(candidate_button).to_be_visible()
    candidate_button.click()
    expect(cad.focused(page).locator('.model-canvas')).to_have_attribute('data-preview-id',candidate['id'])
    expect(cad.focused(page).locator('.model-stage')).to_have_attribute('data-state','ready')
    page.screenshot(path=output/'ordinary-answer-candidate.png',animations='disabled')
    write(output/'completion.json',{'request':second_payload,'receipt':second,'attempt':finished,'goal':goal,
          'events':events,'candidate':candidate,'source_version':binding,'retry':retries,
          'old_a_assets':old_a_assets,'old_b_assets':old_assets,'candidate_assets':new_assets,
          'single_literal_change':'model.py hole_radius 1.7 -> 1.9; shared parameter controls four through-holes',
          'source_file_sha256':sha256(expected_source).hexdigest()})
    return {'session_id':sid,'base_preview_id':base['id'],'candidate_preview_id':candidate['id'],
            'ask_attempt_id':asking_id,'edit_attempt_id':editing_id,'mark_audit':mark_audit,
            'source_commit_id':binding['source_commit_id'],'parent_commit_id':binding['parent_commit_id'],
            'only_one_cad_build':True,'ordinary_messages_started_both_attempts':True,
            'historical_attachment_reveal_did_not_retarget_base':True,
            'old_archives_unchanged':True,'submission_retries_did_not_repeat_work':True}


def main():
    os.environ.pop('OPENAI_API_KEY',None)
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ('bin-dir','web-dir','output'):
        parser.add_argument('--'+name,type=Path,required=True)
    parser.add_argument('--image',default='marker-narrow-a:release')
    parser.add_argument('--source-agent-image',required=True)
    parser.add_argument('--socket',default='/var/run/docker.sock')
    parser.add_argument('--fixture',type=Path,default=ROOT/'artifacts/cad-sample')
    parser.add_argument('--cad-python',type=Path,default=Path(sys.executable))
    args=parser.parse_args()
    for name in ('bin_dir','web_dir','output','fixture','cad_python'):
        setattr(args,name,getattr(args,name).resolve())
    args.output.mkdir(parents=True,exist_ok=False)
    expect.set_options(timeout=30_000)
    report={'status':'running','scope':'Public B offline source policy; normal messages, one CAD build'}
    network,errors,external=[],[],[]
    deployments=[]
    browser=context=page=observer=cleanup=None
    try:
        with TemporaryDirectory(prefix='marker-message-source-') as directory,sync_playwright() as pw:
            scratch=Path(directory)
            browser=pw.chromium.launch(executable_path='/usr/bin/chromium',env=dict(os.environ),args=[
                '--use-angle=swiftshader','--enable-unsafe-swiftshader','--disable-dev-shm-usage',
                '--no-proxy-server','--disable-background-networking','--disable-component-update','--disable-sync'])
            disabled=MessageWorkbench(scratch/'disabled',args.output,args,enabled=False)
            deployments.append(disabled)
            disabled_url=disabled.start('disabled-api')
            sid,_,base=seed_pair(disabled,disabled_url,args.fixture)
            http=pw.request.new_context(base_url=disabled_url)
            try:
                class HTTPPage:
                    request=http
                report['disabled']=lightweight_boundaries(HTTPPage(),sid,base,enabled=False)
            finally:
                http.dispose();disabled.stop()
                report['disabled_cleanup']=disabled.cleanup_owned()
            deploy=MessageWorkbench(scratch/'enabled',args.output,args)
            deployments.append(deploy)
            cleanup=QuestionCleanup(deploy,scratch)
            url=deploy.start('enabled-api')
            sid,a,base=seed_pair(deploy,url,args.fixture)
            observer=ContainerObserver(deploy);observer.start()
            context=browser.new_context(base_url=url,viewport={'width':1560,'height':990})
            def local_only(route):
                if urlsplit(route.request.url).netloc!=urlsplit(url).netloc:
                    external.append(route.request.url);route.abort()
                else:route.continue_()
            context.route('**/*',local_only)
            page=context.new_page()
            page.on('pageerror',lambda error:errors.append(str(error)))
            listen(page,network)
            try:
                report['enabled_boundaries']=lightweight_boundaries(page,sid,base,enabled=True)
                report['scenario']=scenario(page,deploy,cleanup,sid,a,base,args.output)
                forbidden=('/sample-recess-edits','/source-dialogues','/source-edits','/parameter-edits')
                assert not any(row['method']=='POST' and row['path'].endswith(forbidden) for row in network)
                assert not errors and not external
                report.update(status='passed',chromium=browser.version)
            except BaseException:
                if page is not None:
                    page.screenshot(path=args.output/'failure.png',animations='disabled')
                    (args.output/'failure.html').write_text(page.content())
                raise
            finally:
                cleanup.release.touch()
                if context:context.close()
                if browser:browser.close()
                for item in reversed(deployments):item.stop()
                report['container_observation']=observer.stop()
                report['container_cleanup']=[item.cleanup_owned() for item in deployments]
                # Persist observations before leaving the temporary/Playwright
                # contexts. A later teardown error must not erase runtime data.
                write(args.output/'container-observation.json',report['container_observation'])
                write(args.output/'network.json',network)
                write(args.output/'stage-report.json',{**report,'status':'business_checks_finished_runtime_validation_pending'})
                if report['status']=='passed':
                    observed=report['container_observation']
                    assert not observed['errors'],observed['errors']
                    containers=[row['first'] for row in observed['containers']]
                    agents=[row for row in containers if row['Name'].startswith('/marker-agent-')]
                    workers=[row for row in containers if row['Name'].startswith('/marker-cad-source-')]
                    assert len(agents)==2 and len(workers)==1,containers
                    assert all(row['NetworkMode']=='none' and row['ReadonlyRootfs'] and row['CapDrop']==['ALL'] for row in containers)
                    assert not workers[0]['Mounts']
                    assert workers[0]['Image']==deploy.docker('image','inspect','--format','{{.Id}}',args.image).stdout.strip()
                    source_image=deploy.docker('image','inspect','--format','{{.Id}}',args.source_agent_image).stdout.strip()
                    assert all(row['Image']==source_image for row in agents)
                    report['runtime']={'source_agent_image':source_image,'cad_worker_image':workers[0]['Image'],
                                       'source_agents':2,'cad_workers':1,'network_none':True,'worker_has_no_mounts':True}
                write(args.output/'stage-report.json',{**report,'status':'runtime_validation_finished_final_cleanup_pending'})
    except BaseException as error:
        report.update(status='failed',error=repr(error))
        raise
    finally:
        if cleanup and cleanup.release.parent.is_dir():cleanup.release.touch()
        # Browser/context closure belongs to the still-live Playwright context
        # above. Do not issue protocol calls after sync_playwright has exited.
        for item in reversed(deployments):item.stop()
        if observer and observer.thread.is_alive():report['container_observation']=observer.stop()
        if 'container_cleanup' not in report:
            report['container_cleanup']=[item.cleanup_owned() for item in deployments]
        report.update(all_test_services_stopped=all(item.stopped for item in deployments),
                      chromium_closed=browser is None or not browser.is_connected(),
                      temporary_database_removed='scratch' not in locals() or not scratch.exists(),
                      page_errors=errors,external_requests_blocked=external,
                      git_head=subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip(),
                      harness_sha256=file_hash(Path(__file__)),api_binary_sha256=file_hash(args.bin_dir/'marker-api'))
        write(args.output/'network.json',network);write(args.output/'report.json',report)
    print(json.dumps({'status':report['status'],'report':str(args.output/'report.json')}))


if __name__=='__main__':main()
