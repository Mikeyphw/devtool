"""M44: native observation does not acquire another provider or verdict."""
from io import StringIO

import pytest
from rich.console import Console

from devtool import ci24_presentation as presentation
from devtool.lifecycle_live import ci24_display
from devtool.native_lifecycle_events import LifecycleObservation
from devtool.core.events.bus import EventBus
from devtool.lifecycle_live import LifecycleLiveProjection
from tests.test_tlo_m33_lifecycle_plan import plan, flags
from tests.test_qualification_workflows import fixture_source, start, fake_artifacts, SHA, SLUG


def test_native_observer_only_after_durable_receipt(tmp_path, monkeypatch):
    from devtool import qualification_workflows as q
    root = fixture_source(tmp_path, monkeypatch)
    api, _, dispatches = start(root, monkeypatch)
    fake_artifacts(monkeypatch, tmp_path)
    events = []

    def sink(event):
        if event.get('exact_verified'):
            assert q._load(root, SHA, 'ci24')['state'] == 'PASS_CI24_VERIFIED'
        events.append(event)

    with presentation.project(sink):
        result = q.ci24_resume(root, client=api, slug=SLUG)
    assert result['ci_verified'] is True and dispatches == [1]
    assert [e['archives'] for e in events if 'archives' in e] == [(i, 25) for i in range(1, 26)]
    assert sum(e.get('exact_verified') is True for e in events) == 1
    assert events[-1]['exact_verified'] is True
    assert len(next(e['jobs'] for e in events if 'jobs' in e)) == 25


def test_presentation_exception_does_not_change_native_verdict(tmp_path, monkeypatch):
    from devtool import qualification_workflows as q
    root = fixture_source(tmp_path, monkeypatch)
    api, _, _ = start(root, monkeypatch)
    fake_artifacts(monkeypatch, tmp_path)
    def fail(_):
        raise RuntimeError('presentation failure')
    with presentation.project(fail):
        assert q.ci24_resume(root, client=api, slug=SLUG)['ci_verified'] is True


def test_parent_frame_binding_attempt_revocation_and_failure(tmp_path):
    from devtool.actions_runs import _normalize_run
    obs = LifecycleObservation(plan(tmp_path, args=flags(action='lifecycle', approve_apply=True, approve_remote=True)), bus=EventBus())
    view = LifecycleLiveProjection(obs, enabled=True, console=Console(file=StringIO(), width=100, height=30))
    obs.presentation = view
    record = {'source_sha': SHA, 'repository': SLUG, 'event': 'pull_request', 'pr_number': 12}
    run = _normalize_run({'id': 42, 'head_sha': SHA, 'workflow_id': 12, 'run_attempt': 1, 'status': 'completed', 'conclusion': 'success'}, SLUG)
    receipt = {**record, 'run_id': 42, 'state': 'PASS_CI24_VERIFIED', 'ci_verified': True,
               'qualification_complete': True, 'qualification_scope': 'exact-source', 'tested_source_sha': SHA,
               'verification': {'run_id': 42, 'run_attempt': 1}}
    view.start()
    try:
        with obs, pytest.raises(RuntimeError, match='native failure'):
            with ci24_display(repository=SLUG, source_sha=SHA, pr_number=12, session_id='b'*32):
                assert view.live_active and obs.presentation is view
                presentation.observed(record, run=run, jobs=[{'id': 9, 'name': 'shard', 'status': 'completed', 'conclusion': 'success'}])
                assert len(view._ci24_rows) == 1
                assert not view.data['ci24_observation'].get('exact_verified')
                presentation.observed(record, receipt=receipt)
                assert view.data['ci24_observation']['exact_verified'] is False
                assert view.data['ci24_observation']['receipt_state'] == 'TRACKER_VERIFIED_SESSION_RECHECK_PENDING'
                presentation.observed({**record, 'source_sha': 'b'*40}, receipt=receipt)
                assert view.data['ci24_observation']['receipt_state'] == 'TRACKER_VERIFIED_SESSION_RECHECK_PENDING'
                presentation.observed(record, run={**run, 'run_attempt': 2, 'status': 'in_progress', 'conclusion': None})
                assert not view.data['ci24_observation'].get('exact_verified')
                assert not view._ci24_rows
                raise RuntimeError('native failure')
        assert view.data['ci24_observation']['receipt_state'] == 'OBSERVATION_INTERRUPTED_OR_FAILED'
        assert not view.data['ci24_observation']['exact_verified']
    finally:
        view.close()


def test_wait_has_no_new_poll_and_keeps_native_deadline(monkeypatch):
    import time
    clock = [0.0]
    sleeps, redraws = [], []
    monkeypatch.setattr(time, 'monotonic', lambda: clock[0])
    def sleep(duration):
        sleeps.append(duration)
        clock[0] += duration
    def sink(event):
        redraws.append(event)
        return True
    with presentation.project(sink):
        presentation.wait(1, sleep=sleep)
    assert clock[0] == 1 and len(sleeps) == 5
    assert redraws == [{'redraw': True}] * 5
    sleeps.clear()
    presentation.wait(2, sleep=sleep)
    assert sleeps == [2]


