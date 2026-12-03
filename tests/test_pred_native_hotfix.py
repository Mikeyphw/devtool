"""Pre-D regression matrix; real Git/PTY and controlled REST, no live mutation."""
from pathlib import Path
import io
import json
import os
import subprocess
import sys
from unittest.mock import patch
from urllib.error import HTTPError

import pytest

from devtool.recovery import engine as rr, operational as op, provider, credentials
from devtool.transaction_worktree import (prepare_transaction_worktree, cleanup_transaction_worktree,
                                         worktree_changed_paths, sync_paths, TransactionWorktreeError)
from devtool import launcher_contract_v3 as launcher


def git(root, *args):
    return subprocess.check_output(['git','-C',str(root),*args],text=True,stderr=subprocess.STDOUT).strip()


def repo(path):
    path.mkdir();git(path,'init','-q');git(path,'config','user.name','Fixture');git(path,'config','user.email','test@example.invalid')
    (path/'base.txt').write_text('pinned\n');git(path,'add','.');git(path,'commit','-qm','base')
    return path


def test_branch_protection_exact_payload_and_verified_readback(tmp_path):
    original={'required_status_checks':{'strict':True,'contexts':['legacy','bound','any'],
                'checks':[{'context':'bound','app_id':15368},{'context':'any','app_id':None}]},
              'enforce_admins':{'enabled':True},'required_pull_request_reviews':None,'restrictions':None,
              'allow_force_pushes':{'enabled':False},'allow_deletions':{'enabled':False}}
    expected=rr.normalized_protection_payload(original)
    assert expected['required_status_checks']=={'strict':True,'contexts':[],'checks':[
        {'context':'any','app_id':-1},{'context':'bound','app_id':15368},{'context':'legacy','app_id':-1}]}
    calls=[];current=None
    def api(path,method='GET',payload=None,**kw):
        nonlocal current
        if path.endswith('/required_signatures'):
            assert method=='GET'
            return None
        assert path=='repos/x/y/branches/main/protection'
        if method=='PUT':
            assert payload==expected
            current=original
            calls.append(method)
        return current
    with patch.object(rr,'api',side_effect=api):
        rr.restore_repository_rules_and_keys('x/y',{'branch_protections':{'main':original}}, {}, tmp_path)
        rr.restore_repository_rules_and_keys('x/y',{'branch_protections':{'main':original}}, {}, tmp_path)
    assert calls==['PUT']
    changed=json.loads(json.dumps(original));changed['required_status_checks']['checks'][0]['app_id']=None
    with pytest.raises(rr.Refused,match='protection differs'):rr.verify_protection(original,changed)


@pytest.mark.parametrize('app',[True,0,-2,'15368',[]])
def test_invalid_protection_binding_refused(app):
    with pytest.raises(rr.Refused,match='App ID'):
        rr._protection_checks({'strict':True,'checks':[{'context':'build','app_id':app}]})


def test_422_diagnostic_does_not_echo_provider_secrets():
    secret='private-credential-body'
    exc=HTTPError('https://api.github.com/repos/x/y/branches/main/protection',422,'raw '+secret,
                  {'X-GitHub-Request-Id':'AB12:CD34'},io.BytesIO(json.dumps({'message':secret,'errors':[
                      {'field':'app_id','code':'invalid','message':secret}, {'field':secret,'code':secret}]}).encode()))
    detail=provider._http_diagnostic(exc,'PUT','/repos/x/y/branches/main/protection')
    assert all(s in detail for s in ('422','method=PUT','repository/branches/<branch>/protection','app_id:invalid','AB12:CD34'))
    assert secret not in detail


