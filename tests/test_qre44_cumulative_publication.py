"""Real Git/native journal tests; hosted provider transport fixtures."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path

import pytest

from devtool import qualification_cumulative_publication as pub
from devtool import delivery_session as ds, delivery_github as gh
from devtool import delivery_qualification as dq
from devtool.delivery_ci_policy import load_policy, POLICY_PATH
from test_delivery_session import git, repo  # noqa: F401
from test_g0b_qualification_scopes import Client


@pytest.fixture
def source(repo, tmp_path):
    git(repo,'switch','main')
    policy = repo/POLICY_PATH
    policy.parent.mkdir()
    policy.write_text(json.dumps({'schema_version':1,'repository':'Mikeyphw/devtool','base_branch':'main',
                                 'event':'pull_request','release_qualification':'separate',
                                 'required_workflows':[{'name':dq._WORKFLOW_NAME,'workflow_id':700}]}))
    workflow=repo/dq._WORKFLOW_PATH
    workflow.parent.mkdir(parents=True)
    workflow.write_bytes((Path(__file__).resolve().parents[1]/dq._WORKFLOW_PATH).read_bytes())
    git(repo,'add','.');git(repo,'commit','-m','policy')
    base=git(repo,'rev-parse','HEAD')
    git(repo,'switch','-C','feature/test',base)
    (repo/'sample.txt').write_text('two\n');git(repo,'add','.');git(repo,'commit','-m','candidate')
    args={'base':'main','base_sha':base,'head_sha':git(repo,'rev-parse','HEAD'),'tree':git(repo,'rev-parse','HEAD^{tree}')}
    return repo,args,tmp_path/'sessions'


def test_exact_native_journal_and_replay_refusal(source):
    root,args,state=source; item=pub.candidate(root,**args)
    with ThreadPoolExecutor(max_workers=4) as pool:
        ids=list(pool.map(lambda _:pub.start_or_resume(item,state_root=state)['id'],range(4)))
    assert len(set(ids))==1
    sid=ids[0]; calls=[]
    def probe(_,branch):return args['base_sha'] if branch=='main' else None
    def uncertain(*_):calls.append('push');raise OSError('lost')
    for _ in range(2):
        assert pub.start_or_resume(item,state_root=state)['id']==sid
        with pytest.raises(ds.DeliverySessionError):
            gh.push(sid,yes=True,state_root=state,remote_probe=probe,git_push=uncertain)
    assert calls==['push'] and len(ds.status(sid,state_root=state)['intents'])==1
    confirmed=gh.push(sid,yes=True,state_root=state,remote_probe=lambda _,b:args['base_sha'] if b=='main' else args['head_sha'],git_push=uncertain)
    assert not confirmed['pushed_now'] and ds.status(sid,state_root=state)['resumable']


def test_wrong_candidate_and_conflicting_journal(source):
    root,args,state=source;item=pub.candidate(root,**args)
    pub.start_or_resume(item,state_root=state)
    with pytest.raises(ds.DeliverySessionError,match='journal differs'):
        pub.start_or_resume({**item,'base_sha':'a'*40},state_root=state)
    (root/'sample.txt').write_text('dirty')
    with pytest.raises(ds.DeliverySessionError,match='dirty'):
        pub.candidate(root,**args)


def test_required_policy_cannot_be_weakened(source):
    root,args,_=source
    p=root/POLICY_PATH;p.write_text(p.read_text().replace('700','701'))
    git(root,'add','.');git(root,'commit','-m','policy change')
    args.update(head_sha=git(root,'rev-parse','HEAD'),tree=git(root,'rev-parse','HEAD^{tree}'))
    with pytest.raises(ds.DeliverySessionError,match='policy changed'):
        pub.candidate(root,**args)


def test_pr_ci24_reuses_original_required_run(source):
    root,args,_=source; item=pub.candidate(root,**args)
    api=Client(item,123); original=api.get_run
    api.get_run=lambda repo,rid:{**original(repo,rid),'event':'pull_request',
        'repository':{'full_name':item['repository']},'pull_requests':[{'number':4,'head':{'sha':item['head_sha']}}]}
    pr={'number':4}; merge='a'*40
    ci={'runs':[gh._ci_candidate(api.get_run(item['repository'],123),item,pr,merge)]}
    policy=load_policy(root,expected_repository=item['repository'],expected_base='main')
    def read():return pub.pr_ci24(api,item,pr,merge,policy,ci)
    report=read();assert report['passed'] and report['shards_passed']==24 and report['artifacts_verified']==25
    assert report['event']=='pull_request' and not report['manual_dispatch_required']
    missing=api.jobs.pop();assert not read()['passed'];api.jobs.append(missing)
    api.artifacts[0]['expired']=True;assert not read()['passed'];api.artifacts[0]['expired']=False
    api.att=2;assert not read()['passed'];api.att=1
    before=api.get_run; counter=iter([1,2]);api.get_run=lambda repo,rid:{**before(repo,rid),'run_attempt':next(counter)}
    assert not read()['passed']


def test_base_history_is_not_candidate_credit(source,monkeypatch):
    root,args,_=source;item=pub.candidate(root,**args)
    selection={'repository':item['repository'],'branch':'main','review_head':args['base_sha']}
    monkeypatch.setattr(pub.history,'plan',lambda *_:{'review_head':args['base_sha'],'qualification_conferred':False,'skip_authorized':False,'historical_reused':['unit'],'fresh_required':['lint']})
    assert pub.historical_plan(root,None,None,selection,item)['state']=='BASE_HISTORY_ADVISORY'
    with pytest.raises(ds.DeliverySessionError,match='published base'):
        pub.historical_plan(root,None,None,{**selection,'review_head':args['head_sha']},item)


def test_plan_without_session_or_remote_mutation(source):
    root,args,state=source
    class Provider:
        def _get(self,path):
            assert '/branches/main' in path
            return {'commit':{'sha':args['base_sha']}}
    result=pub.reconcile(root,Provider(),**args,state_root=state)
    assert result['state']=='PLANNED' and not result['dispatch_performed'] and not state.exists()


def test_full_native_publication_resume_and_ci24(source, monkeypatch):
    from copy import deepcopy
    from datetime import datetime, timezone
    root,args,state=source; item=pub.candidate(root,**args)
    class Provider(Client):
        def __init__(self):
            super().__init__(item,123)
            self._token='fixture'; self.posts=0; self.pushed=0; self.remote=None; self.prs=[]
            self.created=datetime.now(timezone.utc).isoformat()
        def workflow(self,repo,identity):
            assert identity in ('700',dq._WORKFLOW_FILE)
            return {'id':700,'state':'active','name':dq._WORKFLOW_NAME,'path':dq._WORKFLOW_PATH}
        def _get(self,path):
            if path.endswith('/branches/main'):
                return {'protected':False,'commit':{'sha':args['base_sha']}}
            if '/branches/' in path:
                return {'commit':{'sha':self.remote}}
            if path.endswith('/merge'):
                return {'object':{'sha':'c'*40}}
            if path.endswith('/pulls/4'):
                return deepcopy(self.prs[0])
            raise AssertionError(path)
        def branch_rules(self,*_):return []
        def get_run(self,repo,rid):
            return {**super().get_run(repo,rid),'repository':{'full_name':item['repository']},
                    'event':'pull_request','created_at':self.created,
                    'pull_requests':[{'number':4,'head':{'sha':item['head_sha']}}]}
        def _paged(self,*_,**kw):return [self.get_run(item['repository'],123)]
        def create(self):
            self.posts+=1
            self.prs=[{'number':4,'state':'open','created_at':self.created,'updated_at':self.created,
                       'head':{'sha':self.remote,'ref':item['head'],'label':'Mikeyphw:'+item['head'],
                               'repo':{'full_name':item['repository']}},
                       'base':{'sha':args['base_sha'],'ref':'main','repo':{'full_name':item['repository']}},
                       'merge_commit_sha':'c'*40}]
            return deepcopy(self.prs[0])
    api=Provider(); original=gh.push
    def git_push(*_):api.pushed+=1;api.remote=args['head_sha'];return 0
    def push(*a,**kw):
        return original(*a,**{**kw,'remote_probe':lambda _,b:args['base_sha'] if b=='main' else api.remote,'git_push':git_push})
    monkeypatch.setattr(gh,'push',push)
    monkeypatch.setattr(gh,'pull_requests',lambda *a,**kw:deepcopy(api.prs))
    monkeypatch.setattr(gh,'_github_request',lambda c,method,*_:api.create() if method=='POST' else pytest.fail(method))
    def run():return pub.reconcile(root,api,**args,publish=True,state_root=state)
    a=run();assert a['state']=='PREMERGE_CI_PASSED',a
    b=run();assert b['session_id']==a['session_id'] and b['state']=='PREMERGE_CI_PASSED'
    assert api.pushed==api.posts==1 and not b['dispatch_performed']
    assert not b['push']['pushed_now'] and not b['pr']['created_now']
    api.conclusion='failure'
    assert run()['state']=='PUBLISHED_HOSTED_PENDING_OR_FAILED'
    api.prs[0]['state']='closed'
    with pytest.raises(ds.DeliverySessionError,match='PR history conflicts'):run()
    assert api.pushed==api.posts==1
