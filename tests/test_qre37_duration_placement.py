"""QRE37 timing placement contract: measured costs are planning inputs only."""
from datetime import datetime, timedelta, timezone
import hashlib
import json

import pytest

from devtool import launcher_v4_cost as cost
from devtool import launcher_v4_plan as planner
from tests.test_launcher_v4_plan import repo  # noqa: F401 -- reviewed Git/provider fixture

REQUIRED = 'tests/test_00.py::test_ok'
CHEAP = 'tests/test_01.py::test_ok'
SLOW = 'tests/test_02.py::test_ok'
UNKNOWN = 'tests/test_03.py::test_ok'
ENV = 'a' * 64


def bound(ms, *, observed=False):
    return {'upper_ms': ms, 'kind': 'reviewed-observation' if observed else 'reviewed-estimate',
            'reference': 'Reviewed fixture upper bound including setup and teardown',
            'evidence_sha256': 'b' * 64 if observed else None}


def review(repo):
    root, base, post = repo
    return {'schema': cost.SCHEMA, 'repository': planner.identity(root, clean=True)['repository'], 'base': base, 'post': post,
            'tree': planner.identity(root, clean=True)['source_tree'], 'environment_class': 'termux',
            'environment_sha256': ENV, 'reviewed_at': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
            'startup_collection': bound(5_000),
            'selectors': {REQUIRED: bound(10_000, observed=True), CHEAP: bound(5_000), SLOW: bound(50_000)}}


def args(repo, *, optional=None, mandatory=None, timing=None, **overrides):
    optional = [SLOW, UNKNOWN, CHEAP] if optional is None else optional
    mandatory = [REQUIRED] if mandatory is None else mandatory
    timing = review(repo) if timing is None else timing
    raw = json.dumps(timing, sort_keys=True).encode()
    return dict(mandatory=mandatory, local_budget=3, targeted=True,
                reasons=dict.fromkeys(mandatory + optional, 'Reviewed immediate behavior or optional regression'),
                optional=optional, timing_review=raw, timing_review_sha256=hashlib.sha256(raw).hexdigest(),
                termux_environment_sha256=ENV) | overrides


def test_duration_aware_targeted_placement_preserves_native_argv(repo):
    root, base, post = repo
    kwargs = args(repo)
    result = planner.plan(root, base, post, **kwargs)
    assert result == planner.plan(root, base, post, **kwargs)
    assert result['selection_mode'] == 'duration-aware-targeted'
    assert result['profile']['local_pytest'] == [REQUIRED, CHEAP]
    assert result['local_argv'] == ['python3', '-B', '-m', 'pytest', '-x', '-q', REQUIRED, CHEAP]
    assert result['native_validation']['validation']['rollback_on_failure'] is True
    assert result['profile']['hosted_pytest'] == [f'tests/test_{i:02d}.py' for i in range(26)]
    assert result['hosted_acceptance'] == 'PENDING' and result['release_qualified'] is False
    duration = result['duration_plan']
    assert duration['budget_ms'] == 60_000 and duration['estimated_upper_ms'] == 20_000
    assert duration['preferred_budget_exceeded'] is False and duration['qualification_evidence'] is False
    assert duration['decisions'][SLOW]['reason'] == 'duration-budget'
    assert duration['decisions'][UNKNOWN]['reason'] == 'unknown-cost'
    assert duration['decisions'][REQUIRED]['placement'] == 'LOCAL_REQUIRED'
    assert duration['decisions'][CHEAP]['placement'] == 'LOCAL_OPTIONAL'
    assert duration['timing_review_sha256'] == kwargs['timing_review_sha256']


def test_duration_count_ceiling_and_exact_budget(repo):
    root, base, post = repo
    result = planner.plan(root, base, post, **args(repo, local_budget=1))
    assert result['profile']['local_pytest'] == [REQUIRED]
    assert result['duration_plan']['decisions'][CHEAP]['reason'] == 'selector-count-budget'
    result = planner.plan(root, base, post, **args(repo, time_budget_ms=20_000))
    assert result['duration_plan']['estimated_upper_ms'] == 20_000
    result = planner.plan(root, base, post, **args(repo, time_budget_ms=19_999))
    assert result['profile']['local_pytest'] == [REQUIRED]