def test_backup_checkpoint_resume_and_exact_attempt_pagination(tmp_path):
    rows=[{'id':i,'head_sha':'a'*40,'run_attempt':2,'status':'completed'} for i in range(1,5)]
    calls=[]; fail=True
    def api(path,**kw):
        nonlocal fail
        run=int(path.split('/runs/')[1].split('/')[0]);page=int(path.split('page=')[-1]);calls.append((run,page))
        assert '/attempts/2/jobs?' in path
        if run==3 and fail:raise rr.Refused('interrupted read')
        jobs=[{'id':run*1000+i,'head_sha':'a'*40,'run_id':run,'run_attempt':2} for i in range(105 if run==2 else 1)]
        return {'total_count':len(jobs),'jobs':jobs[(page-1)*100:page*100]}
    with patch.object(rr,'api',side_effect=api):
        with pytest.raises(rr.Refused,match='interrupted'):rr.backup_action_jobs('x/y',tmp_path,rows)
        assert calls==[(1,1),(2,1),(2,2),(3,1)]
        fail=False;calls.clear();rr.backup_action_jobs('x/y',tmp_path,rows)
        assert calls==[(3,1),(4,1)]
        calls.clear();rr.backup_action_jobs('x/y',tmp_path,rows);assert not calls
        receipt=rr.read_json(tmp_path/'job-coverage.json');assert receipt['runs']==4 and receipt['receipts']['2']['jobs']==105
        (tmp_path/'jobs/2.json').write_text('[]')
        with pytest.raises(rr.Refused,match='checkpoint mismatch'):rr.backup_action_jobs('x/y',tmp_path,rows)
        assert not calls


@pytest.mark.parametrize('payload',[{'jobs':[]},{'total_count':1,'jobs':[]},{'total_count':0,'jobs':[{}]},{'total_count':True,'jobs':[]}])
def test_job_inventory_refuses_missing_count_or_pages(payload):
    with patch.object(rr,'api',return_value=payload):
        with pytest.raises(rr.Refused,match='pagination'):rr.collect('repos/x/y/actions/runs/1/attempts/1/jobs',key='jobs',strict_count=True)


def test_large_backup_progress_and_all_checkpoints(tmp_path):
    rows=[{'id':i,'head_sha':'b'*40,'run_attempt':1,'status':'completed'} for i in range(1,917)]
    with patch.object(rr,'collect',return_value=[]) as collect,patch.object(rr,'log') as log:
        rr.backup_action_jobs('x/y',tmp_path,rows)
        assert collect.call_count==916 and log.call_count==1832
        rr.backup_action_jobs('x/y',tmp_path,rows);assert collect.call_count==916
    assert rr.read_json(tmp_path/'job-coverage.json')['runs']==916


def test_registry_original_git_blob_and_disabled_to_registered_transition(tmp_path):
    source=repo(tmp_path/'source');p='.github/workflows/ci.yml';f=source/p;f.parent.mkdir(parents=True);f.write_text('name: CI\n')
    git(source,'add','.');git(source,'commit','-qm','workflow');sha=git(source,'rev-parse','HEAD');blob=git(source,'rev-parse','HEAD:'+p)
    root=tmp_path/'session';backup=root/'primary';branch=git(source,'branch','--show-current');branchref='refs/heads/'+branch
    rr.write_json(backup/'repo.json',{'default_branch':branch});rr.write_json(backup/'source-refs.json',{branchref:sha})
    rr.write_json(backup/'actions/workflows.json',[{'path':p,'state':'active'}]);git(source,'bundle','create',str(backup/'source.bundle'),'--all')
    state={'repo':'x/y','session_id':root.name,'schema':1,'stage':'actions-intent'};registry=[];tip=sha
    def api(endpoint,**kw):
        assert endpoint=='repos/x/y/contents/'+p+'?ref='+sha
        return {'path':p,'type':'file','sha':blob}
    with patch.object(rr,'get_new_repo',return_value={'default_branch':branch,'id':42}),patch.object(rr,'live_refs',side_effect=lambda *_:{branchref:tip}),patch.object(rr,'api',side_effect=api),patch.object(rr,'collect',side_effect=lambda *a,**k:registry.copy()):
        rr.refresh_workflow_registry(root,state,enabled=False)
        assert state['unregistered_workflows'][p]['reason']=='registration-deferred-actions-disabled'
        registry.append({'path':p,'id':8,'state':'active'})
        rr.refresh_workflow_registry(root,state,enabled=True)
        assert state['unregistered_workflows']=={} and state['workflow_registry_source']['sha']==sha
        assert len(state['workflow_registration_history'])==1
        tip='f'*40
        with pytest.raises(rr.Refused,match='restored exact original'):rr.refresh_workflow_registry(root,state,enabled=True)


