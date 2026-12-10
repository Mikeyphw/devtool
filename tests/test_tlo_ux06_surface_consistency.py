"""UX06: one display vocabulary and truthful, read-only native surface parity."""
from copy import deepcopy
from io import StringIO
import asyncio

import pytest
from rich.console import Console
from rich.cells import cell_len

from devtool.presentation_status import observed_status, observed_row_state
from devtool.m6_live import _stage_status, _status, _observed_stage_counts, build_live_view, BoundedLiveFrame
from devtool.operator_rich import _style
from devtool.delivery_rich import _mark
from devtool.workspace_viewport import FocusViewport
from devtool.job_ui import build_compact_execution_app, compact_job_projection
from devtool.launcher_v4 import _completion_rows
from tests.test_compact_job_ui_runtime import Source


@pytest.mark.parametrize('state,label,style', [
    ('success', 'PASS', 'green'), ('completed', 'DONE', 'yellow'),
    ('skipped', 'SKIP', 'yellow'), ('running', 'RUN', 'cyan'),
    ('queued', 'WAIT', 'yellow'), ('cancelled', 'CANCEL', 'bold red'),
    ('timed_out', 'TIMEOUT', 'bold red'), ('blocked_trigger', 'BLOCK', 'bold red'),
    ('failed', 'FAIL', 'bold red'), ('observed', 'SEEN', 'dim'),
    ('command-returned', 'DONE', 'yellow'), ('not-selected', 'SKIP', 'yellow'),
    ('unknown', 'UNKNOWN', 'yellow'), ('verified', 'VERIF', 'cyan'),
])
def test_palette_agrees_across_native_adapters(state, label, style):
    assert _stage_status(state) == (label, style)
    assert _status(state)[1] == _style(state) == _mark(state, None).style == style
    assert observed_status(state).label == label
    if label in ('DONE', 'SKIP', 'WAIT', 'SEEN', 'UNKNOWN', 'VERIF'):
        assert observed_status(state).icon != 'done'


def test_stale_conclusion_not_promoted_and_source_immutable():
    rows = [{'status': 'queued', 'conclusion': 'success'},
            {'status': 'completed', 'conclusion': 'failure'},
            {'status': 'completed'}, {'conclusion': 'success'},
            {'status': 'observed', 'provider_status': 'success'}]
    before = deepcopy(rows)
    assert [observed_status(observed_row_state(r)).label for r in rows] == ['WAIT', 'FAIL', 'DONE', 'PASS', 'SEEN']
    assert _observed_stage_counts(rows).plain == 'Observed 5 · 1 PASS · 1 WAIT · 1 FAIL · 1 DONE · 1 SEEN'
    assert rows == before


def render(kind, source, width=100, height=36, **kwargs):
    stream = StringIO()
    con = Console(file=stream, width=width, height=height, color_system=None)
    con.print(BoundedLiveFrame(build_live_view(kind, source, width=width, height=height,
                                              viewport=FocusViewport(), **kwargs)))
    out = stream.getvalue()
    assert all(cell_len(line) <= width for line in out.splitlines())
    return out


@pytest.mark.parametrize('state', ['REQUIRED_CHECKS_PASSED', 'required_checks_passed', 'required-checks-passed', 'success'])
def test_ci_success_requires_native_qualified_state(state):
    src = {'state': state, 'checks_qualified': False, 'runs': [{'status': 'completed', 'conclusion': 'success', 'name': 'Build'}]}
    before = deepcopy(src)
    text = render('ci', src)
    assert 'CHECKS_EVIDENCE_PENDING' in text
    assert 'Native required checks passed' not in text
    assert src == before