def test_required_duration_exceptions_retain_all_mandatory(repo):
    root, base, post = repo
    timing = review(repo)
    timing['selectors'][REQUIRED] = bound(80_000)
    with pytest.raises(ValueError, match='explicit reviewed exception'):
        planner.plan(root, base, post, **args(repo, timing=timing))
    result = planner.plan(root, base, post, **args(repo, timing=timing, budget_exception='Required atomic safety coverage'))
    assert result['profile']['local_pytest'] == [REQUIRED]
    assert result['duration_plan']['mandatory_over_budget']
    assert result['duration_plan']['estimated_upper_ms'] == 85_000
    assert result['duration_plan']['decisions'][CHEAP]['reason'] == 'mandatory-exception-no-optional-expansion'
    del timing['selectors'][REQUIRED]
    with pytest.raises(ValueError, match='explicit reviewed exception'):
        planner.plan(root, base, post, **args(repo, timing=timing))
    result = planner.plan(root, base, post, **args(repo, timing=timing, budget_exception='Required local cost not measured'))
    assert result['duration_plan']['unknown_mandatory'] == [REQUIRED]
    assert result['duration_plan']['estimated_upper_ms'] is None
    assert result['profile']['local_pytest'] == [REQUIRED]
    with pytest.raises(ValueError, match='unnecessary'):
        planner.plan(root, base, post, **args(repo, budget_exception='No actual overrun'))


@pytest.mark.parametrize('fault', ['repo', 'base', 'post', 'tree', 'env', 'platform', 'stale', 'future',
                                   'foreign', 'bad_cost', 'unproven_observation', 'zero_startup', 'unknown_key'])
def test_invalid_review_refuses_before_placement(repo, fault):
    root, base, post = repo
    timing = review(repo)
    if fault == 'repo':
        timing['repository'] = 'elsewhere/devtool'
    elif fault == 'base':
        timing['base'] = '0' * 40
    elif fault == 'post':
        timing['post'] = '0' * 40
    elif fault == 'tree':
        timing['tree'] = '0' * 40
    elif fault == 'env':
        timing['environment_sha256'] = '0' * 64
    elif fault == 'platform':
        timing['environment_class'] = 'linux'
    elif fault == 'stale':
        timing['reviewed_at'] = (datetime.now(timezone.utc) - timedelta(days=31)).strftime('%Y-%m-%dT%H:%M:%SZ')
    elif fault == 'future':
        timing['reviewed_at'] = (datetime.now(timezone.utc) + timedelta(days=1)).strftime('%Y-%m-%dT%H:%M:%SZ')
    elif fault == 'foreign':
        timing['selectors']['tests/test_04.py::test_ok'] = bound(1)
    elif fault == 'bad_cost':
        timing['selectors'][CHEAP]['upper_ms'] = True
    elif fault == 'unproven_observation':
        timing['selectors'][REQUIRED]['evidence_sha256'] = None
    elif fault == 'zero_startup':
        timing['startup_collection']['upper_ms'] = 0
    elif fault == 'unknown_key':
        timing['extra'] = 0
    with pytest.raises(ValueError):
        planner.plan(root, base, post, **args(repo, timing=timing))


def test_duration_review_integrity_and_required_overlap(repo):
    root, base, post = repo
    kwargs = args(repo)
    with pytest.raises(ValueError, match='SHA-256 mismatch'):
        planner.plan(root, base, post, **(kwargs | {'timing_review_sha256': '0' * 64}))
    with pytest.raises(ValueError, match='distinct'):
        planner.plan(root, base, post, **(kwargs | {'optional': [REQUIRED]}))
    with pytest.raises(ValueError, match='mandatory regression roster'):
        planner.plan(root, base, post, **(kwargs | {'mandatory': []}))
    with pytest.raises(ValueError, match='requires targeted placement'):
        planner.plan(root, base, post, **(kwargs | {'targeted': False}))
    raw = kwargs['timing_review'].replace(b'{', b'{"schema":"invalid",', 1)
    with pytest.raises(ValueError, match='duplicate timing review key'):
        planner.plan(root, base, post, **(kwargs | {'timing_review': raw, 'timing_review_sha256': hashlib.sha256(raw).hexdigest()}))


