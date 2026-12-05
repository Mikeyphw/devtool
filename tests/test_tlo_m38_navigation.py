"""M38 focused viewport and exact native read ownership regressions."""
from tests.detail_read_helpers import drain_reads
from copy import deepcopy
from io import StringIO

import pytest
from rich.cells import cell_len
from rich.console import Console

from devtool.delivery_rich import NativeRichMonitor
from devtool.m6_live import build_live_view
from devtool.workspace_viewport import FocusViewport, LogCursor, log_page


@pytest.mark.parametrize('width', [1, 28, 40, 60, 80, 120])
def test_source_paging_geometry_and_tail(width):
    lines = tuple(f'{i:04} ' + 'abcdef'*20 for i in range(300))
    vp = FocusViewport()
    seen = []
    while True:
        seen.extend(vp.update(lines, width, 7))
        before = vp.cursor
        vp.move(True)
        if before == vp.cursor:
            break
    assert ''.join(seen) == ''.join(lines)
    assert all(cell_len(line) <= width for line in seen)
    vp.follow_tail = True
    assert vp.update(lines, width, 7)[-1].endswith('f')
    assert vp.cursor.line == 299 or vp.cursor.line >= 293
    vp.move(False)
    assert not vp.follow_tail


def test_resize_retains_source_offset_and_backtracks():
    lines = ('a'*80, 'b'*90, 'c'*100)
    vp = FocusViewport()
    vp.update(lines, 17, 3)
    vp.move(True)
    anchor = vp.cursor
    assert anchor == LogCursor(0, 51)
    assert vp.update(lines, 11, 4)[0] == 'a'*11
    assert vp.cursor == anchor
    vp.move(False)
    assert vp.cursor.offset < anchor.offset
    assert log_page(('👩‍💻',), LogCursor(), 1, 1)[0] == ['…']


def test_all_stages_reachable_and_output_redacted():
    snap = {'runs':[{'id':i,'name':f'WORKFLOW-{i:03}','status':'completed'} for i in range(200)]}
    vp = FocusViewport()
    console = Console(file=StringIO(), width=40, height=17, color_system=None)
    view = build_live_view('ci',snap,selected=190,focus='stages',width=40,height=17,viewport=vp,reveal_selection=True)
    console.print(view)
    assert 'WORKFLOW-190' in console.file.getvalue()
    assert len(console.file.getvalue().splitlines()) <= 14
    console.file.seek(0);console.file.truncate()
    console.print(build_live_view('ci', snap, focus='output', logs=True, log_lines=('TOKEN=ghp_abcdefghijklmnopqrstuvwxyz1234567890',),width=40,height=17,viewport=FocusViewport()))
    assert 'ghp_' not in console.file.getvalue()


def test_follow_manual_and_verified_cache_identity():
    calls = []
    m = NativeRichMonitor(enabled=True, log_fetcher=lambda row: calls.append(row['id']) or ('one','two'))
    m.refresh = lambda: None
    snap = {'repository':'a/b','session_id':'a'*32,'source_sha':'b'*40,'runs':[{'id':1,'name':'A','status':'completed'}, {'id':2,'name':'B','status':'in_progress'}]}
    m.observe(snap)
    assert m.selected == 1
    m.key('k'); m.observe(deepcopy(snap)); assert m.selected == 0
    m.key('a'); assert m.selected == 1
    m.key('l'); drain_reads(m); assert calls == [2]
    m.key('1'); m.key('4'); assert m.log_requested and m.log_lines == ('one','two')
    m.key('b'); assert not m.log_requested and m.focus == 'identity'
    m.key('4'); drain_reads(m); assert calls == [2]
    changed = deepcopy(snap);changed['session_id']='c'*32
    m.observe(changed); assert not m.log_lines and m._log_identity is None
    assert calls == [2]


def test_refresh_drill_keeps_exact_job_step():
    from tests.test_m6_live import _drill_fixture
    m,_,calls = _drill_fixture()
    m.key('enter');drain_reads(m);m.key('j');m.key('enter')
    job=m._drill_selected_job()['id'];m.key('r');drain_reads(m)
    assert m._drill_page=='steps' and m._drill_selected_job()['id']==job
    assert len(calls)>=2


def test_real_pty_navigation_resize_and_terminal_restore(tmp_path):
    import os
    import sys
    from pathlib import Path
    import pexpect
    root=Path(__file__).resolve().parents[1]
    code=r'''
import sys,termios,time
from devtool.delivery_rich import NativeRichMonitor
fd=sys.stdin.fileno();before=termios.tcgetattr(fd)
snap={'repository':'fixture/test','state':'CHECKS_RUNNING','runs':[{'id':1,'name':'RUN1','status':'running'}],'events':[{'timestamp':f'TIME-{i:02}','message':'MARK-'+str(i)+'-'+'x'*70} for i in range(30)]}
m=NativeRichMonitor(enabled=True)
anchor=None; resized=False; returned=False; opened=False
with m:
    m.observe(snap)
    deadline=time.monotonic()+12
    while not m.detached and time.monotonic()<deadline:
        try:m.wait_interval(.08)
        except Exception as e:
            from devtool.delivery_rich import MonitorDetached
            if not isinstance(e,MonitorDetached):raise
        if m.focus=='events' and m._viewports['events'].cursor.line>0 and anchor is None:
            anchor=m._viewports['events'].cursor
            m.observe(snap)
            print('M38_ANCHOR='+str(anchor.line),flush=True)
        if anchor is not None and m.console.width==40 and not resized:
            assert m._viewports['events'].cursor==anchor
            resized=True;print('M38_RESIZED',flush=True)
        if resized and m.focus=='identity':opened=True
        if opened and m.focus=='events' and not returned:
            assert m._viewports['events'].cursor==anchor
            returned=True;print('M38_RETURNED',flush=True)
assert m.detached and returned
assert termios.tcgetattr(fd)==before
print('M38_TTY_RESTORED',flush=True)
'''
    env={**os.environ,'PYTHONPATH':str(root),'TERM':'xterm-256color','PYTHONDONTWRITEBYTECODE':'1','HOME':str(tmp_path)}
    for k in ('CI','NO_COLOR','CLICOLOR','COLUMNS','LINES'):env.pop(k,None)
    child=pexpect.spawn(sys.executable,['-B','-c',code],encoding='utf-8',timeout=12,dimensions=(22,80),env=env)
    try:
        child.expect('PR CHECKS');child.send('3');child.expect('EVENTS');child.send(']');child.expect('M38_ANCHOR=')
        child.setwinsize(18,40);child.expect('M38_RESIZED')
        child.send('1');child.expect('IDENTITY');child.send('3');child.expect('M38_RETURNED')
        child.send('q');child.expect('M38_TTY_RESTORED');child.expect(pexpect.EOF);child.close();assert child.exitstatus==0
    finally:
        if child.isalive():child.close(force=True)