def test_overlay_ci24_provider_pass_is_not_native_receipt():
    src = {'state': 'success', 'repository': '/data/data/com.termux/files/home/Code/devtool',
           'ci24_tracking': True, 'ci24_observation': {'provider_conclusion': 'success', 'exact_verified': False},
           'stages': [{'name': 'CI24 · shard', 'status': 'observed', 'provider_status': 'success'}]}
    before = deepcopy(src)
    text = render('overlay', src, focus='evidence')
    assert 'APPLY RETURNED / DELIVERY UNVERIFIED' in text
    assert 'CI24 exact-source qualification NOT VERIFIED' in text
    assert '/data/data/com.termux/files/home' not in text
    assert src == before


def test_launcher_exit_palette_keeps_native_gates_separate():
    value = {'action': 'lifecycle', 'exit_code': 2, 'native_result_verified': False}
    rows = _completion_rows(value)
    assert next(style for label, style in rows if label.startswith('Exit 2')) == observed_status('failed').style
    assert not any('qualification PASS' in text for text, _ in rows)
    assert value == {'action': 'lifecycle', 'exit_code': 2, 'native_result_verified': False}


def test_textual_stage_rows_not_green_without_conclusion_and_clear_stale():
    pytest.importorskip("textual", reason="optional Textual execution backend unavailable")
    from textual.widgets import Static
    source = Source()
    app = build_compact_execution_app(source)
    stages = [{'name': '/data/user/0/com.termux/files/home/Code/foo', 'status': 'completed'},
              {'name': 'optional', 'status': 'skipped'},
              {'name': 'queued', 'status': 'queued', 'conclusion': 'success'},
              {'name': 'test', 'status': 'completed', 'conclusion': 'failure'}]
    payload = {'command': 'build', 'phase_name': 'build', 'completion_status': 'running', 'stages': stages}
    before = deepcopy(payload)

    async def scenario():
        async with app.run_test(size=(42, 18)) as pilot:
            app._snapshot(payload)
            await pilot.pause()
            text = app.query_one('#job-stages', Static).render().plain
            assert '○ ~/Code/foo · completed' in text
            assert '○ optional · skipped' in text
            assert '○ queued · queued' in text
            assert '✕ test · failure' in text
            assert '✓' not in text
            assert compact_job_projection(payload)['title'] == 'build'
            app._snapshot({**payload, 'stages': []})
            assert not app.query_one('#job-stages', Static).render().plain
    asyncio.run(scenario())
    assert payload == before


def test_completed_row_adapter_cannot_promote_stale_conclusion():
    assert _mark('queued', 'success').plain == '○ QUEUED'
    assert _mark('completed', 'success').plain == '✓ SUCCESS'


@pytest.mark.parametrize('state', ['required_checks_passed', 'required-checks-passed', 'success'])
def test_noncanonical_required_ci_state_is_not_native_qualified(state):
    assert 'CHECKS_EVIDENCE_PENDING' in render('ci', {'state': state, 'checks_qualified': True})


@pytest.mark.parametrize('kind,source', [('execution', {}), ('overlay', {}), ('overlay', {'overlay_navigation': False}), ('overlay', {'ci24_tracking': True})])
@pytest.mark.parametrize('width', [40, 80])
@pytest.mark.parametrize('focus', ['overview', 'identity'])
def test_passive_static_views_do_not_advertise_inactive_navigation(kind, source, width, focus):
    stream = StringIO()
    Console(file=stream, width=width, color_system=None).print(
        build_live_view(kind, source, width=width, focus=focus))
    text = stream.getvalue()
    assert 'Ctrl+C' in text
    assert 'q detach' not in text and 'j/k' not in text and '0 overview' not in text


@pytest.mark.parametrize('width,height', [(28, 12), (40, 24), (80, 36)])
@pytest.mark.parametrize('kind,source', [('execution', {}), ('overlay', {}), ('overlay', {'ci24_tracking': True})])
def test_passive_compact_views_keep_native_controls(kind, source, width, height):
    out = render(kind, source, width=width, height=height)
    assert 'Ctrl+C' in out
    assert '0–5' not in out and 'q detach' not in out
    assert len(out.splitlines()) <= height
