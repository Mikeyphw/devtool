"""M33 read-only planning and admission; actual execution remains native."""
from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from devtool import launcher_v4_native as native, launcher_v4_package as p
from devtool.launcher_v4_lifecycle_graph import build_plan, reviewed_ci_policy, LifecyclePlan
from devtool.workflow_graph import ExecutionGraph, WorkflowGraphError
from tests.test_launcher_v4_declarative import (manifest, members, git, init, profile,
                                              reference, runtime, interrupted, target_for)


def flags(**kw):
    result = dict(action='diagnose', entry=None, approve_prepare=False, approve_apply=False,
                  approve_recovery=False, approve_remote=False, ci24=False, checks=25,
                  interval=8, ci24_checks=960, runtime_commit='d'*40, runtime_tree='e'*40)
    return SimpleNamespace(**{**result, **kw})


def plan(tmp_path, *, args=None, candidate=None, recovery=None, route=None, placement=None,
         ci24=None, policy=None, package=None):
    package = package or p.load_bytes(raw := p.build_data(members(), protocol=p.PROJECT_SCHEMA), p.sha(raw))
    m, _ = package.native()
    return build_plan(args or flags(), package, m, package.entry()['post_tree'],
                      tmp_path/'candidate', tmp_path/'runtime', tmp_path/'primary',
                      {'disposition': 'CREATE_FEATURE_BRANCH' if candidate is None else 'EXISTING_CANDIDATE'},
                      recovery, placement or {'local_required': 1, 'hosted_modules': 0},
                      ci24 or {'status': 'UNREVIEWED'}, policy or {'status': 'ABSENT_OPTIONAL'},
                      candidate_source=candidate, committed_route=route)


def stages(graph):
    return {node['name']: node for node in graph.to_dict()['graph']['nodes']}


def test_plan_binds_exact_input_and_stable_logical_nodes(tmp_path):
    a = plan(tmp_path); b = plan(tmp_path, args=flags(action='lifecycle', approve_prepare=True, approve_apply=True))
    doc = a.to_dict(); digest = doc.pop('plan_sha256')
    assert digest == p.sha(p.canonical(doc)) and a.to_dict() == plan(tmp_path).to_dict()
    assert doc['identity']['source_sha'] == 'a'*40 and doc['identity']['expected_post_tree'] == '2'*40
    assert doc['identity']['target_binding'] == p.sha(str(tmp_path/'candidate').encode())
    assert doc['identity']['runtime_sha'] == 'd'*40 and doc['identity']['runtime_tree'] == 'e'*40
    assert doc['execution_ref'] is None and doc['qualification']['native_local'] == 'PENDING'
    assert doc['permissions']['ci24_dispatch'] is False
    assert {n['name']: n['key'] for n in a.to_dict()['graph']['nodes']} == {n['name']: n['key'] for n in b.to_dict()['graph']['nodes']}
    assert a.to_dict()['plan_sha256'] != b.to_dict()['plan_sha256']
    assert str(tmp_path) not in json.dumps(doc)
    assert all(n['metadata']['scheduler_eligible'] is False and n['metadata']['parallel_eligible'] is False for n in doc['graph']['nodes'])
    order = {key: i for i, key in enumerate(doc['graph']['order'])}
    assert all(order[d] < order[n['key']] for n in doc['graph']['nodes'] for d in n['depends_on'])
    s = stages(a)
    assert s['rollback']['metadata']['trigger'] == 'native-rollback-required'
    assert s['rollback']['key'] not in s['session']['depends_on']
    assert s['session']['metadata']['dependency_mode'] == 'one-selected-route'
    assert s['validate']['metadata']['class'] == 'native-owned-local-work'
    assert s['ci24']['metadata']['class'] == 'external-observation'
    assert s['deliver']['metadata']['applicability'] == 'not-selected'


@pytest.mark.parametrize('fault', ['missing', 'cycle', 'duplicate', 'self'])
def test_graph_admission_rejects_invalid_edges(tmp_path, fault):
    graph = plan(tmp_path); nodes = list(graph.graph.nodes)
    if fault == 'missing': nodes[0] = replace(nodes[0], depends_on=('absent',))
    if fault == 'cycle': nodes[0] = replace(nodes[0], depends_on=(nodes[-1].key,))
    if fault == 'duplicate': nodes.append(nodes[0])
    if fault == 'self': nodes[0] = replace(nodes[0], depends_on=(nodes[0].key,))
    with pytest.raises(WorkflowGraphError):
        replace(graph, graph=ExecutionGraph(graph.graph.target, graph.graph.workflow, tuple(nodes)))


@pytest.mark.parametrize('permission,stage', [('approve_prepare','prepare'), ('approve_apply','apply'),
                                             ('approve_recovery','recover'), ('approve_recovery','adopt'),
                                             ('approve_remote','deliver')])
