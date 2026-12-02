"""Batch C acceptance: real local Git, host faults and exact provider evidence."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess

import pytest

from devtool import native_interfaces as api, native_repository as repos
from devtool.native_source_identity import runtime_inventory, observation_scope, separate
from devtool.native_runtime_preflight import NativePreflightError, attest_runtime
from devtool.host_capabilities import observe, publish_exclusive, PublicationError
from devtool.github_actions import GitHubActionsClient, GitHubActionsError
from devtool.native_ci_observation import validate_jobs, assert_same_run


def git(repo, *args):
    return subprocess.check_output(['git','-C',str(repo),*args],text=True).strip()


@pytest.fixture
def source(tmp_path, monkeypatch):
    root=tmp_path/'repo';root.mkdir()
    git(root,'init','-b','feature/test');git(root,'config','user.name','Test')
    git(root,'config','user.email','test@example.invalid')
    git(root,'remote','add','origin','https://github.com/Mikeyphw/devtool.git')
    p=root/'devtool';p.mkdir()
    for name,data in {'launcher_contract_v3.py':'LAUNCHER_CONTRACT_VERSION="3.2.1"\n',
                      'core_cli_schema.json':'{}\n','native_runtime_preflight.py':'# committed\n',
                      '__init__.py':'','actual.py':'value=1\n'}.items():
        (p/name).write_text(data)
    (root/'.gitignore').write_text('ignored.py\n__pycache__/\n')
    git(root,'add','.');git(root,'commit','-m','base')
    monkeypatch.setenv('DEVTOOL_XDG_DIR',str(tmp_path/'state'))
    return root


def test_full_inventory_hidden_edit_and_scope_invalidation(source):
    sha=git(source,'rev-parse','HEAD')
    target=source/'devtool/actual.py'
    with observation_scope():
        assert 'devtool/actual.py' in runtime_inventory(source,sha)
        assert runtime_inventory(source,sha)==runtime_inventory(source,sha)
        git(source,'update-index','--assume-unchanged','devtool/actual.py')
        old=target.stat();target.write_text('value=2\n');os.utime(target,ns=(old.st_atime_ns,old.st_mtime_ns))
        assert not git(source,'status','--porcelain')
        with pytest.raises(NativePreflightError,match='working bytes'):
            runtime_inventory(source,sha)
        with pytest.raises(NativePreflightError,match='working bytes'):
            runtime_inventory(source,sha,mutation=True)


def test_ignored_source_and_nested_runtime_refused(source):
    assert not separate(source,source/'devtool')
    (source/'devtool/ignored.py').write_text('unreviewed import')
    assert not git(source,'status','--porcelain')
    with pytest.raises(NativePreflightError,match='Untracked runtime'):
        attest_runtime(source,{'minimum':'3.2.1','major':3})


def test_repository_observation_no_index_or_ref_changes(source,capsys):
    pins=repos.identity(source);pins.pop('root')
    index=source/'.git/index';before=index.read_bytes();mtime=index.stat().st_mtime_ns
    path=source.parent/'pins.json';path.write_text(json.dumps(pins))
    assert api.main(['--repo',str(source),'prepare','--pins',str(path)])==0
    assert json.loads(capsys.readouterr().out)['data']['disposition']=='MATCHING'
    assert index.read_bytes()==before and index.stat().st_mtime_ns==mtime
    assert not (source.parent/'state').exists()
    (source/'extra.txt').write_text('keep');git(source,'add','extra.txt');git(source,'commit','-m','ahead')
    assert repos.prepare_plan(source,pins)['disposition']=='ALREADY_ADVANCED_NO_REPLAY'
    with pytest.raises(repos.PreparationError,match='NO_REPLAY'):
        repos.fast_forward(source,pins,approved=True)


def test_native_prepare_refuses_unapproved_and_nested_worktree(source,capsys):
    pins=repos.identity(source);pins.pop('root');path=source.parent/'pins.json';path.write_text(json.dumps(pins))
    assert api.main(['--repo',str(source),'prepare','--pins',str(path),'--apply'])==2
    assert json.loads(capsys.readouterr().out)['ok'] is False
    with pytest.raises(repos.PreparationError,match='OVERLAP'):
        repos.detached_worktree(source,source/'candidate',pins['source_sha'],pins['source_tree'],target=source)
    assert not (source/'candidate').exists()


def test_private_publication_no_hardlink_and_partial_refusal(tmp_path,monkeypatch):
    source=tmp_path/'source';source.write_bytes(b'proof')
    dst=tmp_path/'dest';expected=hashlib.sha256(b'proof').hexdigest()
    def denied(*a,**kw):raise PermissionError('hard links denied')
    monkeypatch.setattr(os,'link',denied,raising=False)
    publish_exclusive(source,dst,expected)
    assert dst.read_bytes()==b'proof'
    with pytest.raises(FileExistsError):publish_exclusive(source,dst,expected)
    partial=tmp_path/'partial'
    with pytest.raises(PublicationError):publish_exclusive(source,partial,'a'*64,preserve_failed=True)
    with pytest.raises(FileExistsError):publish_exclusive(source,partial,expected)
    monkeypatch.delattr(os,'link',raising=False)
    assert observe()['hardlink_api'] is False
    assert observe()['hardlink_filesystem']=='UNPROBED'


def test_inventory_and_policy_strict_json(source,capsys):
    for action in ('inventory','capabilities','policy','qualification','sessions','overlay-recovery'):
        assert api.main(['--repo',str(source),action])==0
        result=json.loads(capsys.readouterr().out)
        assert result['schema']==api.SCHEMA and result['action']==action and result['ok']
    assert not (source.parent/'state').exists()
    assert api.main(['--repo',str(source),'session','--id','../private'])==2
    assert json.loads(capsys.readouterr().out)['ok'] is False


@pytest.mark.parametrize('fault',['duplicate','changed_count','short','over_limit'])
def test_exact_pagination_fails_closed(monkeypatch,fault):
    client=GitHubActionsClient(None)
    def get(path):
        if fault=='over_limit':return {'total_count':201,'jobs':[]}
        if path.endswith('page=1'):
            return {'total_count':101,'jobs':[{'id':i+1} for i in range(100)]}
        return {'total_count':102 if fault=='changed_count' else 101,
                'jobs':[] if fault=='short' else [{'id':1 if fault=='duplicate' else 101}]}
    monkeypatch.setattr(client,'_get',get)
    with pytest.raises(GitHubActionsError):client.run_attempt_jobs('Mikeyphw/devtool',8,1)


def test_exact_pagination_uses_fixed_page_size(monkeypatch):
    client=GitHubActionsClient(None);calls=[]
    def get(path):
        calls.append(path)
        return {'total_count':101,'jobs':[{'id':i+1} for i in range(100)] if len(calls)==1 else [{'id':101}]}
    monkeypatch.setattr(client,'_get',get)
    assert len(client.run_attempt_jobs('Mikeyphw/devtool',8,1))==101
    assert all('per_page=100' in p for p in calls)


def test_shared_observer_rejects_job_duplicates_and_rerun():
    with pytest.raises(GitHubActionsError,match='duplicate'):
        validate_jobs([{'id':1},{'id':1}],8,1)
    with pytest.raises(GitHubActionsError,match='Wrong run'):
        validate_jobs([{'id':1,'run_id':9}],8,1)
    with pytest.raises(GitHubActionsError,match='changed'):
        assert_same_run({'id':8,'run_attempt':1},{'id':8,'run_attempt':2})


def test_readonly_launcher_never_creates_runtime(source, monkeypatch):
    from devtool import launcher_contract_v3 as launcher
    state=source.parent/'fresh-state'
    monkeypatch.setenv('XDG_STATE_HOME',str(state))
    pins=launcher.repo_identity(source,clean=True)
    with pytest.raises(launcher.Refused,match='READ_ONLY_RUNTIME_PREPARATION_REQUIRED'):
        launcher.resolve_runtime(source,source,pins,allow_prepare=False)
    assert not state.exists()


def test_repository_refuses_hidden_index_and_push_endpoint(source):
    git(source,'update-index','--skip-worktree','devtool/actual.py')
    with pytest.raises(repos.PreparationError,match='HIDDEN_INDEX_FLAGS'):
        repos.identity(source)
    git(source,'update-index','--no-skip-worktree','devtool/actual.py')
    git(source,'remote','set-url','--push','origin','https://github.com/other/devtool.git')
    with pytest.raises(repos.PreparationError,match='FETCH_PUSH_IDENTITY'):
        repos.identity(source)


def test_explicit_private_filesystem_probe(tmp_path,monkeypatch):
    from devtool.host_capabilities import probe_publication
    private=tmp_path/'private';private.mkdir(mode=0o700)
    def denied(*args):raise PermissionError('restricted')
    monkeypatch.setattr(os,'link',denied,raising=False)
    result=probe_publication(private)
    assert result=={'hardlink':'REFUSED','atomic_replace':True,
                    'exclusive_publication':True,'directory_fsync':True}
    assert not list(private.iterdir())
    private.chmod(0o755)
    with pytest.raises(PublicationError):probe_publication(private)


def test_candidate_plan_and_branch_occupation(source):
    pin=repos.identity(source);pin.pop('root');pin['branch']='feature/candidate'
    dest=source.parent/'candidate'
    assert repos.candidate_worktree(source,dest,pin,approved=False)['disposition']=='CREATE_FEATURE_BRANCH'
    assert not dest.exists()
    assert repos.candidate_worktree(source,dest,pin,approved=True)['mutation_performed']
    assert repos.candidate_worktree(source,dest,pin,approved=True)['disposition']=='MATCHING'
    with pytest.raises(repos.PreparationError,match='BRANCH_OCCUPIED'):
        repos.candidate_worktree(source,source.parent/'other',pin,approved=False)


def test_multiple_remote_endpoints_refuse(source):
    git(source,'remote','set-url','--add','origin','https://github.com/other/devtool.git')
    with pytest.raises(NativePreflightError,match='noncanonical'):
        repos.identity(source)


def test_unverified_host_alias_not_resolved(tmp_path):
    from devtool.host_capabilities import canonical_host_path
    root=tmp_path/'root';root.mkdir();alias=tmp_path/'alias';alias.symlink_to(root)
    assert canonical_host_path(alias/'child')==alias/'child'
    from devtool.native_runtime_preflight import _regular_root
    with pytest.raises(NativePreflightError,match='symlink'):
        _regular_root(alias,'runtime')


@pytest.mark.skipif(os.name != 'posix', reason='POSIX mode semantics')
@pytest.mark.parametrize('mask', [0o022, 0o077])
def test_new_private_candidate_keeps_committed_script_mode(source, mask):
    script=source/'build.sh';script.write_text('#!/bin/sh\nexit 0\n');script.chmod(0o755)
    git(source,'add','build.sh');git(source,'commit','-m','executable fixture')
    pin=repos.identity(source);pin.pop('root');pin['branch']='feature/exec-mode'
    dest=source.parent/'candidate-mode'
    prior=os.umask(mask)
    try:
        assert repos.candidate_worktree(source,dest,pin,approved=True)['mutation_performed']
    finally:
        observed=os.umask(prior)
    assert observed==mask
    assert dest.stat().st_mode & 0o777==0o700
    assert (dest/'build.sh').stat().st_mode & 0o777==0o755
    assert script.stat().st_mode & 0o777==0o755
