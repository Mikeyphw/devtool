"""UX04: same-frame nested navigation with exact refresh identities."""
from copy import deepcopy

from tests.detail_read_helpers import drain_reads
from tests.test_m6_live import _DRILL_SNAP, _DRILL_RUN, _drill_fixture, _drill_render


def opened(**kwargs):
    monitor, client, calls = _drill_fixture(**kwargs)
    monitor.key('2')
    monitor.key('right')
    drain_reads(monitor)
    monitor._automatic_detail_interval = 0
    return monitor, client, calls


def test_back_and_reopen_preserves_selected_step_and_parent_cursor():
    m, _, calls = opened(width=40, height=16)
    m.key('down')
    _drill_render(m)
    jobs_view = m._drill_viewport
    m.key('right')
    m.key('down')
    _drill_render(m)
    steps_view = m._drill_viewport
    assert m._drill_steps()[m._drill_step]['number'] == 2
    m.key('right')
    _drill_render(m)
    m.key('left')
    assert m._drill_viewport is steps_view
    m.key('left')
    assert m._drill_viewport is jobs_view
    m.key('right')
    assert m._drill_steps()[m._drill_step]['number'] == 2
    assert m._drill_viewport is steps_view and len(calls) == 3


def test_step_identity_shows_exact_number_and_name():
    m, _, _ = opened()
    m.key('right'); m.key('down'); m.key('v')
    lines = m._drill_identity_lines()
    assert 'Step number: 2' in lines
    assert 'Step name: Actual failing step' in lines
    assert 'Job id: 89' in lines and 'Attempt: 2' in lines


def test_removed_step_unwinds_identity_to_parent_not_unrelated_record():
    m, _, _ = opened()
    m.key('right'); m.key('down'); m.key('right'); m.key('v')
    native = m.run_fetcher
    def changed(row):
        data = native(row)
        data['items'][0]['steps'].pop()
        return data
    m.run_fetcher = changed
    m.observe(deepcopy(_DRILL_SNAP)); drain_reads(m)
    assert m._drill_page == 'steps' and not m._drill_detail
    assert 'removed' in _drill_render(m).lower()
    assert m._drill_selected_job()['id'] == 89


def test_rename_and_reorder_run_keeps_exact_selected_run_on_back():
    m, _, _ = opened()
    updated = deepcopy(_DRILL_SNAP)
    updated['runs'] = [{**_DRILL_RUN, 'id': 77, 'name': 'Other run'},
                       {**_DRILL_RUN, 'name': 'Renamed workflow'}]
    m.observe(updated); drain_reads(m)
    m.key('left')
    assert m._selected_log_row()['id'] == 23
    assert m.selected == 1


def test_run_identity_available_even_when_jobs_empty():
    m, _, _ = opened()
    native = m.run_fetcher
    def empty(row):
        data = native(row); data['items'] = []; return data
    m.run_fetcher = empty
    m.observe(deepcopy(_DRILL_SNAP)); drain_reads(m)
    m.key('v')
    assert m._drill_page == 'identity'
    assert 'Run: 23' in m._drill_identity_lines()
    assert 'Attempt: 2' in m._drill_identity_lines()


def test_selected_job_removal_unwinds_to_roster_without_opening_replacement():
    m, _, _ = opened()
    m.key('down'); m.key('right'); m.key('down'); m.key('right')
    native = m.run_fetcher
    def changed(row):
        data = native(row); data['items'].pop(); return data
    m.run_fetcher = changed
    m.observe(deepcopy(_DRILL_SNAP)); drain_reads(m)
    assert m._drill_page == 'jobs' and not m._drill_detail
    assert 'removed' in _drill_render(m).lower()
    assert m._drill_selected_job()['id'] == 89
    assert set(m._drill_viewports) == {'jobs'}


def test_run_only_identity_remains_run_only_after_jobs_arrive():
    m, _, _ = opened()
    native = m.run_fetcher
    def empty(row):
        data = native(row); data['items'] = []; return data
    m.run_fetcher = empty
    m.observe(deepcopy(_DRILL_SNAP)); drain_reads(m); m.key('v')
    m.run_fetcher = native
    m.observe(deepcopy(_DRILL_SNAP)); drain_reads(m)
    assert m._drill_page == 'identity'
    assert 'Run: 23' in m._drill_identity_lines()
    assert not any(line.startswith('Job ') for line in m._drill_identity_lines())


