"""UX02: measured terminal geometry, scarce rows and resize-safe anchors."""
from copy import deepcopy
from io import StringIO
import os
from pathlib import Path
import sys

import pytest
from rich.cells import cell_len
from rich.console import Console
from rich.text import Text

from devtool.m6_live import BoundedLiveFrame, WorkflowDetail, build_live_view, _compact_live_view
from devtool.workspace_viewport import FocusViewport, log_page


def render(view, width, height):
    sink = StringIO()
    Console(file=sink, width=width, height=height, color_system=None).print(BoundedLiveFrame(view))
    rows = sink.getvalue().splitlines()
    assert len(rows) == max(1, height - 3)
    assert all(cell_len(row) <= width for row in rows)
    assert 'view clipped' not in sink.getvalue()
    return sink.getvalue()


@pytest.mark.parametrize('width,height', [(18,6),(18,7),(18,8),(24,10),(28,12),(28,16),(40,19),(80,24),(120,40)])
@pytest.mark.parametrize('selected', [0, 11, 23])
def test_live_selection_survives_constrained_geometry(width,height,selected):
    snap = {'repository':'fixture/repo','state':'CHECKS_RUNNING',
            'runs':[{'name':f'job-{i:02}', 'status':'in_progress'} for i in range(24)]}
    old = deepcopy(snap)
    text = render(build_live_view('ci', snap, width=width,height=height,selected=selected,
        viewport=FocusViewport(), reveal_selection=True), width,height)
    assert f'› job-{selected:02}' in text
    assert '0–5' in text and ' q' in text
    assert snap == old
    if width < 24 or height < 10:
        assert '╭' not in text
    else:
        assert 'M6 · NATIVE LIVE' in text


@pytest.mark.parametrize('height', [6, 7, 8, 9, 10])
@pytest.mark.parametrize('percent', [0,60,100])
def test_tiny_passive_progress_is_visible_and_not_a_fake_count(height,percent):
    snap={'command':'validate','completion_status':'running','phase_index':1,'phase_total':1,
          'unit_label':'percent','percent':percent,'completed':percent,'total':100,
          'stages':[{'name':'validate','status':'running','command_summary':True}]}
    text = render(build_live_view('execution',snap,width=18,height=height),18,height)
    assert text.count(f'Reported {percent}%') == 1
    assert f'{percent}/100' not in text
    assert 'Ctrl+C interrupt' in text
    if height >= 7:
        assert 'validate' in text


@pytest.mark.parametrize('geometry', [(18,6),(28,8),(80,10)])
def test_incomplete_percent_does_not_become_measured_work(geometry):
    w,h=geometry
    snap={'completion_status':'running','command':'validate','unit_label':'percent',
          'completed':60,'total':100}
    text=render(build_live_view('execution',snap,width=w,height=h),w,h)
    assert '60/100' not in text
    assert 'Work unknown' in text


def test_resize_reveals_followed_selection_and_preserves_manual_anchor():
    snap={'state':'CHECKS_RUNNING','runs':[{'name':f'job-{i:02}', 'status':'in_progress'} for i in range(24)]}
    vp=FocusViewport()
    for index,(w,h) in enumerate(((80,35),(18,8),(28,16),(120,22))):
        text=render(build_live_view('ci',snap,width=w,height=h,viewport=vp,selected=20,
            reveal_selection=index==0),w,h)
        assert '› job-20' in text
    vp.move(False)
    before=vp.cursor
    render(build_live_view('ci',snap,width=18,height=8,viewport=vp,selected=20),18,8)
    assert vp.cursor==before


def test_log_anchor_and_full_log_coverage_through_resizes():
    lines=tuple(f'{i:02} ascii-logs-'+'abcdefgh'*8 for i in range(18))
    vp=FocusViewport();seen=[]
    # The viewport cursor identifies the original source, not a screen row.
    for iteration in range(400):
        w,h=((28,16),(18,8),(120,24))[iteration%3]
        previous=vp.cursor
        detail=WorkflowDetail('LOGS',lines=lines)
        render(build_live_view('ci',{'state':'CHECKS_RUNNING'},width=w,height=h,viewport=vp,workflow_detail=detail),w,h)
        assert vp.cursor==previous
        page,next_cursor=log_page(vp.lines,vp.cursor,vp.width,vp.capacity)
        seen.extend(page)
        if next_cursor is None:break
        vp.move(True)
    else:pytest.fail('log traversal did not terminate')
    assert ''.join(seen)==''.join(lines)


