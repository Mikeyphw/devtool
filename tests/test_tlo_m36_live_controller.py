"""M36: actual terminal ownership, explicit handoff and native exit fidelity."""
from __future__ import annotations

import os
from pathlib import Path
import signal
import sys
import threading
from io import StringIO

import pytest
from rich.console import Console

from devtool.live_controller import ForegroundLiveController, native_child_handoff
from devtool.execution_presentation import select_execution_presentation

ROOT = Path(__file__).resolve().parents[1]


def test_exclusive_foreground_ownership_and_error_handoff():
    console = Console(file=StringIO(), width=80, height=24)
    a, b = ForegroundLiveController(console), ForegroundLiveController(console)
    signals = {n: signal.getsignal(n) for n in (signal.SIGTERM, signal.SIGHUP)}
    a.start_live(lambda: 'a')
    try:
        with pytest.raises(RuntimeError, match='Another native'):
            b.start_live(lambda: 'b')
        errors = []
        def worker():
            try:
                b.start_live(lambda: 'worker')
            except RuntimeError as exc:
                errors.append(str(exc))
        t = threading.Thread(target=worker); t.start(); t.join()
        assert errors == ['Native Live requires foreground main thread']

        @native_child_handoff
        def child():
            assert not a.live_active
            b.start_live(lambda: 'b')
            try:
                return 9
            finally:
                b.close_live()
        assert child() == 9 and a.live_active
        with pytest.raises(ValueError, match='native failure'):
            with a.suspended():
                raise ValueError('native failure')
        assert not a.live_active and ForegroundLiveController._active is None
    finally:
        a.close_live(); b.close_live()
    assert all(signal.getsignal(n) == v for n, v in signals.items())


@pytest.mark.parametrize('width', [28, 40, 52, 60, 80, 120])
def test_native_runner_and_hook_real_pty(tmp_path, width):
    import pexpect
    code = r'''
import os,sys,termios,signal
from pathlib import Path
from rich.console import Console
from devtool.live_controller import ForegroundLiveController
from devtool.m6_live import OverlayLiveProjection
from devtool.runners import _run_process_live
from devtool.hooks.engine import _run_live_with_events
from tests.test_m6_live import _drill_fixture
fd=sys.stdin.fileno(); before=termios.tcgetattr(fd)
handlers={k:signal.getsignal(k) for k in (signal.SIGINT,signal.SIGTERM,signal.SIGHUP)}
monitor,_,calls=_drill_fixture(); monitor.console=Console()
with monitor:
    assert monitor.live_active
    rc,output=_run_process_live([sys.executable,'-u','-c',"print('CHILD_INPUT_READY',flush=True); answer=input(); print('CHILD_ANSWER='+answer,flush=True); raise SystemExit(7)"],cwd=os.getcwd(),env=os.environ.copy(),verbose=False,command_name='m36-probe',progress_parser='generic')
    assert rc==7 and 'CHILD_ANSWER=q' in output, (rc,output)
    assert monitor.live_active and not monitor.detached and not calls
assert termios.tcgetattr(fd)==before
parent=OverlayLiveProjection(source={'repository':'fixture'},enabled=True)
try:
    parent.start(); assert parent.live_active
    rc,output,tracker,events=_run_live_with_events([sys.executable,'-u','-c',"print('HOOK_ACTUAL_OUTPUT'); raise SystemExit(8)"],cwd=Path.cwd(),env=os.environ.copy(),timeout_seconds=3,activity_label='fixture hook',script_label='validate',stdin_text=None,render_progress=True)
    assert rc==8 and 'HOOK_ACTUAL_OUTPUT' in output
    assert parent.live_active
finally:
    parent.close()
assert ForegroundLiveController._active is None
assert termios.tcgetattr(fd)==before
assert all(signal.getsignal(k)==v for k,v in handlers.items())
print('M36_NATIVE_EXIT_AND_TTY_RESTORED',flush=True)
'''
    env = {**os.environ, 'TERM':'xterm-256color','PYTHONPATH':str(ROOT),'PYTHONDONTWRITEBYTECODE':'1', 'HOME':str(tmp_path)}
    for k in ('CI','NO_COLOR','CLICOLOR','COLUMNS','LINES','DEVTOOL_EXECUTION_PRESENTATION','DEVTOOL_JOB_UI'):
        env.pop(k,None)
    child = pexpect.spawn(sys.executable,['-B','-c',code],env=env,encoding='utf-8',timeout=15,dimensions=(24,width))
    log = StringIO(); child.logfile_read=log
    try:
        child.expect('CHILD_INPUT_READY')
        child.setwinsize(26, width+4)
        child.sendline('q')
        child.expect('M36_NATIVE_EXIT_AND_TTY_RESTORED')
        child.expect(pexpect.EOF)
        child.close()
        assert child.exitstatus == 0, log.getvalue()
        output=log.getvalue()
        assert 'EXECUTION' in output and 'OVERLAY APPLY' in output
        assert '\x1b[?1049h' not in output and 'Traceback' not in output
    finally:
        if child.isalive(): child.close(force=True)