def test_invalid_attempt_alias_and_noninteger_membership_refused():
    m, _, _ = opened()
    original = m.run_fetcher
    for corrupt in (lambda data: data['run'].update(run_attempt=2.0),
                    lambda data: data['items'][0].update(run_id=23.0),
                    lambda data: data['items'][0].update(run_attempt=2.0)):
        def changed(row):
            data = original(row); corrupt(data); return data
        m.run_fetcher = changed
        m.observe(deepcopy(_DRILL_SNAP)); drain_reads(m)
        assert 'STALE' in m._drill_error and len(m._drill_jobs) == 2
    updated = deepcopy(_DRILL_SNAP)
    updated['runs'][0]['run_attempt'] = 3
    m.observe(updated); drain_reads(m)
    assert m._drill_run is None
    m.key('right')
    assert m._drill_run is None


def test_selected_step_and_parent_viewports_survive_reorder_and_resize():
    m, _, calls = opened(width=40, height=16)
    m.key('down'); _drill_render(m); jobs = m._drill_viewport
    m.key('right'); m.key('down'); _drill_render(m); steps = m._drill_viewport
    m.key('right'); _drill_render(m); detail = m._drill_viewport
    assert jobs is not steps and steps is not detail and jobs is not detail
    native = m.run_fetcher
    def changed(row):
        data = native(row); data['items'].reverse(); data['items'][0]['steps'].reverse(); return data
    m.run_fetcher = changed
    m.observe(deepcopy(_DRILL_SNAP)); drain_reads(m)
    m.console.width = 28; m.console.height = 12
    _drill_render(m)
    assert m._drill_selected_job()['id'] == 90 and m._drill_selected_step()['number'] == 2
    m.key('left'); assert m._drill_viewport is steps
    m.key('left'); assert m._drill_viewport is jobs
    m.key('right'); assert m._drill_selected_step()['number'] == 2
    m.key('left'); m.key('down'); m.key('right')
    assert m._drill_selected_job()['id'] == 89
    assert m._drill_selected_step()['number'] == 1 and m._drill_viewport is not steps
    assert len(calls) == 6


def test_real_pty_nested_arrows_resize_and_terminal_restore():
    import os, sys, pexpect
    code = '''import sys,termios
from tests.test_m6_live import _drill_fixture,_DRILL_SNAP
from devtool.delivery_rich import MonitorDetached
from rich.console import Console
fd=sys.stdin.fileno();before=termios.tcgetattr(fd)
m,client,calls=_drill_fixture();m.console=Console(force_terminal=True)
seen=set();original=m._drill_key
def trace(key):
    original(key)
    job=m._drill_selected_job();step=m._drill_selected_step()
    if m._drill_run is not None:seen.add((m._drill_page,m._drill_detail,job and job['id'],step and step['number']))
m._drill_key=trace
try:
    with m:
        m.observe(_DRILL_SNAP);m.wait_interval(20)
except MonitorDetached:pass
assert ('steps',True,89,2) in seen,seen
assert ('steps',False,89,2) in seen,seen
assert ('jobs',False,89,2) in seen,seen
assert len(calls)==3,calls
assert termios.tcgetattr(fd)==before
print('UX04_TERMINAL_RESTORED',flush=True)
'''
    env = dict(os.environ, TERM='xterm-256color', PYTHONDONTWRITEBYTECODE='1')
    for key in ('CI','NO_COLOR','CLICOLOR','COLUMNS','LINES'): env.pop(key,None)
    child = pexpect.spawn(sys.executable,['-B','-c',code],env=env,encoding='utf-8',timeout=10,dimensions=(24,60))
    try:
        child.expect('PR CHECKS'); child.send('2'); child.expect('WORKFLOW RUNS')
        child.send('\x1b[C'); child.expect('Compile job')
        child.send('\x1b[C'); child.expect('Prepare step')
        child.send('\x1b[B'); child.expect('Actual failing step')
        child.setwinsize(19,40); child.send('\x1b[C'); child.expect('STEP DETAIL')
        child.send('\x1b[D'); child.expect('Actual failing step')
        child.send('\x1b[D'); child.expect('Compile job')
        child.send('\x1b[C'); child.expect('Actual failing step')
        child.send('q'); child.expect('UX04_TERMINAL_RESTORED'); child.expect(pexpect.EOF)
        child.close(); assert child.exitstatus == 0
    finally:
        if child.isalive(): child.close(force=True)
