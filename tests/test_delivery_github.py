"""Current delivery behavior: source binding, mutation safety, CI registration."""
from __future__ import annotations

from pathlib import Path
import json
import subprocess
import pytest

from devtool.delivery_session import DeliverySessionError, start, status, resume
from devtool import delivery_github as target


def git(root, *args):
    p = subprocess.run(['git','-C',str(root),*args],text=True,capture_output=True,check=True)
    return p.stdout.strip()


@pytest.fixture
def session(tmp_path):
    repo = tmp_path/'repo'
    repo.mkdir()
    git(repo,'init','-b','main')
    git(repo,'config','user.name','Testing')
    git(repo,'config','user.email','test@example.invalid')
    (repo/'file').write_text('one\n')
    git(repo,'add','file')
    git(repo,'commit','-m','initial')
    git(repo,'switch','-c','feature/test')
    git(repo,'remote','add','origin','git@github.com:Mikeyphw/devtool.git')
    state=tmp_path/'sessions'
    data=start(repo,state_root=state)
    return data,state


def fake_pr(data,n=18,sha=None):
    return {'number':n,'state':'open',
            'head':{'sha':sha or data['head_sha'],'ref':data['head'],
                    'label':data['repository'].split('/')[0]+':'+data['head'],
                    'repo':{'full_name':data['repository']}},
            'base':{'ref':data['base'],'repo':{'full_name':data['repository']}},
            'merge_commit_sha':'b'*40}


class Client:
    def __init__(self,data,items=(),runs=(),merge=None):
        self.data=data
        self.items=list(items)
        self.raw_runs=list(runs)
        self.merge=merge
        self._token='fake'
        self.posts=0
    def _get(self,path):
        if path.endswith('/pulls/18'):
            return fake_pr(self.data)
        if path.endswith('/merge'):
            if not self.merge:
                raise RuntimeError('ref unavailable')
            return {'object':{'sha':self.merge}}
        return {'commit':{'sha':self.data['head_sha']}}
    def runs(self,slug,*,limit):
        assert slug==self.data['repository'] and limit==100
        return list(self.raw_runs)
    def run_attempt_jobs(self,slug,identity,attempt):
        return [{'id':40,'name':'unit-tests','conclusion':'failure',
                 'steps':[{'name':'pytest','conclusion':'failure'}]}]


def test_push_does_not_retry_after_uncertain_outcome(session):
    data,root=session
    absent=lambda *a:None
    calls=[]
    def uncertain(*a):
        calls.append('push')
        raise OSError('connection lost')
    with pytest.raises(DeliverySessionError,match='uncertain'):
        target.push(data['id'],yes=True,state_root=root,remote_probe=absent,git_push=uncertain)
    assert calls==['push']
    assert not status(data['id'],state_root=root)['resumable']
    with pytest.raises(DeliverySessionError,match='cannot be replayed'):
        target.push(data['id'],yes=True,state_root=root,remote_probe=absent,git_push=uncertain)
    assert calls==['push']


def test_push_read_only_reconciliation_and_remote_drift(session):
    data,root=session
    with pytest.raises(DeliverySessionError,match='differs'):
        target.push(data['id'],yes=True,state_root=root,remote_probe=lambda *a:'b'*40)
    res=target.push(data['id'],state_root=root,remote_probe=lambda *a:data['head_sha'])
    assert res['state']=='PUSH_VERIFIED' and not res['pushed_now']


def test_push_approval_and_verified_remote_confirm(session):
    data,root=session
    probe=[None,data['head_sha']]
    def remote(_, branch):
        return data['head_sha'] if branch==data['base'] else probe.pop(0)
    # Missing remote branch does not itself authorize git push.
    assert target.push(data['id'],state_root=root,remote_probe=lambda *a:None)['state']=='PUSH_REQUIRES_APPROVAL'
    pushed=[]
    result=target.push(data['id'],yes=True,state_root=root,remote_probe=remote,
                       git_push=lambda *a:pushed.append(True) or 0)
    assert result['state']=='PUSH_VERIFIED' and pushed == [True]
    assert status(data['id'],state_root=root)['resumable']
    assert status(data['id'],state_root=root)['remote_verified'] is True


