"""Ancestry-preserving admission and native delivery, using real Git objects."""
from __future__ import annotations
import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest
from devtool import delivery_session as ds, delivery_github as dg
from devtool import native_merge_delivery as md
from devtool.github_app import _check_git_argv, GitHubAppError


def git(root, *args):
    return subprocess.check_output(['git', '-C', str(root), *args], text=True, stderr=subprocess.PIPE).strip()


@pytest.fixture
def merge(tmp_path, monkeypatch):
    monkeypatch.setenv('DEVTOOL_XDG_DIR', str(tmp_path/'private'))
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path/'legacy'))
    repo = tmp_path/'repo'; repo.mkdir(); git(repo, 'init', '-b', 'main')
    git(repo, 'config', 'user.name', 'Fixture'); git(repo, 'config', 'user.email', 'fixture@example.invalid')
    git(repo, 'remote', 'add', 'origin', 'https://github.com/example/fork.git')
    (repo/'root').write_text('root');git(repo,'add','.');git(repo,'commit','-m','root')
    git(repo,'branch','upstream');(repo/'fork').write_text('fork');git(repo,'add','.');git(repo,'commit','-m','fork')
    base = git(repo,'rev-parse','HEAD');base_tree=git(repo,'rev-parse','HEAD^{tree}')
    git(repo,'switch','upstream');(repo/'upstream').write_text('upstream');git(repo,'add','.');git(repo,'commit','-m','upstream')
    upstream=git(repo,'rev-parse','HEAD');upstream_tree=git(repo,'rev-parse','HEAD^{tree}')
    git(repo,'switch','-c','feature/sync',base);git(repo,'merge','--no-ff','-m','integrate',upstream)
    manifest={'schema':md.SCHEMA,'repository':'example/fork','branch':'feature/sync','base_branch':'main',
              'base_commit':base,'base_tree':base_tree,'upstream_commit':upstream,'upstream_tree':upstream_tree,
              'merge_commit':git(repo,'rev-parse','HEAD'),'merge_tree':git(repo,'rev-parse','HEAD^{tree}')}
    return repo,manifest


def start(repo,m):
    return ds.start(repo,base=m['base_branch'],head=m['branch'],base_sha=m['base_commit'],reviewed_merge=m)


def test_plan_start_repeat_and_ordinary_collision(merge,tmp_path):
    repo,m=merge
    planned=ds.plan(repo,base='main',base_sha=m['base_commit'],reviewed_merge=m)
    assert planned['reviewed_merge']==m and not (tmp_path/'private').exists()
    first=start(repo,m); second=start(repo,m)
    assert first['id']==second['id']; assert ds.status(first['id'])['source_binding']=='matching'
    assert len(list((tmp_path/'private'/'delivery'/'sessions').glob('*.json')))==1
    with pytest.raises(ds.DeliverySessionError,match='reconciliation'):ds.start(repo)
    (repo/'fork').write_text('dirty')
    assert ds.status(first['id'])['source_binding']=='unavailable'
    with pytest.raises((RuntimeError,ValueError),match='DIRTY'):start(repo,m)
    with pytest.raises((RuntimeError,ValueError),match='DIRTY'):ds.record_intent(first['id'],'push','one',approved=True)


@pytest.mark.parametrize('key', ['base_tree','upstream_tree','merge_tree','base_commit','upstream_commit','merge_commit','repository','branch'])
def test_mismatched_pin_refused(merge,key):
    repo,m=merge;m[key]='other/fork' if key=='repository' else 'feature/wrong' if key=='branch' else 'f'*40
    with pytest.raises((RuntimeError,ValueError)):start(repo,m)