def fixture_gitlinks(tmp_path):
    leaf=repo(tmp_path/'leaf');nested=repo(tmp_path/'nested');parent=repo(tmp_path/'parent')
    git(nested,'-c','protocol.file.allow=always','submodule','add',str(leaf),'deep/leaf');git(nested,'commit','-qam','nested pin')
    git(parent,'-c','protocol.file.allow=always','submodule','add',str(nested),'third_party/shared');git(parent,'commit','-qam','pin')
    git(parent,'-c','protocol.file.allow=always','submodule','update','--init','--recursive')
    return parent


def test_offline_recursive_gitlink_isolation_dirty_primary_unchanged(tmp_path):
    parent=fixture_gitlinks(tmp_path);mod=parent/'third_party/shared';leaf=mod/'deep/leaf'
    (leaf/'base.txt').write_text('private dirty checkout');(mod/'untracked').write_text('never copied')
    before=git(parent,'status','--porcelain','--ignore-submodules=none');config=(parent/'.git/config').read_bytes()
    tx=tmp_path/'transaction';tx.mkdir();head=git(parent,'rev-parse','HEAD')
    isolation=prepare_transaction_worktree(parent,tx,transaction_id='fixture',git_state={'is_git_repo':True,'initial_head':head},requested='worktree')
    try:
        root=Path(isolation['execution_root']);isolated=root/'third_party/shared/deep/leaf'
        assert (isolated/'base.txt').read_text()=='pinned\n' and not (root/'third_party/shared/untracked').exists()
        assert [x['path'] for x in isolation['submodules']]==['third_party/shared','third_party/shared/deep/leaf']
        assert git(root,'status','--porcelain','--ignore-submodules=none')==''
        (isolated/'base.txt').write_text('dirty isolated')
        with pytest.raises(TransactionWorktreeError,match='Submodule changes'):worktree_changed_paths(root)
        with pytest.raises(TransactionWorktreeError,match='Submodule integration'):sync_paths(root,parent,['third_party'])
        assert (leaf/'base.txt').read_text()=='private dirty checkout'
    finally:cleanup_transaction_worktree(parent,isolation)
    assert not Path(isolation['execution_root']).exists()
    assert (parent/'.git/config').read_bytes()==config and git(parent,'status','--porcelain','--ignore-submodules=none')==before


def test_offline_missing_pin_refuses_and_cleans_without_remote_fetch(tmp_path):
    parent=fixture_gitlinks(tmp_path);head=git(parent,'rev-parse','HEAD')
    git(parent,'submodule','deinit','-f','--all');tx=tmp_path/'transaction';tx.mkdir()
    import shutil
    shutil.rmtree(parent/'.git/modules/third_party/shared')
    with pytest.raises(TransactionWorktreeError,match='Missing offline pinned submodule object closure'):
        prepare_transaction_worktree(parent,tx,transaction_id='fixture',git_state={'is_git_repo':True,'initial_head':head},requested='worktree')
    assert not (tx/'worktree').exists() and git(parent,'rev-parse','HEAD')==head


def test_discovery_noninteractive_saves_only_candidate_names(tmp_path,monkeypatch):
    root=tmp_path/'session';backup=root/'primary'
    rr.write_json(backup/'configuration.json',{'secrets':{'actions':[]},'environments':{}})
    rr.write_json(backup/'dependency-audit.json',{'referenced_secret_names':['CI_PAT','GITHUB_TOKEN']})
    rr.write_json(backup/'MANIFEST.json',{})
    monkeypatch.setenv('CI_PAT','secret-value-never-persisted')
    with patch.object(sys.stdin,'isatty',return_value=False):
        with pytest.raises(rr.Refused,match='credential discovery saved'):credentials.discover_policy(root,{'repo':'x/y'})
    text=(root/'credential-discovery.json').read_text();assert 'CI_PAT' in text and 'secret-value-never-persisted' not in text
    assert not (root/'credential-policy.json').exists()


