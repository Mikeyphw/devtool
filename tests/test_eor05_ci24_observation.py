"""Cumulative EOR05: bounded native observation, without dispatch or proof shortcuts."""
from datetime import datetime, timezone

import pytest

from devtool import qualification_workflows as q
from devtool.github_actions import GitHubActionsError, GitHubGatewayReadUnavailable
from test_qualification_workflows import (SHA, SLUG, PrApi, fixture_source, start, fake_artifacts)


@pytest.fixture
def registration(tmp_path, monkeypatch):
    root = fixture_source(tmp_path, monkeypatch)
    api = PrApi()
    api.rows = []
    now = [1800000000]
    monkeypatch.setattr(q, 'time', lambda: now[0])
    monkeypatch.setattr(q, '_client', lambda _: (api, SLUG))
    monkeypatch.setattr(q, 'dispatch_workflow', lambda *a, **k: pytest.fail('never dispatch automatic PR CI'))
    fake_artifacts(monkeypatch, tmp_path)
    return root, api, now


def test_pending_registration_durable_and_explicit_resume(registration):
    root, api, now = registration
    pending = q.ci24_track(root, approved=False, pr_number=9, checks=1)
    assert pending['state'] == 'WAITING_PR_RUN' and not pending['ci_verified']
    row = q._load(root, SHA, 'ci24')
    assert row['registration'] == {'started_at': now[0], 'deadline_at': now[0]+1800, 'status': 'pending'}
    assert row['run_id'] is None and row['request_id'] is None
    now[0] += 75
    again = q.ci24_resume(root, pr_number=9, client=api, slug=SLUG)
    assert again['qualification_status'] == 'pending-pr-run'
    assert q._load(root, SHA, 'ci24')['registration'] == row['registration']
    api.rows = [1234]
    result = q.ci24_resume(root, pr_number=9, client=api, slug=SLUG)
    assert result['ci_verified'] and result['verification']['artifact_archives_verified'] == 25
    assert q._load(root, SHA, 'ci24')['registration']['status'] == 'adopted'


def test_registration_deadline_is_not_renewed(registration):
    root, api, now = registration
    q.ci24_adopt_pr(root, pr_number=9, client=api, slug=SLUG)
    now[0] += 1800
    with pytest.raises(q.CI24ObservationError) as failure:
        q.ci24_adopt_pr(root, pr_number=9, client=api, slug=SLUG)
    assert failure.value.code == 'CI24_REGISTRATION_EXPIRED'
    row = q._load(root, SHA, 'ci24')
    assert row['registration']['deadline_at'] == now[0]
    assert row['registration']['status'] == 'expired'
    assert row['last_observation']['error_code'] == 'CI24_REGISTRATION_EXPIRED'
    with pytest.raises(q.CI24ObservationError):
        q.ci24_resume(root, pr_number=9, client=api, slug=SLUG)
    # An explicit fresh read may still establish a now-existing exact run.
    api.rows = [1234]
    assert q.ci24_resume(root, pr_number=9, client=api, slug=SLUG)['ci_verified']


def test_pending_registration_rejects_explicit_run_and_workflow_change(registration, monkeypatch):
    root, api, _ = registration
    q.ci24_adopt_pr(root, pr_number=9, client=api, slug=SLUG)
    path = q._state_path(root, SHA, 'ci24')
    before = path.read_bytes()
    with pytest.raises(q.CI24ObservationError, match='explicit run'):
        q.ci24_resume(root, pr_number=9, explicit_run_id=1234, client=api, slug=SLUG)
    old = api.workflow
    monkeypatch.setattr(api, 'workflow', lambda *a: {**old(*a), 'id': 43})
    with pytest.raises(q.CI24ObservationError, match='identity changed'):
        q.ci24_adopt_pr(root, pr_number=9, client=api, slug=SLUG)
    assert path.read_bytes() == before


def test_registration_gateway_retry_is_durable_and_bounded(registration, monkeypatch):
    root, api, _ = registration
    reads = []
    waits = []
    def unavailable(*a, **kw):
        reads.append(1)
        if len(reads) == 1:
            raise GitHubGatewayReadUnavailable(503)
        return []
    monkeypatch.setattr(api, 'exact_workflow_runs', unavailable)
    def wait(seconds):
        waits.append(seconds)
        row = q._load(root, SHA, 'ci24')
        assert row['registration']['status'] == 'provider-unavailable'
        assert row['last_observation']['error_code'] == 'CI24_PROVIDER_GATEWAY_UNAVAILABLE'
    monkeypatch.setattr(q, 'sleep', wait)
    result = q.ci24_track(root, approved=False, pr_number=9, checks=2, interval=1)
    assert len(reads) == 2 and waits == [1] and result['qualification_status'] == 'pending-pr-run'


