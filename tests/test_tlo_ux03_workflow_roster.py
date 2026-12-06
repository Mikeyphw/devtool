"""UX03: compact truthful status cells and exact native detail access."""
from copy import deepcopy
from io import StringIO

import pytest
from rich.cells import cell_len
from rich.console import Console

from devtool.m6_live import (
    BoundedLiveFrame, WorkflowDetail, _compact_progress, _observed_stage_counts,
    _stage_line, _stage_status, build_live_view,
)
from devtool.workspace_viewport import FocusViewport


@pytest.mark.parametrize('width', [18, 24, 36, 76, 116])
def test_fixed_cell_with_long_unicode_and_repo_prefix(width):
    for status, expected in [('success', 'PASS'), ('in_progress', 'RUN'),
                             ('queued', 'WAIT'), ('completed', 'DONE'),
                             ('failure', 'FAIL'), ('cancelled', 'CANCEL'),
                             ('timed_out', 'TIMEOUT'), ('skipped', 'SKIP'),
                             ('neutral', 'NEUTRAL'), ('blocked_unknown', 'BLOCK'),
                             ('unknown', 'UNKNOWN')]:
        row = _stage_line('Devtool DN03 👨‍👩‍👧‍👦 漢字 e\u0301 very long workflow name', status,
                          selected=True, width=width, repository='Mikeyphw/devtool')
        assert row.plain.endswith(expected)
        assert row.plain.startswith('› ')
        assert cell_len(row.plain) == width
        assert row.plain[-7:] == expected.rjust(7)
        assert '\x1b' not in row.plain
        if width <= 36:
            assert row.plain.startswith('› DN03')


def test_unknown_completed_and_skipped_are_not_pass():
    rows = [{'status': 'completed'}, {'status': 'in_progress'}, {'status': 'queued'},
            {'status': 'completed', 'conclusion': 'success'}, {'conclusion': 'skipped'},
            {'conclusion': 'neutral'}, {'conclusion': 'failure'}, {'status': 'mystery'}]
    before = deepcopy(rows)
    assert _observed_stage_counts(rows).plain == (
        'Observed 8 · 1 PASS · 1 RUN · 1 WAIT · 1 FAIL · 1 SKIP · 1 NEUTRAL · 1 DONE · 1 UNKNOWN')
    assert rows == before
    assert _stage_status('completed')[0] == 'DONE'
    assert _stage_status('required_checks_passed')[0] == 'PASS'
    native = [{'status': status} for status in ('accepted', 'declined', 'observed', 'not-selected', 'unverified')]
    assert _observed_stage_counts(native).plain == 'Observed 5 · 1 SKIP · 1 ACCEPT · 1 DECLINE · 1 SEEN · 1 UNVERIF'


@pytest.mark.parametrize('item, expected', [
    ({'completed': 3, 'total': 8, 'unit_label': 'jobs'}, '3/8 jobs'),
    ({'completed': 0, 'total': 8}, '0/8'),
    ({'completed': 60, 'total': 100, 'unit_label': 'percent', 'percent': 60}, 'Reported 60%'),
    ({'completed': 5, 'unit_label': 'tests'}, '5 tests · total unknown'),
    ({'percent': 0.5}, 'Reported 0.5%'),
    ({'completed': 60, 'total': 100, 'unit_label': 'percent'}, None),
    ({'completed': 9, 'total': 8}, None),
    ({'completed': True, 'total': 2}, None),
    ({'percent': float('nan')}, None),
    ({'status': 'in_progress'}, None),
])
def test_measured_only_progress(item, expected):
    row = _compact_progress(item, 40)
    if expected is None:
        assert row is None
    else:
        assert expected in row.plain
        assert '60/100' not in row.plain
        assert cell_len(row.plain) <= 40


def render(kind, snapshot, width=40, height=22, **kwargs):
    stream = StringIO()
    console = Console(file=stream, width=width, height=height, color_system=None)
    view = build_live_view(kind, snapshot, width=width, height=height,
                           viewport=FocusViewport(), **kwargs)
    console.print(BoundedLiveFrame(view))
    rows = stream.getvalue().splitlines()
    assert len(rows) == height - 3
    assert all(cell_len(row) <= width for row in rows)
    assert 'view clipped' not in stream.getvalue()
    return stream.getvalue()


@pytest.mark.parametrize('width,height', [(18, 8), (28, 16), (40, 24), (80, 35)])
def test_live_ci_roster_no_fragmented_status_or_synthetic_activity(width, height):
    snapshot = {'repository': 'Mikeyphw/devtool', 'state': 'CHECKS_RUNNING',
                'runs': [{'name': 'Devtool DN03 generated native node verification', 'status': 'in_progress'},
                         {'name': 'CI24 full repository regression', 'status': 'queued'},
                         {'name': 'Required build', 'status': 'completed', 'conclusion': 'success'}],
                'required': ['a', 'b', 'c', 'd'], 'missing': ['d']}
    before = deepcopy(snapshot)
    text = render('ci', snapshot, width, height, selected=0, reveal_selection=True)
    assert '› ' in text and 'RUN' in text
    assert 'activity ongoing' not in text
    assert 'PASS / REQUIRED_CHECKS_PASSED' not in text
    assert snapshot == before
    if width >= 40:
        assert '1 PASS' in text and '1 RUN' in text and '1 WAIT' in text
        assert 'required 4' in text and 'missing 1' in text


