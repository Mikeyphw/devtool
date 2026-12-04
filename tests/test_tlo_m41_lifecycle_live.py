"""M41 — continuous parent observation across actual native terminal handoffs."""
from io import StringIO
import os
from pathlib import Path
import sys

import pytest
from rich.console import Console

from devtool.core.events.bus import EventBus
from devtool.lifecycle_live import LifecycleLiveProjection, native_terminal_handoff
from devtool.native_lifecycle_events import LifecycleObservation
from tests.test_tlo_m33_lifecycle_plan import plan, flags


def _view(tmp_path):
    obs = LifecycleObservation(plan(tmp_path, args=flags(action='lifecycle', approve_apply=True, approve_remote=True)), bus=EventBus())
    view = LifecycleLiveProjection(obs, enabled=True, console=Console(file=StringIO(), width=80, height=24))
    return obs, view


def test_exact_native_rows_and_separate_qualification(tmp_path):
    obs, view = _view(tmp_path)
    with obs:
        obs.observed('apply')
        obs.session({'id':'1'*32, 'head_sha':'2'*40, 'native_apply':{}}, applied=True)
        view._render()
        assert 'native_apply_state' not in view.data
        assert view.data['remote_state'] == 'unknown'
        assert view.data['ci24_state'] == 'not-selected'
        obs.observed('deliver')
        obs.observed('required-ci', status='blocked', rc=3)
        obs.finish(3)
        view._render()
        assert view.data['remote_state'] == 'succeeded'
        assert view.data['required_ci_state'] == 'blocked'
        assert view.data['native_exit'] == 3
        assert view.data['completion_status'] == 'failed'
        assert len({r['id'] for r in view._rows}) == len(view._rows)
        assert all(row['run_id'] == obs.run_id for row in view._rows)


def test_committed_session_evidence_and_resume_without_replay(tmp_path):
    obs, view = _view(tmp_path)
    with obs:
        session={'id':'1'*32,'head_sha':'2'*40,'native_apply':{'commit':'2'*40,'state':'COMMITTED',
                 'transaction_status':'completed','transaction_id':'actual-transaction','validation_status':'ok'}}
        obs.session(session,applied=False)
        view._render()
        assert view.data['commit']=='2'*40 and view.data['session_id']=='1'*32
        assert view.data['native_apply_state']=='COMMITTED'
        assert next(row for row in view._rows if row['name']=='apply')['status']=='unknown'
        obs.finish(0)
        view._render()
        assert view.data['native_exit']==0 and view.data['required_ci_state']=='not-selected'


def test_ui_failure_does_not_replace_native_result(tmp_path):
    obs, view = _view(tmp_path)
    def broken():raise ValueError('UI failure')
    view.refresh_observation=broken
    obs.presentation=view
    with obs:
        with obs.boundary('apply') as complete:complete()
        obs.finish(0)
    assert obs.reference()['view']['status']=='succeeded'


def test_nested_handoff_and_exception_without_view():
    with native_terminal_handoff():
        with native_terminal_handoff():pass
        with pytest.raises(RuntimeError,match='native failure'):
            with native_terminal_handoff():raise RuntimeError('native failure')


@pytest.mark.parametrize('exit_code',[0,7])
def test_real_native_child_terminal_and_parent_view_continuity(tmp_path,exit_code):
    import pexpect
    root=Path(__file__).resolve().parents[1]
    code=r'''
import sys, termios, signal
from pathlib import Path
from devtool.core.events.bus import EventBus
from devtool.live_controller import ForegroundLiveController
from devtool.lifecycle_live import lifecycle_display
from devtool.native_lifecycle_events import LifecycleObservation
from devtool.launcher_contract_v3 import exec_cmd, NativeCommandRefused
from tests.test_tlo_m33_lifecycle_plan import plan,flags
fd=sys.stdin.fileno(); before=termios.tcgetattr(fd)
handlers={sig:signal.getsignal(sig) for sig in (signal.SIGTERM,signal.SIGHUP,signal.SIGINT)}
obs=LifecycleObservation(plan(Path(sys.argv[1]),args=flags(action='lifecycle',approve_apply=True,approve_remote=True)),bus=EventBus())
rc=int(sys.argv[2]); actual=None
try:
    with lifecycle_display(obs),obs:
        view=obs.presentation
        assert view is not None and view.live_active
        view.focus='identity'; focus=view.focus
        with obs.boundary('apply') as complete:complete()
        with obs.boundary('deliver') as complete:
            script="import sys; print('M41_NATIVE_PROMPT',flush=True); assert input()=='native-input'; print('M41_NATIVE_CHILD_RETURN',flush=True); raise SystemExit("+str(rc)+")"
            exec_cmd([sys.executable,'-c',script],stage='native-test-child',cwd=None,devtool_root=None,timeout=12,live=True,tty_live=True)
            complete()
        assert view.live_active and view.focus==focus and obs.presentation is view
        with obs.boundary('required-ci') as complete:complete(status='blocked',rc=3)
        obs.finish(3)
        actual=3
except NativeCommandRefused as exc:
    actual=exc.returncode
assert actual==(3 if rc==0 else rc)
assert ForegroundLiveController._active is None and termios.tcgetattr(fd)==before
assert all(signal.getsignal(s)==v for s,v in handlers.items())
assert obs.presentation is None
assert not view._broken and view.data['native_exit']==actual
assert view.data['required_ci_state']==('blocked' if rc==0 else 'not-selected')
print('M41_RESTORED',flush=True)
raise SystemExit(actual)
'''
    env={**os.environ,'PYTHONPATH':str(root),'HOME':str(tmp_path),'TERM':'xterm-256color','PYTHONDONTWRITEBYTECODE':'1'}
    for k in ('CI','NO_COLOR','CLICOLOR','DEVTOOL_EXECUTION_PRESENTATION','DEVTOOL_JOB_UI'):env.pop(k,None)
    child=pexpect.spawn(sys.executable,['-B','-c',code,str(tmp_path),str(exit_code)],env=env,encoding='utf-8',timeout=20,dimensions=(30,100))
    log=StringIO();child.logfile_read=log
    try:
        child.expect('M41_NATIVE_PROMPT');child.sendline('native-input')
        child.expect(pexpect.EOF);child.close()
        assert 'M41_NATIVE_CHILD_RETURN' in log.getvalue()
        assert 'M41_RESTORED' in log.getvalue(),log.getvalue()[-5000:]
        assert 'NATIVE LIFECYCLE' in log.getvalue()
        assert 'M6_PRESENTATION_WARNING' not in log.getvalue()
        assert child.exitstatus==(3 if exit_code==0 else exit_code)
    finally:
        if child.isalive():child.close(force=True)
