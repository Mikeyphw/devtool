"""QRE08: real Git projections, exact JUnit and provider-bound shard provenance."""
from copy import deepcopy
from pathlib import Path
import json
import subprocess

import pytest

from devtool import actions_artifacts as artifacts, ci24_receiver as r, ci24_profiles as profiles
from devtool import ci24_shard_reuse as reuse, qualification_workflows as q
from devtool.github_actions import GitHubActionsError
from tests.test_ci24_receiver import make, admit, put, commit, git, record_for, archive_bytes, xml


@pytest.fixture
def setup(tmp_path, monkeypatch):
    root, _, api, policy, path = make(tmp_path, monkeypatch, active=False)
    cfg = {'schema': 1, 'shared_paths': ['tools/producer.py'], 'image': 'example/image@sha256:'+'a'*64,
           'image_id': 'sha256:'+'b'*64, 'producer_sha256':reuse.producer_sha256(), 'producer_step':'Native shard', 'upload_step':'Upload shard', 'argv': ['test-shard'], 'environment': {},
           'toolchain_probes': [{'name': 'python', 'argv': ['python','-V'], 'stdout_sha256': r.digest(b'Python fixture')}]}
    put(root, reuse.POLICY, cfg)
    policy['producers'] = sorted(policy['producers'] + [reuse.POLICY])
    put(root, r.DECLARATION, policy)
    source = commit(root); api.source = source
    path.write_bytes(r.canonical({**r._review_value(root,source,api.repo,policy),'predecessor_sha256':None}))
    admit(root,source,api,path)
    profile = profiles.select(root,source,api.repo)
    previous = deepcopy(api.get_run(api.repo, 70)); previous['conclusion']='failure'
    previous['created_at']='2026-12-03T00:00:00Z';previous['updated_at']='2026-12-03T00:01:00Z'
    old_record = record_for(root,source,api,profile);old_record['run_id']=70
    identity = r.remote_binding(api,profile,root,old_record,previous)
    old_paths={};old_catalog=[]
    for n,group in enumerate(r.partition(profile.roster),1):
        fp,_,_,_=reuse.inputs(root,source,profile,n)
        files={f'unit-{i+1}.xml':xml(group[unit]) for i,unit in enumerate(sorted(group))}
        files['receipt.json']=r.canonical(reuse._receipt(files,identity,group,n,fp,None))
        name=profile.shard_name(n,70,2);file=tmp_path/(name+'.zip');file.write_bytes(archive_bytes(files));old_paths[100+n]=file
        old_catalog.append({'id':100+n,'name':name,'digest':'sha256:'+r.digest(file.read_bytes()),'size_in_bytes':file.stat().st_size,'expired':False,'workflow_run':{'id':70,'head_sha':source,'run_attempt':2}})
    old_jobs=[{'id':i,'name':n,'status':'completed','conclusion':'skipped' if n in profile.skipped_jobs('workflow_dispatch') else 'failure' if n in ('CI24 shard 2/24','CI24 aggregate') else 'success','run_id':70,'run_attempt':2} for i,n in enumerate(sorted(profile.jobs('workflow_dispatch')),1)]
    put(root,'tests/test_00.py',b'def test_case():\n    assert 1 == 1\n');target=commit(root);api.source=target
    target_profile=profiles.select(root,target,api.repo)
    target_raw=api.get_run(api.repo,77)
    target_jobs=[{'id':i+100,'name':n,'status':'completed','conclusion':'skipped' if n in profile.skipped_jobs('workflow_dispatch') else 'success','run_id':77,'run_attempt':2} for i,n in enumerate(sorted(profile.jobs('workflow_dispatch')),1)]
    for job in old_jobs+target_jobs:
        if job['name'].startswith('CI24 shard '):
            job['steps']=[{'name':'Native shard','number':2,'status':'completed','conclusion':'success'},{'name':'Upload shard','number':3,'status':'completed','conclusion':'success'}]
    api.get_run=lambda slug,rid: deepcopy(previous if rid==70 else target_raw)
    api._get=lambda route: {'sha':route.rsplit('/',1)[1],'tree':{'sha':git(root,'rev-parse',route.rsplit('/',1)[1]+'^{tree}')}}
    api.run_attempt_jobs=lambda slug,rid,attempt:deepcopy(old_jobs if rid==70 else target_jobs)
    api.run_artifacts=lambda slug,rid:deepcopy(old_catalog) if rid==70 else []
    def verify_download(client, slug, rid, aid, repo_root):
        assert rid==70
        a=next(a for a in old_catalog if a['id']==aid)
        return {'file':str(old_paths[aid]),'sha256':a['digest'][7:],'archive_verified':True}
    monkeypatch.setattr(artifacts,'verify_download',verify_download)
    target_record=record_for(root,target,api,target_profile)
    target_identity=r.remote_binding(api,target_profile,root,target_record,target_raw)
    return root,source,target,api,profile,target_profile,target_identity,target_record,old_catalog,old_jobs,old_paths,cfg


