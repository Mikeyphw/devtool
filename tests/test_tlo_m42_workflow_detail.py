"""M42: verified workflow details share the native M6 chrome and viewport."""
from tests.detail_read_helpers import drain_reads
from copy import deepcopy
from io import StringIO
import os
from pathlib import Path
import sys

import pytest
from rich.cells import cell_len
from rich.console import Console

from devtool import m6_live, workspace_viewport
from devtool.workspace_viewport import FocusViewport, LogCursor
from tests.test_m6_live import _drill_fixture, _drill_render, _DRILL_SNAP


@pytest.mark.parametrize('width,height',[(28,16),(40,19),(80,24),(120,40)])
def test_workflow_pages_use_existing_m6_renderer_without_provider_reads(monkeypatch,width,height):
    def forbidden(*args,**kwargs):
        raise AssertionError('Standalone workspace renderer must not be entered')
    monkeypatch.setattr(workspace_viewport,'render_workspace',forbidden)
    calls=[]
    real=m6_live._compact_live_view
    def record(**kwargs):
        calls.append(kwargs['label'])
        return real(**kwargs)
    monkeypatch.setattr(m6_live,'_compact_live_view',record)
    m,_,gets=_drill_fixture(width=width,height=height)
    before=deepcopy(m.last)
    m.job_log_fetcher=lambda run,job:('EXACT_BOUND_JOB_OUTPUT','token=ghp_abcdefghijklmnopqrstuvwxyz1234567890')
    m.key('2');root=_drill_render(m)
    assert 'WORKFLOW RUNS' in root and not gets
    m.key('enter');_drill_render(m);assert not gets
    drain_reads(m);assert len(gets)==3
    frames=[root,_drill_render(m)]
    m.key('enter');frames.append(_drill_render(m))
    m.key('down');m.key('enter');frames.append(_drill_render(m))
    m.key('v');frames.append(_drill_render(m))
    m.key('b');m.key('l');drain_reads(m);frames.append(_drill_render(m))
    assert any('LOGS' in x for x in calls)
    assert any('IDENTITY' in x for x in calls)
    assert any('DETAIL' in x for x in calls)
    assert 'EXACT_BOUND_JOB_OUTPUT' in frames[-1]
    for frame in frames:
        assert 'DEVTOOL · PR CHECKS' in frame
        assert 'CI CHECKS_RUNNING' in frame
        assert len(frame.splitlines()) <= height-3
        assert all(cell_len(row)<=width for row in frame.splitlines())
        assert 'ghp_' not in frame
    assert m.last==before and len(gets)==3 and not m.refresh_requested


def test_log_viewport_reflows_and_pages_without_new_reads_or_keyboard_render(monkeypatch):
    m,_,gets=_drill_fixture(width=40,height=19)
    requested=[]
    m.job_log_fetcher=lambda run,job:requested.append((run['id'],job['id'])) or tuple(f'LOG-{i:03}-'+ 'x'*80 for i in range(100))
    m.key('enter');drain_reads(m);m.key('enter');m.key('l');drain_reads(m)
    _drill_render(m)
    initial=m._drill_viewport.cursor
    with monkeypatch.context() as patch:
        patch.setattr(m,'_render_drilldown',lambda:pytest.fail('keyboard must not render'))
        m.key(']')
    cursor=m._drill_cursor
    assert cursor!=initial
    m.console.width=28;m.console.height=16
    _drill_render(m)
    assert m._drill_cursor==cursor
    m.key('G');_drill_render(m)
    assert m._drill_cursor.line>=96
    m.key('g');_drill_render(m)
    assert m._drill_cursor==LogCursor()
    assert requested==[(23,89)] and len(gets)==3
    m.key('b');assert not m._drill_lines
    _drill_render(m);assert requested==[(23,89)]


def test_large_roster_selection_and_native_verdict_are_independent():
    vp=FocusViewport()
    snapshot={'state':'REQUIRED_CHECKS_PASSED','checks_qualified':False}
    rows=tuple({'id':i+1,'name':f'WORKFLOW-{i:03}','conclusion':'success'} for i in range(200))
    page=m6_live.WorkflowDetail('WORKFLOW RUNS',rows,selected=190,reveal_selection=True)
    stream=StringIO();console=Console(file=stream,width=40,height=16,color_system=None)
    console.print(m6_live.build_live_view('ci',snapshot,width=40,height=16,viewport=vp,workflow_detail=page))
    text=stream.getvalue()
    assert 'WORKFLOW-190' in text and 'CHECKS_EVIDENCE_PENDING' in text
    assert 'PASS / REQUIRED_CHECKS_PASSED' not in text
    assert len(text.splitlines())<=13
    assert snapshot=={'state':'REQUIRED_CHECKS_PASSED','checks_qualified':False}


def test_real_single_live_owner_through_workflow_job_step_identity_and_log(tmp_path):
    import pexpect
    code=r"""
import sys,termios,time
from rich.console import Console
from tests.test_m6_live import _drill_fixture,_DRILL_SNAP
from devtool.delivery_rich import MonitorDetached
from devtool.live_controller import ForegroundLiveController
from devtool import workspace_viewport
fd=sys.stdin.fileno();before=termios.tcgetattr(fd)
def forbidden(*args,**kwargs): raise AssertionError('alternate renderer')
workspace_viewport.render_workspace=forbidden
m,_,calls=_drill_fixture();m.console=Console(force_terminal=True)
logs=[];m.job_log_fetcher=lambda run,job:logs.append((run['id'],job['id'])) or ('M42_BOUND_LOG',)
with m:
    owner=m._live
    keyboard=m._keyboard
    m.observe(_DRILL_SNAP)
    deadline=time.monotonic()+20
    while not m.detached and time.monotonic()<deadline:
        try:m.wait_interval(.08)
        except MonitorDetached:pass
        assert m._live is owner and m._keyboard is keyboard
        assert ForegroundLiveController._active is m
assert m.detached and termios.tcgetattr(fd)==before
assert ForegroundLiveController._active is None and len(calls)==3 and logs==[(23,89)]
print('M42_OWNER_RESTORED',flush=True)
"""
    env={**os.environ,'PYTHONPATH':str(Path(__file__).resolve().parents[1]),'TERM':'xterm-256color','HOME':str(tmp_path),'PYTHONDONTWRITEBYTECODE':'1'}
    for key in ('CI','NO_COLOR','CLICOLOR','COLUMNS','LINES'):env.pop(key,None)
    child=pexpect.spawn(sys.executable,['-B','-c',code],env=env,encoding='utf-8',timeout=12,dimensions=(24,80))
    try:
        child.expect('PR CHECKS');child.send('2');child.expect('WORKFLOW RUNS');child.send('\r');child.expect('Compile job')
        child.send('\r');child.expect('Prepare step');child.send('v');child.expect('PR source:')
        child.send('b');child.expect('Prepare step');child.setwinsize(19,40);child.send('l');child.expect('M42_BOUND_LOG')
        child.send('b');child.expect('Prepare step');child.send('b');child.expect('Compile job');child.send('q');child.expect('M42_OWNER_RESTORED');child.expect(pexpect.EOF)
        child.close();assert child.exitstatus==0
    finally:
        if child.isalive():child.close(force=True)