def test_confirmed_push_backfills_verified_remote_without_replay(session):
    from devtool.delivery_session import _read, _write
    data,root=session
    seq=[None,data['head_sha']]
    assert target.push(data['id'],yes=True,state_root=root,
                       remote_probe=lambda _,branch:data['head_sha'] if branch==data['base'] else seq.pop(0), git_push=lambda *a:0)['pushed_now']
    path=root/(data['id']+'.json')
    original=_read(path)
    assert original['remote_verified'] is True
    original['remote_verified']=False
    original['events']=[e for e in original['events'] if e.get('kind')!='remote_head_verified']
    _write(path,original)
    assert status(data['id'],state_root=root)['remote_verified'] is False
    events_before=status(data['id'],state_root=root)['events_count']
    reconciled=target.push(data['id'],state_root=root,
                           remote_probe=lambda *a:data['head_sha'])
    assert reconciled['pushed_now'] is False
    now=status(data['id'],state_root=root)
    assert now['remote_verified'] is True
    assert now['events_count']==events_before+1
    assert target.push(data['id'],state_root=root,
        remote_probe=lambda *a:data['head_sha'])['pushed_now'] is False
    assert status(data['id'],state_root=root)['events_count']==now['events_count']


def test_wrong_push_key_and_failed_push_never_qualify_remote(session):
    from devtool.delivery_session import record_intent, confirm_intent
    data,root=session
    wrong='wrong-repo:refs/heads/'+data['head']+':'+data['head_sha']
    record_intent(data['id'],'push',wrong,approved=True,state_root=root)
    with pytest.raises(DeliverySessionError,match='exact origin/ref/HEAD'):
        confirm_intent(data['id'],'push',wrong,{'head_sha':data['head_sha']},state_root=root)
    assert status(data['id'],state_root=root)['remote_verified'] is False


def test_failed_push_cannot_persist_remote_qualification(session):
    data,root=session
    with pytest.raises(DeliverySessionError,match='uncertain'):
        target.push(data['id'],yes=True,state_root=root,remote_probe=lambda *a:None,
                    git_push=lambda *a:1)
    assert status(data['id'],state_root=root)['remote_verified'] is False


def test_pr_existing_does_not_post_and_binds_exact_source(session,monkeypatch):
    data,root=session
    cli=Client(data,items=[fake_pr(data)])
    monkeypatch.setattr(target,'pull_requests',lambda client,slug,head,base:cli.items)
    result=target.pr(data['id'],state_root=root,client=cli)
    assert result['state']=='PR_VERIFIED' and not result['created_now']
    assert status(data['id'],state_root=root)['pr']['number']==18
    cli.items=[fake_pr(data,sha='b'*40)]
    with pytest.raises(DeliverySessionError,match='Existing PR head differs'):
        target.pr(data['id'],state_root=root,client=cli)


def test_pr_post_once_and_verify_with_read_after_write(session,monkeypatch):
    data,root=session
    cli=Client(data)
    def listing(*a):return cli.items
    def create(client,method,path,payload=None):
        assert method=='POST'
        cli.posts+=1
        cli.items=[fake_pr(data)]
        return fake_pr(data)
    monkeypatch.setattr(target,'pull_requests',listing)
    monkeypatch.setattr(target,'_github_request',create)
    assert target.pr(data['id'],client=cli,state_root=root)['state']=='PR_REQUIRES_APPROVAL'
    result=target.pr(data['id'],yes=True,client=cli,state_root=root,title='Delivery test')
    assert result['created_now'] and cli.posts==1
    assert status(data['id'],state_root=root)['resumable']
    again=target.pr(data['id'],yes=True,client=cli,state_root=root)
    assert not again['created_now'] and cli.posts==1


def test_uncertain_pr_post_cannot_be_retried(session,monkeypatch):
    data,root=session
    cli=Client(data)
    monkeypatch.setattr(target,'pull_requests',lambda *a:[])
    def unknown(*a,**kw):
        cli.posts+=1
        raise DeliverySessionError('PR POST outcome uncertain')
    monkeypatch.setattr(target,'_github_request',unknown)
    with pytest.raises(DeliverySessionError,match='uncertain'):
        target.pr(data['id'],yes=True,client=cli,state_root=root)
    with pytest.raises(DeliverySessionError,match='do not retry'):
        target.pr(data['id'],yes=True,client=cli,state_root=root)
    assert cli.posts==1 and not status(data['id'],state_root=root)['resumable']


def run(data,*,name='Unit CI',event='push',sha=None,status='completed',conclusion='success',rid=12,prs=None):
    return {'id':rid,'event':event,'head_branch':data['head'],'head_sha':sha or data['head_sha'],
            'name':name,'workflow_id':200,'status':status,'conclusion':conclusion,
            'repository':{'full_name':data['repository']},
            'run_attempt':1,'pull_requests':prs or []}


def test_missing_registration_is_pending_not_a_failure(session):
    data,root=session
    cli=Client(data)
    res=target.observe_ci(data['id'],client=cli,state_root=root,required=('Unit CI',),
                          checks=2,interval=1,sleep=lambda x:None)
    assert res['state']=='WAITING_REGISTRATION' and res['missing']==['Unit CI']
    assert res['release_qualified'] is False
    assert [x['state'] for x in res['history']]==['WAITING_REGISTRATION']*2
    assert status(data['id'],state_root=root)['ci']['checks_qualified'] is False


