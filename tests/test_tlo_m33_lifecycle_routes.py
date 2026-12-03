"""Real local route qualification; remote provider behavior is controlled only."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from devtool import launcher_v4_native as native, launcher_v4_package as p
from devtool.launcher_v4_author import author
from devtool import launcher_v4_lifecycle_graph as plans
from devtool.workflow_graph import WorkflowGraphError
from tests.test_launcher_v4_declarative import (reference, runtime, interrupted, target_for, git)
from tests.test_tlo_m33_lifecycle_plan import native_args


def state(monkeypatch, tmp_path):
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path/'state'))
    monkeypatch.setenv('XDG_DATA_HOME', str(tmp_path/'data'))
    monkeypatch.setenv('DEVTOOL_XDG_DIR', str(tmp_path/'native-state'))


def test_invalid_graph_refuses_before_any_preparation(reference, runtime, tmp_path, monkeypatch):
    repo,cfg=reference; raw=author(repo,runtime,cfg); package=p.load_bytes(raw,p.sha(raw))
    primary=target_for(tmp_path,repo,cfg);git(primary,'switch','-c','main-plan');git(primary,'branch','-D',cfg['branch'])
    dest=tmp_path/'candidate';state(monkeypatch,tmp_path)
    before=git(primary,'worktree','list','--porcelain')
    def invalid(*a,**k): raise WorkflowGraphError('fixture invalid graph')
    monkeypatch.setattr(plans,'build_plan',invalid)
    args=native_args('lifecycle',package,runtime,dest,tmp_path,'--primary',str(primary),'--approve-prepare','--approve-apply')
    with pytest.raises(WorkflowGraphError,match='invalid graph'):native.execute(args,package)
    assert not dest.exists() and not (tmp_path/'native-state').exists()
    assert git(primary,'worktree','list','--porcelain')==before


def test_invalid_committed_ci_policy_refuses_before_apply(reference,runtime,tmp_path,monkeypatch):
    repo,cfg=reference;policy=repo/'config/delivery-required-ci.json';policy.parent.mkdir();policy.write_text('{}')
    git(repo,'add','.');git(repo,'commit','-m','Invalid policy fixture')
    cfg.update(base_commit=git(repo,'rev-parse','HEAD'),base_tree=git(repo,'rev-parse','HEAD^{tree}'))
    (repo/'next.txt').write_text('next');git(repo,'add','.');git(repo,'commit','-m','Overlay fixture')
    cfg.update(post_commit=git(repo,'rev-parse','HEAD'),post_tree=git(repo,'rev-parse','HEAD^{tree}'))
    raw=author(repo,runtime,cfg);package=p.load_bytes(raw,p.sha(raw))
    target=target_for(tmp_path,repo,cfg);state(monkeypatch,tmp_path)
    before=git(target,'rev-parse','HEAD');args=native_args('diagnose',package,runtime,target,tmp_path)
    rc,data=native.execute(args,package);assert rc==0
    assert data['lifecycle_plan']['qualification']['required_ci']['status']=='UNVERIFIED'
    args.action='lifecycle';args.approve_apply=True;args.approve_remote=True
    with pytest.raises(ValueError,match='policy refused before mutation'):native.execute(args,package)
    assert git(target,'rev-parse','HEAD')==before and not git(target,'status','--porcelain')
    assert not (target/'next.txt').exists() and not (tmp_path/'native-state').exists()


def test_actual_recovery_then_apply_routes(interrupted,runtime,tmp_path):
    target,package,m,payload,archive,child=interrupted;child.kill();child.wait(timeout=10)
    args=native_args('lifecycle',package,runtime,target,tmp_path,'--approve-recovery','--approve-apply')
    rc,data=native.execute(args,package);assert rc==0
    assert data['lifecycle_plan']['selection']['operation']=='resolve-after-recovery'
    assert data['lifecycle_plan']['permissions']['recovery'] is True
    assert data['recovery']['ready'] and data['recovery']['mutation_performed']
    assert data['recovery']['replay_authorized'] is False and data['operation']=='applied'
    assert data['operation_replayed'] is False and git(target,'rev-parse','HEAD^{tree}')==package.entry()['post_tree']
    assert data['session']['head_sha']==git(target,'rev-parse','HEAD')
    ref=data['execution_ref']
    assert ref['status']=='OBSERVED',ref
    nodes={n['name']:n for n in ref['view']['nodes']}
    assert nodes['commit']['status']=='succeeded'
    assert nodes['session']['receipt']['commit']==data['session']['head_sha']
    assert nodes['session']['child_binding']=='native-receipt-and-journal',nodes['session']
    assert nodes['session']['child_run_id']==data['session']['native_apply']['operation_id']
    import hashlib
    from devtool.core.execution_recovery import recover_event_bus
    child_directory=Path(ref['journal']['directory']).parent/nodes['session']['child_run_id']
    journal=child_directory/'execution-events.jsonl'
    assert hashlib.sha256(journal.read_bytes()).hexdigest()==nodes['session']['child_journal_sha256']
    child_bus,report=recover_event_bus(child_directory,run_id=nodes['session']['child_run_id'])
    snapshot=child_bus.execution_store.snapshot(nodes['session']['child_run_id'])
    job=next(n for n in snapshot.nodes if n.label=='artifact-test:launcher-profile-local')
    assert job.status=='succeeded' and job.process_ids
    assert all(p.exit_code==0 for p in snapshot.processes if p.node_id==job.node_id)
    assert report.last_sequence==nodes['session']['child_journal_sequence']
    assert nodes['rollback']['status']=='unknown'

    rc,again=native.execute(args,package);assert rc==0
    assert again['operation']=='continued' and again['session']['id']==data['session']['id']
    assert again['operation_replayed'] is False
    assert again['execution_ref']['run_id']!=ref['run_id']
    assert again['execution_ref']['status']=='OBSERVED'
    assert next(n for n in again['execution_ref']['view']['nodes'] if n['name']=='apply')['status']=='not-selected'



def test_real_commit_adoption_and_controlled_remote_route(reference,runtime,tmp_path,monkeypatch):
    repo,cfg=reference;raw=author(repo,runtime,cfg);package=p.load_bytes(raw,p.sha(raw))
    target=target_for(tmp_path,repo,cfg);state(monkeypatch,tmp_path)
    args=native_args('lifecycle',package,runtime,target,tmp_path,'--approve-apply')
    rc,data=native.execute(args,package);assert rc==0 and data['operation']=='applied'
    head=git(target,'rev-parse','HEAD');session=data['session']
    # Isolated fixture only: retain the original exact session journal outside
    # native discovery to exercise committed-history adoption, never a replay.
    from devtool.delivery_session import _path,_state_root
    journal=_path(_state_root(identity=session['id']),session['id'])
    original=journal.read_bytes();retained=tmp_path/'retained-session.json';journal.rename(retained)
    args.action='diagnose';args.approve_apply=False
    rc,preview=native.execute(args,package);assert rc==0
    assert preview['lifecycle_plan']['selection']['operation']=='adopt'
    assert preview['lifecycle_plan']['selection']['committed_evidence']['artifact_sha256']==session['overlay']['sha256']
    args.action='lifecycle'
    with pytest.raises(ValueError,match='adoption approval'):native.execute(args,package)
    args.approve_recovery=True
    rc,adopted=native.execute(args,package);assert rc==0 and adopted['operation']=='adopted'
    assert adopted['session']['head_sha']==head and git(target,'rev-parse','HEAD')==head
    assert retained.read_bytes()==original and adopted['operation_replayed'] is False
    # Route only: exercise the real session-bound native delivery branch and
    # stop at a controlled remote refusal. No actual GitHub mutation or PASS.
    seen=[]
    def push(repo_,runtime_,m,sid):seen.append(('push',sid))
    def verify(repo_,sid):seen.append(('verified-fixture',sid))
    def watch(repo_,runtime_,m,sid,args_):
        seen.append(('observe',sid));assert not args_.ci24
        return 3,{'required_ci_exit':3,'required_ci_selected':False,'ci24_selected':False}
    monkeypatch.setattr(native.v3,'push_pr',push);monkeypatch.setattr(native,'verify_remote_session',verify);monkeypatch.setattr(native,'_watch',watch)
    args.approve_recovery=False;args.approve_remote=True
    rc,remote=native.execute(args,package);assert rc==3
    sid=adopted['session']['id'];assert seen==[('push',sid),('verified-fixture',sid),('observe',sid)]
    assert remote['operation']=='continued' and remote['lifecycle_plan']['selection']['remote_selected']
    assert not remote['lifecycle_plan']['permissions']['ci24_dispatch']
    assert remote['lifecycle_plan']['qualification']['required_ci_acceptance']=='PENDING'
    assert git(target,'rev-parse','HEAD')==head
