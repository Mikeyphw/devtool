"""M37: actual native progress remains measured and inspectable on shared Live."""
from io import StringIO
import json
import os
from pathlib import Path
import sys

import pytest
from rich.console import Console

from devtool.core.events import EventBus, NodeStarted, NodeDiscovered, ProcessStarted, NodeProgressChanged
from devtool.execution_telemetry import execution_projection, tracker_projection
from devtool.execution_presentation import _RichExecutionPresenter
from devtool.generic_progress import GenericProgressTracker
from devtool.gradle_progress import GradleProgressTracker
from devtool.npm_progress import NpmProgressTracker
from devtool.dotnet_progress import DotnetProgressTracker
from devtool.m6_live import build_live_view


def render(source, *, focus='stages', width=120):
    stream = StringIO()
    console = Console(file=stream, width=width, height=60, color_system=None)
    console.print(build_live_view('execution', source, width=width, focus=focus, height=60))
    return stream.getvalue()


def test_measured_counts_and_position_are_independent():
    source = tracker_projection(dict(completed=2, total=8, unit_label='tests', percent=25,
                                     tests_passed=1, tests_failed=1, tests_skipped=0,
                                     tests_total=8, warnings=2, errors=1,
                                     phase_index=3, phase_total=5, target_phase_index=1, target_phase_total=2,
                                     returncode=7))
    text = render(source)
    for word in ('3/5 (position)', '1/2 (position)', '2/8 tests', '1 passed', '1 failed', '8 total', '2 warnings', '1 errors'):
        assert word in text
    assert '100%' not in text
    source = tracker_projection(dict(completed=8, total=8, unit_label='tests', percent=100,
                                     progress_finalization='process-exit', measured_completed=2, measured_percent=25))
    assert '2/8 tests' in render(source)
    assert '8/8 tests' not in render(source)


@pytest.mark.parametrize('raw', [{}, {'completed': True, 'total': 0, 'percent': float('nan')},
                                 {'completed': 8, 'total': 2, 'percent': 100},
                                 {'completed': 2, 'total': None, 'returncode': 0}])
def test_invalid_or_unknown_work_never_manufactures_completion(raw):
    text = render(tracker_projection(raw))
    assert '100%' not in text and '8/2' not in text
    assert 'indeterminate' in text or 'total unknown' in text


def test_exact_run_node_attempt_selection():
    bus = EventBus()
    for node in ('ours', 'other'):
        bus.publish(NodeStarted(run_id='m37', node_id=node, label=node))
        bus.publish(NodeDiscovered(run_id='m37', node_id=node+'-child', parent_id=node, label=node+' child'))
        bus.publish(NodeProgressChanged(run_id='m37', node_id=node+'-child', current=1, total=3, percent=33))
    bus.publish(ProcessStarted(run_id='m37', node_id='ours', process_id='first', pid=11))
    bus.publish(ProcessStarted(run_id='m37', node_id='ours', process_id='second', pid=12))
    bus.publish(ProcessStarted(run_id='m37', node_id='other', process_id='foreign', pid=13))
    snap = bus.execution_store.snapshot('m37')
    value = execution_projection(snap, run_id='m37', node_id='ours', process_id='second')
    assert value['pid'] == 12 and value['process_id'] == 'second'
    assert [r['name'] for r in value['child_stages']] == ['ours child']
    assert execution_projection(snap, run_id='wrong', node_id='ours', process_id='second') == {}
    assert 'pid' not in execution_projection(snap, run_id='m37', node_id='ours', process_id='foreign')