def test_wrong_parent_order_and_single_parent_refused(merge):
    repo,m=merge
    bad=dict(m,base_commit=m['upstream_commit'],base_tree=m['upstream_tree'],upstream_commit=m['base_commit'],upstream_tree=m['base_tree'])
    with pytest.raises(ValueError,match='parent'):start(repo,bad)
    (repo/'new').write_text('new');git(repo,'add','.');git(repo,'commit','-m','ordinary')
    bad=dict(m,merge_commit=git(repo,'rev-parse','HEAD'),merge_tree=git(repo,'rev-parse','HEAD^{tree}'))
    with pytest.raises(ValueError,match='parent'):start(repo,bad)


def test_replace_graft_hidden_index_and_wrong_push_origin(merge):
    repo,m=merge
    git(repo,'replace',m['upstream_commit'],m['base_commit'])
    with pytest.raises(ValueError,match='replacement'):start(repo,m)
    git(repo,'replace','-d',m['upstream_commit'])
    graft=Path(git(repo,'rev-parse','--path-format=absolute','--git-path','info/grafts'));graft.write_text('')
    with pytest.raises(ValueError,match='grafted'):start(repo,m)
    graft.unlink();git(repo,'update-index','--assume-unchanged','fork')
    with pytest.raises(RuntimeError,match='HIDDEN_INDEX'):start(repo,m)
    git(repo,'update-index','--no-assume-unchanged','fork')
    git(repo,'remote','set-url','--push','origin','https://github.com/other/fork.git')
    with pytest.raises(RuntimeError,match='ORIGIN'):start(repo,m)


def test_legacy_existing_session_refuses_duplicate(merge):
    repo,m=merge
    ds.start(repo)
    with pytest.raises(ds.DeliverySessionError,match='reconciliation'):start(repo,m)


def test_cli_digest_and_approval(merge,tmp_path,capsys):
    repo,m=merge; f=tmp_path/'manifest.json';f.write_text(json.dumps(m)); digest=hashlib.sha256(f.read_bytes()).hexdigest()
    args=['--repo',str(repo),'--manifest',str(f),'--sha256',digest]
    assert md.main(['plan',*args])==0;assert json.loads(capsys.readouterr().out)['reviewed_merge']==m
    assert md.main(['start',*args])==2;capsys.readouterr()
    assert md.main(['start',*args,'--approve-session'])==0;result=json.loads(capsys.readouterr().out)
    assert result['reviewed_merge']==m
    f.write_text('{}');assert md.main(['plan',*args])==2


def test_real_two_parent_native_push_and_replay(merge,tmp_path):
    repo,m=merge;remote=tmp_path/'remote.git';remote.mkdir();git(remote,'init','--bare')
    git(repo,'push',str(remote),m['base_commit']+':refs/heads/main')
    sid=start(repo,m)['id'];calls=[]
    def probe(root,branch):
        assert Path(root)==repo
        proc=subprocess.run(['git','-C',str(remote),'rev-parse','--verify','refs/heads/'+branch],capture_output=True,text=True)
        return proc.stdout.strip() if proc.returncode==0 else None
    def publish(root,branch):
        calls.append(branch)
        args=dg._push_argv(branch,create_only=True,reviewed_source=m['merge_commit']);args[3]=str(remote)
        return subprocess.run(['git','-C',root,*args],capture_output=True,text=True)
    assert dg.push(sid,remote_probe=probe,git_push=publish)['state']=='PUSH_REQUIRES_APPROVAL'
    assert calls==[]
    assert dg.push(sid,yes=True,remote_probe=probe,git_push=publish)['pushed_now'] is True
    assert git(remote,'rev-list','--parents','-n','1',m['merge_commit']).split()==[m['merge_commit'],m['base_commit'],m['upstream_commit']]
    assert dg.push(sid,yes=True,remote_probe=probe,git_push=publish)['pushed_now'] is False
    assert calls==['feature/sync']
    assert ds.status(sid)['remote_verified'] is True