def test_independent_permissions(tmp_path, permission, stage):
    denied = plan(tmp_path, args=flags(action='lifecycle'))
    with pytest.raises(ValueError): denied.authorize(stage)
    approved = plan(tmp_path, args=flags(action='lifecycle', **{permission: True, **({'approve_apply':True} if stage=='prepare' else {})}))
    approved.authorize(stage)
    with pytest.raises(ValueError, match='read-only'): plan(tmp_path).authorize(stage)


def test_selected_paths_and_recovery_approval(tmp_path):
    base='a'*40; head='3'*40
    pending={'ready':False, 'action':'rollback', 'mutation_performed':False}
    candidate=plan(tmp_path, args=flags(action='lifecycle', approve_recovery=True), candidate=base, recovery=pending)
    assert candidate.selection['operation'] == 'resolve-after-recovery'
    assert stages(candidate)['recover']['metadata']['applicability'] == 'selected'
    with pytest.raises(ValueError, match='apply requires'):candidate.preflight_permissions()
    continued=plan(tmp_path, args=flags(action='lifecycle'), candidate=head, recovery={'ready':True}, route={'operation':'continue','head_sha':head})
    continued.preflight_permissions()
    assert stages(continued)['apply']['metadata']['applicability'] == 'not-selected'
    assert stages(continued)['continue']['metadata']['applicability'] == 'selected'
    continued.confirm_source({'source_sha':head,'source_tree':'2'*40})
    with pytest.raises(ValueError, match='no replay'):continued.confirm_source({'source_sha':base,'source_tree':'b'*40})
    adopt=plan(tmp_path,args=flags(action='lifecycle'),candidate=head,route={'operation':'adopt'})
    with pytest.raises(ValueError,match='adoption approval'):adopt.preflight_permissions()


def test_hosted_admission_does_not_dispatch_or_qualify(tmp_path):
    with pytest.raises(ValueError,match='provider not verified'):
        plan(tmp_path,args=flags(action='lifecycle',approve_remote=True,ci24=True))
    with pytest.raises(ValueError,match='hosted deferral'):
        plan(tmp_path,args=flags(action='lifecycle',approve_remote=True),placement={'local_required':1,'hosted_modules':2})
    with pytest.raises(ValueError,match='policy refused'):
        plan(tmp_path,args=flags(action='lifecycle',approve_remote=True),policy={'status':'UNVERIFIED'})
    g=plan(tmp_path,args=flags(action='lifecycle',approve_remote=True,ci24=True),ci24={'status':'REVIEWED_SOURCE'},policy={'status':'REVIEWED_SOURCE'})
    g.authorize('deliver')
    assert g.permissions['ci24_dispatch'] is False and g.selection['ci24_observation_selected'] is True
    assert g.qualification['required_ci_acceptance'] == g.qualification['ci24_acceptance'] == 'PENDING'
    assert stages(g)['ci24']['metadata']['applicability'] == 'selected'


def test_reviewed_ci_policy_uses_committed_bytes(tmp_path):
    repo=tmp_path/'repo';init(repo);(repo/'file').write_text('base');git(repo,'add','.');git(repo,'commit','-m','base')
    m=manifest(source=git(repo,'rev-parse','HEAD'),tree=git(repo,'rev-parse','HEAD^{tree}'))
    assert reviewed_ci_policy(repo,m,{},required=True)=={'status':'ABSENT_OPTIONAL'}
    policy={'schema_version':1,'repository':'example/showcase-private','base_branch':'main','event':'pull_request',
            'required_workflows':[{'name':'CI','workflow_id':23}],'release_qualification':'separate'}
    raw=p.canonical(policy);path=repo/'config/delivery-required-ci.json';path.parent.mkdir();path.write_bytes(raw)
    git(repo,'add','.');git(repo,'commit','-m','reviewed policy');m['source']['source_sha']=git(repo,'rev-parse','HEAD')
    path.write_text('uncommitted invalid bytes')
    r=reviewed_ci_policy(repo,m,{},required=True);assert r['policy_sha256']==p.sha(raw) and r['required_workflows']==policy['required_workflows']
    assert reviewed_ci_policy(repo,m,{'config/delivery-required-ci.json':b'{}'},required=False)=={'status':'UNVERIFIED'}
    with pytest.raises(ValueError,match='policy refused'):
        reviewed_ci_policy(repo,m,{'config/delivery-required-ci.json':b'{}'},required=True)
    git(repo,'add','.');git(repo,'commit','-m','invalid committed policy');m['source']['source_sha']=git(repo,'rev-parse','HEAD')
    with pytest.raises(ValueError,match='policy refused'):reviewed_ci_policy(repo,m,{},required=True)