def test_ci_appears_later_after_unrelated_runs(session):
    data,root=session
    wrong=run(data,sha='e'*40,rid=11)
    good=run(data,rid=15)
    cli=Client(data)
    sequences=[[wrong],[wrong,good]]
    cli.runs=lambda *a,**k:sequences.pop(0)
    result=target.observe_ci(data['id'],client=cli,state_root=root,
                             required=('Unit CI',),checks=3,interval=1,sleep=lambda x:None)
    assert result['state']=='REQUIRED_CHECKS_PASSED' and result['poll']==2
    assert [x['state'] for x in result['history']]==['WAITING_REGISTRATION','REQUIRED_CHECKS_PASSED']


def test_ci_pr_merge_ref_must_be_current_and_source_attested(session):
    data,root=session
    from devtool.delivery_session import record_pr_observation
    record_pr_observation(data['id'],{'number':18,'head':data['head'],'base':data['base'],
                          'head_sha':data['head_sha'],
                          'url':f"https://github.com/{data['repository']}/pull/18"},state_root=root)
    verified_merge='c'*40
    cli=Client(data,merge=verified_merge,runs=[run(data,event='pull_request',sha=verified_merge,rid=100)])
    result=target.observe_ci(data['id'],client=cli,state_root=root,required=('Unit CI',))
    assert result['state']=='REQUIRED_CHECKS_PASSED'
    cli.merge='d'*40
    result=target.observe_ci(data['id'],client=cli,state_root=root,required=('Unit CI',))
    assert result['state']=='WAITING_REGISTRATION'


def test_ci_completed_failure_extracts_exact_step(session):
    data,root=session
    cli=Client(data,runs=[run(data,conclusion='failure')])
    result=target.observe_ci(data['id'],client=cli,state_root=root,required=('Unit CI',))
    assert result['state']=='CHECKS_FAILED'
    assert result['failures'][0]['jobs'][0]['steps']==['pytest']


def test_no_required_check_cannot_qualify(session):
    data,root=session
    cli=Client(data,runs=[run(data)])
    result=target.observe_ci(data['id'],client=cli,state_root=root)
    assert result['state']=='OBSERVED_ONLY' and result['checks_qualified'] is False
    assert not status(data['id'],state_root=root)['ci']['checks_qualified']


def test_safety_bounds_are_enforced_before_network(session):
    data,root=session
    with pytest.raises(DeliverySessionError,match='CI polling limits'):
        target.observe_ci(data['id'],checks=1000,state_root=root)
    with pytest.raises(DeliverySessionError,match='Required workflow'):
        target.observe_ci(data['id'],required=('',),state_root=root)


def test_unauthed_pr_create_refuses_before_intent(session,monkeypatch):
    data,root=session
    cli=Client(data)
    cli._token=None
    monkeypatch.setattr(target,'pull_requests',lambda *a:[])
    with pytest.raises(DeliverySessionError,match='Authenticated GitHub PR write access'):
        target.pr(data['id'],yes=True,state_root=root,client=cli)
    assert status(data['id'],state_root=root)['resumable']

def test_ci_rejects_moved_open_pr(session):
    data,root=session
    from devtool.delivery_session import record_pr_observation
    record_pr_observation(data['id'],{'number':18,'head':data['head'],'base':data['base'],
                          'head_sha':data['head_sha'],
                          'url':f"https://github.com/{data['repository']}/pull/18"},state_root=root)
    cli=Client(data)
    cli._get=lambda path: ({'commit':{'sha':'e'*40}} if '/branches/' in path else fake_pr(data))
    with pytest.raises(DeliverySessionError,match='Remote branch moved'):
        target.observe_ci(data['id'],client=cli,state_root=root,required=('Unit CI',))

def test_unrelated_dispatch_cannot_satisfy_unlinked_required_ci(session):
    data,root=session
    cli=Client(data,runs=[run(data,event='workflow_dispatch')])
    result=target.observe_ci(data['id'],client=cli,state_root=root,required=('Unit CI',))
    assert result['state']=='WAITING_REGISTRATION'