def test_pending_and_failed_verification_never_publish_pass(tmp_path, monkeypatch):
    from devtool import qualification_workflows as q
    from devtool.github_actions import GitHubActionsError
    root = fixture_source(tmp_path, monkeypatch)
    api, _, _ = start(root, monkeypatch)
    api.remote_status = 'in_progress'
    api.remote_conclusion = None
    events = []
    with presentation.project(events.append):
        assert q.ci24_resume(root, client=api, slug=SLUG)['ci_verified'] is False
    assert events[-1]['receipt_state'] == 'WAITING_REMOTE'
    assert not any(e.get('exact_verified') for e in events)
    api.remote_status = 'completed'
    api.remote_conclusion = 'failure'
    events.clear()
    with presentation.project(events.append), pytest.raises(GitHubActionsError, match='run failed'):
        q.ci24_resume(root, client=api, slug=SLUG)
    assert not any(e.get('exact_verified') for e in events)
    assert q._load(root, SHA, 'ci24')['last_observation']['status'] == 'FAILED'


def test_real_parent_and_standalone_pty_restore(tmp_path):
    import os
    import sys
    from pathlib import Path
    import pexpect
    code = r'''import sys, termios, time
from pathlib import Path
from devtool.core.events.bus import EventBus
from devtool.native_lifecycle_events import LifecycleObservation
from devtool.lifecycle_live import lifecycle_display, ci24_display
from devtool.live_controller import ForegroundLiveController
from devtool import ci24_presentation as p
from tests.test_tlo_m33_lifecycle_plan import plan,flags
from tests.test_qualification_workflows import SHA, SLUG
from contextlib import nullcontext
fd=sys.stdin.fileno(); before=termios.tcgetattr(fd)
record={'repository':SLUG,'source_sha':SHA,'pr_number':12,'event':'pull_request'}
run={'id':42,'run_attempt':1,'workflow_id':10,'status':'completed','conclusion':'success','head_sha':SHA,'repository':SLUG}
receipt={**record,'run_id':42,'state':'PASS_CI24_VERIFIED','ci_verified':True,'qualification_complete':True,'qualification_scope':'exact-source','tested_source_sha':SHA,'verification':{'run_id':42,'run_attempt':1}}
parent = sys.argv[2]=='parent'
obs=LifecycleObservation(plan(Path(sys.argv[1]),args=flags(action='lifecycle',approve_apply=True,approve_remote=True)),bus=EventBus()) if parent else None
with (lifecycle_display(obs) if parent else nullcontext()), (obs if parent else nullcontext()):
    if parent:
        view=obs.presentation
    with ci24_display(repository=SLUG,source_sha=SHA,pr_number=12,session_id='b'*32 if parent else None):
        if not parent:view=ForegroundLiveController._active
        assert view is ForegroundLiveController._active and view.live_active
        p.observed(record,run=run,jobs=[{'id':1,'name':'CI24 shard example','status':'completed','conclusion':'success'}])
        p.observed(record,run=run,archives=(1,25))
        p.wait(1.5,sleep=time.sleep)
        assert view.focus=='evidence', view.focus
        p.observed(record,receipt=receipt)
        assert view.data['ci24_observation']['exact_verified'] is not parent
    assert view.data['ci24_observation']['exact_verified'] is True
    if parent:
        assert view.live_active and view is obs.presentation
        obs.finish(0)
assert ForegroundLiveController._active is None and termios.tcgetattr(fd)==before
print('M44_RESTORED',flush=True)
'''
    env={**os.environ,'PYTHONPATH':os.pathsep.join([str(Path(__file__).resolve().parents[1]),os.environ.get('PYTHONPATH','')]),'HOME':str(tmp_path),'TERM':'xterm-256color','PYTHONDONTWRITEBYTECODE':'1'}
    for key in ('CI','NO_COLOR','CLICOLOR','DEVTOOL_EXECUTION_PRESENTATION','DEVTOOL_JOB_UI'):env.pop(key,None)
    for mode in ('parent','standalone'):
        child=pexpect.spawn(sys.executable,['-B','-c',code,str(tmp_path),mode],env=env,encoding='utf-8',timeout=20,dimensions=(30,100))
        log=StringIO();child.logfile_read=log
        try:
            child.expect('CI24 shard example')
            child.send('5')
            child.expect(pexpect.EOF);child.close()
            assert child.exitstatus==0, log.getvalue()[-5000:]
            assert 'M44_RESTORED' in log.getvalue()
            assert 'M6_PRESENTATION_WARNING' not in log.getvalue()
            assert 'CI24 exact-source qualification' in log.getvalue()
        finally:
            if child.isalive():child.close(force=True)
