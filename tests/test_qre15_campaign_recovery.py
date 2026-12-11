"""Exact interrupted native dispatch and partial-campaign recovery regressions."""
from copy import deepcopy
import json

import pytest

from devtool import actions_dispatch as dispatch, ci24_shard_reuse as reuse, qualification_workflows as q
from devtool.github_actions import GitHubActionsClient, GitHubActionsError
from test_actions_02_workflow_dispatch import prepared
from test_qre14_execution_reservations import manual  # noqa: F401
from tests.test_eor04_ci24_receipts import source, store  # noqa: F401
from tests.test_qualification_workflows import SLUG
from test_qre08_ci24_shard_reuse import setup  # noqa: F401


def test_native_dispatch_reserves_exact_request_before_post(tmp_path):
    opener = prepared()
    request = 'a' * 32
    result = dispatch.dispatch_workflow(GitHubActionsClient('fixture', opener=opener), 'owner/repo', 'ci.yml', 'main',
        {'mode':'debug'}, execute=True, state_root=tmp_path, reserved_request_id=request,
        expected_dispatch_identity={'repository_id':66,'workflow_id':11,'workflow_path':'.github/workflows/ci.yml'})
    assert result['request_id'] == request
    path = tmp_path/(request+'.json')
    original = path.read_bytes()
    assert json.loads(original)['run_id'] == 3434
    second = prepared()
    with pytest.raises(GitHubActionsError, match='no second POST'):
        dispatch.dispatch_workflow(GitHubActionsClient('fixture', opener=second), 'owner/repo', 'ci.yml', 'main',
            {'mode':'debug'}, execute=True, state_root=tmp_path, reserved_request_id=request)
    assert all(x.get_method()=='GET' for x in second.requests) and path.read_bytes() == original


def test_reserved_route_drift_never_posts(tmp_path):
    opener = prepared()
    with pytest.raises(dispatch.GitHubDispatchPreflightError, match='no dispatch attempted'):
        dispatch.dispatch_workflow(GitHubActionsClient('fixture', opener=opener), 'owner/repo', 'ci.yml', 'main',
            {'mode':'debug'}, execute=True, state_root=tmp_path, reserved_request_id='a'*32,
            expected_dispatch_identity={'repository_id':67,'workflow_id':11,'workflow_path':'.github/workflows/ci.yml'})
    assert all(x.get_method()=='GET' for x in opener.requests) and not list(tmp_path.glob('*.json'))


@pytest.fixture
def interrupted(manual, monkeypatch):
    root, other, head, tree, api, remote, posts = manual
    native_save = q._save
    def stop_after_response(*args, **kwargs):
        if args[2]=='ci24' and args[3].get('run_id') is not None:
            raise KeyboardInterrupt('process ended after correlated dispatch')
        return native_save(*args, **kwargs)
    with monkeypatch.context() as m:
        m.setattr(q, '_save', stop_after_response)
        with pytest.raises(KeyboardInterrupt):
            q.ci24_start(root, client=api, slug=SLUG)
    s = q._ci24_store(other, head, 'feature/source', SLUG)
    row = s.select().row
    assert row['state']=='DISPATCH_OUTCOME_UNKNOWN' and row['run_id'] is None
    request = row['request_id']
    assert row['reserved_request_id']==request and posts==[1]
    path = dispatch._request_root(request)/(request+'.json')
    assert json.loads(path.read_bytes())['run_id']==1234
    return root,other,head,tree,api,remote,posts,s,path


def test_correlated_journal_recovers_across_worktrees(interrupted, monkeypatch):
    root,other,head,tree,api,remote,posts,s,path = interrupted
    remote.update(status='in_progress', conclusion=None)
    journal = path.read_bytes()
    monkeypatch.setattr(q, 'dispatch_workflow', lambda *a,**k:pytest.fail('resume may not dispatch'))
    result=q.ci24_resume(other,client=api,slug=SLUG)
    assert result['run_id']==1234 and result['run_correlated'] and result['state']=='WAITING_REMOTE'
    assert not result['qualification_complete'] and posts==[1]
    assert s.select().row['dispatch_recovery']['state']=='RECOVERED_CORRELATED'
    assert s.select().row['run_attempt']==1 and path.read_bytes()==journal
    assert q.ci24_resume(root,client=api,slug=SLUG)['run_id']==1234


