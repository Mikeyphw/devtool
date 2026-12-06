"""UX05: view-only filtering, immutable logs and human Termux path spelling."""
from copy import deepcopy
from hashlib import sha256
from io import StringIO
import os
from pathlib import Path
import sys

from rich.console import Console

from devtool.host_context import display_home
from devtool.output_view import OutputFilter
from devtool.m6_live import OverlayLiveProjection, safe, build_live_view
from devtool.delivery_rich import NativeRichMonitor
from devtool.workspace_viewport import FocusViewport, LogCursor
from devtool.m6_receipt_logs import read_native_log_lines
from devtool.operator_rich import _secure
from devtool.job_ui import styled_job_line
from devtool.rich_progress import compact_detail_text, compact_display_target
from devtool.textual_ux import fit_middle
from devtool.launcher_v4 import _display_shell_path
from tests.detail_read_helpers import drain_reads
from tests.test_m6_live import _drill_fixture, _drill_render

HOME = '/data/data/com.termux/files/home'


def enter_filter(owner, query):
    owner.key('/')
    owner.key('\x15')
    for char in query:
        owner.key(char)
    owner.key('enter')


def test_home_spelling_respects_path_components_and_other_apps():
    original = f'cwd={HOME}/Code/devtool; "{HOME}/a b" ({HOME}) /data/user/0/com.termux/files/home/log'
    assert display_home(original) == 'cwd=~/Code/devtool; "~/a b" (~) ~/log'
    for value in (HOME+'brew', HOME+'-old', '/other'+HOME+'/file', '/data/data/other.app/files/home', '/data/data/com.termux/files/usr', 'https://example.com'+HOME+'/file'):
        # URLs have a preceding word/slash boundary; never rewrite a path in a URL.
        assert display_home(value) == value
    assert display_home(display_home(original)) == display_home(original)


def test_shared_presentation_paths_are_compacted_without_rewriting_source():
    path = HOME+'/Code/devtool'
    assert safe(path) == '~/Code/devtool'
    assert _secure('path',path) == '~/Code/devtool'
    assert fit_middle(path,80) == '~/Code/devtool'
    assert styled_job_line('\x1b[31m'+path+'\x1b[0m').plain == '~/Code/devtool'
    assert compact_display_target(path) == '~/Code/devtool'
    assert compact_detail_text('error: '+path) == 'error: ~/Code/devtool'
    src = {'repository':'owner/repo','branch':'feature','worktree':path,'repo_root':path}
    before=deepcopy(src)
    con=Console(file=StringIO(),width=120,height=40,color_system=None)
    con.print(build_live_view('overlay',src,focus='identity',viewport=FocusViewport(),width=120,height=40))
    assert HOME not in con.file.getvalue()
    assert src==before
    assert _display_shell_path(Path(HOME+'/log a;$(not-a-command)')) == "~/'log a;$(not-a-command)'"
    assert _display_shell_path(Path('/tmp/log a')) == "'/tmp/log a'"


def test_filter_editor_is_bounded_literal_and_never_a_shortcut():
    f=OutputFilter()
    assert f.handle('/') == (True,False)
    for c in 'qR[.*]': assert f.handle(c)==(True,False)
    assert f.handle('down')==(True,False)
    assert f.handle('enter')==(True,True)
    source=('qR[.*] exact','qr[.*] lower','qr ANY','not matching')
    assert f.project(source)==source[:2]
    assert f.project(source) is f.project(source)
    f.handle('/'); f.handle('\x15')
    for _ in range(300): f.handle('a')
    assert len(f.draft)==128 and len(f.edit_footer(28))<=28
    f.handle('\x1b'); assert f.query=='qR[.*]'
    f.handle('/'); f.handle('\x15'); f.handle('\r'); assert f.project(source)==source
    assert f.handle('q')==(False,False)


