import json
from pathlib import Path
from devtool import (local_source_qualification as q, qualification_composite_admission as admission,
                     qualification_effective_inputs as e, qualification_graph_session as session,
                     qualification_selective_invalidation as graph, qualification_native_gate as native_gate)
from test_qre43_composite_admission import save, commit, worker, reviewed_campaign, reviewed_spec, dependency_row  # noqa: F401
import pytest
from devtool import qualification_lane_scheduler as lanes
from devtool import qualification_guest_gate as guest
from devtool import workflow_scheduler as scheduler
from test_qre43_composite_admission import build, scenario, runtime, options  # noqa: F401


def row(args, name, deps=()):
    root, graph, review, pin, *_ = args
    return dict(id=name, depends_on=list(deps), repo=str(root), graph=str(graph),
                review=str(review), review_sha256=pin, session='qre32')


def test_real_mixed_shared_lane_resume(scenario, tmp_path):
    args = build(scenario, tmp_path, warm=True)
    a = row(args, 'a'); b = row(args, 'b'); c = row(args, 'c', ('a','b'))
    plan = dict(lanes=[a,b,c], max_parallel=2)
    result = lanes.execute(plan)
    assert result['complete'], result
    assert result['lanes']['b']['shared_execution']=='a'
    assert result['lanes']['a']['report']==result['lanes']['c']['report']
    assert {r['gate']:r['state'] for r in result['lanes']['a']['report']['gates']} == {'python':'REUSED_VERIFIED','javascript':'FRESH_VERIFIED'}
    assert lanes.execute(plan)==result
    assert not result['hosted_omission_authorized']
    # Native reader must reject damaged evidence on a subsequent invocation.
    store = scenario[1]; review = args[-1]['reviews']['javascript']
    receipt = guest._scope(store,review)/'attempt-000001/result.json'
    receipt.write_bytes(receipt.read_bytes().replace(b'EXECUTED_PASS',b'EXECUTED_FAIL'))
    result = lanes.execute(plan)
    assert not result['complete']
    assert result['lanes']['c']['state']=='BLOCKED_DEPENDENCY'


def test_dependency_cycle_and_unknown(scenario,tmp_path):
    args=build(scenario,tmp_path,('python',),fresh=True)
    a=row(args,'a',('b',)); b=row(args,'b',('a',))
    with pytest.raises(scheduler.WorkflowScheduleError,match='cycle'):
        lanes.prepare(dict(lanes=[a,b],max_parallel=2))
    with pytest.raises(scheduler.WorkflowScheduleError,match='unknown'):
        lanes.prepare(dict(lanes=[a],max_parallel=2))


def test_real_independent_parallel_lanes(scenario,tmp_path):
    args=build(scenario,tmp_path,('python',),fresh=True)
    root,_,_,_,review,request=args
    other=q.private(tmp_path/'other-store',create=True)
    graph_path=tmp_path/'other-graph.json'
    graph_pin=save(graph_path,{**request,'store':str(other)})
    review_path=tmp_path/'other-review.json'
    review_pin=save(review_path,{**review,'graph_request_sha256':graph_pin})
    a=row(args,'a'); b=row((root,graph_path,review_path,review_pin),'b')
    plan=dict(lanes=[a,b],max_parallel=2)
    assert lanes.prepare(plan)[2][0].nodes==('a','b')
    result=lanes.execute(plan)
    assert result['complete'],result
    assert all(r['report']['reviewed_coverage_complete'] for r in result['lanes'].values())
    assert len(lanes.prepare({**plan,'max_parallel':1})[2])==2
    with pytest.raises(q.Refusal,match='SHARED_STORE_REQUIRES_EXACT_SESSION'):
        lanes.prepare(dict(lanes=[a,{**a,'id':'other','session':'different'}],max_parallel=2))
    assert lanes.execute(plan)==result

