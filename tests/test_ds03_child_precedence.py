"""Verified child cause precedence, without shared-reader promotion."""
import json
import sys

import pytest

from devtool import launcher_contract_v3 as legacy
from devtool import native_refusal as diag
from devtool import native_refusal_transport as transport
from tests.test_ds01_ds02_child_stage import receipt, ROOT

SPECIFIC = 'REMOTE_APPROVAL_REQUIRED'
OTHER = 'APPLY_APPROVAL_REQUIRED'
GENERIC = ['NATIVE_CHILD_FAILED', 'UNCLASSIFIED_REFUSAL', 'NATIVE_PR_CHILD_FAILED']
ARGV = [sys.executable, '-B', '-m', 'devtool', 'plan']


@pytest.mark.parametrize('generic', GENERIC)
@pytest.mark.parametrize('reverse', [False, True])
def test_generic_does_not_erase_bound_specific(generic, reverse):
    expected = diag.describe(SPECIFIC, causes=['RECOVERY_PREIMAGE_MISMATCH'])
    records = [diag.describe(generic), expected]
    if reverse:
        records.reverse()
    with transport.child_offer(ARGV, {}, ROOT) as (_, offer):
        state = transport.Invocation(offer)
        for row in records:
            state.record(row)
        state.finish(7)
        assert offer.read(7) == expected
        assert offer.read(2) is None
        assert not state.ambiguous


@pytest.mark.parametrize('reverse', [False, True])
def test_cause_chain_monotonic(reverse):
    full = diag.describe(SPECIFIC, causes=['RECOVERY_PREIMAGE_MISMATCH', 'NATIVE_CHILD_FAILED'])
    short = diag.describe(SPECIFIC, causes=['RECOVERY_PREIMAGE_MISMATCH'])
    records = [short, full] if not reverse else [full, short]
    with transport.child_offer(ARGV, {}, ROOT) as (_, offer):
        state = transport.Invocation(offer)
        for row in records:
            state.record(row)
        state.finish(2)
        assert offer.read(2) == full


@pytest.mark.parametrize('conflict', [diag.describe(OTHER), diag.describe(SPECIFIC, causes=['NATIVE_CHILD_FAILED'])])
def test_conflicting_specifics_fail_closed_even_after_repeat(conflict):
    first = diag.describe(SPECIFIC, causes=['RECOVERY_PREIMAGE_MISMATCH'])
    with transport.child_offer(ARGV, {}, ROOT) as (_, offer):
        state = transport.Invocation(offer)
        for row in [first, conflict, diag.describe('UNCLASSIFIED_REFUSAL'), first]:
            state.record(row)
        state.finish(7)
        assert state.ambiguous
        assert offer.read(7) == diag.describe('NATIVE_CHILD_FAILED')


@pytest.mark.parametrize('child_code', [SPECIFIC, *GENERIC, None])
@pytest.mark.parametrize('hosted', [False, True])
def test_native_receipt_precedence(tmp_path, monkeypatch, child_code, hosted):
    exc = legacy.NativeCommandRefused('private-message', 7, operation_stage='native-push')
    exc.child_diagnostic = diag.describe(child_code)
    if hosted:
        exc.hosted_observation = {'observation': {'state': 'BOUND_CI_OBSERVED', 'ci': {'state': 'CHECKS_FAILED'}}}
    def run(*_):
        raise exc
    rc, result = receipt(tmp_path, monkeypatch, run)
    assert rc == result['exit_code'] == 7
    data = result['data']
    assert data['native_child_operation'] == 'native-push'
    assert data['native_exit'] == 7 and data['recovery_required'] is True
    assert not result['ok'] and not result['release_qualified']
    expected = SPECIFIC if child_code == SPECIFIC else 'REQUIRED_CI_CHECKS_FAILED' if hosted else 'NATIVE_CHILD_FAILED'
    assert data['diagnostic']['code'] == expected
    assert data['diagnostic']['replay_authorized'] is False
    if expected == 'NATIVE_CHILD_FAILED':
        assert data['native_child_failure'] == diag.child_failure('native-push')
    else:
        assert 'native_child_failure' not in data
    assert 'private-message' not in json.dumps(result)


def test_invalid_projection_cannot_displace_specific():
    expected = diag.describe(SPECIFIC)
    with transport.child_offer(ARGV, {}, ROOT) as (_, offer):
        state = transport.Invocation(offer)
        state.record(expected)
        state.record({**diag.describe(OTHER), 'replay_authorized': True})
        state.finish(7)
        assert offer.read(7) == expected
