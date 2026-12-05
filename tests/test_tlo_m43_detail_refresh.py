"""M43 real native adapter and foreground single-flight regressions."""
from copy import deepcopy
from threading import Event
import time

import pytest

from devtool.detail_reads import DetailFlight, ReadBudget, check_read_budget, read_timeout
from devtool.github_actions import GitHubActionsError
from tests.detail_read_helpers import drain_reads
from tests.test_m6_live import _drill_fixture, _DRILL_SNAP, _drill_render


def opened():
    m, client, calls = _drill_fixture()
    m.key('enter')
    drain_reads(m)
    m._automatic_detail_interval = 0
    return m, client, calls


def test_observation_refresh_stable_step_and_single_flight():
    m, client, calls = opened()
    m.key('j'); m.key('enter'); m.key('j'); m.key('enter'); m.key('G')
    assert m._drill_selected_job()['id'] == 90 and m._drill_steps()[m._drill_step]['number'] == 2
    entered, release = Event(), Event()
    original = m.run_fetcher
    def slow(row):
        entered.set()
        assert release.wait(4)
        value = original(row)
        value['items'].reverse()
        value['items'][0]['steps'].reverse()
        return value
    m.run_fetcher = slow
    try:
        before = time.monotonic()
        m.observe(deepcopy(_DRILL_SNAP))
        assert entered.wait(1)
        assert time.monotonic()-before < 1
        for _ in range(4):
            m.key('r'); m.observe(deepcopy(_DRILL_SNAP))
        assert len(calls) == 3 and m._drill_request is None
        m.wait_interval(.03)
        assert m._drill_loading and m._drill_detail
        assert m._drill_selected_job()['id'] == 90
        release.set(); drain_reads(m)
        assert len(calls) == 6
        assert m._drill_selected_job()['id'] == 90
        assert m._drill_steps()[m._drill_step]['number'] == 2
        assert m._drill_page == 'steps' and m._drill_detail and m._drill_viewport.follow_tail
        assert m.last == _DRILL_SNAP
    finally:
        release.set()


@pytest.mark.parametrize('drift', ['back', 'selection', 'attempt', 'session', 'detach'])
def test_revoked_late_result_cannot_publish_or_start_followup(drift):
    m, client, calls = opened()
    entered, release = Event(), Event()
    original = m.run_fetcher
    def slow(row):
        entered.set(); release.wait(4)
        check_read_budget()
        return original(row)
    m.run_fetcher = slow
    try:
        m.key('r'); m._poll_detail_reads(); assert entered.wait(1)
        stamp = m._drill_observed_at
        if drift == 'back': m.key('b')
        elif drift == 'selection': m.key('j'); m.key('k')
        elif drift == 'detach': m.key('q')
        else:
            changed = deepcopy(_DRILL_SNAP)
            if drift == 'attempt': changed['runs'][0]['attempt'] = 3
            else: changed['session_id'] = 'd'*32
            m.observe(changed)
        assert m._read_flight.budget.cancelled.is_set()
        release.set(); drain_reads(m)
        assert len(calls) == 3
        if drift == 'selection': assert m._drill_observed_at == stamp
        else: assert m._drill_run is None
    finally: release.set()


def test_failure_retains_verified_cache_and_rate_limit_cooldown():
    m, _, calls = opened()
    cached = deepcopy(m._drill_jobs)
    def refused(row): raise GitHubActionsError('GitHub API rate limit exceeded')
    original = m.run_fetcher; m.run_fetcher = refused
    m.key('r'); drain_reads(m)
    assert m._drill_jobs == cached and 'STALE' in m._drill_error
    assert 'Provider permission/rate limit' in m._drill_error
    m.run_fetcher = original
    for _ in range(5): m.key('r'); m.observe(deepcopy(_DRILL_SNAP))
    assert len(calls) == 3 and m._read_flight is None
    assert 'cooldown' in m._drill_error
    m._detail_retry_not_before = 0
    m.key('r'); drain_reads(m)
    assert len(calls) == 6 and not m._drill_error


def test_timeout_retains_cache_and_blocks_overlap_until_transport_returns():
    m, _, calls = opened()
    entered, release = Event(), Event()
    original = m.run_fetcher
    def slow(row): entered.set(); release.wait(3); return original(row)
    m.run_fetcher = slow; m._detail_deadline = .05
    try:
        m.key('r'); m._poll_detail_reads(); assert entered.wait(1)
        m.wait_interval(.08); m._poll_detail_reads()
        assert 'Deadline exceeded' in m._drill_error and m._drill_jobs
        flight = m._read_flight
        m.key('r'); m._poll_detail_reads()
        assert m._read_flight is flight
        m.wait_interval(.08); m._poll_detail_reads()
        assert 'Queue deadline exceeded' in m._drill_error
        release.set(); drain_reads(m)
        m.run_fetcher = original; m._detail_deadline = 2
        m.key('r'); drain_reads(m)
        assert not m._drill_error
    finally: release.set()