def test_real_campaign_adapter(tmp_path,worker,options):
    root=tmp_path/'repo'
    paths=[str(Path(worker['python']).parent), *worker['path']]
    binding={**worker,'path':paths,'environment_sha256':q.digest(q.canonical(q.environment(worker['python'],paths,[])))}
    source=reviewed_campaign(root,binding,{'test_sample.py':'def test_pass(): assert 3 + 4 == 7\n'},partitions=1)
    (root/'.devtool.toml').write_text('[project]\nrunner="command"\nroot="."\n[[test]]\nid="pytest-full"\nrunner="pytest"\ncommand='+json.dumps([source['python'],'-m','pytest'])+'\n')
    target=commit(root,'configure full pytest obligation')
    source.update(post_commit=target,post_tree=e.commit_tree(root,target))
    pre,_=reviewed_spec(source,[dependency_row('tests/test_sample.py')])
    contract={'id':'pytest-native','paths':['*'],'requires':[],'resources':[],'profile':'native'}
    gate={'schema':native_gate.REVIEW,'repository':source['repository'],'repository_id':1,
          'gate':contract['id'],'paths':contract['paths'],'requires':[],'adapter':'pytest-campaign','execution':source,'preflight':pre}
    gates=[contract]; plan=graph.plan(root,source['base_commit'],target,gates,gates)
    policy={'schema':graph.GRAPH_REVIEW,'repository':source['repository'],'repository_id':1,
            'previous_gates':gates,'gates':gates,'reviews':{gate['gate']:e.digest(gate)},
            'retired_gates':{},'integration_gates':[],'plan_sha256':plan['plan_sha256']}
    request={'schema':session.SCHEMA,'base':source['base_commit'],'target':target,
             'store':str(q.private(tmp_path/'campaign-store',create=True)),'node':str(options['node']),
             'plan':plan,'graph_review':policy,'graph_pin':e.digest(policy),'reviews':{gate['gate']:gate},'external':{},'lanes':[],'fresh':True}
    gp=tmp_path/'campaign-graph.json'; rp=tmp_path/'campaign-composite.json'
    review={'schema':admission.REVIEW,'repository':source['repository'],'repository_id':1,
            'source':target,'source_tree':source['post_tree'],'graph_request_sha256':save(gp,request),
            'reader_sha256':q.file_hash(Path(admission.__file__))[0],'requirements':[],'hosted':None,
            'derive_requirements':True,'project_transition_sha256':admission.project_transition(root,request)}
    a=row((root,gp,rp,save(rp,review)),'campaign')
    result=lanes.execute(dict(lanes=[a],max_parallel=2))['lanes']['campaign']['report']
    assert result['reviewed_coverage_complete'],result
    assert {r['id'] for r in result['requirements']} >= {'derived-test-pytest-full'}
    assert result['gates'][0]['execution_profile']=='pytest-campaign'


def test_incomplete_lane_does_not_block_independent_work(scenario,tmp_path):
    args=build(scenario,tmp_path,('python',),external=True,fresh=True)
    root,_,_,_,review,request=args
    other=q.private(tmp_path/'independent-lane',create=True)
    gp=tmp_path/'independent-graph.json'; rp=tmp_path/'independent-review.json'
    pin=save(gp,{**request,'store':str(other)})
    review_pin=save(rp,{**review,'graph_request_sha256':pin,
                        'requirements':[r for r in review['requirements'] if r['id']!='browser-behavior']})
    a=row(args,'pending'); b=row((root,gp,rp,review_pin),'independent')
    c={**b,'id':'dependent','depends_on':['pending']}
    result=lanes.execute(dict(lanes=[a,b,c],max_parallel=2))
    assert result['lanes']['pending']['state']=='INCOMPLETE'
    assert result['lanes']['independent']['state']=='PASS'
    assert result['lanes']['dependent']['state']=='BLOCKED_DEPENDENCY'
    assert not result['complete']