def native_args(action, package, runtime, target, tmp_path, *extra):
    return native.parser().parse_args([action,'--package',str(tmp_path/'data.zip'),'--sha256',package.digest,
        '--repo',str(target),'--runtime',str(runtime),'--runtime-commit',git(runtime,'rev-parse','HEAD'),
        '--runtime-tree',git(runtime,'rev-parse','HEAD^{tree}'),'--result',str(tmp_path/'result.json'),*extra])


def test_actual_diagnose_no_writes_and_refusals(reference,runtime,tmp_path,monkeypatch):
    from devtool.launcher_v4_author import author
    repo,cfg=reference; raw=author(repo,runtime,cfg); package=p.load_bytes(raw,p.sha(raw))
    primary=target_for(tmp_path,repo,cfg);git(primary,'switch','-c','main-plan');git(primary,'branch','-D',cfg['branch'])
    dest=tmp_path/'candidate';state=tmp_path/'state'
    monkeypatch.setenv('XDG_STATE_HOME',str(state));monkeypatch.setenv('DEVTOOL_XDG_DIR',str(tmp_path/'native-state'))
    before=git(primary,'worktree','list','--porcelain')
    args=native_args('diagnose',package,runtime,dest,tmp_path,'--primary',str(primary))
    rc,data=native.execute(args,package); assert rc==0 and data['snapshot_only'] and data['lifecycle_plan']['selection']['operation']=='apply'
    assert not dest.exists() and not state.exists() and not (tmp_path/'native-state').exists()
    assert git(primary,'worktree','list','--porcelain')==before
    args.action='lifecycle';args.approve_apply=True;args.approve_remote=True;args.ci24=True
    with pytest.raises(ValueError,match='CI24 provider not verified'):native.execute(args,package)
    args.ci24=False;args.approve_remote=False
    with pytest.raises(ValueError,match='preparation and apply approvals'):native.execute(args,package)
    args.approve_prepare=True;args.runtime_tree='0'*40
    with pytest.raises(ValueError,match='runtime changed'):native.execute(args,package)
    assert not dest.exists() and git(primary,'worktree','list','--porcelain')==before


def test_actual_recovery_plan_preserves_interrupted_run(interrupted,runtime,tmp_path):
    from devtool.run_store import RunCatalog
    from devtool.core_runtime import private_run_root
    target,package,m,payload,archive,child=interrupted
    child.kill();child.wait(timeout=10)
    catalog=RunCatalog.open(private_run_root(target),create=False)
    before=json.dumps(catalog.runs,sort_keys=True)
    args=native_args('diagnose',package,runtime,target,tmp_path)
    rc,data=native.execute(args,package);assert rc==0
    assert data['lifecycle_plan']['selection']['recovery_required'] is True
    assert data['lifecycle_plan']['selection']['operation']=='resolve-after-recovery'
    args.action='lifecycle';args.approve_apply=True
    with pytest.raises(ValueError,match='recovery approval'):native.execute(args,package)
    assert json.dumps(RunCatalog.open(catalog.root,create=False).runs,sort_keys=True)==before
    assert git(target,'rev-parse','HEAD')==m['source']['source_sha']


def test_eor06_guarded_merge_graph_opt_in(tmp_path):
    ordinary = plan(tmp_path)
    assert 'guarded-merge' not in stages(ordinary)
    a = flags(action='lifecycle', approve_remote=True, ci24=True, merge_after_ci=True,
              approve_merge=False, expected_plan=None)
    graph = plan(tmp_path,args=a,ci24={'status':'REVIEWED_SOURCE'},policy={'status':'REVIEWED_SOURCE'})
    nodes = stages(graph)
    assert graph.permissions['guarded_merge_approval'] is False
    assert {nodes[n]['key'] for n in ('session','required-ci','ci24')} == set(nodes['guarded-merge']['depends_on'])
    assert graph.selection['merge_after_ci'] is True and graph.selection['expected_merge_plan'] is None
    a.approve_merge=True; a.expected_plan='c'*64
    approved=plan(tmp_path,args=a,ci24={'status':'REVIEWED_SOURCE'},policy={'status':'REVIEWED_SOURCE'})
    assert approved.permissions['guarded_merge_approval'] is True and approved.selection['expected_merge_plan']=='c'*64


def test_eor06_lifecycle_child_does_not_inherit_merge_approval():
    from devtool.launcher_v4_lifecycle import _child
    a=flags(merge_after_ci=True,approve_merge=True,acknowledge_base_race=True,expected_plan='a'*64)
    child=_child(a,'apply')
    assert not child.merge_after_ci and not child.approve_merge and not child.acknowledge_base_race
    assert child.expected_plan is None and a.expected_plan=='a'*64