def test_plain_opt_out_and_native_default():
    class TTY:
        def isatty(self): return True
    c=Console(file=StringIO(),force_terminal=True)
    assert select_execution_presentation(c,env={},stdin=TTY()).backend=='rich'
    for env in ({'CI':'true'}, {'TERM':'dumb'}, {'NO_COLOR':''}, {'CLICOLOR':'0'}, {'DEVTOOL_JOB_UI':'plain'}):
        assert select_execution_presentation(c,env=env,stdin=TTY()).backend=='plain'


@pytest.mark.parametrize('signum', [signal.SIGINT, signal.SIGTERM])
def test_signal_restores_passive_host_and_terminates_native_child(tmp_path, signum):
    import pexpect
    script = r'''
import os,sys,termios,signal
from devtool.live_controller import ForegroundLiveController
from devtool.runners import _run_process_live
fd=sys.stdin.fileno(); before=termios.tcgetattr(fd)
handlers={k:signal.getsignal(k) for k in (signal.SIGINT,signal.SIGTERM,signal.SIGHUP)}
rc=None
try:
    rc,_=_run_process_live([sys.executable,'-u','-c',"import os,time; print('CHILD_PID='+str(os.getpid()),flush=True); time.sleep(60)"],cwd=os.getcwd(),env=os.environ.copy(),verbose=False,command_name='interrupt-fixture',progress_parser='generic')
except SystemExit as exc:
    rc=exc.code
finally:
    assert ForegroundLiveController._active is None
    assert termios.tcgetattr(fd)==before
    assert all(signal.getsignal(k)==v for k,v in handlers.items())
    print('SIGNAL_RESTORED='+str(rc),flush=True)
raise SystemExit(rc)
'''
    env={**os.environ,'TERM':'xterm-256color','PYTHONPATH':str(ROOT),'HOME':str(tmp_path)}
    for k in ('CI','NO_COLOR','CLICOLOR','DEVTOOL_JOB_UI','DEVTOOL_EXECUTION_PRESENTATION'):env.pop(k,None)
    child=pexpect.spawn(sys.executable,['-B','-c',script],env=env,encoding='utf-8',timeout=12,dimensions=(24,80))
    try:
        child.expect(r'CHILD_PID=(\d+)')
        pid=int(child.match.group(1))
        os.kill(child.pid,signum)
        child.expect('SIGNAL_RESTORED='+str(128+signum))
        child.expect(pexpect.EOF); child.close()
        assert child.exitstatus==128+signum
        with pytest.raises(ProcessLookupError): os.kill(pid,0)
    finally:
        if child.isalive():child.close(force=True)


def test_output_burst_is_coalesced_and_private_key_not_rendered(monkeypatch):
    from devtool.execution_presentation import _RichExecutionPresenter
    console = Console(file=StringIO(), width=80, height=24, force_terminal=True)
    presenter = _RichExecutionPresenter(console)
    presenter.host.start_live(presenter._render)
    try:
        monkeypatch.setattr('devtool.execution_presentation.time.monotonic', lambda: 10.0)
        for i in range(50):
            line = f'burst-{i}\n'
            presenter.output_line(line)
            assert presenter.stream_line(line)
        assert 'burst-49' not in console.file.getvalue()
        for line in ('-----BEGIN PRIVATE KEY-----\n', 'private-body-sentinel\n',
                     '-----END PRIVATE KEY-----\n'):
            presenter.output_line(line)
            assert presenter.stream_line(line)
        presenter.refresh(force=True)
        text = console.file.getvalue()
        assert 'burst-0' not in text and 'burst-49' in text
        assert 'private-body-sentinel' not in text
        assert list(presenter._lines).count('burst-49') == 1
        assert presenter._lines[0] == 'burst-0'
    finally:
        presenter.stop()