def test_exact_detail_preserved_without_overwriting_native_record():
    name = 'Devtool DN03 generated native node verification source qualification'
    snap = {'repository': 'Mikeyphw/devtool', 'state': 'CHECKS_RUNNING',
            'runs': [{'name': name, 'status': 'in_progress', 'id': 123}]}
    text = render('ci', snap, 120, 36, focus='stages', detail=True)
    assert 'Name: ' + name in text
    assert 'State ACTIVE / IN_PROGRESS' in text
    assert 'ID 123' in text
    assert snap['runs'][0]['name'] == name


def test_workflow_drill_list_status_cell_and_identity_use_same_snapshot():
    full = 'Devtool long workflow name that cannot fit the 28-column screen'
    snap = {'repository': 'Mikeyphw/devtool', 'state': 'CHECKS_RUNNING'}
    page = WorkflowDetail('WORKFLOW RUNS', rows=({'name': full, 'status': 'completed'},), reveal_selection=True)
    text = render('ci', snap, 28, 16, workflow_detail=page)
    assert 'DONE' in text and 'PASS / REQUIRED_CHECKS_PASSED' not in text
    detail = WorkflowDetail('IDENTITY', lines=('Name: ' + full,))
    text = render('ci', snap, 120, 24, workflow_detail=detail)
    assert 'Name: ' + full in text


def test_real_pty_echo_cannot_split_unicode_frame_or_consume_native_input(tmp_path):
    """Queue a line *between bytes* of a genuine Rich redraw, not after it."""
    import os
    from pathlib import Path
    import sys
    import time

    import pexpect

    script = r"""
import os,sys,time,termios
from pathlib import Path
from rich.console import Console
from devtool.inline_live import InlineLive,_frame_output
fd=sys.stdout.fileno(); original=termios.tcgetattr(fd)
assert original[3] & termios.ECHO
ready=Path(sys.argv[1]);ack=Path(sys.argv[2]);glyph='\uf017'.encode('utf-8')
class SplitWriter:
    encoding='utf-8'
    def __init__(self):self.split=False
    def fileno(self):return fd
    def isatty(self):return True
    def flush(self):pass
    def write(self,value):
        raw=value.encode('utf-8')
        if not self.split and glyph in raw:
            self.split=True;pos=raw.index(glyph)+1
            # Force the exact kernel echo race: parent sends a complete line
            # after a multibyte glyph has begun, before its final bytes.
            assert not termios.tcgetattr(fd)[3] & (termios.ECHO|termios.ECHONL)
            os.write(fd,raw[:pos]);ready.touch();deadline=time.monotonic()+5
            while not ack.exists():
                assert time.monotonic()<deadline,'input injection missing';time.sleep(.005)
            os.write(fd,raw[pos:])
        else:os.write(fd,raw)
        return len(value)
writer=SplitWriter();console=Console(file=writer,force_terminal=True,width=40,height=15)
print('FRAME_READY',flush=True)
with InlineLive('\uf017 EVENTS',console=console) as live:
    assert writer.split and termios.tcgetattr(fd)==original
    live.update('\uf017 EVENTS refreshed')
    assert termios.tcgetattr(fd)==original
assert termios.tcgetattr(fd)==original
assert sys.stdin.readline()=='queued-native-input\n'
try:
    with _frame_output(console):raise ValueError('intentional draw failure')
except ValueError:pass
assert termios.tcgetattr(fd)==original
assert input('NATIVE_PROMPT: ')=='normal-echo'
assert termios.tcgetattr(fd)==original
print('FRAME_UTF8_AND_NATIVE_INPUT_RESTORED',flush=True)
"""
    root = Path(__file__).resolve().parents[1]
    ready, ack = tmp_path / 'split-ready', tmp_path / 'input-sent'
    env = {**os.environ, 'TERM': 'xterm-256color', 'PYTHONPATH': str(root),
           'HOME': str(tmp_path), 'PYTHONDONTWRITEBYTECODE': '1'}
    for key in ('CI', 'NO_COLOR', 'CLICOLOR', 'COLUMNS', 'LINES'):
        env.pop(key, None)
    child = pexpect.spawn(sys.executable, ['-B', '-c', script, str(ready), str(ack)],
                          env=env, encoding='utf-8', timeout=12, dimensions=(15, 40))
    log = StringIO()
    child.logfile_read = log
    try:
        child.expect('FRAME_READY')
        deadline = time.monotonic() + 5
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(.005)
        assert ready.exists()
        child.sendline('queued-native-input')
        ack.touch()
        child.expect('NATIVE_PROMPT: ')
        child.sendline('normal-echo')
        child.expect('FRAME_UTF8_AND_NATIVE_INPUT_RESTORED')
        child.expect(pexpect.EOF)
        child.close()
        assert child.exitstatus == 0, log.getvalue()
        assert 'queued-native-input' not in log.getvalue()
        assert 'normal-echo' in log.getvalue()
    finally:
        if child.isalive():
            child.close(force=True)