def test_short_detail_keeps_refusal_notice_and_selected_row():
    view=_compact_live_view(title=Text('DEVTOOL  ACTIVE'),label='DETAILS',entries=[Text('› selected')],
        viewport=FocusViewport(),width=18,height=7,controls='↑↓ · Enter · b · r · q',notice='Read refused',
        identity=(Text('Repository fixture'),Text('Source abc')),short_controls='↑↓ Enter b r q ?')
    text=render(view,18,7)
    assert 'Read refused' in text and '› selected' in text and 'q' in text


@pytest.mark.parametrize('height',[4,5])
def test_physically_impossible_body_prioritizes_native_interrupt(height):
    snap={'completion_status':'running','command':'validate'}
    text=render(build_live_view('execution',snap,width=18,height=height),18,height)
    assert 'Ctrl+C' in text


def test_first_real_pty_draw_is_bounded_and_resize_keeps_native_owner(tmp_path):
    import pexpect
    code=r'''
import sys,time,termios
from rich.console import Console
from devtool.delivery_rich import NativeRichMonitor
from devtool.live_controller import ForegroundLiveController
from devtool.m6_live import BoundedLiveFrame
from io import StringIO
fd=sys.stdin.fileno(); before=termios.tcgetattr(fd)
class Monitor(NativeRichMonitor):
    def render(self):
        # Inspect the real first frame produced by start_live, not a later refresh.
        view=super().render(); assert isinstance(view,BoundedLiveFrame)
        sink=StringIO(); Console(file=sink,width=self.console.width,height=self.console.height,color_system=None).print(view)
        assert len(sink.getvalue().splitlines())==max(1,self.console.height-3)
        assert 'view clipped' not in sink.getvalue()
        if self.console.height==8:
            assert '0–5' in sink.getvalue()
        return view
m=Monitor(enabled=True,console=Console(force_terminal=True,width=120,height=40))
m.last={'repository':'fixture/repo','state':'CHECKS_RUNNING','runs':[{'name':'target','status':'in_progress'}]}
with m:
    assert m.live_active and m.console.width==18 and m.console.height==8
    assert m._viewports['overview'].width==18
    print('UX02_FIRST_DRAW',flush=True)
    deadline=time.monotonic()+8
    while (m.console.width,m.console.height)!=(80,24) and time.monotonic()<deadline:
        m.refresh_live();time.sleep(.04)
    assert (m.console.width,m.console.height)==(80,24)
    assert ForegroundLiveController._active is m
    print('UX02_GROWN',flush=True)
    while (m.console.width,m.console.height)!=(18,8) and time.monotonic()<deadline:
        m.refresh_live();time.sleep(.04)
    assert (m.console.width,m.console.height)==(18,8)
assert ForegroundLiveController._active is None and termios.tcgetattr(fd)==before
print('UX02_RESTORED',flush=True)
'''
    env={**os.environ,'TERM':'xterm-256color','PYTHONPATH':str(Path(__file__).resolve().parents[1]),'HOME':str(tmp_path)}
    for key in ('CI','NO_COLOR','CLICOLOR','COLUMNS','LINES','DEVTOOL_JOB_UI'):env.pop(key,None)
    child=pexpect.spawn(sys.executable,['-B','-c',code],env=env,encoding='utf-8',timeout=12,dimensions=(8,18))
    output=StringIO();child.logfile_read=output
    try:
        child.expect('UX02_FIRST_DRAW');child.setwinsize(24,80)
        child.expect('UX02_GROWN');child.setwinsize(8,18)
        child.expect('UX02_RESTORED');child.expect(pexpect.EOF);child.close()
        assert child.exitstatus==0 and 'M6_PRESENTATION_WARNING' not in output.getvalue(),output.getvalue()
    finally:
        if child.isalive():child.close(force=True)
