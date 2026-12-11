"""Cross-run composition through real Git policies, native proof ZIPs and CI24."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path

import pytest

from devtool import qualification_composition as c, source_reuse as s
from devtool import ci24_receiver as r, ci24_profiles as profiles, qualification_workflows as q
from test_eor13_source_reuse import commit, git, REPO, SLUG
import test_qre03_workflow_graph as graph
from test_qre04_partial_qualification import fail_original, remove_proof
from tests.test_ci24_receiver import put, evidence, record_for
from types import SimpleNamespace

SID = 'a'*32


@pytest.fixture
def composed(tmp_path, monkeypatch):
    route = {'workflow':'ci24.yml','workflow_id':44,'mode':'standalone','prefix':'','required_jobs':[]}
    ci_policy = {'schema':2,'provider':r.PROVIDER,'repository':SLUG,'repository_id':99,
                 'routes':{'workflow_dispatch':route,'pull_request':None},
                 'producers':['.github/workflows/ci24.yml','tools/producer.py'],
                 'inventory':{'root':'tests','pattern':'test_*.py','roster':'config/tests.json'},'supplements':[]}
    def reviewed(root, message):
        if message == 'reviewed':
            policy = json.loads((root/s.POLICY).read_text())
            policy['schema_version'] = 3
            for gate in policy['gates']:
                gate.update(reuse_mode='equivalent', allow_failed_original=True, qualification_needs=[])
            policy['gates'][1].update(reuse_mode='fresh-only',allow_failed_original=False)
            policy['gates'][2]['qualification_needs'] = ['integration','unit']
            put(root,s.POLICY,policy)
            roster = {f'tests/test_{n:02}.py':[f'module{n:02}::test_case'] for n in range(24)}
            for path in roster:
                put(root,path,b'def test_case():\n    assert True\n')
            put(root,'config/tests.json',roster); put(root,'tools/producer.py',b'# reviewed producer\n')
            put(root,'.github/workflows/ci24.yml',b'name: CI24\n'); put(root,r.DECLARATION,ci_policy)
            put(root,c.POLICY,{'schema':c.POLICY_SCHEMA,'repository':SLUG,'repository_id':99,'base_branch':'main',
                               'source_policy_sha256':s.digest((root/s.POLICY).read_bytes()),
                               'ci24_policy_sha256':s.digest((root/r.DECLARATION).read_bytes()),
                               'gate_events':{'unit':['pull_request','push'],'integration':['push'],'lint':['pull_request','push']}})
        return commit(root,message)
    monkeypatch.setattr(graph,'commit',reviewed)
    monkeypatch.setenv('DEVTOOL_XDG_DIR',str(tmp_path/'operator-state'))
    f = graph.build_repo(tmp_path,monkeypatch)
    # Actual native proof ZIPs: independently qualified unit from a failed PR,
    # exact fresh integration and lint from postmerge push workflows.
    f.host('unit','pull_request'); fail_original(f)
    f.host('integration','push'); f.host('lint','push')
    git(f.root,'checkout','feature')
    git(f.root,'remote','add','origin','https://github.com/'+SLUG+'.git')
    git(f.root,'update-ref','refs/heads/main',f.target,f.base)
    ci_root = tmp_path/'ci-main'; git(f.root,'worktree','add',str(ci_root),'main')
    f.binding.update(head='feature',session_id=SID,merge_method='merge')
    f.proof.update(head_sha=f.head,base_sha=f.base,pr_number=7,source_tree=f.tree)
    # Keep native session observation boundary isolated; all downstream native
    # source verification and CI24 admission/receiver run without stubbing.
    def observe_merge(operation,sid,root,**kwargs):
        assert operation=='merge-status' and sid==SID and root==f.root
        assert kwargs['approved'] is False and kwargs['durable'] is False
        return {'state':'MERGED_VERIFIED','remote_mutation_requested':False,**f.binding,'merge':f.proof,
                'execution_ref':{'invocation':'changes per observation'}}
    monkeypatch.setattr(c.merge_api,'run',observe_merge)
    f.api._token='fixture-authenticated'
    ci_run = {'id':77,'workflow_id':44,'path':'.github/workflows/ci24.yml','name':'CI24','head_sha':f.target,
              'head_branch':'main','run_attempt':2,'event':'workflow_dispatch','status':'completed','conclusion':'success',
              'repository':deepcopy(REPO),'head_repository':deepcopy(REPO),'html_url':f'https://github.com/{SLUG}/actions/runs/77',
              'created_at':'2026-12-04T00:00:00Z','updated_at':'2026-12-04T00:01:00Z','pull_requests':[]}
    f.api.repository=lambda slug:{**REPO,'default_branch':'main'}
    wf=f.api.workflow
    f.api.workflow=lambda slug,identifier: {'id':44,'path':'.github/workflows/ci24.yml','name':'CI24','state':'active'} if identifier in ('44','ci24.yml') else wf(slug,identifier)
    get=f.api.get_run; f.api.get_run=lambda slug,rid: deepcopy(ci_run) if rid==77 else get(slug,rid)
    exact=f.api.exact_workflow_runs
    f.api.exact_workflow_runs=lambda slug,wid,sha,branch,*,event='workflow_dispatch': [deepcopy(ci_run)] if wid==44 else exact(slug,wid,sha,branch,event=event)
    review_path=tmp_path/'ci-review.json';review_path.write_bytes(r.canonical({**r._review_value(ci_root,f.target,SLUG,ci_policy),'predecessor_sha256':None}))
    r.admit(ci_root,f.target,SLUG,f.api,review_path,r.digest(review_path.read_bytes()),approved=True)
    profile=profiles.select(ci_root,f.target,SLUG)
    holder=SimpleNamespace(repo=SLUG,branch='main',event='workflow_dispatch',route=route,id=77)
    record=record_for(ci_root,f.target,holder,profile)
    identity=r.remote_binding(f.api,profile,ci_root,record,ci_run)
    paths=evidence(tmp_path,ci_root,f.target,profile,identity)
    jobs=[{'id':10000+i,'name':n,'status':'completed','conclusion':'success','run_id':77,'run_attempt':2}
          for i,n in enumerate(sorted(profile.jobs('workflow_dispatch')),1)]
    catalog=[{'name':n,'id':50000+i,'digest':'sha256:'+r.digest(p.read_bytes()),'size_in_bytes':p.stat().st_size,
              'expired':False,'workflow_run':{'id':77,'head_sha':f.target,'run_attempt':2}}
             for i,(n,p) in enumerate(sorted(paths.items()),1)]
    by_id={a['id']:a for a in catalog}
    old_jobs=f.api.run_attempt_jobs; f.api.run_attempt_jobs=lambda slug,rid,attempt:deepcopy(jobs) if rid==77 else old_jobs(slug,rid,attempt)
    old_catalog=f.api.run_artifacts; f.api.run_artifacts=lambda slug,rid:deepcopy(catalog) if rid==77 else old_catalog(slug,rid)
    old_artifact=f.api.get_artifact;f.api.get_artifact=lambda slug,aid:deepcopy(by_id[aid]) if aid in by_id else old_artifact(slug,aid)
    def verified_download(client,slug,rid,aid,root):
        path=paths[by_id[aid]['name']]
        return {'archive_verified':True,'file':str(path),'sha256':r.digest(path.read_bytes())}
    monkeypatch.setattr(q,'verify_download',verified_download)
    monkeypatch.setattr(q,'dispatch_workflow',lambda *a,**kw:pytest.fail('unexpected dispatch'))
    raw={'schema':c.SELECTION_SCHEMA,'repository':SLUG,'repository_id':99,'pr_number':7,'head_sha':f.head,
         'base_sha':f.base,'target_sha':f.target,'policy_sha256':s.digest((f.root/c.POLICY).read_bytes()),
         'gates':{g:{'event':ev,'run_id':f.api.ids[f.gates[g]['workflow_id'],ev],'run_attempt':1}
                  for g,ev in [('unit','pull_request'),('integration','push'),('lint','push')]},
         'ci24':{'run_id':77,'run_attempt':2}}
    f.ci_root=ci_root; f.selection=raw; f.ci_run=ci_run;f.ci_jobs=jobs;f.ci_catalog=catalog
    f.compose=lambda: c.compose(f.root,ci_root,f.api,SID,f.selection)
    return f


def test_cross_run_failed_pr_fresh_main_and_attempt_two_ci24(composed):
    f=composed; result=f.compose(); assert result['composition_qualified'],result
    by={e['gate']:e for e in result['source_evidence']}
    assert by['unit']['workflow_conclusion']=='failure' and by['unit']['state']=='INPUT_EQUIVALENT_REUSED'
    assert by['integration']['state']==by['lint']['state']=='EXACT_COMMIT_QUALIFIED'
    assert len({e['run_id'] for e in by.values()})==3
    assert result['ci24']['run_attempt']==2 and len(result['ci24']['artifact_archive_sha256'])==25
    assert result['fresh_required']==[] and result['required_workflows_replaced'] is False
    assert result['release_qualified'] is False and result['dispatch_authorized'] is False
    assert f.api.rows[by['unit']['run_id']]['conclusion']=='failure'
    assert f.compose()==result


@pytest.mark.parametrize('fault,expected', [('missing-gate','unit'),('missing-proof','unit'),('failed-job','unit'),
    ('wrong-attempt','unit'),('bad-artifact','unit'),('missing-ci24','ci24'),('failed-ci24','ci24'),
    ('missing-ci-artifact','ci24'),('wrong-ci-attempt','ci24'),('changed-ci-job','ci24')])
def test_incomplete_evidence_falls_back(composed,fault,expected):
    f=composed
    if fault=='missing-gate':f.selection['gates'].pop('unit')
    elif fault=='missing-proof':remove_proof(f,'unit','pull_request')
    elif fault=='failed-job':fail_original(f,name='Prepare')
    elif fault=='wrong-attempt':f.selection['gates']['unit']['run_attempt']=2
    elif fault=='bad-artifact':
        aid=next(aid for aid,v in f.api.artifacts.items() if v[0]==f.api.ids[42,'pull_request']); f.api.artifacts[aid][2].write_bytes(b'bad archive')
    elif fault=='missing-ci24':f.selection['ci24']=None
    elif fault=='failed-ci24':f.ci_run['conclusion']='failure'
    elif fault=='missing-ci-artifact':f.ci_catalog.pop()
    elif fault=='wrong-ci-attempt':f.selection['ci24']['run_attempt']=3
    elif fault=='changed-ci-job':f.ci_jobs[0]['conclusion']='failure'
    result=f.compose();assert not result['composition_qualified'] and expected in result['fresh_required'],result
    if expected=='unit':
        assert next(x for x in result['source_obligations']['gates'] if x['gate']=='lint')['blocked_by']==['unit']
    assert result['release_qualified'] is False


@pytest.mark.parametrize('fault',['unknown-gate','fresh-only-pr','wrong-policy','foreign-repo','bool-attempt','wrong-target'])
def test_selection_cannot_change_authority(composed,fault):
    f=composed
    if fault=='unknown-gate':f.selection['gates']['unknown']=f.selection['gates']['unit']
    elif fault=='fresh-only-pr':f.selection['gates']['integration']['event']='pull_request'
    elif fault=='wrong-policy':f.selection['policy_sha256']='0'*64
    elif fault=='foreign-repo':f.selection['repository_id']=98
    elif fault=='bool-attempt':f.selection['gates']['unit']['run_attempt']=True
    else:f.selection['target_sha']='0'*40
    with pytest.raises(s.ReuseInvalidation):f.compose()


def test_late_provider_drift_invalidates_verified_job(composed,monkeypatch):
    f=composed; actual=c._source_evidence
    def observe(*args):
        row=actual(*args)
        if row['gate']=='lint':f.api.rows[f.api.ids[42,'pull_request']]['conclusion']='cancelled'
        return row
    monkeypatch.setattr(c,'_source_evidence',observe)
    result=f.compose();assert not result['composition_qualified'] and 'unit' in result['fresh_required']


def test_cli_exclusive_receipt_and_refusal(composed,tmp_path,monkeypatch,capsys):
    f=composed; out=tmp_path/'private-output';out.mkdir(mode=0o700); path=out/'receipt.json'
    raw=tmp_path/'selection.json';raw.write_text(json.dumps(f.selection));sha=hashlib.sha256(raw.read_bytes()).hexdigest()
    monkeypatch.setattr(c.merge_api,'_client',lambda mode:f.api)
    args=['--repo',str(f.root),'--ci24-repo',str(f.ci_root),'--id',SID,'--selection',str(raw),'--selection-sha256',sha,'--output',str(path)]
    assert c.main(args)==0; result=json.loads(capsys.readouterr().out); assert json.loads(path.read_text())==result
    assert path.stat().st_mode & 0o777==0o600
    saved=path.read_bytes();assert c.main(args)==2 and path.read_bytes()==saved
    f.selection['ci24']=None;raw.write_text(json.dumps(f.selection));sha=hashlib.sha256(raw.read_bytes()).hexdigest()
    args[args.index('--selection-sha256')+1]=sha;args[-1]=str(out/'missing.json')
    assert c.main(args)==3 and not Path(args[-1]).exists()


from test_qre08_ci24_shard_reuse import setup as mixed_setup  # noqa: E402,F401
from test_qre08_ci24_shard_reuse import test_mixed_24_shard_campaign_through_native_receiver as mixed_campaign  # noqa: E402


@pytest.mark.parametrize('conclusion',['failure','cancelled'])
def test_native_mixed_shard_origin_binding(mixed_setup,tmp_path,monkeypatch,conclusion):
    root,source,target,api,old,profile,identity,record,old_catalog,old_jobs,*_=mixed_setup
    if conclusion=='cancelled':
        prior=api.get_run
        def interrupted(slug,rid):
            row=prior(slug,rid)
            if rid==70:row['conclusion']='cancelled'
            return row
        api.get_run=interrupted
        old_jobs[:]=[j for j in old_jobs if j['name'] not in ('CI24 shard 1/24','CI24 aggregate')]
    mixed_campaign(mixed_setup,tmp_path,monkeypatch)
    # The native fixture builds real archive bytes; add the provider catalog's
    # identity and lifetime fields for the composition observation as well.
    raw=q.artifact_list(api,api.repo,77)['artifacts']
    catalog=[{**a,'expired':False,'workflow_run':{'id':77,'head_sha':target,'run_attempt':2},
              'size_in_bytes':(tmp_path/(a['name']+'.zip')).stat().st_size} for a in raw]
    get=api.run_artifacts;api.run_artifacts=lambda slug,rid: deepcopy(catalog) if rid==77 else get(slug,rid)
    api.get_artifact=lambda slug,aid:deepcopy(next(a for a in old_catalog if a['id']==aid))
    from devtool.actions_artifacts import artifact_list
    monkeypatch.setattr(q,'artifact_list',artifact_list)
    binding={'repository':api.repo,'base':'main','source_tree':identity['tree']}
    proof={'merge_commit':target,'repository_id':81}
    policy={'repository':api.repo,'repository_id':81,'ci24_policy_sha256':profile.binding()['policy_sha256']}
    row=c._ci24(root,api,binding,proof,policy,{'run_id':77,'run_attempt':2})
    stamp,outcomes=c._ci_stamp(root,api,binding,proof,policy,row)
    assert outcomes=={'70':{'run_attempt':2,'workflow_conclusion':conclusion}}
    assert sum(v['origin'] is not None for v in row['shard_provenance'].values())==22
    assert c._ci_stamp(root,api,binding,proof,policy,row)==(stamp,outcomes)
    old_catalog[2]['expired']=True
    with pytest.raises(s.ReuseInvalidation):c._ci_stamp(root,api,binding,proof,policy,row)


def test_postmerge_reused_gate_reverifies_original(composed):
    f=composed
    row=f.host('unit','push');assert row['mode']=='reused'
    git(f.root,'checkout','feature')
    f.selection['gates']['unit']={'event':'push','run_id':f.api.ids[42,'push'],'run_attempt':1}
    result=f.compose();assert result['composition_qualified'],result
    unit=next(row for row in result['source_evidence'] if row['gate']=='unit')
    assert unit['original']['workflow_conclusion']=='failure' and unit['workflow_conclusion']=='success'
    assert unit['state']=='INPUT_EQUIVALENT_REUSED'
    remove_proof(f,'unit','pull_request')
    result=f.compose();assert not result['composition_qualified'] and 'unit' in result['fresh_required']