def test_declared_resource_serializes_separate_stores(scenario,tmp_path):
    args=build(scenario,tmp_path,('python',),fresh=True)
    root,_,_,_,review,request=args
    gates=[{**g,'resources':['physical-device']} for g in request['graph_review']['gates']]
    updated=graph.plan(root,request['base'],request['target'],gates,gates)
    policy={**request['graph_review'],'previous_gates':gates,'gates':gates,'plan_sha256':updated['plan_sha256']}
    request={**request,'plan':updated,'graph_review':policy,'graph_pin':e.digest(policy)}
    rows=[]
    for name in ('a','b'):
        store=q.private(tmp_path/(name+'-store'),create=True)
        gp=tmp_path/(name+'-graph.json'); rp=tmp_path/(name+'-review.json')
        pin=save(gp,{**request,'store':str(store)})
        rows.append(row((root,gp,rp,save(rp,{**review,'graph_request_sha256':pin})),name))
    assert [w.nodes for w in lanes.prepare(dict(lanes=rows,max_parallel=2))[2]]==[('a',),('b',)]


def test_alias_rechecks_evidence_instead_of_copying_stdout(scenario, tmp_path, monkeypatch):
    args = build(scenario, tmp_path, ('python',), fresh=True)
    a = row(args, 'a'); b = row(args, 'b', ('a',))
    store = scenario[1]
    receipt = guest._scope(store, args[-1]['reviews']['python'])/'attempt-000001/result.json'
    original = lanes.subprocess.Popen
    calls = []
    def spawn(*argv, **kwargs):
        if argv and isinstance(argv[0], (list, tuple)) and lanes._WORKER in argv[0]:
            calls.append(1)
            if len(calls) == 2:
                receipt.write_bytes(receipt.read_bytes().replace(b'EXECUTED_PASS', b'EXECUTED_FAIL'))
        return original(*argv, **kwargs)
    monkeypatch.setattr(lanes.subprocess, 'Popen', spawn)
    report = lanes.execute(dict(lanes=[a,b], max_parallel=1))
    assert len(calls) == 2
    assert report['lanes']['a']['state'] == 'PASS'
    assert report['lanes']['b']['state'] == 'REFUSED'
    assert not report['complete']


def test_cli_interrupt_and_resume_keeps_completed_lane(scenario, tmp_path):
    import signal
    import subprocess
    import sys
    import time
    args = build(scenario, tmp_path, ('python',), fresh=True)
    root, _, _, _, review, request = args
    other = q.private(tmp_path/'interrupt-store', create=True)
    gp = tmp_path/'interrupt-graph.json'; rp = tmp_path/'interrupt-review.json'
    pin = save(gp, {**request, 'store':str(other)})
    b = row((root,gp,rp,save(rp,{**review,'graph_request_sha256':pin})), 'b', ('a',))
    plan = dict(lanes=[row(args,'a'), b], max_parallel=1)
    pp = tmp_path/'lanes.json'; pp_pin = save(pp,plan)
    command = [sys.executable,'-B','-m',lanes.__name__,str(pp),'--sha256',pp_pin]
    first = guest._scope(scenario[1],request['reviews']['python'])/'attempt-000001/result.json'
    second_scope = guest._scope(other,request['reviews']['python'])
    second = second_scope/'attempt-000001/intent.json'
    proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    try:
        deadline = time.monotonic()+45
        while not second.exists():
            assert proc.poll() is None, proc.communicate()
            assert time.monotonic() < deadline, 'second lane did not start'
            time.sleep(.01)
        assert first.exists()
        saved = first.read_bytes()
        proc.send_signal(signal.SIGTERM)
        out, err = proc.communicate(timeout=15)
        assert proc.returncode == 130, (out,err)
        assert json.loads(out)['state'] == 'INTERRUPTED'
        assert not (second.parent/'result.json').exists(), 'second lane was not interrupted before completion'
    finally:
        if proc.poll() is None:
            proc.kill(); proc.communicate(timeout=10)
    # Exact session resume: no new attempt in the already completed lane.
    resumed = subprocess.run(command, capture_output=True, timeout=60)
    assert resumed.returncode == 0, (resumed.stdout,resumed.stderr)
    assert json.loads(resumed.stdout)['complete']
    assert first.read_bytes() == saved
    assert not (first.parent.parent/'attempt-000002').exists()
    assert (second.parent/'result.json').exists()
