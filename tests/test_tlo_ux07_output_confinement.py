"""UX07: real native pipe output never escapes its admitted Rich frame."""
from __future__ import annotations

from io import StringIO
import os
from pathlib import Path
import re
import sys

import pytest
from rich.console import Console

from devtool.m6_live import BoundedLiveFrame, build_live_view
from devtool.workspace_viewport import FocusViewport

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize('width,height', [(18, 6), (28, 12), (40, 19), (80, 24)])
@pytest.mark.parametrize('kind', ['execution', 'overlay'])
def test_output_reserved_even_when_stages_fill_the_view(kind, width, height):
    source = {'stages': [{'name': f'long native stage {i}', 'status': 'running'} for i in range(40)]}
    output = StringIO()
    Console(file=output, width=width, height=height, color_system=None).print(
        BoundedLiveFrame(build_live_view(kind, source, width=width, height=height,
            focus='stages' if kind == 'overlay' else 'overview',
            viewport=FocusViewport() if kind == 'overlay' else None,
            log_lines=('old-output', 'LATEST-READY'))))
    rendered = output.getvalue()
    assert 'LATEST-READY' in rendered
    assert 'Ctrl+C' in rendered
    assert len(rendered.splitlines()) <= height - 3


@pytest.mark.parametrize('width,height', [(28, 12), (80, 24)])
@pytest.mark.parametrize('parent', [False, True])
def test_real_pty_runner_hook_output_and_native_prompt(tmp_path, width, height, parent):
    import pexpect
    script = r'''
import os,sys,termios,signal
from pathlib import Path
from rich.console import Console
from devtool.runners import _run_process_live
from devtool.hooks.engine import _run_live_with_events
from devtool.live_controller import ForegroundLiveController
from devtool.m6_live import OverlayLiveProjection
from devtool import lifecycle_live
from types import SimpleNamespace
from unittest.mock import patch
root=Path(sys.argv[1]); parent_mode=sys.argv[2]=='1'
fd=sys.stdin.fileno(); before=termios.tcgetattr(fd)
handlers={k:signal.getsignal(k) for k in (signal.SIGINT,signal.SIGTERM,signal.SIGHUP)}
parent=OverlayLiveProjection(source={'repository':'fixture'},enabled=True,console=Console()) if parent_mode else None
if parent:
    parent.start(); assert parent.live_active
    live=parent._live
    original=parent.output_line
    def checked(line):
        assert ForegroundLiveController._active is parent and parent._live is live
        original(line)
    parent.output_line=checked
    with patch.object(lifecycle_live,'active_observation',return_value=SimpleNamespace(presentation=parent)):
        assert lifecycle_live.lifecycle_notice('LIFECYCLE-NOTICE')
try:
    program="import sys; [print(f'BURST-OUT-{i:03}',flush=True) if i%2==0 else print(f'BURST-ERR-{i:03}',file=sys.stderr,flush=True) for i in range(420)]; print('READY-INPUT',flush=True); a=input(); print('ANSWER-'+a,flush=True); raise SystemExit(7)"
    rc,output=_run_process_live([sys.executable,'-u','-c',program],cwd=str(root),env=os.environ.copy(),verbose=parent_mode,command_name='ux07',progress_parser='generic',live_log_path=root/'native.log')
    expected=''.join(f'BURST-{"OUT" if i%2==0 else "ERR"}-{i:03}\n' for i in range(420))+'READY-INPUT\nANSWER-yes\n'
    assert rc==7 and output==expected, (rc,len(output))
    assert (root/'native.log').read_text()==expected
    if parent:
        assert parent._live is live and parent.live_active
        for stream in (False, True):
            rc,out,_,_=_run_live_with_events([sys.executable,'-u','-c',"print('HOOK-OUT',flush=True); import sys; print('HOOK-ERR',file=sys.stderr,flush=True); raise SystemExit(8)"],cwd=root,env=os.environ.copy(),timeout_seconds=4,activity_label='validation',script_label='validate',stdin_text=None,render_progress=True,stream_output=stream)
            assert rc==8 and out=='HOOK-OUT\nHOOK-ERR\n' and parent._live is live
        assert parent._output_seen >= 427 and len(parent._output)==400
        assert 'HOOK-ERR' in parent._output
        parent._refresh(force=True)
        with parent.prompt_display():
            assert not parent.live_active
            assert input('NATIVE-CONFIRM: ')=='approve'
        assert parent.live_active
finally:
    if parent: parent.close()
assert ForegroundLiveController._active is None
assert termios.tcgetattr(fd)==before
assert all(signal.getsignal(k)==v for k,v in handlers.items())
print('UX07-RESTORED',flush=True)
'''
    env = {**os.environ, 'TERM': 'xterm-256color', 'PYTHONPATH': os.pathsep.join((str(ROOT), os.environ.get('PYTHONPATH', ''))),
           'HOME': str(tmp_path), 'PYTHONDONTWRITEBYTECODE': '1'}
    for key in ('CI', 'NO_COLOR', 'CLICOLOR', 'COLUMNS', 'LINES', 'DEVTOOL_EXECUTION_PRESENTATION', 'DEVTOOL_JOB_UI'):
        env.pop(key, None)
    child = pexpect.spawn(sys.executable, ['-B', '-c', script, str(tmp_path), '1' if parent else '0'],
                          env=env, encoding='utf-8', timeout=25, dimensions=(height, width))
    log = StringIO(); child.logfile_read = log
    try:
        child.expect('READY-INPUT')
        child.sendline('yes')
        if parent:
            child.expect('NATIVE-CONFIRM: ')
            child.sendline('approve')
        child.expect('UX07-RESTORED')
        child.expect(pexpect.EOF); child.close()
        assert child.exitstatus == 0, log.getvalue()[-6000:]
        output = log.getvalue()
        assert '\x1b[?1049h' not in output and 'Traceback' not in output
        assert 'M6_PRESENTATION_WARNING' not in output
        assert '\x1b[' in output
        rendered = re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]', '', output)
        matching = [line for line in rendered.splitlines() if re.search(r'BURST-(OUT|ERR)-\d+', line)]
        assert matching and all('│' in line for line in matching), matching[:10]
        assert 'BURST-ERR-419' in output
        if parent:
            for sentinel in ('LIFECYCLE-NOTICE', 'HOOK-OUT', 'HOOK-ERR'):
                rows = [line for line in rendered.splitlines() if sentinel in line]
                assert rows and all('│' in line for line in rows), rows
    finally:
        if child.isalive(): child.close(force=True)