def test_duration_cli_real_resolved_argv(repo, tmp_path, capsys):
    root, base, post = repo
    kwargs = args(repo)
    path = tmp_path / 'review.json'
    path.write_bytes(kwargs['timing_review'])
    cli = ['--repo', str(root), '--base', base, '--post', post, '--targeted', '--local-budget', '3',
           '--mandatory', REQUIRED, '--optional', SLOW, '--optional', CHEAP, '--optional', UNKNOWN,
           '--timing-review', str(path), '--timing-review-sha256', kwargs['timing_review_sha256'],
           '--termux-environment-sha256', ENV]
    for selector, reason in kwargs['reasons'].items():
        cli.extend(['--local-reason', selector, reason])
    assert planner.main(cli) == 0
    actual = json.loads(capsys.readouterr().out)
    assert actual == planner.plan(root, base, post, **kwargs)
    path.write_bytes(b'{}')
    assert planner.main(cli) == 2
    captured = capsys.readouterr()
    assert not captured.out and 'SHA-256 or identity mismatch' in captured.err


def test_preferred_ceiling_limits_only_optional_selectors(repo):
    root, base, post = repo
    timing = review(repo)
    timing['selectors'][CHEAP] = bound(20_000)
    result = planner.plan(root, base, post, **args(repo, timing=timing))
    assert result['profile']['local_pytest'] == [REQUIRED]
    duration = result['duration_plan']
    assert duration['decisions'][CHEAP]['reason'] == 'preferred-duration-budget'
    assert duration['optional_budget_ms'] == 30_000
    assert duration['base'] == base and duration['post'] == post
    assert duration['tree'] == result['post_tree']
    timing['selectors'][REQUIRED] = bound(35_000)
    result = planner.plan(root, base, post, **args(repo, timing=timing))
    assert result['profile']['local_pytest'] == [REQUIRED]
    assert result['duration_plan']['preferred_budget_exceeded'] is True
    assert result['duration_plan']['exception'] is None
    timing['selectors'][REQUIRED] = bound(10_000)
    timing['selectors'][CHEAP] = bound(15_000)
    result = planner.plan(root, base, post, **args(repo, timing=timing))
    assert result['duration_plan']['estimated_upper_ms'] == 30_000
    assert result['profile']['local_pytest'] == [REQUIRED, CHEAP]


@pytest.mark.parametrize('raw', [b'\xff', b'{', b'[' * 1500 + b']' * 1500])
def test_malformed_timing_review_uses_typed_refusal(repo, raw):
    root, base, post = repo
    with pytest.raises(ValueError) as exc:
        planner.plan(root, base, post, **args(repo, timing_review=raw,
                     timing_review_sha256=hashlib.sha256(raw).hexdigest()))
    from devtool import native_refusal
    assert native_refusal.typed_projection(exc.value)['code'] == 'VALIDATION_DURATION_REVIEW_REFUSED'


def test_invalid_timestamp_and_oversized_reason_refuse(repo):
    root, base, post = repo
    timing = review(repo)
    timing['reviewed_at'] = '2026-02-30T00:00:00Z'
    with pytest.raises(ValueError, match='invalid UTC timing review timestamp'):
        planner.plan(root, base, post, **args(repo, timing=timing))
    timing = review(repo)
    timing['selectors'][CHEAP]['reference'] = ' ' * 241 + 'valid'
    with pytest.raises(ValueError, match='unreviewed timing provenance'):
        planner.plan(root, base, post, **args(repo, timing=timing))