def test_native_live_inherits_real_terminal_and_machine_stays_json():
    pexpect=pytest.importorskip('pexpect')
    env={k:v for k,v in os.environ.items() if k not in ('NO_COLOR','CLICOLOR','CI','FORCE_COLOR')};env['TERM']='xterm-256color'
    probe='from devtool.delivery_rich import terminal_rich_enabled; print("NATIVE_TTY="+str(terminal_rich_enabled()))'
    code=f'from devtool.launcher_contract_v3 import exec_cmd; import sys; exec_cmd([sys.executable,"-c",{probe!r}],stage="probe",live=True,tty_live=True)'
    child=pexpect.spawn(sys.executable,['-B','-c',code],env=env,encoding='utf-8',timeout=25)
    try:
        child.expect_exact('NATIVE_TTY=True');child.expect(pexpect.EOF)
    finally:child.close()
    assert child.exitstatus==0
    cp=subprocess.run([sys.executable,'-B','-c',code],env=env,capture_output=True,text=True,timeout=25)
    assert cp.returncode==0 and 'NATIVE_TTY=False' in cp.stdout
    with patch.dict(os.environ,{'NO_COLOR':'1'},clear=True):assert launcher.safe_env()['NO_COLOR']=='1'


def test_offline_deinitialized_cache_remains_usable(tmp_path):
    parent=fixture_gitlinks(tmp_path);head=git(parent,'rev-parse','HEAD')
    git(parent,'submodule','deinit','-f','--all');tx=tmp_path/'transaction';tx.mkdir()
    before=(parent/'.git/config').read_bytes()
    isolation=prepare_transaction_worktree(parent,tx,transaction_id='fixture',git_state={'is_git_repo':True,'initial_head':head},requested='worktree')
    try:
        assert (Path(isolation['execution_root'])/'third_party/shared/deep/leaf/base.txt').read_text()=='pinned\n'
    finally:cleanup_transaction_worktree(parent,isolation)
    assert (parent/'.git/config').read_bytes()==before and not (parent/'third_party/shared/.git').exists()


def test_guided_credential_scope_requires_explicit_confirmation(tmp_path):
    root=tmp_path/'session';backup=root/'primary'
    rr.write_json(backup/'configuration.json',{'secrets':{'actions':[]},'environments':{}})
    rr.write_json(backup/'dependency-audit.json',{'referenced_secret_names':['CI_PAT']})
    rr.write_json(backup/'MANIFEST.json',{})
    with patch.object(sys.stdin,'isatty',return_value=True),patch.object(sys.stdout,'isatty',return_value=True),patch('rich.prompt.Prompt.ask',side_effect=['fine_grained_pat','x/y','OWNER_CI_PAT','actions-secrets','']),patch('rich.prompt.Confirm.ask',side_effect=[False,False]):
        with pytest.raises(rr.Refused,match='not approved'):credentials.discover_policy(root,{'repo':'x/y'})
    assert not (root/'credential-policy.json').exists()
    with patch.object(sys.stdin,'isatty',return_value=True),patch.object(sys.stdout,'isatty',return_value=True),patch('rich.prompt.Prompt.ask',side_effect=['fine_grained_pat','x/y','OWNER_CI_PAT','actions-secrets','']),patch('rich.prompt.Confirm.ask',side_effect=[False,True]):
        path=credentials.discover_policy(root,{'repo':'x/y'})
    assert rr.read_json(path)['credentials'][0]['token_env']=='OWNER_CI_PAT'
    assert rr.read_json(root/'credential-discovery.json')['approved'] is True
