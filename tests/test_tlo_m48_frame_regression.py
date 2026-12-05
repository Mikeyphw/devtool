"""DT-20261205-01: preserve shared chrome and context, not only reachability."""
from copy import deepcopy
from io import StringIO

import pytest
from rich.cells import cell_len
from rich.console import Console

from devtool.m6_live import BoundedLiveFrame, WorkflowDetail, build_live_view
from devtool.workspace_viewport import FocusViewport, LogCursor


def frame(kind, snapshot, width, height, **kwargs):
    stream = StringIO()
    console = Console(file=stream, width=width, height=height, color_system=None)
    view = build_live_view(kind, snapshot, width=width, height=height, **kwargs)
    console.print(BoundedLiveFrame(view))
    rows = stream.getvalue().splitlines()
    assert len(rows) == height-3
    assert all(cell_len(row) <= width for row in rows)
    return rows


def assert_frame(rows):
    assert rows[0].startswith('╭') and 'M6 · NATIVE LIVE' in rows[0]
    assert sum('M6 · NATIVE LIVE' in row for row in rows) == 1
    assert any(row.startswith('╰') for row in rows)
    # No unframed evidence/controls below the border.
    end = next(i for i,row in enumerate(rows) if row.startswith('╰'))
    assert all(row.startswith('│') and row.endswith('│') for row in rows[1:end])
    assert all(not row.strip() for row in rows[end+1:])
    return '\n'.join(rows)


@pytest.mark.parametrize('width,height',[(28,16),(40,18),(60,30),(80,35),(120,40)])
@pytest.mark.parametrize('selected',[0,9,19])
def test_overlay_context_and_density(width,height,selected):
    snapshot = {'repository':'fixture/repo','elapsed':'33s','completion_status':'in_progress',
                'stages':[{'name':f'stage-{i:02}','status':'running' if i==selected else
                           'success' if i<selected else 'planned'} for i in range(20)]}
    before = deepcopy(snapshot)
    rows=frame('overlay',snapshot,width,height,focus='stages',selected=selected,
               viewport=FocusViewport(),reveal_selection=True,icons='unicode')
    text=assert_frame(rows)
    assert 'Repository fixture/repo' in text
    assert 'Elapsed 33s' in text
    assert f'› stage-{selected:02}' in text
    assert 'Ctrl+C native interrupt' in text
    if selected and width>=40:
        assert f'stage-{selected-1:02}' in text
    if width>=60:
        assert sum(bool(row.strip()) for row in rows) >= min(height-3,20)
    assert snapshot==before


@pytest.mark.parametrize('width,height',[(28,16),(40,19),(60,25),(80,35),(120,40)])
def test_ci_ci24_details_share_frame_and_truth(width,height):
    ci={'repository':'fixture/repo','state':'CHECKS_RUNNING','monitor_elapsed':'7s',
        'runs':[{'id':i,'name':f'CI-{i:02}','status':'completed'} for i in range(19)]+
               [{'id':20,'name':'ACTIVE-CI','status':'in_progress','completed':3,'total':10}],
        'poll':2,'events':[{'timestamp':'2026-12-05T00:00Z','message':'native observation'}]}
    text=assert_frame(frame('ci',ci,width,height,selected=19,viewport=FocusViewport(),reveal_selection=True))
    assert 'Repository fixture/repo' in text and 'ACTIVE-CI' in text
    assert 'CHECKS_RUNNING' in text and 'PASS / REQUIRED_CHECKS_PASSED' not in text
    detail=WorkflowDetail('WORKFLOW RUNS',tuple(ci['runs']),selected=19,reveal_selection=True)
    text=assert_frame(frame('ci',ci,width,height,viewport=FocusViewport(),workflow_detail=detail))
    assert 'ACTIVE-CI' in text and 'CI CHECKS_RUNNING' in text
    tracker={'repository':'fixture/repo','elapsed':'9s','completion_status':'in_progress',
             'ci24_tracking':True,'stages':ci['runs'],'ci24_observation':{
                 'run_id':22,'archive_progress':'3/25','receipt_state':'WAITING_REMOTE','exact_verified':False}}
    text=assert_frame(frame('overlay',tracker,width,height,focus='stages',selected=19,
                            viewport=FocusViewport(),reveal_selection=True))
    assert 'ACTIVE-CI' in text and 'Ctrl+C native interrupt' in text
    assert 'VERIFIED NATIVE RECEIPT' not in text


def test_execution_short_overview_reserves_native_footer_and_real_measurement():
    snapshot={'command':'pytest','target':'/very/long/path/'+'abc/'*35,'elapsed':'12s','completion_status':'running',
              'completed':2,'total':4,'unit_label':'tests','stages':[{'name':'test','status':'running'}]}
    for width,height in ((28,16),(40,18),(80,35),(120,40)):
        text=assert_frame(frame('execution',snapshot,width,height,log_lines=('real output',)))
        assert 'Ctrl+C native interrupt' in text
        assert '2/4 tests' in text
        assert '100%' not in text


def test_reveal_does_not_jump_when_visible_and_backfills_tail():
    rows=tuple(f'row-{i:02}' for i in range(20))
    vp=FocusViewport();vp.reveal_row=4
    assert vp.update(rows,20,7)==list(rows[:7])
    assert vp.cursor==LogCursor()
    vp.reveal_row=19
    assert vp.update(rows,20,7)==list(rows[-7:])
    assert vp.cursor==LogCursor(13)
    # Shrink and grow while following: active selection stays visible.
    vp.reveal_row=19
    assert vp.update(rows,12,3)==list(rows[-3:])
    vp.reveal_row=19
    assert vp.update(rows,20,9)==list(rows[-9:])
    # Explicit manual pages keep their anchor across observations and resize.
    vp.move(False);anchor=vp.cursor
    vp.update(rows,16,5)
    assert vp.cursor==anchor


