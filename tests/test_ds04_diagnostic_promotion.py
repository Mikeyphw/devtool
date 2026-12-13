"""DS04 only promotes a canonical operation fallback from a bound failed child."""
import copy
import pytest
from devtool import native_refusal as d
from devtool import launcher_v4 as ui


def native(stage='native-push', code='NATIVE_CHILD_FAILED'):
    return dict(schema='devtool.launcher-native.v1', action='lifecycle',
                package_sha256='a'*64, exit_code=7, ok=False, release_qualified=False,
                device_qualified=False, data=dict(error_type='NativeCommandRefused',
                native_exit=7, recovery_required=True, native_child_operation=stage,
                native_child_failure=d.child_failure(stage), **d.fields(code)))


def launcher(n):
    return dict(schema='devtool.launcher-result.v1', action=n['action'],
                package_sha256=n['package_sha256'], exit_code=n['exit_code'],
                process_exit=n['exit_code'], ok=False, native_result_verified=True,
                native=n, **d.fields('NATIVE_CHILD_FAILED'))


@pytest.mark.parametrize('stage', sorted(d._CHILD_OPERATIONS))
def test_all_operations(stage):
    n=native(stage); r=launcher(n); expected=d.child_failure(stage)
    assert d.result_diagnostic(n)==d.result_diagnostic(r)==expected
    assert any(expected['code'] in row[0] for row in ui._completion_rows(r))
    assert n['data']['diagnostic']['code']=='NATIVE_CHILD_FAILED'
    assert r['exit_code']==7 and not expected['replay_authorized']


@pytest.mark.parametrize('mutation', [
    lambda n:n['data'].update(native_exit=8),
    lambda n:n['data'].update(native_child_operation='native-pr'),
    lambda n:n['data'].update(native_child_operation='arbitrary'),
    lambda n:n['data']['native_child_failure'].update(replay_authorized=True),
    lambda n:n['data']['native_child_failure'].update(causes=[]),
    lambda n:n['data']['native_child_failure'].update(remediation='secret'),
    lambda n:n['data'].update(error_type='Other'),
    lambda n:n['data'].update(recovery_required=False),
    lambda n:n['data'].update(refusal_stage='native-push'),
    lambda n:n.update(ok=True),
    lambda n:n.update(device_qualified=True),
    lambda n:n.update(release_qualified=True),
])
def test_invalid_additive_never_promoted(mutation):
    n=native();mutation(n);r=launcher(n)
    assert d.result_diagnostic(r)==d.describe('NATIVE_CHILD_FAILED')


@pytest.mark.parametrize('key,value', [('process_exit',8),('ok',True),('schema','unknown')])
def test_incomplete_outer_binding_no_promotion(key,value):
    r=launcher(native());r[key]=value
    assert d.result_diagnostic(r)==d.describe('NATIVE_CHILD_FAILED')


@pytest.mark.parametrize('key,value', [('package_sha256','b'*64),('action','check'),('exit_code',8)])
def test_drifted_outer_binding_refused(key,value):
    r=launcher(native());r[key]=value
    assert d.result_diagnostic(r) is None


@pytest.mark.parametrize('code',['REMOTE_APPROVAL_REQUIRED','REQUIRED_CI_CHECKS_FAILED'])
def test_specific_or_hosted_observation_wins(code):
    n=native(code=code); before=copy.deepcopy(n)
    assert d.result_diagnostic(launcher(n))==d.describe(code)
    assert n==before


def test_interrupt_not_overwritten():
    r=launcher(native());r.update(signal_received=2,**d.fields('NATIVE_EXECUTION_INTERRUPTED'))
    assert d.result_diagnostic(r)==d.describe('NATIVE_EXECUTION_INTERRUPTED')