def test_track_recovers_without_dispatch_permission(interrupted, monkeypatch):
    root,other,head,tree,api,remote,posts,s,path = interrupted
    remote.update(status='in_progress',conclusion=None)
    monkeypatch.setattr(q,'_client',lambda _: (api,SLUG))
    monkeypatch.setattr(q,'dispatch_workflow',lambda *a,**k:pytest.fail('unexpected dispatch'))
    result=q.ci24_track(other,approved=False,checks=1,interval=1)
    assert result['run_id']==1234 and result['state']=='WAITING_REMOTE' and posts==[1]


@pytest.mark.parametrize('fault',['missing','uncertain','204','rejected','wrong-input','wrong-workflow','wrong-repo','wrong-source','wrong-attempt'])
def test_interrupted_request_refuses_guess_or_replay(interrupted, fault, monkeypatch):
    root,other,head,tree,api,remote,posts,s,path = interrupted
    row=json.loads(path.read_bytes())
    if fault=='missing':path.unlink()
    elif fault in ('uncertain','204','rejected'):
        row.update(state={'uncertain':'dispatch-outcome-unknown','204':'accepted-uncorrelated','rejected':'rejected-by-api'}[fault],run_id=None)
    elif fault=='wrong-input':row['inputs_sha256']='0'*64
    elif fault=='wrong-workflow':row['workflow_id']=99
    elif fault=='wrong-repo':row['repository_id']=99
    elif fault=='wrong-source':row['pre_dispatch_sha']='0'*40
    elif fault=='wrong-attempt':remote['run_attempt']=2
    if fault!='missing':dispatch._durable_record(path,row)
    monkeypatch.setattr(q,'dispatch_workflow',lambda *a,**k:pytest.fail('no dispatch'))
    if fault in ('missing','uncertain','204','rejected'):
        result=q.ci24_resume(other,client=api,slug=SLUG)
        assert result['qualification_status']=='pending-dispatch-reconciliation' and result['run_id'] is None
    else:
        with pytest.raises(GitHubActionsError):q.ci24_resume(other,client=api,slug=SLUG)
    assert posts==[1] and s.select().row['run_id'] is None


def test_preallocated_request_is_immutable(interrupted):
    *_,s,path=interrupted
    with s.locked():
        previous=s.select(); row=deepcopy(previous.row)
        row['reserved_request_id']=row['request_id']='e'*32
        with pytest.raises(GitHubActionsError,match='request changed'):s.save(row,previous)
        assert s.select().row==previous.row


@pytest.mark.parametrize('conclusion',['cancelled','timed_out'])
def test_partial_original_only_recovers_verified_shard(setup, conclusion):
    root,source,target,api,old,profile,identity,record,catalog,jobs,paths,cfg=setup
    get=api.get_run
    def remote(slug,rid):
        row=get(slug,rid)
        if rid==70:row['conclusion']=conclusion
        return row
    api.get_run=remote
    jobs[:]=[job for job in jobs if job['name'] not in ('CI24 shard 4/24','CI24 aggregate')]
    fp,*_=reuse.inputs(root,target,profile,3)
    origin,_=reuse.original(root,api,profile,identity,3,fp,70)
    assert origin['run_id']==70 and origin['shard']==3
    fp,*_=reuse.inputs(root,target,profile,4)
    with pytest.raises(GitHubActionsError,match='missing'):reuse.original(root,api,profile,identity,4,fp,70)
    jobs[:]=[job for job in jobs if job['name']!='CI24 evidence web']
    fp,*_=reuse.inputs(root,target,profile,3)
    with pytest.raises(GitHubActionsError,match='roster'):reuse.original(root,api,profile,identity,3,fp,70)


