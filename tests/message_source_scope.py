#!/usr/bin/env python3
"""Verify explicit shared-hole scope through ordinary messages and one CAD build.

HTTP only: the selected public B annotation is attached in every turn. Geometry
checks read frozen downloaded BREPs; they do not add a product comparison flow.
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
import time
import traceback
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, ProxyHandler, build_opener
from uuid import uuid4

from message_source_dialogue_browser import (
    MessageWorkbench, ContainerObserver, api, assert_dispatch, attempt_events,
    download_archive, file_hash, retry_saved_message, seed_pair, source_context,
    state, wait_attempt, write,
)
from single_host_deployment import Deployment

ROOT = Path(__file__).resolve().parents[1]
UNSCOPED = '通孔半径改为 1.9 mm'
LOCAL = '只改这个'
SCALAR = '1.9 mm'
GLOBAL = '四个都改，通孔半径改为 1.9 mm'


class ScopeDeployment(MessageWorkbench):
    # Reuse command/isolation/cleanup helpers, without a Web/static-file server.
    start = Deployment.start


class Reply:
    def __init__(self, response):
        self.status, self.content = response.status, response.read()
        self.ok = 200 <= self.status < 300

    def body(self):return self.content
    def text(self):return self.content.decode('utf-8')
    def json(self):return json.loads(self.content)


class LocalHTTP:
    def __init__(self, url, network):
        self.url, self.network = url.rstrip('/'), network
        self.opener = build_opener(ProxyHandler({}))

    def call(self, method, path, data=None):
        assert path.startswith('/v1/') and not urlsplit(path).netloc
        body = None if data is None else json.dumps(data).encode()
        request = Request(self.url+path, data=body, method=method,
                          headers={'Content-Type':'application/json'} if body else {})
        try:
            response=self.opener.open(request,timeout=90)
        except HTTPError as error:
            response=error
        with response:
            reply=Reply(response)
        row={'method':method,'path':path,'status':reply.status}
        if data is not None:
            row.update(request=data,response=reply.json())
        self.network.append(row)
        return reply

    def get(self,path):return self.call('GET',path)
    def post(self,path,*,data):return self.call('POST',path,data)


class HTTPOnly:
    def __init__(self,url,network):self.request=LocalHTTP(url,network)
    @staticmethod
    def wait_for_timeout(milliseconds):time.sleep(milliseconds/1000)


def wait_cleanup(deploy, aid):
    deadline=time.monotonic()+35
    while deploy.docker('ps','-aq','--filter','label=io.marker.attempt='+aid).stdout.strip():
        assert time.monotonic()<deadline,'Owned Agent cleanup did not finish'
        time.sleep(.15)
    time.sleep(.2)


def send_turn(client, sid, base, annotation, text, previous=None):
    context=source_context(base,api(client,f'/v1/sessions/{sid}')['input_revision'],previous)
    body={'submission_id':str(uuid4()),'text':text,'source_context':context,
          'attachments':[{'id':annotation['id'],'preview_id':base['id'],
              'source':{'kind':'annotation','annotation_id':annotation['id'],
                        'view':{'point':[18,21.5,5.1]}}}]}
    receipt=api(client,f'/v1/sessions/{sid}/messages',body,expected=201)
    assert receipt['source_context']==context and len(receipt['attachments'])==1
    aid=assert_dispatch(receipt,base)
    return body,receipt,aid


def frozen_goal(attempt, receipt, text, base, annotation):
    goal=json.loads(attempt['goal'])
    assert goal['text']==text and goal['source_commit_id']==base['source_commit_id']
    assert goal['message']['message_id']==receipt['id']
    expected={'attachment':receipt['attachments'][0],'source_commit_id':base['source_commit_id'],
              'cad_identity':base['cad_identity']}
    assert goal['message']['attachments']==[expected]
    assert expected['attachment']['source']['annotation']['reference']==annotation['reference']
    assert attempt['base_preview_id']==base['id']
    return goal


def ask_turn(client,deploy,sid,base,annotation,text,previous,need,baseline,output):
    body,receipt,aid=send_turn(client,sid,base,annotation,text,previous)
    attempt=wait_attempt(client,aid,'awaiting_input',timeout=60)
    clarification=attempt['source_dialogue']['clarification']
    assert clarification['need']==need,clarification
    assert all(phrase in clarification['message'] for phrase in ('四个通孔','三个锥形孔口','不能可靠地只改这个孔'))
    goal=frozen_goal(attempt,receipt,text,base,annotation)
    events=attempt_events(client,sid,aid)
    assert [row['kind'] for row in events]==['attempt_started','progress','attempt_finished']
    assert events[1]['payload']['stage']=='scripted_reply'
    assert events[1]['payload']['clarification']=={'need':need}
    assert events[1]['payload']['message']==clarification['message']
    assert not any(row['payload'].get('source_tool') or row['payload'].get('stage')=='cad_build' for row in events)
    assert not (Path(attempt['workspace_path'])/'source-edits').exists()
    current=state(client,sid)
    assert current['previews']==baseline['previews'] and current['session']['current_preview_id']==base['id']
    retry=retry_saved_message(client,sid,body,receipt)
    record={'request':body,'receipt':receipt,'attempt':attempt,'goal':goal,'events':events,
            'clarification':clarification,'retry':retry,'no_list_read_patch_or_cad':True}
    write(output,record)
    wait_cleanup(deploy,aid)
    return record


def bbox(shape):
    box=shape.BoundingBox()
    return {'min':[box.xmin,box.ymin,box.zmin],'max':[box.xmax,box.ymax,box.zmax]}


def native_scope(before_path,after_path,base,candidate,output):
    """Read-only acceptance: native set differences and an exact horizontal cut."""
    import cadquery as cq
    sys.path.insert(0,str(ROOT))
    from cad_samples.review.section import intersect_shape,make_plane
    output.mkdir()
    before=cq.Shape.importBrep(str(before_path))
    after=cq.Shape.importBrep(str(after_path))
    assert before.isValid() and after.isValid()
    removed=before.cut(after)
    added=after.cut(before)
    solids=removed.Solids()
    raw={'removed_solids':[{'valid':solid.isValid(),'volume_mm3':solid.Volume(),'bbox_mm':bbox(solid)} for solid in solids],
         'added_solids':[{'valid':solid.isValid(),'volume_mm3':solid.Volume(),'bbox_mm':bbox(solid)} for solid in added.Solids()]}
    for name,shape in [('removed-all',removed),('added-all',added)]:
        if not shape.wrapped.IsNull():
            path=output/(name+'.brep')
            assert shape.exportBrep(str(path))
            raw[name]={'brep':path.name,'sha256':file_hash(path)}
    write(output/'boolean-observations.json',raw)
    assert len(solids)==4 and all(solid.isValid() and solid.Volume()>1e-7 for solid in solids)
    added_volume=sum(solid.Volume() for solid in added.Solids())
    assert abs(added_volume)<1e-7
    assert math.isclose(before.Volume()-after.Volume(),sum(s.Volume() for s in solids),abs_tol=1e-6)
    centres={(-18.,-18.),(-18.,18.),(18.,-18.),(18.,18.)}
    regions=[]
    for index,solid in enumerate(solids,1):
        bounds=bbox(solid)
        middle=tuple((bounds['min'][axis]+bounds['max'][axis])/2 for axis in (0,1))
        matching=[centre for centre in centres if all(math.isclose(a,b,abs_tol=1e-6) for a,b in zip(centre,middle))]
        assert len(matching)==1,(bounds,middle)
        centre=matching[0];centres.remove(centre)
        assert all(abs(bounds[edge][axis]-centre[axis])<=3.500001 for axis in (0,1) for edge in ('min','max'))
        assert bounds['min'][2]>=-1e-6 and bounds['max'][2]<=6.000001
        expected_top=4.2 if centre==(18.,18.) else 6.0
        assert math.isclose(bounds['max'][2],expected_top,abs_tol=1e-6)
        path=output/f'removed-{index}.brep'
        assert solid.exportBrep(str(path))
        regions.append({'fixture_hole_centre_mm':[*centre,0], 'volume_mm3':solid.Volume(),
                        'original_mouth':'flat counterbore' if centre==(18.,18.) else 'conical countersink',
                        'bbox_mm':bounds,'brep':path.name,'sha256':file_hash(path)})
    assert not centres
    sections={}
    expected_centres={(-18.,-18.),(-18.,18.),(18.,-18.),(18.,18.)}
    for label,shape,preview,radius in [('before',before,base,1.7),('after',after,candidate,1.9)]:
        plane,frame=make_plane([0,0,2],[0,0,1])
        section=intersect_shape(shape,output/('section-'+label),plane=plane,frame=frame,
            identity=preview['cad_identity'],section_id='scope-z2',revision=0,coincident=[])
        circles=[edge for edge in section['edges'] if edge['geometry_type']=='CIRCLE']
        holes=[]
        for centre in sorted(expected_centres):
            matched=[edge for edge in circles if all(math.isclose(edge['centre_mm'][axis],centre[axis],abs_tol=1e-7) for axis in (0,1))]
            assert len(matched)==1 and math.isclose(matched[0]['radius_mm'],radius,abs_tol=1e-7)
            holes.append({'centre_mm':matched[0]['centre_mm'],'radius_mm':matched[0]['radius_mm']})
        opening=[edge for edge in circles if all(abs(edge['centre_mm'][axis])<1e-7 for axis in (0,1))]
        assert len(opening)==1 and math.isclose(opening[0]['radius_mm'],13,abs_tol=1e-7)
        assert len(circles)==5
        sections[label]={'holes':holes,'opening_radius_mm':opening[0]['radius_mm'],
                         'section_json':f'section-{label}/section.json'}
    result={'method':'Read-only OpenCascade set differences and BRepAlgoAPI_Section; acceptance evidence only',
            'before':base['cad_identity'],'after':candidate['cad_identity'],
            'before_brep_sha256':file_hash(before_path),'after_brep_sha256':file_hash(after_path),
            'removed_solid_count':4,'added_volume_mm3':added_volume,'removed_regions':regions,
            'volume_before_mm3':before.Volume(),'volume_after_mm3':after.Volume(),'sections':sections}
    write(output/'scope.json',result)
    return result


def verify(client,deploy,args):
    sid,a,base=seed_pair(deploy,deploy.url,args.fixture)
    baseline=state(client,sid)
    old_a,_=download_archive(client,a)
    old_b,old_bytes=download_archive(client,base,args.output/'before')
    reference={'preview_id':base['id'],'kind':'face','entity_id':'fan-seat/face-0011'}
    assert base['sample_recess_wall']==reference['entity_id']
    annotation=api(client,f"/v1/previews/{base['id']}/annotations",{'reference':reference,'text':'选中的 B 孔壁'},expected=201)
    turns=[]
    previous=None
    for index,text in enumerate((UNSCOPED,LOCAL,SCALAR),1):
        turn=ask_turn(client,deploy,sid,base,annotation,text,previous,args.scope_need,baseline,args.output/f'ask-{index}.json')
        turns.append(turn);previous=turn['attempt']['id']
    body,receipt,aid=send_turn(client,sid,base,annotation,GLOBAL,previous)
    completed=wait_attempt(client,aid,'completed')
    goal=frozen_goal(completed,receipt,GLOBAL,base,annotation)
    events=attempt_events(client,sid,aid)
    tools=[event['payload']['source_tool'] for event in events if event['payload'].get('stage')=='source_tool']
    assert [tool['tool'] for tool in tools]==['list_source','read_source','patch_source']
    assert sum(event['payload'].get('stage')=='cad_build' for event in events)==1
    assert sum(event['kind']=='preview' for event in events)==1
    previews=api(client,f'/v1/sessions/{sid}/previews')
    assert len(previews)==len(baseline['previews'])+1
    candidate=next(preview for preview in previews if preview['attempt_id']==aid)
    assert candidate['base_preview_id']==base['id'] and candidate['parameters']['hole_radius']==1.9
    binding=api(client,f"/v1/previews/{candidate['id']}/source-version")['source']
    assert binding['parent_commit_id']==base['source_commit_id']
    new_assets,new_bytes=download_archive(client,candidate,args.output/'after')
    expected=old_bytes['source/model.py'].replace(b'"hole_radius": 1.7,',b'"hole_radius": 1.9,',1)
    assert expected!=old_bytes['source/model.py'] and new_bytes['source/model.py']==expected
    for name in old_bytes:
        if name.startswith('source/') and name.endswith('.py') and name!='source/model.py':
            assert new_bytes[name]==old_bytes[name]
    assert tools[1]['sha256']==sha256(old_bytes['source/model.py']).hexdigest()
    assert tools[2]['sha256']==sha256(expected).hexdigest()
    assert download_archive(client,a)[0]==old_a and download_archive(client,base)[0]==old_b
    retried=retry_saved_message(client,sid,body,receipt)
    old_retry=retry_saved_message(client,sid,turns[0]['request'],turns[0]['receipt'])
    completion={'request':body,'receipt':receipt,'attempt':completed,'goal':goal,'events':events,
                'candidate':candidate,'source_version':binding,'old_a_assets':old_a,'old_b_assets':old_b,
                'candidate_assets':new_assets,'retry':retried,'old_ask_retry':old_retry}
    write(args.output/'completion.json',completion)
    geometry=native_scope(args.output/'before/model.brep',args.output/'after/model.brep',base,candidate,args.output/'native-scope')
    return {'session_id':sid,'annotation':annotation,'ask_attempt_ids':[turn['attempt']['id'] for turn in turns],
            'edit_attempt_id':aid,'base_preview_id':base['id'],'candidate_preview_id':candidate['id'],
            'source_commit_id':binding['source_commit_id'],'parent_commit_id':binding['parent_commit_id'],
            'same_selected_reference_attached_in_all_four_turns':True,'one_candidate_one_cad_build':True,
            'old_archives_unchanged':True,'geometry':geometry}


def main():
    os.environ.pop('OPENAI_API_KEY',None)
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ('bin-dir','output'):
        parser.add_argument('--'+name,type=Path,required=True)
    parser.add_argument('--source-agent-image',required=True)
    parser.add_argument('--image',default='marker-narrow-a:release')
    parser.add_argument('--socket',default='/var/run/docker.sock')
    parser.add_argument('--scope-need',default='source_bore_scope')
    parser.add_argument('--fixture',type=Path,default=ROOT/'artifacts/cad-sample')
    parser.add_argument('--cad-python',type=Path,default=Path(sys.executable))
    args=parser.parse_args()
    for name in ('bin_dir','output','fixture','cad_python'):
        setattr(args,name,getattr(args,name).resolve())
    args.web_dir=ROOT/'web/dist'  # Required by the reused helper; never served.
    args.output.mkdir(parents=True,exist_ok=False)
    report={'status':'running','scope':'Existing public B; HTTP source-scope guard plus read-only native geometry'}
    network=[]
    deploy=observer=None
    try:
        with TemporaryDirectory(prefix='marker-source-scope-') as directory:
            scratch=Path(directory)
            deploy=ScopeDeployment(scratch/'data',args.output,args)
            try:
                url=deploy.start('api')
                observer=ContainerObserver(deploy);observer.start()
                client=HTTPOnly(url,network)
                report['result']=verify(client,deploy,args)
                report['status']='passed'
            finally:
                deploy.stop()
                if observer:report['container_observation']=observer.stop()
                report['container_cleanup']=deploy.cleanup_owned()
                if observer:write(args.output/'container-observation.json',report['container_observation'])
                write(args.output/'network.json',network)
                write(args.output/'stage-report.json',{**report,'status':'execution_finished_final_cleanup_pending'})
                if report['status']=='passed':
                    observed=report['container_observation']
                    assert not observed['errors'],observed['errors']
                    rows=[item['first'] for item in observed['containers']]
                    workers=[row for row in rows if row['Name'].startswith('/marker-cad-source-')]
                    agents=[row for row in rows if row['Name'].startswith('/marker-agent-')]
                    assert len(workers)==1 and agents
                    assert all(row['NetworkMode']=='none' and row['ReadonlyRootfs'] and row['CapDrop']==['ALL'] for row in rows)
                    assert not workers[0]['Mounts']
                    source_image=deploy.docker('image','inspect','--format','{{.Id}}',args.source_agent_image).stdout.strip()
                    cad_image=deploy.docker('image','inspect','--format','{{.Id}}',args.image).stdout.strip()
                    assert workers[0]['Image']==cad_image and all(row['Image']==source_image for row in agents)
                    report['runtime']={'source_agent_image':source_image,'cad_worker_image':cad_image,
                                       'observed_source_agents':len(agents),'observed_cad_workers':1,
                                       'network_none':True,'cad_worker_has_no_mounts':True}
    except BaseException as error:
        report.update(status='failed',error=repr(error))
        (args.output/'traceback.txt').write_text(traceback.format_exc())
        raise
    finally:
        report.update(all_test_services_stopped=deploy is None or deploy.stopped,
                      temporary_database_removed='scratch' not in locals() or not scratch.exists(),
                      git_head=subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip(),
                      harness_sha256=file_hash(Path(__file__)),api_binary_sha256=file_hash(args.bin_dir/'marker-api'))
        write(args.output/'network.json',network);write(args.output/'report.json',report)
    print(json.dumps({'status':report['status'],'report':str(args.output/'report.json')}))


if __name__=='__main__':main()
