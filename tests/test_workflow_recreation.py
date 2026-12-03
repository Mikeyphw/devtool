"""Missing workflow recovery must be add-only and retain native authority."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import subprocess
from unittest.mock import patch

import pytest

from devtool import launcher_v4_author as author, launcher_v4_package as p
from devtool import workflow_recreation as recovery
from devtool.recovery import engine as rr

PATH='.github/workflows/ci.yml'
OTHER='.github/workflows/other.yml'
RAW=b'name: CI\non: [pull_request]\njobs:\n  test:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo reviewed\n'


def git(repo,*args):
    return subprocess.check_output(['git','-C',str(repo),*args],text=True).strip()


def write(repo,path,raw):
    dest=repo/path;dest.parent.mkdir(parents=True,exist_ok=True);dest.write_bytes(raw)


def commit(repo):
    git(repo,'add','.');git(repo,'commit','-qm','fixture change')
    return git(repo,'rev-parse','HEAD')


def pin(repo,config):
    config.update(base_commit=git(repo,'rev-parse','HEAD'),base_tree=git(repo,'rev-parse','HEAD^{tree}'))


@pytest.fixture
def fixture(tmp_path):
    repo=tmp_path/'repo';repo.mkdir();git(repo,'init','-b','main');git(repo,'config','user.name','Fixture');git(repo,'config','user.email','fixture@example.invalid');git(repo,'remote','add','origin','https://github.com/example/consumer.git')
    write(repo,'tests/test_workflow.py',b'from pathlib import Path\ndef test_workflow():\n    root=Path(__file__).resolve().parents[1]\n    assert (root/".github/workflows/ci.yml").read_bytes().startswith(b"name: CI\\n")\n    assert (root/".github/workflows/other.yml").read_bytes().startswith(b"name: Other\\n")\n')
    write(repo,PATH,RAW);write(repo,OTHER,RAW.replace(b'name: CI',b'name: Other'));source=commit(repo);tree=git(repo,'rev-parse','HEAD^{tree}')
    rows=[{'path':name,'blob':git(repo,'rev-parse',f'{source}:{name}'),'sha256':p.sha((repo/name).read_bytes())} for name in (PATH,OTHER)]
    git(repo,'switch','-c','feature/workflow-recovery');git(repo,'rm',PATH,OTHER);commit(repo)
    conf={'schema':author.AUTHOR_SCHEMA,'repository':'example/consumer','branch':'feature/workflow-recovery','base_branch':'main',
          'project':'Workflow recovery fixture','post_commit':None,'post_tree':None,'runtime_commit':'d'*40,'runtime_tree':'e'*40,
          'entry':'repair','milestone':'M1','roadmap':{'id':'workflow-recovery','revision':'1','milestones':[{'id':'M1','title':'Restore reviewed workflows'}]},
          'name':'workflow-recovery-fixture','commit_message':'fix: restore reviewed workflow','pr_title':'Restore workflow','pr_body':'Reviewed exact source',
          'validation':{'schema':p.PROFILE_SCHEMA,'dependencies':['pytest'],'local_pytest':['tests/test_workflow.py'],'hosted_pytest':[],'hosted_provider':'none'}}
    pin(repo,conf)
    review={'schema':recovery.SCHEMA,'repository':'example/consumer','source_commit':source,'source_tree':tree,'workflows':rows}
    return repo,conf,review


def test_exact_missing_only_read_only(fixture):
    repo,conf,review=fixture;head=git(repo,'rev-parse','HEAD');index=(repo/'.git/index').read_bytes()
    inventory,payload,report=recovery.plan(repo,conf,review)
    assert [x['action'] for x in inventory]==['add','add']
    assert payload[PATH]==RAW and set(payload)=={PATH,OTHER}
    assert all(x['status']=='ADD_REQUIRED' for x in report['workflows'])
    assert report['mutation_performed'] is report['ci_qualified'] is False
    assert git(repo,'rev-parse','HEAD')==head and not git(repo,'status','--porcelain')
    assert (repo/'.git/index').read_bytes()==index and not (repo/PATH).exists()


def test_concurrently_restored_identical_skipped_and_stale_base_refused(fixture):
    repo,conf,review=fixture;write(repo,PATH,RAW);commit(repo)
    with pytest.raises(ValueError,match='base or feature branch differs'):recovery.plan(repo,conf,review)
    pin(repo,conf);inventory,payload,report=recovery.plan(repo,conf,review)
    assert [x['path'] for x in inventory]==[OTHER] and PATH not in payload
    assert report['workflows'][0]['status']=='ALREADY_PRESENT'
    write(repo,OTHER,RAW.replace(b'name: CI',b'name: Other'));commit(repo);pin(repo,conf)
    raw,report=author.author_workflow_recovery(repo,repo.parent/'not-needed',conf,review)
    assert raw is None and all(x['status']=='ALREADY_PRESENT' for x in report['workflows'])


def test_existing_different_workflow_never_overwritten(fixture):
    repo,conf,review=fixture;write(repo,PATH,b'name: new workflow\n');commit(repo);pin(repo,conf)
    with pytest.raises(ValueError,match='no overwrite'):recovery.plan(repo,conf,review)
    assert (repo/PATH).read_bytes()==b'name: new workflow\n' and not git(repo,'status','--porcelain')


@pytest.mark.parametrize('field,value',[
    ('path','.github/workflows/../evil.yml'),('path','.github/workflows/nested/ci.yml'),
    ('blob','f'*40),('sha256','f'*64),('path','tests/test_workflow.py'),
])
def test_invalid_review_refuses(fixture,field,value):
    repo,conf,review=fixture;review['workflows'][0][field]=value
    with pytest.raises(ValueError):recovery.plan(repo,conf,review)
    assert not git(repo,'status','--porcelain')


def test_wrong_source_repository_tree_duplicate_and_dirty_refused(fixture):
    repo,conf,review=fixture
    for bad in ({**review,'repository':'other/consumer'},{**review,'source_tree':'f'*40},{**review,'workflows':review['workflows']*2}):
        with pytest.raises(ValueError):recovery.plan(repo,conf,bad)
    write(repo,PATH,RAW)
    with pytest.raises(RuntimeError,match='DIRTY'):recovery.plan(repo,conf,review)
    assert (repo/PATH).read_bytes()==RAW


def test_real_native_package_is_add_only_and_tree_derived(fixture,monkeypatch):
    # Actual isolated Git postimage, existing package manifest validator and
    # profile source verifier; runtime attestation mocked only at its boundary.
    from types import SimpleNamespace
    from devtool.launcher_v4_native import prove_post_tree
    repo,conf,review=fixture;runtime=repo.parent/'runtime';runtime.mkdir()
    monkeypatch.setattr(author,'attest_runtime',lambda *a,**k: SimpleNamespace(commit='d'*40,tree='e'*40,version='3.2.1'))
    real=author._git
    monkeypatch.setattr(author,'_git',lambda root,*args:'f'*40 if root==runtime else real(root,*args))
    raw,report=author.author_workflow_recovery(repo,runtime,conf,review)
    raw2,_=author.author_workflow_recovery(repo,runtime,conf,review)
    assert raw==raw2
    package=p.load_bytes(raw,p.sha(raw));m,payload=package.native()
    assert set(payload)=={PATH,OTHER} and {x['action'] for x in m['inventory']}=={'add'}
    expected=package.entry(package.current)['post_tree'];prove_post_tree(repo,m,payload,expected)
    assert expected==review['source_tree'] and not git(repo,'status','--porcelain')
    # Simulate a concurrent actual commit: the old package can no longer prove
    # an addition over that new source or be blindly re-authored.
    write(repo,PATH,RAW);commit(repo)
    with pytest.raises(ValueError):author.author_workflow_recovery(repo,runtime,conf,review)


@pytest.fixture
def registry_fixture(tmp_path):
    source=tmp_path/'source';source.mkdir();git(source,'init','-b','main');git(source,'config','user.name','Fixture');git(source,'config','user.email','fixture@example.invalid')
    write(source,PATH,RAW);sha=commit(source);blob=git(source,'rev-parse','HEAD:'+PATH)
    root=tmp_path/'session';backup=root/'primary';rr.write_json(backup/'repo.json',{'default_branch':'main'});rr.write_json(backup/'source-refs.json',{'refs/heads/main':sha})
    rr.write_json(backup/'actions/workflows.json',[{'path':PATH,'state':'active','id':5,'name':'CI'},{'path':OTHER,'state':'active','id':6,'name':'Other'}]);git(source,'bundle','create',str(backup/'source.bundle'),'--all')
    state={'repo':'example/consumer','session_id':root.name,'schema':1,'stage':'actions-intent','created_new_id':42}
    def api(endpoint,**kw):
        assert kw.get('method','GET')=='GET'
        if endpoint=='repos/example/consumer/contents/'+PATH+'?ref='+sha:return {'path':PATH,'type':'file','sha':blob}
        assert endpoint=='repos/example/consumer/contents/'+OTHER+'?ref='+sha;return None
    return root,state,sha,blob,api


def test_registration_waits_for_concurrent_recreation_and_records_identity(registry_fixture):
    root,state,sha,blob,api=registry_fixture
    registered={'path':PATH,'id':17,'state':'active','name':'CI'}
    with patch.object(rr,'get_new_repo',return_value={'id':42,'default_branch':'main'}),patch.object(rr,'live_refs',return_value={'refs/heads/main':sha}),patch.object(rr,'api',side_effect=api),patch.object(rr,'collect',side_effect=[[],[],[registered]]) as collect,patch.object(rr,'time') as recovery_time:
        sleep=recovery_time.sleep
        assert rr.refresh_workflow_registry(root,state,enabled=True)=={PATH:registered}
        assert collect.call_count==3 and sleep.call_count==2
    assert state['unregistered_workflows'][OTHER]['original_git_blob'] is None
    assert PATH not in state['unregistered_workflows']
    assert state['workflow_id_mapping'][PATH]=={'original_id':5,'registered_id':17,'source_blob':blob,'name':'CI','source_sha':sha,'repository_id':42}
    assert state['workflow_registration_observation']=={'attempts':3,'read_only':True,'ci_qualified':False}


def test_registration_disabled_and_exhaustion_remain_unqualified(registry_fixture):
    root,state,sha,blob,api=registry_fixture
    with patch.object(rr,'get_new_repo',return_value={'id':42,'default_branch':'main'}),patch.object(rr,'live_refs',return_value={'refs/heads/main':sha}),patch.object(rr,'api',side_effect=api),patch.object(rr,'collect',return_value=[]) as collect,patch.object(rr,'time') as recovery_time:
        sleep=recovery_time.sleep
        rr.refresh_workflow_registry(root,state,enabled=False);assert collect.call_count==1 and sleep.call_count==0
        rr.refresh_workflow_registry(root,state,enabled=True);assert collect.call_count==5 and sleep.call_count==3
    assert state['unregistered_workflows'][PATH]['reason']=='source-present-identical-but-not-registered'
    assert not state['workflow_id_mapping']


def test_registry_identity_drift_during_retry_refuses(registry_fixture):
    root,state,sha,blob,api=registry_fixture
    extra={'path':'.github/workflows/extra.yml','id':23,'name':'Extra','state':'active'}
    with patch.object(rr,'get_new_repo',return_value={'id':42,'default_branch':'main'}),patch.object(rr,'live_refs',return_value={'refs/heads/main':sha}),patch.object(rr,'api',side_effect=api),patch.object(rr,'collect',side_effect=[[extra],[{**extra,'id':24}]]),patch.object(rr.time,'sleep'):
        with pytest.raises(rr.Refused,match='identity changed'):rr.refresh_workflow_registry(root,state,enabled=True)
    assert 'workflow_id_mapping' not in state


def test_normal_actions_lookup_retries_same_get_and_never_remaps_numeric_id(monkeypatch):
    from devtool import github_actions as ga
    client=ga.GitHubActionsClient(); calls=[]; observations=iter([ga.GitHubResourceUnavailable('missing'),ga.GitHubResourceUnavailable('missing'),{'id':7,'name':'CI','path':PATH}])
    def get(endpoint):
        calls.append(endpoint);result=next(observations)
        if isinstance(result,Exception):raise result
        return result
    monkeypatch.setattr(client,'_get',get);monkeypatch.setattr(ga.time,'sleep',lambda delay:None)
    assert client.workflow('example/consumer',PATH)['id']==7
    assert calls==['/repos/example/consumer/actions/workflows/ci.yml']*3
    monkeypatch.setattr(client,'_get',lambda *a:{'id':8,'path':PATH})
    with pytest.raises(ga.GitHubActionsError,match='ID differs'):client.workflow('example/consumer','7')


def test_normal_actions_lookup_404_budget_and_non404_refusal(monkeypatch):
    from devtool import github_actions as ga
    client=ga.GitHubActionsClient();delays=[];attempts=[]
    monkeypatch.setattr(ga.time,'sleep',delays.append)
    def get(endpoint):
        attempts.append(endpoint);raise ga.GitHubResourceUnavailable('missing')
    monkeypatch.setattr(client,'_get',get)
    with pytest.raises(ga.GitHubActionsError,match='missing or inaccessible'):client.workflow('example/consumer','ci.yml')
    assert len(attempts)==4 and len(delays)==3
    def denied(endpoint):raise ga.GitHubActionsError('access denied')
    monkeypatch.setattr(client,'_get',denied)
    with pytest.raises(ga.GitHubActionsError,match='denied'):client.workflow('example/consumer','ci.yml')
    assert len(delays)==3