def test_single_row_scroll_preserves_wrapped_source_anchor():
    vp=FocusViewport(); lines=('abcdefghijk','x'*20,'tail')
    vp.update(lines,4,3);vp.step(True)
    assert vp.cursor==LogCursor(0,4)
    assert vp.update(lines,5,3)[0]=='efghi'
    vp.step(False);assert vp.cursor==LogCursor()
    vp.follow_tail=True;vp.update(lines,5,3);assert vp.cursor.line>=1
    vp.step(False);assert not vp.follow_tail


def test_overlay_filter_preserves_retained_output_and_eviction_anchor():
    v=OverlayLiveProjection(source={'repo_root':HOME+'/Code/devtool'},enabled=True,
                            console=Console(file=StringIO(),width=80,height=24))
    v._navigation=True;v.key('4')
    for i in range(400):v.output_line(('MATCH ' if i%2==0 else 'other ')+str(i)+' '+('x'*170)+' '+HOME+'/a')
    enter_filter(v,'MATCH');v._render()
    vp=v._viewports['output'];assert len(vp.lines)==203
    assert 'MATCH 0' in vp.lines[3] and vp.lines[3].endswith('~/a')
    assert len(vp.lines[3])>140
    vp.cursor=LogCursor(20,0);old=vp.lines[20]
    v.output_line('other 400');v._render()
    assert vp.lines[vp.cursor.line]==old and len(v._output)==400 and v._output_seen==401
    v.output_line('MATCH 401');v._render();assert vp.lines[vp.cursor.line]==old
    v.key('G');v._render();v.key('/')
    frame=StringIO();Console(file=frame,width=80,height=24,color_system=None).print(v._render())
    assert 'Enter/Esc' in frame.getvalue()
    # A native prompt owns the tty and cancels unfinished filter input.
    with v.prompt_display():assert v._output_filter.draft is None
    assert v._output_filter.query=='MATCH' and len(v._output)==400
    v.close()


def test_job_filter_no_fetch_or_source_mutation_and_reset_on_identity_change():
    m,_,calls=_drill_fixture(width=80,height=30)
    log_calls=[];raw=('ordinary', 'ERROR '+HOME+'/logs/a', 'qR[.*]')
    m.job_log_fetcher=lambda run,job: log_calls.append((run['id'],job['id'])) or raw
    m.key('enter');drain_reads(m);m.key('l');drain_reads(m)
    before=deepcopy(m.last);logs=m._drill_lines
    enter_filter(m,'ERROR');text=_drill_render(m)
    assert 'ERROR ~/logs/a' in text and 'ordinary' not in text
    assert m._drill_lines==logs and m.last==before and log_calls==[(23,89)]
    enter_filter(m,'not present');assert 'No matching retained lines' in _drill_render(m)
    m.key('G');_drill_render(m);m.key('/');assert 'Enter/Esc' in _drill_render(m)
    m.key('\x1b');assert m._job_output_filter.query=='not present'
    m.key('b');assert m._job_output_filter.query=='' and not m._drill_lines
    m.key('down');m.key('l');drain_reads(m)
    assert m._job_output_filter.query=='' and log_calls==[(23,89),(23,90)]
    assert len(calls)==3


def test_split_private_key_and_immutable_native_log(tmp_path,monkeypatch):
    lines=('first','-----BEGIN PRIVATE KEY-----','body-should-not-leak','-----END PRIVATE KEY-----','ERROR '+HOME+'/x')
    redacted=NativeRichMonitor._bounded_logs(lines)
    assert len(redacted)==len(lines) and 'body-should-not-leak' not in repr(redacted)
    assert redacted[-1]=='ERROR ~/x'
    repo=tmp_path/'repo';repo.mkdir();logs=tmp_path/'state'/'devtool'/'logs';logs.mkdir(parents=True)
    path=logs/'native.log';path.write_text('\n'.join(lines)+'\n')
    monkeypatch.setenv('XDG_STATE_HOME',str(tmp_path/'state'))
    digest=sha256(path.read_bytes()).hexdigest()
    preview=read_native_log_lines(repo,str(path))
    f=OutputFilter(query='error');matches=f.project(preview['lines'])
    assert len(matches)==1 and matches[0].endswith('ERROR ~/x')
    assert sha256(path.read_bytes()).hexdigest()==digest and HOME.encode() in path.read_bytes()
    assert 'body-should-not-leak' not in repr(preview)