def test_explicit_log_refresh_no_automatic_log_reads_and_stale_cache():
    m, _, _ = opened()
    reads = []
    def logs(run, job):
        reads.append(job['id'])
        return tuple('exact line '+str(i) for i in range(100))
    m.job_log_fetcher = logs
    m.key('l'); drain_reads(m)
    assert reads == [89]
    m.key('G'); _drill_render(m)
    original = m._drill_lines
    m.observe(deepcopy(_DRILL_SNAP)); drain_reads(m)
    assert reads == [89]
    def failure(run, job): raise RuntimeError('private token must not appear')
    m.job_log_fetcher = failure
    m.key('r'); drain_reads(m)
    assert m._drill_lines == original and m._drill_viewport.follow_tail
    assert 'STALE' in m._drill_error and 'private token' not in _drill_render(m)
    assert m.last == _DRILL_SNAP


def test_provider_budget_and_cancellation():
    entered, release = Event(), Event()
    observed = []
    flight = DetailFlight('fixture', (), ReadBudget(time.monotonic()+2))
    def load():
        observed.append(read_timeout(30)); entered.set(); release.wait(2)
        check_read_budget(); observed.append('forbidden second request')
    flight.start(load)
    assert entered.wait(1)
    flight.cancel(); release.set()
    end = time.monotonic()+2
    result = None
    while result is None and time.monotonic()<end:
        result = flight.take(); time.sleep(.005)
    assert result == (None, 'DetailReadCancelled') and 0 < observed[0] <= 2 and len(observed) == 1


def test_app_read_adapters_are_lazy_and_capability_scoped(monkeypatch):
    from types import SimpleNamespace
    from devtool import workspace_actions, github_app, delivery_remote_logs
    from devtool.delivery_cli import _monitor_read_adapters
    made, used = [], []
    def make(repo, scope):
        client = object(); made.append((repo, scope, client)); return client
    monkeypatch.setattr(github_app, 'make_app_client', make)
    monkeypatch.setattr(workspace_actions, 'run_jobs', lambda client, repo, run: used.append((client, run['run_attempt'])))
    monkeypatch.setattr(workspace_actions, 'job_logs', lambda client, repo, run, job: {'log_lines': (str(id(client)),)})
    monkeypatch.setattr(delivery_remote_logs, 'fetch_selected_run_logs', lambda client, repo, run: (str(id(client)),))
    m = SimpleNamespace(); _monitor_read_adapters(m, 'owner/repo', 'app')
    assert not made
    for _ in range(3): m.run_fetcher({'attempt': 2})
    assert len(made) == 1 and made[0][1] == 'actions_read'
    assert all(x == (made[0][2], 2) for x in used)
    assert m.job_log_fetcher({'attempt': 2}, {}) == (str(id(made[0][2])),)
    assert m.log_fetcher({}) == m.log_fetcher({})
    assert [x[1] for x in made] == ['actions_read', 'checks_read']


def test_slow_detail_real_pty_detach_restores_terminal():
    import os, sys, pexpect
    code = '''import sys,termios,time
from threading import Event
from tests.test_m6_live import _drill_fixture,_DRILL_SNAP
from devtool.delivery_rich import MonitorDetached
from rich.console import Console
fd=sys.stdin.fileno();before=termios.tcgetattr(fd)
m,_,_=_drill_fixture();m.console=Console(force_terminal=True)
entered=Event()
def slow(row):
    entered.set();time.sleep(10);raise RuntimeError('late fixture')
m.run_fetcher=slow
try:
    with m:
        m.observe(_DRILL_SNAP);m.wait_interval(20)
except MonitorDetached: pass
assert entered.is_set() and m.detached and m.last['state']=='CHECKS_RUNNING'
assert termios.tcgetattr(fd)==before
print('M43_SLOW_TERMINAL_RESTORED',flush=True)
'''
    env = dict(os.environ, TERM='xterm-256color', PYTHONDONTWRITEBYTECODE='1')
    for key in ('CI','NO_COLOR','CLICOLOR','COLUMNS','LINES'): env.pop(key,None)
    child = pexpect.spawn(sys.executable,['-B','-c',code],env=env,encoding='utf-8',timeout=6,dimensions=(24,60))
    try:
        child.expect('PR CHECKS'); child.send('2'); child.expect('WORKFLOW RUNS')
        child.send('\r'); child.expect('Reading exact run attempt')
        time.sleep(.3); child.setwinsize(19,40); child.send('q')
        child.expect('M43_SLOW_TERMINAL_RESTORED'); child.expect(pexpect.EOF)
        child.close(); assert child.exitstatus == 0
    finally:
        if child.isalive(): child.close(force=True)
