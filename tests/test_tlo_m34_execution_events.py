"""M34: exact observations, bounded replay and attempt isolation."""
import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

from devtool.core.events import NodeFinished, NodeProgressChanged, ProcessExited, ProcessStarted, get_execution_store, publish_event
from devtool.core.events.bus import EventBus
from devtool.core.execution_store import ExecutionTransitionError
from devtool.core.execution_recovery import recover_event_bus
from devtool.hooks.execution import HookExecutionAdapter
from devtool.m6_live import OverlayLiveProjection
from devtool.native_lifecycle_events import LifecycleObservation, native_command, observed_run, presentation_snapshot
from tests.test_tlo_m33_lifecycle_plan import plan


def view_node(ref, name):
    return next(n for n in ref['view']['nodes'] if n['name'] == name)


def test_partial_receipt_and_exact_replay(tmp_path):
    obs = LifecycleObservation(plan(tmp_path), directory=tmp_path/'projection', history=tmp_path/'history', bus=EventBus())
    with obs:
        obs.observed('startup')
        obs.session({'id':'1'*32, 'head_sha':'2'*40, 'native_apply':{}}, applied=True)
        obs.finish(0)
        ref = obs.reference()
    assert ref['status'] == 'OBSERVED', ref
    assert view_node(ref, 'validate')['status'] == 'unknown'
    assert view_node(ref, 'commit')['status'] == 'unknown'
    assert view_node(ref, 'session')['started_at'] is None
    assert view_node(ref, 'deliver')['status'] == 'not-selected'
    replay, _ = recover_event_bus(obs.directory, run_id=obs.run_id)
    assert presentation_snapshot(replay.execution_store.snapshot(obs.run_id)) == ref['view']
    journal = obs.directory/'execution-events.jsonl'
    lines = journal.read_text().splitlines()
    for changed in (lines[:2]+lines[3:], lines[:2]+[lines[3],lines[2]]+lines[4:], lines+['broken']):
        journal.write_text('\n'.join(changed)+'\n')
        assert obs.reference()['status']=='DEGRADED'
    journal.write_text('\n'.join(lines)+'\n')
    assert obs.reference()['status']=='OBSERVED'


def test_process_attempts_actual_pid_and_no_false_receipt(tmp_path):
    obs=LifecycleObservation(plan(tmp_path),bus=EventBus())
    with obs:
        with obs.boundary('apply') as complete:
            for code in (0,7):
                with native_command('native-step',[sys.executable,'-m','devtool.native_overlay_delivery'],{}):
                    cp=observed_run([sys.executable,'-c',f'import sys;sys.exit({code})'],check=False,capture_output=True)
                    assert cp.returncode==code
                    if code: # The real launcher raises on nonzero return.
                        pass
            complete()
        obs.finish(0)
        ref=obs.reference()
    processes=ref['view']['processes']
    assert len(processes)==2 and len({p['process_id'] for p in processes})==2
    assert [p['exit_code'] for p in processes]==[0,7]
    assert all(p['pid']>0 for p in processes)
    assert view_node(ref,'commit')['status']=='unknown'
    assert len(presentation_snapshot(obs.bus.execution_store.snapshot(obs.run_id),limit=2)['nodes'])==2


def test_hook_concurrent_allocation_and_immutable_terminals():
    run='m34-test-hook-attempt-isolation'
    store=get_execution_store();store.clear(run)
    hooks=[HookExecutionAdapter(run,'apply','validation','validate','hook',('python','--token','private-credential')) for _ in range(2)]
    for h in hooks:
        h.start(); h.process_started(pid=4242,argv=('python','--token','private-credential'),cwd='/tmp')
        h.process_exited(exit_code=0,duration_seconds=1)
        h.finish(exit_code=0,duration_seconds=1)
    snap=store.snapshot(run)
    assert len(snap.nodes)==2 and len(snap.processes)==2
    assert [n.metadata['hook_attempt'] for n in snap.nodes]==[1,2]
    assert 'private-credential' not in json.dumps(snap.to_dict())
    first=snap.nodes[0]; proc=snap.processes[0]
    publish_event(NodeFinished(run_id=run,node_id=first.node_id,status='succeeded',exit_code=0,duration_seconds=99))
    publish_event(NodeProgressChanged(run_id=run,node_id=first.node_id,percent=10))
    publish_event(ProcessStarted(run_id=run,node_id=first.node_id,process_id=proc.process_id,pid=4242))
    publish_event(ProcessExited(run_id=run,node_id=first.node_id,process_id=proc.process_id,exit_code=0,duration_seconds=99))
    now=store.snapshot(run)
    assert now.nodes[0].to_dict()==first.to_dict()
    assert now.processes[0].to_dict()==proc.to_dict()
    with pytest.raises(ExecutionTransitionError):
        publish_event(NodeFinished(run_id=run,node_id=first.node_id,status='failed',exit_code=1))