def test_mixed_24_shard_campaign_through_native_receiver(setup,tmp_path,monkeypatch):
    root,source,target,api,old,profile,identity,record,*_=setup
    fresh=[]; archives={}; digests={}
    def actual_fresh(root,source,fingerprint,group,selected,row):
        fresh.append(next(iter(group)))
        return {f'unit-{i+1}.xml':xml(group[unit]) for i,unit in enumerate(sorted(group))}
    monkeypatch.setattr(reuse,'fresh',actual_fresh)
    for n in range(1,25):
        folder=tmp_path/f'output-{n}'
        result=reuse.produce(root,api,profile,identity,n,folder,[70])
        assert result['decision']==('FRESH_QUALIFIED' if n in (1,2) else 'REUSED_VERIFIED')
        name=profile.shard_name(n,77,2);files={p.name:p.read_bytes() for p in folder.iterdir()}
        target_file=tmp_path/(name+'.zip');target_file.write_bytes(archive_bytes(files));archives[name]=target_file
        digests[name]=r.digest(files['receipt.json'])
    assert len(fresh)==2
    summary={'schema':2,'identity':identity,'status':'PASS','shards':24,'tests':24,'supplemental_tests':0,
             'inventory_sha256':r.digest(r.canonical(profile.roster)),'receipt_sha256':digests,'device_qualified':False,'release_qualified':False}
    name=profile.summary_name(77,2);file=tmp_path/(name+'.zip');file.write_bytes(archive_bytes({'summary.json':r.canonical(summary)}));archives[name]=file
    catalog=[{'name':n,'id':i,'digest':'sha256:'+r.digest(f.read_bytes())} for i,(n,f) in enumerate(sorted(archives.items()),1)]
    by_id={x['id']:x for x in catalog}
    monkeypatch.setattr(q,'artifact_list',lambda *a:{'artifacts':catalog})
    monkeypatch.setattr(q,'verify_download',lambda c,s,i,a,rt:{'archive_verified':True,'file':str(archives[by_id[a]['name']]),'sha256':by_id[a]['digest'][7:]})
    result=q._ci24_evaluate(api,api.repo,root,record,77)
    assert result['status']=='PASS_CI24_VERIFIED' and result['complete'] and result['tests']==24
    assert result['shards_reused']==list(range(3,25)) and result['shards_fresh']==[1,2]
    assert result['shard_provenance']['3']['origin']['artifact_id']==103
    # Removing any artifact still blocks completeness, including a reused one.
    broken=dict(archives);broken.pop(profile.shard_name(4,77,2))
    with pytest.raises(GitHubActionsError,match='inventory'):r.verify(root,target,profile,identity,broken,client=api)


@pytest.mark.parametrize('fault', ['wrong-fingerprint','missing-artifact','expired','digest','duplicate-artifact','failed-job','wrong-attempt','wrong-run','foreign-source','reuse-chain','junit-failure','bad-prerequisite','future-run','missing-job','skipped-producer','wrong-step-order'])
def test_original_refusal_and_fresh_fallback(setup,tmp_path,monkeypatch,fault):
    root,source,target,api,old,profile,identity,record,catalog,jobs,paths,cfg=setup
    shard=3; fp,group,_,_=reuse.inputs(root,target,profile,shard)
    a=catalog[shard-1]; job=next(j for j in jobs if j['name']=='CI24 shard 3/24')
    if fault=='missing-artifact':catalog.remove(a)
    elif fault=='expired':a['expired']=True
    elif fault=='digest':a['digest']='sha256:'+'0'*64
    elif fault=='duplicate-artifact':catalog.append(dict(a))
    elif fault=='failed-job':job['conclusion']='failure'
    elif fault=='wrong-attempt':job['run_attempt']=1
    elif fault=='wrong-run':a['workflow_run']['id']=999
    elif fault=='foreign-source':a['workflow_run']['head_sha']='0'*40
    elif fault=='bad-prerequisite':next(j for j in jobs if j['name']=='CI24 evidence web')['conclusion']='failure'
    elif fault=='missing-job':jobs.pop()
    elif fault=='skipped-producer':job['steps'][0]['conclusion']='skipped'
    elif fault=='wrong-step-order':job['steps'][0]['number']=4
    elif fault=='future-run':
        get=api.get_run
        def changed(slug,rid):
            x=get(slug,rid)
            if rid==70:x['updated_at']='2026-12-05T00:00:00Z'
            return x
        api.get_run=changed
    else:
        path=paths[103];files=r._archive(path);row=r.obj(files['receipt.json'])
        if fault=='wrong-fingerprint':row['fingerprint']='0'*64
        elif fault=='reuse-chain':row['origin']={'run_id':10,'run_attempt':1,'shard':3,'artifact_id':1,'sha256':'0'*64}
        elif fault=='junit-failure':
            files['unit-1.xml']=files['unit-1.xml'].replace(b'failures="0"',b'failures="1"');row['members']['unit-1.xml']=r.digest(files['unit-1.xml'])
        files['receipt.json']=r.canonical(row);path.write_bytes(archive_bytes(files));a['digest']='sha256:'+r.digest(path.read_bytes());a['size_in_bytes']=path.stat().st_size
    with pytest.raises(GitHubActionsError):reuse.original(root,api,profile,identity,shard,fp,70)
    monkeypatch.setattr(reuse,'fresh',lambda *args:{'unit-1.xml':xml(next(iter(group.values())))})
    result=reuse.produce(root,api,profile,identity,shard,tmp_path/'fallback',[70])
    assert result['decision']=='FRESH_QUALIFIED' and result['receipt']['origin'] is None


