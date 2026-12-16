"""Operational validation session entrypoints for reviewed local graphs."""
import os
from pathlib import Path
import subprocess
import sys

import pytest

from devtool import qualification_effective_inputs as e
from devtool import qualification_guest_gate as guest
from devtool import qualification_graph_session as adapter
from devtool import qualification_selective_invalidation as graph
from devtool import local_source_qualification as q
from devtool.cli import build_parser
from devtool.validation_sessions import load_session, stored_specs
from test_qre41_guest_gate import scenario, runtime, options  # noqa: F401
from test_qre20_local_source_qualification import worker  # noqa: F401


@pytest.mark.parametrize('comparison',[False,True],ids=['graph','independent-comparison'])
def test_operational_session_pins_graph_request(scenario, tmp_path, monkeypatch, comparison):
    root, store, commit, review, node = scenario
    contracts = [{'id':review['gate'], 'paths':review['paths'], 'requires':[], 'resources':[],
                  'profile':'deterministic-guest'}]
    plan=graph.plan(root,commit,commit,contracts,contracts)
    policy={'schema':graph.GRAPH_REVIEW,'repository':review['repository'],'repository_id':review['repository_id'],
            'previous_gates':contracts,'gates':contracts,'reviews':{review['gate']:e.digest(review)},
            'retired_gates':{},'integration_gates':[],'plan_sha256':plan['plan_sha256']}
    request={'schema':adapter.SCHEMA,'base':commit,'target':commit,'store':str(store),'node':str(node),
             'plan':plan,'graph_review':policy,'graph_pin':e.digest(policy),'reviews':{review['gate']:review},
             'external':{},'lanes':[],'fresh':False}
    if comparison:
        independent=q.private(tmp_path/'independent',create=True)
        request['independent_store']=str(independent)
    path = tmp_path/'request.json'; raw=q.canonical(request); path.write_bytes(raw); pin=guest.sha(raw)
    parser=build_parser()
    args=parser.parse_args(['validate','start','--qualification-graph-request',str(path),'--qualification-graph-sha256',pin])
    assert args.qualification_graph_sha256 == pin
    monkeypatch.setenv('DEVTOOL_XDG_DIR',str(tmp_path/'xdg'))
    env={**os.environ,'PYTHONPATH':str(Path(__file__).resolve().parents[1])}
    # Explicit reviewed graph selection is independent of normal project runner.
    command=[sys.executable,'-B','-c','import sys; from devtool.cli import main; sys.exit(main())']
    def cli(*args):
        return subprocess.run([*command,'--repo',str(root),'--yes','--no-clipboard','validate',*args],env=env,
                              stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,timeout=120)
    result=cli('start','--qualification-graph-request',str(path),'--qualification-graph-sha256',pin)
    assert result.returncode == 0, result.stdout
    scope=guest._scope(store,{**review,'gate':'$comparison' if comparison else '$graph'})
    history,_=guest._history(scope)
    assert len(history)==1 and history[0][1]['receipt']['local_coverage_complete']
    if comparison:
        assert history[0][1]['receipt']['closed_equivalence_verified']
        independent_history,_=guest._history(guest._scope(independent,{**review,'gate':'$graph'}))
        assert len(independent_history)==1 and independent_history[0][1]['receipt']['local_coverage_complete']
    session_id=history[0][0]['effective']['resume_id']
    session=load_session(root,session_id)
    assert session.complete and session.apply_context['reviewed_local_graph_only'] is True
    assert session.required_checkpoint_name == adapter.PHASE
    assert stored_specs(session)[0].argv[-2:]==['--session-id',session_id]
    assert stored_specs(session)[0].metadata['reuse_fingerprint']['reusable'] is False
    result=cli('resume','--session',session_id)
    assert result.returncode==0, result.stdout
    assert len(guest._history(scope)[0])==1
    path.write_bytes(raw+b' ')
    result=cli('resume','--session',session_id)
    assert result.returncode!=0, result.stdout
    assert len(guest._history(scope)[0])==1


@pytest.mark.parametrize('abrupt', [False, True], ids=['controlled', 'sigkill'])
def test_operational_mixed_stop_resume(tmp_path, worker, runtime, options, monkeypatch, abrupt):
    import time
    from test_qre41_mixed_graph import make_mixed
    from devtool.validation_sessions import load_active_session, write_control_request
    _, root, store, common, policies, request = make_mixed(tmp_path, worker, runtime, options, partitions=2, slow_last=True)
    path = tmp_path/'mixed-request.json'; raw=q.canonical(request); path.write_bytes(raw); pin=guest.sha(raw)
    monkeypatch.setenv('DEVTOOL_XDG_DIR',str(tmp_path/'xdg'))
    env={**os.environ,'PYTHONPATH':str(Path(__file__).resolve().parents[1])}
    command=[sys.executable,'-B','-c','import sys; from devtool.cli import main; sys.exit(main())',
             '--repo',str(root),'--yes','--no-clipboard','validate']
    native_scope=guest._scope(store,policies['b'])
    native_attempt=native_scope/'attempt-000001'
    first=native_attempt/'campaign/partition-001/attempt-001/receipt.json'
    second=native_attempt/'campaign/partition-002/attempt-001/argv.json'
    logfile=tmp_path/'start.log'
    with logfile.open('wb') as log:
        proc=subprocess.Popen([*command,'start','--qualification-graph-request',str(path),
                               '--qualification-graph-sha256',pin],env=env,stdout=log,stderr=subprocess.STDOUT)
        try:
            deadline=time.monotonic()+120
            while not second.is_file() and proc.poll() is None and time.monotonic()<deadline:
                time.sleep(.05)
            assert second.is_file() and first.is_file(), logfile.read_text(errors='replace')
            original=q.read(first)
            session=load_active_session(root,required=True)
            if abrupt:
                proc.kill(); proc.wait(timeout=30)
                # The graph is parent-bound; its worker guard owns the native
                # lease until the interrupted worker group has stopped.
                from devtool.validation_sessions import recover_interrupted_phases
                stopped=load_session(root,session.session_id)
                recover_interrupted_phases(stopped)
                deadline=time.monotonic()+20
                while time.monotonic()<deadline:
                    try:
                        with q.lock(store), q.lock(first.parents[2]): pass
                        break
                    except q.Refusal: time.sleep(.05)
                else: pytest.fail('orphan campaign lease did not release')
            else:
                write_control_request(session,'stop-now',requested_by='test')
                proc.wait(timeout=30)
                stopped=load_session(root,session.session_id)
                assert 'Validation interrupted' in logfile.read_text(errors='replace')
                assert 'Completed successfully' not in logfile.read_text(errors='replace')
            assert not stopped.complete and stopped.phases[0].status=='interrupted', logfile.read_text(errors='replace')
        finally:
            if proc.poll() is None:
                proc.terminate(); proc.wait(timeout=20)
    resumed=subprocess.run([*command,'resume','--session',session.session_id],env=env,stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT,text=True,timeout=120)
    assert resumed.returncode==0, resumed.stdout
    assert load_session(root,session.session_id).complete
    assert q.read(first)==original and not (first.parent.parent/'attempt-002').exists()
    assert q.load(second.parent.parent/'attempt-002/admission.json')['kind']=='INTERRUPTED'
    history,_=guest._history(guest._scope(store,{**common,'gate':'$graph'}))
    assert len(history)==1 and history[-1][1]['receipt']['local_coverage_complete']