def test_pred_hf02_post_push_visibility_lag(session, monkeypatch):
    data, root = session
    probes = iter([None, None, None, data['head_sha']])
    pushes, reads = [], []
    monkeypatch.setattr(target.time, 'sleep', lambda n: None)
    def remote(_, branch):
        if branch==data['base']:
            return data['head_sha']
        value = next(probes)
        reads.append(value)
        return value
    result = target.push(data['id'], yes=True, state_root=root,
                         remote_probe=remote, git_push=lambda *a: pushes.append(a) or 0)
    assert result['state'] == 'PUSH_VERIFIED'
    assert len(pushes) == 1 and len(reads) == 4
    assert status(data['id'], state_root=root)['remote_verified'] is True


def test_pred_hf02_post_push_competing_ref_refused(session, monkeypatch):
    data, root = session
    probes = iter([None, 'b'*40])
    pushes = []
    # Keep the polling sentinel local: subprocess waits use the shared time module.
    from types import SimpleNamespace
    monkeypatch.setattr(target, 'time', SimpleNamespace(
        sleep=lambda n: pytest.fail('unexpected ref must not be polled')))
    with pytest.raises(DeliverySessionError, match='uncertain'):
        target.push(data['id'], yes=True, state_root=root,
                    remote_probe=lambda _,branch:data['head_sha'] if branch==data['base'] else next(probes), git_push=lambda *a: pushes.append(a) or 0)
    assert len(pushes) == 1


def test_pred_hf02_confirmed_push_api_projection_lag(session, monkeypatch):
    data, root = session
    seq = iter([None, data['head_sha']])
    target.push(data['id'], yes=True, state_root=root, remote_probe=lambda _,branch:data['head_sha'] if branch==data['base'] else next(seq), git_push=lambda *a:0)
    cli = Client(data, items=[fake_pr(data)])
    remote = iter(['b'*40, data['head_sha'], data['head_sha']])
    cli._get = lambda path: {'commit':{'sha':next(remote)}}
    monkeypatch.setattr(target.time,'sleep',lambda n:None)
    monkeypatch.setattr(target,'pull_requests',lambda *a:cli.items)
    assert target.pr(data['id'],state_root=root,client=cli)['state'] == 'PR_VERIFIED'
    assert cli.posts == 0


def test_pred_hf02_confirmed_push_stale_pr_projection(session, monkeypatch):
    data, root = session
    seq = iter([None, data['head_sha']])
    target.push(data['id'], yes=True, state_root=root, remote_probe=lambda _,branch:data['head_sha'] if branch==data['base'] else next(seq), git_push=lambda *a:0)
    assert status(data['id'],state_root=root)['remote_verified'] is True
    cli=Client(data)
    stale=fake_pr(data,sha='b'*40)
    inventory=iter([[stale],[],[fake_pr(data)]])
    monkeypatch.setattr(target.time,'sleep',lambda n:None)
    monkeypatch.setattr(target,'pull_requests',lambda *a:next(inventory))
    out=target.pr(data['id'],yes=True,state_root=root,client=cli)
    assert out['state']=='PR_VERIFIED' and out['created_now'] is False
    assert cli.posts==0


def test_pred_hf02_pr_post_projection_lag_never_reposts(session,monkeypatch):
    data,root=session
    cli=Client(data)
    inventory=iter([[],[],[fake_pr(data)]])
    monkeypatch.setattr(target.time,'sleep',lambda n:None)
    monkeypatch.setattr(target,'pull_requests',lambda *a:next(inventory))
    def post(client,method,path,payload):
        assert method=='POST'
        cli.posts+=1
        return fake_pr(data)
    monkeypatch.setattr(target,'_github_request',post)
    assert target.pr(data['id'],yes=True,client=cli,state_root=root)['created_now']
    assert cli.posts==1


def test_observer_persists_bound_read_health_without_changing_ci_verdict(session):
    from devtool.m6_credential_evidence import capture
    data,root=session
    snap=capture({'repository':data['repository'],'status':'VALID','identity_verified':True,
                  'effective_read_verified':True,'token_expiry_verified':True,
                  'probe_token_capability':'repository_read','observed_at':'2026-12-04T00:00:00Z',
                  'probe_token_expires_at':'2026-12-04T01:00:00Z'},repository=data['repository'],
                 source_sha=data['head_sha'],session_id=data['id'])
    observed=[]
    result=target.observe_ci(data['id'],client=Client(data),state_root=root,auth='app',
        required=('Unit CI',),checks=2,interval=1,sleep=lambda _:None,
        credential_health=snap,progress=observed.append)
    assert result['checks_qualified'] is False and result['state']=='WAITING_REGISTRATION'
    assert len(observed)==2 and all(o['credential_health']==snap for o in observed)
    assert status(data['id'],state_root=root)['ci']['credential_health']==snap
    result=target.observe_ci(data['id'],client=Client(data),state_root=root,auth='auto',
        required=('Unit CI',),credential_health=snap)
    assert 'credential_health' not in result
