"""M31: real PTY bytes through the shared reader and native M6 dispatcher."""
from __future__ import annotations
from tests.detail_read_helpers import drain_reads

import os
import pty
import sys
import threading
import time
from copy import deepcopy
from pathlib import Path

import pytest

from devtool.posix_input import KeyDecoder, PosixInput, read_key
from tests.test_m6_live import _drill_fixture, _DRILL_SNAP

pytestmark = pytest.mark.skipif(os.name != 'posix', reason='POSIX PTY required')


@pytest.fixture
def terminal():
    import tty
    master, slave = pty.openpty()
    try:
        tty.setraw(slave)
        yield master, slave
    finally:
        os.close(master)
        os.close(slave)


@pytest.mark.parametrize('prefix', [b'[', b'O'])
@pytest.mark.parametrize('mod', [b'', b'1;2', b'1;3', b'1;5', b'1;8', b'1;16'])
@pytest.mark.parametrize('final,expected', [(b'A','up'), (b'B','down'), (b'C','right'), (b'D','left')])
def test_arrows_csi_ss3_modified(terminal, prefix, mod, final, expected):
    master, slave = terminal
    os.write(master, b'\x1b'+prefix+mod+final)
    assert read_key(slave, .5) == expected


def test_fragmented_sequence_survives_timeout_without_leaking_commands(terminal):
    master, slave = terminal
    decoder = KeyDecoder()
    os.write(master, b'\x1b[1;')
    assert decoder.read(slave, .01) is None
    assert decoder.state == 'csi'
    os.write(master, b'5')
    assert decoder.read(slave, .01) is None
    os.write(master, b'D\r\x1b[C')
    assert decoder.read(slave, .1) == 'left'
    assert decoder.read(slave, .1) == '\r'
    assert decoder.read(slave, .1) == 'right'


def test_fragmented_prefix_before_escape_deadline(terminal):
    master, slave = terminal
    def write():
        os.write(master,b'\x1b')
        time.sleep(.025)
        os.write(master,b'O')
        time.sleep(.025)
        os.write(master,b'A')
    thread = threading.Thread(target=write)
    thread.start()
    try:
        assert read_key(slave,.5) == 'up'
    finally:
        thread.join(1)
    assert not thread.is_alive()


@pytest.mark.parametrize('raw', [b'\x1b[9~', b'\x1b[1;99A', b'\x1bOq', b'\x1b[[A',
                                 b'\x1b[1;\r\nq', b'\x1bq',
                                 b'\x1b]some\rq\x07', b'\x1bPq\r\x1b\\',
                                 b'\x1b['+b'1'*70+b'q', b'\x1b(0'])
def test_unknown_control_neutral_and_following_real_key_preserved(terminal,raw):
    master, slave = terminal
    decoder = KeyDecoder()
    os.write(master,raw+b'\r')
    assert decoder.read(slave,.5) == '\x00'
    assert decoder.read(slave,.1) == '\r'


def test_long_control_and_bracketed_paste_span_multiple_reads(terminal):
    master, slave = terminal
    decoder = KeyDecoder()
    os.write(master,b'\x1b['+b'1'*400)
    assert decoder.read(slave,.2) is None
    assert len(decoder.sequence) <= 32
    # Drain remaining bytes; final q is part of the control, not detach.
    os.write(master,b'q\x1b[200~'+b'q\r\x1b[C'*70+b'\x1b[201~\t')
    seen=[]
    for _ in range(12):
        key=decoder.read(slave,.1)
        if key is not None:seen.append(key)
        if key=='\t':break
    assert seen==['\x00','\x00','\t']


def test_bare_escape_enter_backspace_tab_and_eof(terminal):
    master, slave = terminal
    decoder = KeyDecoder()
    assert decoder.read(slave,.005) is None
    os.write(master,b'\x1b')
    assert decoder.read(slave,.01) == '\x1b'
    os.write(master,b'\r\n\x7f\x08\t\x1b[Z')
    assert [decoder.read(slave,.1) for _ in range(6)] == ['\r','\n','\x7f','\b','\t','shift-tab']
    r,w=os.pipe()
    try:
        os.close(w)
        assert decoder.read(r,.1)==''
    finally:os.close(r)


def test_nested_lease_and_failure_restore(terminal):
    import signal
    import termios
    master, slave = terminal
    saved=termios.tcgetattr(slave)
    handlers={k:signal.getsignal(k) for k in (signal.SIGINT,signal.SIGTERM,signal.SIGHUP)}
    with pytest.raises(ValueError,match='fixture'):
        with PosixInput(slave) as first:
            with pytest.raises(RuntimeError,match='owner'):
                PosixInput(slave).start()
            os.write(master,b'\x1b[C')
            assert first.read(.5)=='right'
            raise ValueError('fixture')
    assert termios.tcgetattr(slave)==saved
    assert all(signal.getsignal(k)==v for k,v in handlers.items())
    with PosixInput(slave) as again:
        os.write(master,b'\x1b[D')
        assert again.read(.5)=='left'