def test_plain_verbose_still_streams_complete_output(tmp_path, capsys):
    from devtool.runners import _run_process_live
    rc, output = _run_process_live([sys.executable, '-u', '-c', "print('plain-out'); import sys; print('plain-err',file=sys.stderr); raise SystemExit(5)"],
        cwd=str(tmp_path), env={**os.environ, 'DEVTOOL_EXECUTION_PRESENTATION': 'plain'}, verbose=True)
    assert rc == 5 and output == 'plain-out\nplain-err\n'
    assert capsys.readouterr().out == output


def test_scheduler_workers_publish_only_to_their_bound_parent(tmp_path, capsys):
    from concurrent.futures import ThreadPoolExecutor
    from devtool.live_controller import captured_output_owner
    from devtool.m6_live import OverlayLiveProjection
    from devtool.workflow_scheduler import run_workflow_specs
    from test_rm02_dependency_ready import _fixture

    stream = StringIO()
    parent = OverlayLiveProjection(source={'repository': 'fixture'}, enabled=True,
        console=Console(file=stream, force_terminal=True, width=80, height=24))
    jobs = {name: {'command': [sys.executable, '-u', '-c', code]} for name, code in {
        'a': "import time; print('-----BEGIN PRIVATE KEY-----'); time.sleep(.4); print('SECRET-BODY-A'); print('-----END PRIVATE KEY-----'); print('NODE-A-END')",
        'b': "import time; time.sleep(.2); print('NODE-B-OUTPUT'); time.sleep(.4); print('NODE-B-END')",
    }.items()}
    config, specs = _fixture(tmp_path, jobs=jobs, edges={'a': [], 'b': []})
    parent.start()
    try:
        owner = parent._live
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(captured_output_owner).result() is None
        results, raw, plan = run_workflow_specs(config, specs, verbose=True,
            dry_run=False, continue_on_error=False, log_path=tmp_path/'complete.log',
            parallel_requested=True, max_parallel_nodes=2)
        assert all(r.returncode == 0 for r in results)
        assert len(plan.actual_start_order) == 2
        assert parent._live is owner
        assert 'NODE-A-END' in parent._output and 'NODE-B-OUTPUT' in parent._output
        assert 'NODE-B-END' in parent._output
        assert 'SECRET-BODY-A' not in '\n'.join(parent._output)
        assert all(x in raw for x in ('NODE-A-END', 'NODE-B-OUTPUT', 'NODE-B-END'))
        assert 'NODE-B-OUTPUT' in (tmp_path/'complete.log').read_text()
        parent._refresh(force=True)
    finally:
        parent.close()
    assert 'NODE-B-OUTPUT' not in capsys.readouterr().out
    assert 'SECRET-BODY-A' not in stream.getvalue()


def test_validation_announcements_use_active_frame_and_machine_stays_silent(capsys):
    from types import SimpleNamespace
    from unittest.mock import patch
    from devtool import cli
    phase = SimpleNamespace(index=1, total=1, label='fixture', status='passed')
    session = SimpleNamespace(phases=[phase], session_id='fixture')
    with patch.object(cli, 'overlay_status', return_value=True) as route:
        cli._announce_validation_phase_started(SimpleNamespace(), phase)
        cli._announce_validation_phase_finished(SimpleNamespace(), session, phase)
        cli._announce_validation_session_completed(SimpleNamespace(), session)
        assert route.call_count == 3
        cli._announce_validation_phase_started(SimpleNamespace(json=True), phase)
        assert route.call_count == 3
    assert not capsys.readouterr().out