def test_overlay_active_terminal_converge_and_retry():
    view=OverlayLiveProjection(source={},enabled=True)
    ok=SimpleNamespace(returncode=0,metadata={'hook_event':{'ended_at':'2026-12-02T00:00:00Z'}})
    bad=SimpleNamespace(returncode=1,metadata={})
    view.stage('validation','validate');view.stage('validation','validate')
    view.stage('validation','validate',ok);view.stage('validation','validate',bad)
    assert len(view.stages)==1 and view.stages[0]['status']=='success'
    assert view.events[-1]['at']=='2026-12-02T00:00:00Z'
    view.stage('validation','validate');view.stage('validation','validate',bad)
    assert [r['status'] for r in view.stages]==['success','failure']
    assert [r['attempt'] for r in view.stages]==[1,2]
    for i in range(100):
        view.stage('validation',str(i));view.stage('validation',str(i),ok)
    assert len(view.stages)==60 and len(view.events)==30


def test_verified_validation_receipt_has_distinct_job_identity(tmp_path):
    obs=LifecycleObservation(plan(tmp_path),bus=EventBus())
    session={'id':'1'*32,'head_sha':'2'*40,'native_apply':{'transaction_status':'completed',
        'transaction_id':'fixture-transaction','state':'COMMITTED','validation_status':'ok','artifact_sha256':'3'*64,
        'validation_steps':[{'name':'configured-test','outcome':'passed','returncode':0,'skipped':False},
                            {'name':'configured-test','outcome':'passed','returncode':0,'skipped':False}]}}
    with obs:
        obs.session(session,applied=True);obs.session(session,applied=True);obs.finish(0)
    rows=[n for n in obs.reference()['view']['nodes'] if n['name']=='configured-test']
    assert len(rows)==2 and rows[0]['node_id']!=rows[1]['node_id']
    assert all(r['status']=='succeeded' and r['started_at'] is None and r['progress'] is None for r in rows)
    assert [r['receipt']['validation_step'] for r in rows]==[0,1]


def test_observed_subprocess_timeout_has_real_reaped_process(tmp_path):
    obs=LifecycleObservation(plan(tmp_path),bus=EventBus())
    with obs:
        with pytest.raises(subprocess.TimeoutExpired):
            with native_command('native-timeout',[sys.executable,'-m','devtool.native_overlay_delivery'],{}):
                observed_run([sys.executable,'-c','import time;time.sleep(20)'],timeout=.1,capture_output=True)
        obs.finish(2)
    ref=obs.reference()
    proc=ref['view']['processes'][0]
    assert proc['finished_at'] is not None and proc['exit_code']!=0
    assert view_node(ref,'native-timeout')['status']=='blocked'


def test_provider_identity_requires_exact_attempt_and_source():
    from devtool.native_lifecycle_events import required_ci_metadata, ci24_metadata
    head='a'*40; sid='1'*32
    proof={'source_sha':head,'source_bound':True,'jobs_scope':'exact-run-attempt','run_id':10,'attempt':2,'workflow_id':3}
    record={'head_sha':head,'ci':{'source_sha':head,'state':'REQUIRED_CHECKS_PASSED','exact_run_evidence':{'runs':[proof,{**proof,'source_sha':'b'*40},{**proof,'attempt':None}]}}}
    assert required_ci_metadata(record,sid)['provider_runs']==[{'head_sha':head,'run_id':10,'run_attempt':2,'workflow_id':3}]
    assert 'provider_runs' not in required_ci_metadata({**record,'head_sha':'c'*40},sid)
    receipt={'source_sha':head,'run_id':10,'verification':{'run_id':10,'run_attempt':2}}
    assert ci24_metadata(receipt,sid)['run_attempt']==2
    assert 'run_attempt' not in ci24_metadata({**receipt,'run_id':11},sid)