def test_projection_is_actual_and_probes_measured(setup,monkeypatch):
    root,source,target,api,old,profile,identity,record,*_=setup
    fp,group,selected,row=reuse.inputs(root,target,profile,3)
    assert sorted(selected)==['tests/test_02.py','tools/producer.py']
    monkeypatch.setattr(reuse.s,'capsule_image',lambda gate:gate['image_id'])
    def command_actual(snapshot,cid,gate,image,argv,env,**kw):
        actual=sorted(p.relative_to(snapshot).as_posix() for p in snapshot.rglob('*') if p.is_file())
        assert actual==sorted([*selected,reuse.ROSTER_FILE])
        assert json.loads((snapshot/reuse.ROSTER_FILE).read_bytes())=={'fingerprint':fp,'tests':group}
        assert env==reuse.s.CAPSULE_ENV
        if kw.get('capture'):return b'Python fixture'
        assert kw['artifact_capture']
        subprocess.run(['python','-I','-c','import runpy; runpy.run_path("tests/test_02.py")["test_case"]()'],cwd=snapshot,check=True)
        return archive_bytes({'unit-1.xml':xml(next(iter(group.values())))})
    monkeypatch.setattr(reuse.s,'run_capsule',command_actual)
    assert reuse.fresh(root,target,fp,group,selected,row)=={'unit-1.xml':xml(next(iter(group.values())))}
    monkeypatch.setattr(reuse.s,'run_capsule',lambda *a,**kw:b'bad probe')
    with pytest.raises(GitHubActionsError,match='probe'):reuse.fresh(root,target,fp,group,selected,row)


def test_policy_opt_in_and_dispatch_binding(setup,monkeypatch):
    root,source,target,api,old,profile,identity,record,*_=setup
    calls=[]
    api.exact_workflow_runs=lambda *args:[]
    def dispatch(client,slug,workflow,branch,inputs,*,execute,expected_source_sha, reserved_request_id=None, expected_dispatch_identity=None):
        calls.append((execute,inputs,expected_source_sha))
        return {'pre_dispatch_sha':target,'workflow_path':'.github/workflows/ci.yml','workflow_id':41,'repository_id':81,'run_id':77,'request_id':reserved_request_id}
    monkeypatch.setattr(q,'dispatch_workflow',dispatch)
    result=q.ci24_start(root,client=api,slug=api.repo,candidate_runs=[70])
    assert result['run_id']==77 and calls==[(False,{'devtool_candidate_runs':'70'},target),(True,{'devtool_candidate_runs':'70'},target)]
    assert q._load(root,target,'ci24')['candidate_runs']==[70]
    with pytest.raises(GitHubActionsError,match='NEVER dispatch twice'):q.ci24_start(root,client=api,slug=api.repo,candidate_runs=[70])
    assert len(calls)==2


def test_stable_group_identity_survives_redistribution(setup):
    root,source,target,api,old,profile,identity,record,*_=setup
    roster=deepcopy(profile.roster);roster['tests/test_24.py']=['aaa::new']
    put(root,'config/tests.json',roster);put(root,'tests/test_24.py',b'def new(): pass\n')
    new=commit(root);api.source=new
    get=api.get_run
    def target_run(slug,rid):
        row=get(slug,rid)
        if rid==77:row['head_sha']=new
        return row
    api.get_run=target_run
    p=profiles.select(root,new,api.repo)
    identity=r.remote_binding(api,p,root,record_for(root,new,api,p),api.get_run(api.repo,77))
    fp,group,_,_=reuse.inputs(root,new,p,4)
    assert group==r.partition(old.roster)[2]
    locator,_=reuse.original(root,api,p,identity,4,fp,70)
    assert locator['shard']==3
    fp,_,_,_=reuse.inputs(root,new,p,1)
    with pytest.raises(GitHubActionsError,match='roster'):reuse.original(root,api,p,identity,1,fp,70)