def test_remote_drift_refused_without_intent(merge):
    repo,m=merge;sid=start(repo,m)['id']
    for base,head in [('f'*40,None),(m['base_commit'],m['base_commit'])]:
        with pytest.raises(ds.DeliverySessionError,match='Reviewed merge'):
            dg.push(sid,yes=True,remote_probe=lambda root,branch:base if branch=='main' else head,
                    git_push=lambda *_:pytest.fail('unexpected write'))
    assert ds.status(sid)['intents']==[]


def test_exact_refspec_app_scope(merge):
    _,m=merge;args=dg._push_argv(m['branch'],create_only=True,reviewed_source=m['merge_commit'])
    assert args[-1]==m['merge_commit']+':refs/heads/'+m['branch']
    _check_git_argv(args,'branch_write_workflows');_check_git_argv(args,'branch_write')
    with pytest.raises(GitHubAppError):_check_git_argv(args,'repository_read')
    with pytest.raises(GitHubAppError):_check_git_argv([*args[:2],'origin',args[-1]],'branch_write')
    with pytest.raises(GitHubAppError):_check_git_argv([*args[:2],args[2]+'a',*args[3:]],'branch_write')
    with pytest.raises(ds.DeliverySessionError):dg._push_argv(m['branch'],reviewed_source=m['merge_commit'])


def test_bundle_prepare_exact_idempotent_no_base_mutation(merge,tmp_path):
    source,m=merge;bundle=tmp_path/'merge.bundle'
    git(source,'bundle','create',str(bundle),'refs/heads/'+m['branch'],'^'+m['base_commit'])
    target=tmp_path/'target'
    subprocess.run(['git','clone','--no-local','--single-branch','--branch','main',str(source),str(target)],check=True,capture_output=True)
    git(target,'remote','set-url','origin','https://github.com/example/fork.git')
    assert subprocess.run(['git','-C',str(target),'cat-file','-e',m['upstream_commit']],capture_output=True).returncode != 0
    (target/'local-untracked').write_text('preserve this')
    before=(git(target,'rev-parse','HEAD'),git(target,'status','--porcelain'),git(target,'branch','--show-current'))
    digest=hashlib.sha256(bundle.read_bytes()).hexdigest();dest=tmp_path/'candidate'
    with pytest.raises(ValueError,match='SHA-256'):md.prepare(target,dest,m,bundle,'0'*64)
    assert not dest.exists()
    assert md.prepare(target,dest,m,bundle,digest)['imported'] is True
    assert md.prepare(target,dest,m,bundle,digest)['imported'] is False
    assert before==(git(target,'rev-parse','HEAD'),git(target,'status','--porcelain'),git(target,'branch','--show-current'))
    assert git(dest,'rev-list','--parents','-n','1','HEAD').split()==[m['merge_commit'],m['base_commit'],m['upstream_commit']]
    assert (target/'local-untracked').read_text()=='preserve this'
    assert start(dest,m)['reviewed_merge']==m
    other=tmp_path/'other.bundle';git(source,'bundle','create',str(other),'refs/heads/main')
    with pytest.raises(ValueError,match='advertise'):md.prepare(target,dest,m,other,hashlib.sha256(other.read_bytes()).hexdigest())


def test_reviewed_merge_closed_pr_not_recreated(merge,monkeypatch):
    repo,m=merge;sid=start(repo,m)['id']
    monkeypatch.setattr(dg,'_pr_head_after_push',lambda *a,**kw:m['merge_commit'])
    monkeypatch.setattr(dg,'_remote_head',lambda *a,**kw:m['base_commit'])
    def inventory(*args,**kwargs):
        assert kwargs['inventory_state']=='all'
        return [{'state':'closed','number':1}]
    monkeypatch.setattr(dg,'pull_requests',inventory)
    monkeypatch.setattr(dg,'_github_request',lambda *a,**kw:pytest.fail('no POST expected'))
    with pytest.raises(ds.DeliverySessionError,match='historical PR'):dg.pr(sid,yes=True,client=object())
    assert ds.status(sid)['intents']==[]
