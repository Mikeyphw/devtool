"""Exact native CI refusal remains nonzero and retains bounded fresh evidence."""
from argparse import Namespace
from copy import deepcopy
import json

import pytest

from devtool import launcher_v4_native as native
from devtool import launcher_v4_package as package
from tests.test_launcher_v4_declarative import members

SID = 'a' * 32
HEAD = 'b' * 40
POLICY = {'policy_sha256': 'c' * 64, 'required_workflows': [{'name': 'CI', 'workflow_id': 42}]}
ARGS = Namespace(checks=1, interval=1, ci24=True)


def snapshot(state=None, *, count=2):
    row = {'id': SID, 'repository': 'owner/project', 'head_sha': HEAD,
           'source_binding': 'matching', 'remote_verified': True,
           'updated_at': f'2026-12-05T00:00:0{count}Z',
           'head': 'feature', 'base': 'main', 'head_repository': 'owner/project',
           'base_repository': 'owner/project', 'events_count': count,
           'pr': {'number': 74, 'head_sha': HEAD, 'head': 'feature', 'base': 'main',
                  'head_repository': 'owner/project', 'base_repository': 'owner/project'},
           'event_stream': {'source_sha': HEAD, 'events': []}}
    if state:
        row['ci'] = {'state': state, 'source_sha': HEAD, 'policy_sha256': POLICY['policy_sha256'],
                     'required': ['CI'], 'diagnosis': {'secret': 'ghp_private_fixture'}}
        row['event_stream']['events'].append({'kind': 'ci_observed', 'state': state,
                                              'source_sha': HEAD, 'at': f'2026-12-05T00:00:0{count}Z'})
    return row


@pytest.mark.parametrize('state', ['CHECKS_RUNNING', 'CHECKS_FAILED', 'WAITING_REGISTRATION',
                                    'REGISTRATION_PROVIDER_UNAVAILABLE', 'REQUIRED_CHECKS_PASSED'])
def test_fresh_native_state_preserved(monkeypatch, tmp_path, state):
    rows = iter([snapshot(), snapshot(state, count=3)])
    monkeypatch.setattr(native, 'bound_session', lambda *a: next(rows))
    exc = native.v3.NativeCommandRefused('ghp_private_fixture', 2)
    monkeypatch.setattr(native.v3, 'observe_delivery_ci', lambda *a, **k: (_ for _ in ()).throw(exc))
    with pytest.raises(native.v3.NativeCommandRefused) as caught:
        native._observe_required_ci(tmp_path, tmp_path, SID, POLICY, ARGS)
    data = caught.value.hosted_observation
    assert caught.value is exc and caught.value.returncode == 2
    assert data['session']['pr']['number'] == 74
    assert data['observation']['state'] == 'BOUND_CI_OBSERVED'
    assert data['observation']['ci'] == {'state': state, 'source_sha': HEAD}
    assert data['observation']['checks_qualified'] is False
    assert 'checks_qualified' not in data['observation']['ci']
    assert 'private_fixture' not in json.dumps(data)


@pytest.mark.parametrize('kind', ['stale', 'foreign', 'policy', 'badstate', 'pr', 'noevent', 'readerror', 'stale_without_baseline', 'unchanged_count_without_ci',
                                    'regressed_count_without_ci', 'future_event', 'invalid_baseline_count'])
def test_unproven_diagnosis_never_promoted(monkeypatch, tmp_path, kind):
    before = snapshot('REQUIRED_CHECKS_PASSED')
    after = deepcopy(before) if kind == 'stale' else snapshot('CHECKS_RUNNING', count=3)
    if kind == 'stale_without_baseline':
        before = snapshot(count=4)
    if kind in ('unchanged_count_without_ci', 'regressed_count_without_ci', 'invalid_baseline_count'):
        before = snapshot()
        if kind == 'invalid_baseline_count':
            before['events_count'] = True
        else:
            after['events_count'] = before['events_count'] - (kind == 'regressed_count_without_ci')
    if kind == 'future_event':
        after['event_stream']['events'][0]['at'] = '2026-12-05T00:00:09Z'
    if kind == 'foreign': after['head_sha'] = 'f' * 40
    if kind == 'policy': after['ci']['policy_sha256'] = '0' * 64
    if kind == 'badstate': after['ci']['state'] = 'ghp_private_fixture'
    if kind == 'pr': after['pr']['number'] = 75
    if kind == 'noevent': after['event_stream']['events'] = []
    rows = iter([before, after])
    def read(*args):
        value = next(rows)
        if kind == 'readerror' and value is after:
            raise OSError('private path')
        return value
    monkeypatch.setattr(native, 'bound_session', read)
    exc = native.v3.NativeCommandRefused('fixture', 7)
    monkeypatch.setattr(native.v3, 'observe_delivery_ci', lambda *a, **k: (_ for _ in ()).throw(exc))
    with pytest.raises(native.v3.NativeCommandRefused) as caught:
        native._observe_required_ci(tmp_path, tmp_path, SID, POLICY, ARGS)
    assert caught.value.returncode == 7
    assert caught.value.hosted_observation['observation']['state'] == 'OBSERVATION_UNAVAILABLE'
    assert 'ci' not in caught.value.hosted_observation['observation']


def test_native_main_refusal_never_advances_to_ci24(monkeypatch, tmp_path):
    rows = iter([snapshot(), snapshot('CHECKS_RUNNING', count=3)])
    monkeypatch.setattr(native, 'bound_session', lambda *a: next(rows))
    monkeypatch.setattr(native.v3, 'required_ci_preflight', lambda *a: POLICY)
    monkeypatch.setattr(native.v3, 'observe_delivery_ci', lambda *a, **k: (_ for _ in ()).throw(native.v3.NativeCommandRefused('fixture', 2)))
    monkeypatch.setattr(native, '_ci24', lambda *a: pytest.fail('failed child must not start another stage'))
    monkeypatch.setattr(native, 'execute', lambda *a: native._watch(tmp_path, tmp_path, {}, SID, ARGS))
    raw = package.build_data(members(), protocol=package.PROJECT_SCHEMA); path = tmp_path / 'package.zip'; path.write_bytes(raw)
    out = tmp_path / 'receipt.json'
    assert native.main(['lifecycle','--package',str(path),'--sha256',package.sha(raw),'--repo',str(tmp_path),
                        '--runtime',str(tmp_path),'--runtime-commit','a'*40,'--runtime-tree','b'*40,
                        '--result',str(out)]) == 2
    receipt = json.loads(out.read_text())
    assert not receipt['ok'] and not receipt['release_qualified']
    assert receipt['data']['refusal_code'] == 'REQUIRED_CI_OBSERVATION_PENDING'
    assert receipt['data']['diagnostic']['causes'] == ['NATIVE_CHILD_FAILED']
    assert receipt['data']['native_exit'] == 2
    assert receipt['data']['observation']['checks_qualified'] is False
    assert receipt['data']['observation']['ci']['state'] == 'CHECKS_RUNNING'
    assert receipt['data']['session']['id'] == SID