def test_unrelated_source_change_does_not_invalidate_shards(setup):
    root,source,target,api,old,profile,identity,record,*_=setup
    # The producer itself is pinned, so change a shared source directory under
    # a new independently reviewed policy; use a non-producer file for drift.
    before=[reuse.inputs(root,target,profile,n)[0] for n in (1,3)]
    # An unrelated excluded file never affects the actual capsule input.
    put(root,'README.md',b'not a capsule input');new=commit(root)
    p=profiles.select(root,new,api.repo)
    assert [reuse.inputs(root,new,p,n)[0] for n in (1,3)]==before


@pytest.mark.parametrize('fault',['producer','image','env','missing-path','bad-schema'])
def test_policy_validation_refuses_invalid_inputs(setup, fault):
    root,source,target,api,old,profile,identity,record,catalog,jobs,paths,cfg=setup
    bad=deepcopy(cfg)
    if fault=='producer':bad['producer_sha256']='0'*64
    elif fault=='image':bad['image']='example/image:latest'
    elif fault=='env':bad['environment']={'TOKEN':'not allowed'}
    elif fault=='bad-schema':bad['schema']=True
    else:bad['shared_paths']=['missing']
    put(root,reuse.POLICY,bad);new=commit(root)
    review={**profile.review,'producers':{**profile.review['producers'],reuse.POLICY:r.digest(r._blob(root,new,reuse.POLICY))}}
    candidate=r.Profile(profile.repository,profile.policy,review,profile.roster,profile.supplemental_rosters,profile.active)
    with pytest.raises(GitHubActionsError):reuse.inputs(root,new,candidate,3)


def test_reviewed_network_profile_stages_and_mounts_pins(setup,tmp_path,monkeypatch):
    root,source,target,api,old,profile,identity,record,catalog,jobs,paths,cfg=setup
    cfg=deepcopy(cfg);cfg['shared_paths']=['requirements.lock','tools/producer.py'];cfg['file_roles']={'requirements.lock':'dependency-lock'}
    data=b'pinned wheel';cfg['dependency_profile']={'profile':'python','hosts':['example.org'],'scratch_bytes':64*1024*1024,
          'files':[{'name':'input.whl','url':'https://example.org/input.whl','sha256':r.digest(data),'size':len(data)}]}
    put(root,'requirements.lock',b'example==1');put(root,reuse.POLICY,cfg);new=commit(root)
    review={**profile.review,'producers':{**profile.review['producers'],reuse.POLICY:r.digest(r._blob(root,new,reuse.POLICY))}}
    candidate=r.Profile(profile.repository,profile.policy,review,profile.roster,profile.supplemental_rosters,profile.active)
    fp,group,selected,row=reuse.inputs(root,new,candidate,3)
    monkeypatch.setattr(reuse.s,'capsule_image',lambda gate:gate['image_id'])
    calls=[]
    def retrieve(item,hosts,path,deadline):
        calls.append(item['name']);path.write_bytes(data);path.chmod(0o444)
    monkeypatch.setattr(reuse.s,'retrieve_dependency',retrieve)
    def run(snapshot,cid,gate,image,argv,env,**kw):
        assert env['DEVTOOL_DEPENDENCIES']=='/deps' and (snapshot/'requirements.lock').read_bytes()==b'example==1'
        if kw.get('capture'):return b'Python fixture'
        assert (kw['dependencies']/'input.whl').read_bytes()==data
        assert (kw['dependencies']/'input.whl').stat().st_mode & 0o777==0o444
        return archive_bytes({'unit-1.xml':xml(next(iter(group.values())))})
    monkeypatch.setattr(reuse.s,'run_capsule',run)
    assert reuse.fresh(root,new,fp,group,selected,row)=={'unit-1.xml':xml(next(iter(group.values())))}
    assert calls==['input.whl']
    def corrupt(item,hosts,path,deadline):path.write_bytes(b'wrong');path.chmod(0o444)
    monkeypatch.setattr(reuse.s,'retrieve_dependency',corrupt)
    with pytest.raises(GitHubActionsError,match='dependency'):reuse.fresh(root,new,fp,group,selected,row)


def test_existing_output_refused_before_any_execution(setup,tmp_path,monkeypatch):
    root,source,target,api,old,profile,identity,record,*_=setup
    output=tmp_path/'existing';output.mkdir();(output/'untouched').write_text('keep')
    monkeypatch.setattr(reuse,'original',lambda *a:pytest.fail('should not retrieve'))
    monkeypatch.setattr(reuse,'fresh',lambda *a:pytest.fail('should not execute'))
    with pytest.raises(GitHubActionsError,match='destination'):reuse.produce(root,api,profile,identity,3,output,[70])
    assert (output/'untouched').read_text()=='keep'