@pytest.mark.parametrize('page',range(6))
def test_actual_decoded_vertical_arrows_never_open_or_change_page(terminal,page):
    master,slave=terminal
    monitor,_,calls=_drill_fixture()
    original=deepcopy(monitor.last)
    monitor.key(str(page))
    focus=monitor.focus
    decoder=KeyDecoder()
    for raw in (b'\x1b[B',b'\x1bOA',b'\x1b[1;5B',b'\x1b[1;2A',b'\x1b[9~'):
        os.write(master,raw)
        monitor.key(decoder.read(slave,.5))
        assert monitor.focus==focus and monitor._drill_run is None and not monitor.detached
    assert monitor.last==original and calls==[]


def test_real_worker_pty_navigation_action_counts_and_restore():
    import pexpect
    code=r'''
import os,sys,termios,signal,time
from rich.console import Console
from tests.test_m6_live import _drill_fixture,_DRILL_SNAP
from devtool.delivery_rich import MonitorDetached
fd=sys.stdin.fileno(); before=termios.tcgetattr(fd)
handlers={k:signal.getsignal(k) for k in (signal.SIGINT,signal.SIGTERM,signal.SIGHUP)}
m,_,calls=_drill_fixture(); m.console=Console(force_terminal=True)
original=m.key; seen=[]
def key(k):
    original(k);seen.append(k)
    print('ACTION:'+repr(k)+':'+m.focus+':'+str(m._drill_page if m._drill_run else '-')+':'+str(m._drill_detail),flush=True)
m.key=key
try:
    with m:
        m.observe(_DRILL_SNAP)
        print('INPUT_READY',flush=True)
        m.wait_interval(20)
except MonitorDetached:pass
assert m.detached and len(calls)==3 and m.last==_DRILL_SNAP
assert seen==['down','up','2','right','right','down','right','left','left','left','shift-tab','\t','q'],seen
assert termios.tcgetattr(fd)==before
assert all(signal.getsignal(k)==v for k,v in handlers.items())
print('ACTION_COUNTS_AND_TTY_RESTORED',flush=True)
'''
    env={**os.environ,'TERM':'xterm-256color','PYTHONPATH':str(Path(__file__).resolve().parents[1]),'PYTHONDONTWRITEBYTECODE':'1'}
    for k in ('CI','NO_COLOR','CLICOLOR','COLUMNS','LINES'):env.pop(k,None)
    child=pexpect.spawn(sys.executable,['-B','-c',code],env=env,encoding='utf-8',timeout=10,dimensions=(24,52))
    child.delaybeforesend=0
    def send(raw,marker):
        child.send(raw);child.expect_exact(marker)
    try:
        child.expect_exact('INPUT_READY')
        send('\x1b[B',"ACTION:'down':overview:-:False")
        child.send('\x1b[9~\x1b[200~q\r\x1b[C\x1b[201~')
        send('\x1b[1;5A',"ACTION:'up':overview:-:False")
        send('2',"ACTION:'2':stages:-:False")
        send('\x1bOC',"ACTION:'right':stages:jobs:False")
        child.expect('Compile job')
        send('\x1b[C',"ACTION:'right':stages:steps:False")
        send('\x1b[B',"ACTION:'down':stages:steps:False")
        send('\x1b[C',"ACTION:'right':stages:steps:True")
        send('\x1b[D',"ACTION:'left':stages:steps:False")
        send('\x1b[D',"ACTION:'left':stages:jobs:False")
        send('\x1b[D',"ACTION:'left':stages:-:False")
        send('\x1b[Z',"ACTION:'shift-tab':identity:-:False")
        send('\t',"ACTION:'\\t':stages:-:False")
        child.send('q');child.expect_exact('ACTION_COUNTS_AND_TTY_RESTORED');child.expect(pexpect.EOF)
        child.close();assert child.exitstatus==0
    finally:
        if child.isalive():child.close(force=True)


def test_explicit_page_key_revokes_pending_drill_and_no_implicit_enter():
    m,_,calls=_drill_fixture()
    m.key('2');m.key('right')
    assert m._drill_loading
    m.key('5');drain_reads(m)
    assert m.focus=='evidence' and m._drill_run is None and not calls
    m.key('right');m.key('enter')
    assert m.focus=='evidence' and m._drill_run is None and not calls
    m.key('left');assert m.focus=='evidence' and not m.detached
    m.key('0');m.key('right');drain_reads(m)
    assert len(calls)==3
    m.key('0');assert m.focus=='overview' and m._drill_run is None