@pytest.fixture
def publication(tmp_path, monkeypatch):
    root = fixture_source(tmp_path, monkeypatch)
    api, _, calls = start(root, monkeypatch)
    fake_artifacts(monkeypatch, tmp_path)
    now = [1800000000]
    remote = api.get_run
    completion = [now[0]-10]
    monkeypatch.setattr(q, 'time', lambda: now[0])
    monkeypatch.setattr(api, 'get_run', lambda *a: {**remote(*a), 'updated_at': datetime.fromtimestamp(completion[0], timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')})
    monkeypatch.setattr(q, '_client', lambda _: (api, SLUG))
    rows = q.artifact_list(api, SLUG, 1234)['artifacts']
    inventory = [rows[:-1]]
    monkeypatch.setattr(q, 'artifact_list', lambda *a: {'artifacts': inventory[0]})
    return root, api, now, completion, rows, inventory, calls


def test_pending_artifacts_eventually_verify_every_archive(publication, monkeypatch):
    root, api, _, _, rows, inventory, calls = publication
    verify = q.verify_download
    seen = []
    def check(*args):
        seen.append(args[3])
        return verify(*args)
    monkeypatch.setattr(q, 'verify_download', check)
    first = q.ci24_resume(root, client=api, slug=SLUG)
    assert first['state'] == 'WAITING_ARTIFACTS' and first['qualification_status'] == 'pending-artifacts'
    assert not first['ci_verified'] and not first['qualification_complete'] and seen == []
    proof = q.qualify_status(root)['ci24_artifact_visibility']
    assert proof['visible_count'] == 24 and proof['missing_count'] == 1
    inventory[0] = rows
    final = q.ci24_resume(root, client=api, slug=SLUG)
    assert final['ci_verified'] and len(set(seen)) == 25 and calls == [1]


def test_artifact_deadline_does_not_renew_on_provider_timestamp_change(publication):
    root, api, now, completed, _, _, _ = publication
    first = q.ci24_resume(root, client=api, slug=SLUG)
    deadline = first['verification']['artifact_visibility']['deadline_at']
    now[0] = deadline
    completed[0] = now[0]-1
    with pytest.raises(q.CI24ObservationError, match='publication deadline') as failure:
        q.ci24_resume(root, client=api, slug=SLUG)
    assert failure.value.code == 'CI24_ARTIFACT_VISIBILITY_EXPIRED'
    row = q._load(root, SHA, 'ci24')
    assert row['verification']['artifact_visibility']['deadline_at'] == deadline
    assert row['last_observation']['error_code'] == failure.value.code


@pytest.mark.parametrize('flaw,code', [
    ('foreign','CI24_ARTIFACT_INVENTORY_MISMATCH'), ('duplicate','CI24_ARTIFACT_INVENTORY_MISMATCH'),
    ('duplicate-id','CI24_ARTIFACT_INVENTORY_MISMATCH'), ('digest','CI24_ARTIFACT_DIGEST_MISSING'),
    ('expired','CI24_ARTIFACT_EXPIRED'),
])
def test_partial_inventory_does_not_retry_contradictions(publication, monkeypatch, flaw, code):
    root, api, _, _, rows, inventory, calls = publication
    bad = [dict(r) for r in rows[:-1]]
    if flaw == 'foreign': bad[0]['name'] = 'foreign'
    if flaw == 'duplicate': bad[0]['name'] = bad[1]['name']
    if flaw == 'duplicate-id': bad[0]['id'] = bad[1]['id']
    if flaw == 'digest': bad[0]['digest'] = None
    if flaw == 'expired': bad[0]['expired'] = True
    inventory[0] = bad
    monkeypatch.setattr(q, 'sleep', lambda *_: pytest.fail('hard refusal must not retry'))
    with pytest.raises(q.CI24ObservationError) as failure:
        q.ci24_track(root, approved=False, checks=3)
    assert failure.value.code == code and calls == [1]
    assert q._load(root, SHA, 'ci24')['last_observation']['error_code'] == code


def test_previous_partial_metadata_cannot_change(publication):
    root, api, _, _, rows, inventory, _ = publication
    q.ci24_resume(root, client=api, slug=SLUG)
    inventory[0] = [dict(r) for r in rows]
    inventory[0][0]['digest'] = 'sha256:'+'c'*64
    with pytest.raises(q.CI24ObservationError) as failure:
        q.ci24_resume(root, client=api, slug=SLUG)
    assert failure.value.code == 'CI24_ARTIFACT_INVENTORY_CHANGED'


@pytest.mark.parametrize('conclusion', ['failure', 'cancelled', 'timed_out'])
def test_terminal_failure_is_typed_and_never_repolled(publication, monkeypatch, conclusion):
    root, api, _, _, _, _, calls = publication
    api.remote_conclusion = conclusion
    monkeypatch.setattr(q, 'sleep', lambda *_: pytest.fail('terminal failure must not poll'))
    with pytest.raises(q.CI24ObservationError) as failure:
        q.ci24_track(root, approved=False, checks=5)
    assert failure.value.code == 'CI24_REMOTE_RUN_'+conclusion.upper() and calls == [1]
    assert q._load(root, SHA, 'ci24')['last_observation']['error_code'] == failure.value.code


@pytest.mark.parametrize('message,code', [
    ('GitHub authentication failed; check token', 'CI24_PROVIDER_AUTHENTICATION_FAILED'),
    ('GitHub API access denied; check token permissions and SSO', 'CI24_PROVIDER_ACCESS_DENIED'),
    ('GitHub API rate limit exceeded', 'CI24_PROVIDER_RATE_LIMITED'),
    ('GitHub API connection failed or timed out', 'CI24_PROVIDER_CONNECTION_FAILED'),
])
def test_non_gateway_provider_errors_do_not_retry(publication, monkeypatch, message, code):
    root, api, _, _, _, _, calls = publication
    def error(*_): raise GitHubActionsError(message)
    monkeypatch.setattr(api, 'get_run', error)
    monkeypatch.setattr(q, 'sleep', lambda *_: pytest.fail('unproven provider error must not poll'))
    with pytest.raises(GitHubActionsError):
        q.ci24_track(root, approved=False, checks=5)
    assert q._load(root, SHA, 'ci24')['last_observation']['error_code'] == code and calls == [1]


def test_completed_run_cannot_return_to_running_and_reset_budget(publication):
    root, api, _, _, _, _, _ = publication
    q.ci24_resume(root, client=api, slug=SLUG)
    api.remote_status = 'in_progress'
    api.remote_conclusion = None
    with pytest.raises(q.CI24ObservationError, match='reverted'):
        q.ci24_resume(root, client=api, slug=SLUG)
    assert q._load(root, SHA, 'ci24')['state'] == 'WAITING_ARTIFACTS'


def test_gateway_budget_exhaustion_does_not_spin(publication, monkeypatch):
    root, api, _, _, _, _, calls = publication
    reads, waits = [], []
    def unavailable(*_):
        reads.append(1)
        raise GitHubGatewayReadUnavailable(503)
    monkeypatch.setattr(api, 'get_run', unavailable)
    monkeypatch.setattr(q, 'sleep', waits.append)
    with pytest.raises(GitHubGatewayReadUnavailable):
        q.ci24_track(root, approved=False, checks=960, interval=1)
    assert reads == [1,1,1] and waits == [1,2] and calls == [1]
    assert q._load(root, SHA, 'ci24')['last_observation']['error_code'] == 'CI24_PROVIDER_GATEWAY_UNAVAILABLE'


def test_fresh_failure_does_not_project_old_success(publication):
    root, api, _, _, rows, inventory, _ = publication
    inventory[0] = rows
    assert q.ci24_resume(root, client=api, slug=SLUG)['ci_verified']
    api.remote_conclusion = 'failure'
    with pytest.raises(q.CI24ObservationError):
        q.ci24_resume(root, client=api, slug=SLUG)
    prior = q._load(root, SHA, 'ci24')
    assert prior['state'] == 'PASS_CI24_VERIFIED' and prior['verification']['complete']
    assert not q._public_ci(prior)['ci_verified'] and not q._public_ci(prior)['tree_verified']