def test_real_pty_filter_edit_resize_and_terminal_restoration():
    import pexpect
    code=r'''import sys,termios
from rich.console import Console
from tests.test_m6_live import _drill_fixture,_DRILL_SNAP
from devtool.delivery_rich import MonitorDetached
fd=sys.stdin.fileno();before=termios.tcgetattr(fd)
m,_,calls=_drill_fixture();m.console=Console(force_terminal=True)
logs=[];m.job_log_fetcher=lambda run,job:logs.append((run['id'],job['id'])) or ('FILTER_TARGET qR7','OTHER_NATIVE_LINE')
seen=[];original=m._key_locked
def trace(key):
    original(key)
    if m._job_output_filter.query:seen.append(m._job_output_filter.query)
m._key_locked=trace
try:
    with m:
        m.observe(_DRILL_SNAP);m.wait_interval(20)
except MonitorDetached:pass
assert 'qR7' in seen,seen
assert logs==[(23,89)],logs
assert termios.tcgetattr(fd)==before
print('UX05_RESTORED',flush=True)
'''
    env=dict(os.environ,TERM='xterm-256color',PYTHONDONTWRITEBYTECODE='1')
    for key in ('CI','NO_COLOR','CLICOLOR','COLUMNS','LINES'):env.pop(key,None)
    child=pexpect.spawn(sys.executable,['-B','-c',code],env=env,encoding='utf-8',timeout=12,dimensions=(30,80))
    try:
        child.expect('PR CHECKS');child.send('2');child.expect('WORKFLOW RUNS');child.send('\r');child.expect('Compile job')
        child.send('l');child.expect('FILTER_TARGET');child.send('/');child.expect('Enter/Esc');child.send('qR7');child.expect('qR7 Enter/Esc');child.send('\r')
        child.expect('1/2 retained');child.setwinsize(19,40);child.send('\x1b[B');child.send('q');child.expect('UX05_RESTORED');child.expect(pexpect.EOF);child.close();assert child.exitstatus==0
    finally:
        if child.isalive():child.close(force=True)


def test_saved_native_log_filter_real_pty_preserves_bound_file(tmp_path):
    import pexpect
    repo=tmp_path/'repo';logs=repo/'.devtool'/'logs';logs.mkdir(parents=True)
    log=logs/'exact.log';original=('OTHER_NATIVE_ROW\nFILTER_TARGET '+HOME+'/Code\n').encode();log.write_bytes(original)
    code=r'''import sys,termios
from pathlib import Path
from devtool.m6_operation_view import browse_inspection
fd=sys.stdin.fileno();before=termios.tcgetattr(fd)
assert browse_inspection({0:[('state','READY_NATIVE')]},repo=Path(sys.argv[1]),log_refs=(sys.argv[2],))
assert termios.tcgetattr(fd)==before
print('SAVED_RESTORED',flush=True)
'''
    env=dict(os.environ,TERM='xterm-256color',DEVTOOL_UI_INSPECT='1',PYTHONDONTWRITEBYTECODE='1')
    for key in ('CI','NO_COLOR','CLICOLOR','COLUMNS','LINES'):env.pop(key,None)
    child=pexpect.spawn(sys.executable,['-B','-c',code,str(repo),str(log)],env=env,encoding='utf-8',timeout=12,dimensions=(24,80))
    try:
        child.expect('READY_NATIVE');child.send('l');child.expect('FILTER_TARGET ~/Code')
        child.send('/');child.expect('Enter/Esc');child.send('TARGET');child.send('\r');child.expect('1/2 retained');child.send('q')
        child.expect('SAVED_RESTORED');child.expect(pexpect.EOF);child.close();assert child.exitstatus==0
        assert log.read_bytes()==original
    finally:
        if child.isalive():child.close(force=True)