def test_terminal_campaign_plan_retains_only_proved_shards(setup):
    root,source,target,api,old,profile,identity,record,catalog,jobs,paths,cfg=setup
    get=api.get_run
    def remote(slug,rid):
        row=get(slug,rid)
        if rid==70:row['conclusion']='cancelled'
        return row
    api.get_run=remote
    # Two missing registrations and one failed job; successful proof bytes
    # remain independently verifiable even though the aggregate is not PASS.
    jobs[:]=[job for job in jobs if job['name'] not in ('CI24 shard 4/24','CI24 aggregate')]
    catalog[4]['expired']=True
    raw=remote(api.repo,70)
    old_record={**record,'source_sha':source,'run_id':70,'run_attempt':2,**old.binding()}
    old_identity=reuse.r.remote_binding(api,old,root,old_record,raw)
    report=reuse.recover_campaign(root,api,old,old_record,raw,old_identity)
    assert report['workflow_conclusion']=='cancelled' and report['aggregate_blocked']
    assert not report['qualification_conferred'] and not report['dispatch_authorized']
    assert {x['shard'] for x in report['fresh_required']}=={2,4,5}
    assert len(report['verified_shards'])==21
    assert reuse.project_recovery(report,{**old_record,'source_tree':old_identity['tree']})==report
    report['qualification_conferred']=True
    assert reuse.project_recovery(report,{**old_record,'source_tree':old_identity['tree']}) is None


def test_first_observed_attempt_survives_interrupted_archive_read(tmp_path, monkeypatch):
    from tests.test_qualification_workflows import fixture_source, start, fake_artifacts, SHA
    root=fixture_source(tmp_path,monkeypatch)
    api,_,posts=start(root,monkeypatch)
    fake_artifacts(monkeypatch,tmp_path)
    with monkeypatch.context() as m:
        def interrupted_download(*a,**kw):
            raise KeyboardInterrupt('observer stopped during archive read')
        m.setattr(q,'verify_download',interrupted_download)
        with pytest.raises(KeyboardInterrupt):q.ci24_resume(root,client=api,slug=SLUG)
    row=q._load(root,SHA,'ci24')
    assert row['run_id']==1234 and row['run_attempt']==1
    assert row['last_observation']['status']=='PENDING' and not q._public_ci(row)['ci_verified']
    api.attempt=2
    with pytest.raises(GitHubActionsError,match='attempt conflict'):q.ci24_resume(root,client=api,slug=SLUG)
    assert q._load(root,SHA,'ci24')['run_attempt']==1
    api.attempt=1
    assert q.ci24_resume(root,client=api,slug=SLUG)['ci_verified'] and posts==[1]


def test_native_terminal_recovery_persists_advisory_plan(setup, monkeypatch):
    root,source,target,api,old,profile,identity,record,catalog,jobs,paths,cfg=setup
    get=api.get_run
    def terminal(slug,rid):
        row=get(slug,rid)
        if rid==77:row['conclusion']='cancelled'
        return row
    api.get_run=terminal
    monkeypatch.setattr(q,'dispatch_workflow',lambda *a,**k:pytest.fail('recovery cannot dispatch'))
    q.ci24_adopt_run(root,run_id=77,client=api,slug=api.repo)
    with pytest.raises(q.CI24ObservationError,match='cancelled'):
        q.ci24_resume(root,client=api,slug=api.repo)
    state=q.qualify_status(root)
    plan=state['ci24_campaign_recovery']
    assert plan['last_recorded_only'] and plan['aggregate_blocked']
    assert plan['run_id']==77 and plan['run_attempt']==2 and not plan['qualification_conferred']
    assert not plan['verified_shards'] and len(plan['fresh_required'])==24
    assert state['ci24_last_observation']['error_code']=='CI24_REMOTE_RUN_CANCELLED'
    assert not q._public_ci(q._load(root,target,'ci24'))['ci_verified']
    def retry(slug,rid):
        row=terminal(slug,rid);row['run_attempt']=3;return row
    api.get_run=retry
    with pytest.raises(GitHubActionsError,match='attempt conflict'):
        q.ci24_resume(root,client=api,slug=api.repo)
    assert q.qualify_status(root)['ci24_campaign_recovery']==plan