def test_real_parser_snapshots(tmp_path):
    console = Console(file=StringIO(), color_system=None)
    generic = GenericProgressTracker([sys.executable, '-m', 'pytest'], str(tmp_path), 'pytest', console)
    generic.update_from_line('collected 4 items')
    generic.update_from_line('tests/test_a.py .F [ 50%]')
    snap = tracker_projection(generic.snapshot())
    assert snap['tests_passed'] == 1 and snap['tests_failed'] == 1 and snap['total'] == 4
    assert '2/4 tests' in render(snap)
    gradle = GradleProgressTracker(['gradle', 'test'], str(tmp_path), 'test', console)
    # Parse recorded hosted protocol-shaped events, never launch Gradle locally.
    for seq, kind, payload in ((1, 'task-graph', {'total': 5}),
                               (2, 'task-start', {'task': ':app:test', 'completed': 2, 'total': 5}),
                               (3, 'test-finish', {'test': 'A.fails', 'passed': 1, 'failed': 1, 'skipped': 0, 'total': 2})):
        gradle.update_from_line('DEVTOOL_EVENT '+json.dumps(dict(sequence=seq, kind=kind, **payload)))
    snap = tracker_projection(gradle.snapshot())
    assert snap['completed'] == 2 and snap['total'] == 5 and snap['tests_failed'] == 1
    assert ':app:test' in render(snap)
    (tmp_path/'package.json').write_text(json.dumps({'name':'pkg', 'scripts':{'build':'echo ok'}}))
    npm = NpmProgressTracker(['npm', 'run', 'build'], str(tmp_path), 'build', console)
    npm.update_from_line('> pkg@1.0.0 build')
    snap = tracker_projection(npm.snapshot())
    assert snap['current_task'] and snap['unit_label'] == 'scripts'
    assert 'build' in render(snap)
    (tmp_path/'App.csproj').write_text('<Project/>')
    dotnet = DotnetProgressTracker(['dotnet', 'test', 'App.csproj'], str(tmp_path), 'test', console)
    dotnet.update_callback = lambda _: None
    dotnet.update_from_line('Failed!  - Failed: 1, Passed: 2, Skipped: 1, Total: 4, Duration: 1 s - App.dll (net8.0)')
    snap = tracker_projection(dotnet.snapshot())
    assert snap['tests_passed'] == 2 and snap['tests_failed'] == 1 and snap['tests_skipped'] == 1
    assert '2 passed' in render(snap)


def test_redacted_preview_bounded_and_clock_is_child_activity_only(monkeypatch):
    stream = StringIO()
    presenter = _RichExecutionPresenter(Console(file=stream, width=120, height=60, color_system=None))
    now = [10.0]
    monkeypatch.setattr('devtool.execution_presentation.time.monotonic', lambda: now[0])
    presenter.note_child_output()
    presenter.output_line('first')
    now[0] = 17.0
    presenter.output_line('Devtool heartbeat')
    assert presenter._last_output_at == 10.0
    for line in ('-----BEGIN PRIVATE KEY-----', 'private-body-m37', '-----END PRIVATE KEY-----'):
        presenter.output_line(line+'\n')
        presenter.update({'detail': line, 'current_test': line})
        presenter.host.console.print(presenter._render())
    assert 'private-body-m37' not in stream.getvalue()
    for index in range(500):
        presenter.output_line(str(index))
    assert len(presenter._lines) == 400 and presenter._lines[-1] == '499'


@pytest.mark.parametrize('exit_code', [0, 7])
def test_real_pty_native_progress_before_exit(tmp_path, exit_code):
    import pexpect
    root = Path(__file__).resolve().parents[1]
    script = '''import os, sys
from devtool.runners import _run_process_live
rc,out = _run_process_live([sys.executable,'-u','-c',"import time; print('collected 4 items', flush=True); print('tests/test_a.py .F [ 50%]', flush=True); time.sleep(1.5); raise SystemExit(" + sys.argv[1] + ")"],cwd=os.getcwd(),env=os.environ.copy(),verbose=False,command_name='pytest',progress_argv=[sys.executable,'-m','pytest'],phase_index=2,phase_total=4,live_log_path=sys.argv[2])
print('ACTUAL_EXIT='+str(rc), flush=True)
raise SystemExit(rc)
'''
    env={**os.environ, 'TERM':'xterm-256color', 'PYTHONPATH':str(root)+os.pathsep+os.environ.get('PYTHONPATH',''), 'HOME':str(tmp_path)}
    for name in ('CI','NO_COLOR','CLICOLOR','DEVTOOL_EXECUTION_PRESENTATION','DEVTOOL_JOB_UI'):
        env.pop(name,None)
    log = tmp_path/'native.log'
    child=pexpect.spawn(sys.executable,['-B','-c',script,str(exit_code),str(log)],env=env,encoding='utf-8',timeout=10,dimensions=(34,100))
    try:
        child.expect('2/4 tests')
        assert child.isalive() and 'collected 4 items' in log.read_text()
        child.expect('ACTUAL_EXIT='+str(exit_code))
        child.expect(pexpect.EOF)
        child.close()
        assert child.exitstatus==exit_code
    finally:
        if child.isalive(): child.close(force=True)