def test_short_stages_use_real_adjacent_observations_without_polling():
    snapshot={'repository':'fixture/repo','elapsed':'2s','completion_status':'running',
              'stages':[{'name':'git-commit','status':'running'}],
              'events':[{'timestamp':'2026-12-05T00:00Z','message':'REAL-EVENT'}],
              'output_seen':1}
    text=assert_frame(frame('overlay',snapshot,80,35,focus='stages',viewport=FocusViewport(),
                            log_lines=('REAL-OUTPUT',),reveal_selection=True))
    assert 'REAL-EVENT' in text and 'REAL-OUTPUT' in text and 'EVIDENCE' in text


def test_log_paging_remains_lossless_at_panel_inner_width():
    lines=tuple(f'{i:02} '+'abcdefghijklmnop'*5 for i in range(30))
    snap={'repository':'fixture/repo','state':'CHECKS_RUNNING'}
    vp=FocusViewport();seen=[]
    while True:
        frame('ci',snap,28,16,viewport=vp,workflow_detail=WorkflowDetail('LOGS',lines=lines))
        from devtool.workspace_viewport import log_page
        page,_=log_page(vp.lines,vp.cursor,vp.width,vp.capacity)
        seen.extend(page)
        anchor=vp.cursor;vp.move(True)
        if vp.cursor==anchor:break
    assert ''.join(seen)==''.join(lines)
    assert vp.width==24


def test_resize_keeps_selection_until_explicit_manual_page():
    rows=tuple(f'row-{i:02}' for i in range(40))
    vp=FocusViewport();vp.reveal_row=38
    vp.update(rows,40,20)
    assert rows[38] in vp.update(rows,20,5)
    assert rows[38] in vp.update(rows,40,20)
    vp.move(False);anchor=vp.cursor
    assert vp.selection_row is None
    vp.update(rows,20,5)
    assert vp.cursor==anchor


def test_actual_live_overlay_resize_prompt_and_same_controller(tmp_path):
    import os
    import sys
    from pathlib import Path
    import pexpect
    script = r'''
import sys,time,termios
from types import SimpleNamespace
from devtool.m6_live import OverlayLiveProjection
from devtool.live_controller import ForegroundLiveController
from rich.console import Console
from io import StringIO
fd=sys.stdin.fileno();before=termios.tcgetattr(fd)
view=OverlayLiveProjection(source={'repository':'fixture/repo'},enabled=True,console=Console(force_terminal=True))
result=SimpleNamespace(returncode=0,skipped=False,metadata={})
def capture(w,h):
    sink=StringIO(); console=Console(file=sink,width=w,height=h,color_system=None)
    console.print(view._render())
    out=sink.getvalue();assert 'M6 · NATIVE LIVE' in out and 'Repository fixture/repo' in out
    assert 'git-commit' in out and 'Ctrl+C native interrupt' in out
    assert len(out.splitlines())==h-3
    if w>=60:assert 'stage-18' in out and sum(bool(x.strip()) for x in out.splitlines())>=min(h-3,20)
try:
    view.start()
    for i in range(19):
        tok=view.begin(f'stage-{i:02}','completed');view.end(tok,results=[result])
    tok=view.begin('git-commit','native')
    capture(80,35)
    print('M48_READY_RESIZE',flush=True)
    deadline=time.monotonic()+7
    while view.console.height!=16 and time.monotonic()<deadline:
        view.refresh_live();time.sleep(.05)
    assert (view.console.width,view.console.height)==(28,16)
    capture(28,16)
    print('M48_NARROW_FRAME',flush=True)
    while view.console.height!=35 and time.monotonic()<deadline:
        view.refresh_live();time.sleep(.05)
    assert (view.console.width,view.console.height)==(80,35)
    capture(80,35)
    with view.prompt_display():
        assert not view.live_active
        assert input('M48_NATIVE_PROMPT: ')=='q'
    assert view.live_active and ForegroundLiveController._active is view
    view.end(tok,results=[result])
finally:view.close()
assert ForegroundLiveController._active is None and termios.tcgetattr(fd)==before
print('M48_TERMINAL_RESTORED',flush=True)
'''
    env={**os.environ,'TERM':'xterm-256color','PYTHONPATH':str(Path(__file__).resolve().parents[1]),
         'PYTHONDONTWRITEBYTECODE':'1','HOME':str(tmp_path)}
    for key in ('CI','NO_COLOR','CLICOLOR','COLUMNS','LINES','DEVTOOL_JOB_UI'):
        env.pop(key,None)
    child=pexpect.spawn(sys.executable,['-B','-c',script],env=env,encoding='utf-8',timeout=12,dimensions=(35,80))
    log=StringIO();child.logfile_read=log
    try:
        child.expect('M48_READY_RESIZE');child.setwinsize(16,28)
        child.expect('M48_NARROW_FRAME');child.setwinsize(35,80)
        child.expect('M48_NATIVE_PROMPT: ');child.sendline('q')
        child.expect('M48_TERMINAL_RESTORED');child.expect(pexpect.EOF);child.close()
        assert child.exitstatus==0 and 'M6_PRESENTATION_WARNING' not in log.getvalue()
    finally:
        if child.isalive():child.close(force=True)
