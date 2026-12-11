"""Observe actual native evidence without new qualification authority."""
from copy import deepcopy
import hashlib
import json
from types import SimpleNamespace
import pytest
from devtool import qualification_efficiency as e, ci24_presentation
from devtool import qualification_workflows as q
from devtool.ci24_shard_reuse import CI24ShardInvalidation
from test_eor13_source_reuse import fixture  # noqa: F401
from test_qre04_partial_qualification import make, by_id, remove_proof  # noqa: F401
from test_qre06_artifact_reuse import configured


def post(f):
    return {'schema': 'devtool.delivery-pr-merge.v1', 'repository': 'fixture/source',
            'head_sha': f.head, 'source_tree': f.binding['source_tree'], 'number': 7,
            'merge': {'merge_commit': f.target}, 'source_reuse': f.observe()}


def test_native_gate_provenance_invalidation_and_estimates(fixture):
    f = fixture
    f.host('pull_request'); f.host('push')
    n = post(f); report = e.source_report(n, elapsed_ns=123)
    row = report['units'][0]
    assert row['decision'] == 'reused' and row['satisfied'] and row['origin']['run_id'] == 101
    assert row['current']['run_id'] == 102 and row['workflow_id'] == 42
    assert report['measurement']['observation_elapsed_ns'] == 123
    assert report['savings']['saved_runner_minutes'] is None
    estimates = {'schema': e.ESTIMATES, 'rows': [{'unit': 'source', 'origin_sha256': row['origin_sha256'],
                  'build_seconds': 90, 'runner_seconds': 120, 'download_count': 1, 'download_bytes': 100}]}
    result = e.source_report(n, estimates=estimates)
    assert result['savings']['saved_runner_minutes'] == 2
    assert result['savings']['avoided_download_bytes'] == 100
    assert result['qualification_granted'] is False and result['dispatch_authorized'] is False
    assert len(f.calls) == 1
    f.api.rows[101]['conclusion'] = 'failure'
    result = e.source_report(post(f))
    assert result['counts']['fresh_required'] == 1 and result['counts']['satisfied'] == 0
    assert result['invalidation_reasons'] and result['units'][0]['origin'] is None


def test_native_artifact_and_blocked_obligations(make, monkeypatch):
    def config(policy):
        by_id(policy)['lint']['qualification_needs'] = ['integration']
    f = configured(make, monkeypatch, change_policy=config)
    for event in ('pull_request', 'push'):
        for gate in f.gates:
            f.host(gate, event)
    remove_proof(f, 'integration', 'pull_request')
    report = e.source_report(post(f))
    row = next(row for row in report['units'] if row['unit'] == 'lint')
    assert row['decision'] == 'reused' and row['artifact_reused'] and not row['satisfied']
    assert row['blocked_by'] == ['integration'] and len(row['artifact_outputs']) == 3
    assert report['counts']['artifact_reused'] == 1 and report['savings']['avoided_download_bytes'] is None


def campaign():
    return {'workflow': 'CI24', 'repository': 'fixture/source', 'source_sha': 'a'*40,
            'source_tree': 'b'*40, 'tested_source_sha': 'a'*40, 'run_id': 77, 'run_attempt': 2,
            'pr_number': 7, 'workflow_id': 42, 'state': 'PASS_CI24_VERIFIED',
            'ci_verified': True, 'qualification_complete': True, 'qualification_scope': 'exact-source',
            'verification': {'complete': True, 'run_id': 77, 'run_attempt': 2, 'shards_reused': list(range(2,25)),
                             'shards_fresh': [1], 'shard_provenance': {str(n): {'fingerprint': 'c'*64,
                                'origin': {'run_id': 70, 'run_attempt': 1, 'artifact_id': n+100,
                                           'sha256': 'd'*64, 'shard': n} if n != 1 else None} for n in range(1,25)}}}


def test_ci24_counts_hud_and_legacy():
    n = campaign(); report = e.ci24_report(n)
    assert report['counts'] == {'reused': 23, 'executed': 1, 'fresh_required': 0, 'satisfied': 24, 'artifact_reused': 0}
    assert report['savings']['unique_reused_executions'] == 23
    rows = []
    with ci24_presentation.project(rows.append):
        ci24_presentation.observed(n, receipt=n)
    assert rows[0]['exact_verified'] and '23 reused' in rows[0]['efficiency_summary']
    n['ci_verified'] = False
    assert e.ci24_report(n)['counts']['reused'] == 0
    n['qualification_scope'] = 'tree-equivalent'; n['tested_source_sha'] = 'f'*40
    assert e.ci24_report(n)['status'] == 'TREE_EQUIVALENT_CAMPAIGN_NOT_EXACT'


@pytest.mark.parametrize('fault', ['duplicate', 'missing', 'invalid-origin-shard', 'same-run', 'bad-fingerprint'])
def test_invalid_shard_inventory(fault):
    n = campaign(); p = n['verification']
    if fault == 'duplicate': p['shards_reused'].append(2)
    elif fault == 'missing': p['shard_provenance'].pop('2')
    elif fault == 'invalid-origin-shard': p['shard_provenance']['2']['origin']['shard'] = 25
    elif fault == 'same-run': p['shard_provenance']['2']['origin']['run_id'] = 77
    else: p['shard_provenance']['2']['fingerprint'] = 'TOKEN'
    with pytest.raises(ValueError): e.ci24_report(n)


def test_invalidation_exact_partition():
    n = campaign(); n['ci_verified'] = False
    n['invalidation'] = CI24ShardInvalidation({2: 'EVIDENCE_EXPIRED'}, [1,*range(3,25)]).plan
    report = e.ci24_report(n)
    assert report['status'] == 'INVALIDATED' and not report['inventory_complete']
    assert report['counts']['fresh_required'] == 1 and report['counts']['reused'] == 0
    assert len(report['independently_verified_shards']) == 23
    assert report['savings']['saved_runner_minutes'] is None


def test_cli_receipt_atomic_no_dispatch(tmp_path, monkeypatch, capsys):
    root = tmp_path/'repo'; root.mkdir(); out = tmp_path/'out'; out.mkdir(mode=0o700)
    path = out/'report.json'; native = campaign()
    monkeypatch.setattr(q, '_identity', lambda root: ('a'*40, 'feature'))
    monkeypatch.setattr(q, 'resolve_repository', lambda *a: 'fixture/source')
    monkeypatch.setattr(q, '_ci24_lookup', lambda *a, **kw: None)
    calls = []
    def track(root, **kw):
        calls.append(kw); return deepcopy(native)
    monkeypatch.setattr(q, 'ci24_track', track)
    args = ['--repo', str(root), '--output', str(path), '--json', 'ci24', '--pr-number', '7']
    assert e.main(args) == 0
    assert len(calls) == 1 and calls[0]['approved'] is False and calls[0]['checks'] == 1
    report = json.loads(path.read_text()); assert json.loads(capsys.readouterr().out) == report
    assert path.stat().st_mode & 0o777 == 0o600
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    assert e.main(args) == 2 and len(calls) == 1 and hashlib.sha256(path.read_bytes()).hexdigest() == sha
    with pytest.raises(ValueError): e.retain(root, root/'bad.json', report)
    link = tmp_path/'link'; link.symlink_to(out, target_is_directory=True)
    with pytest.raises(ValueError): e.retain(root, link/'bad.json', report)


def test_failed_native_observation_requires_new_bound_receipt(tmp_path, monkeypatch):
    args = SimpleNamespace(pr_number=7, run_id=None, auth='auto')
    exc = CI24ShardInvalidation({2: 'EVIDENCE_MISSING'}, [1,*range(3,25)])
    row = {'source_sha': 'a'*40, 'repository': 'fixture/source', 'event': 'pull_request', 'pr_number': 7,
           'run_id': 77, 'state': 'PASS_CI24_VERIFIED', 'last_observation': {'id': 'old', 'status': 'VERIFIED'}}
    selected = SimpleNamespace(row=row, canonical=True)
    monkeypatch.setattr(q, '_identity', lambda root: ('a'*40, 'feature'))
    monkeypatch.setattr(q, 'resolve_repository', lambda *a: 'fixture/source')
    monkeypatch.setattr(q, '_ci24_lookup', lambda *a, **kw: selected)
    def track(*a, **kw):
        assert kw['approved'] is False
        row['last_observation'] = {'id': 'new', 'status': 'FAILED', 'error_code': 'CI24_SHARD_REUSE_INVALIDATED',
                                   'run_id': 77, 'invalidation': exc.plan}
        raise exc
    monkeypatch.setattr(q, 'ci24_track', track)
    result = e._observe_ci24(tmp_path, args)
    assert result['ci_verified'] is False and e.ci24_report(result)['status'] == 'INVALIDATED'
    with pytest.raises(ValueError): e._observe_ci24(tmp_path, args)


def test_unknown_and_ambiguous_costs_never_fabricated():
    n = campaign(); report = e.ci24_report(n); row = report['units'][1]
    baseline = {'unit': row['unit'], 'origin_sha256': row['origin_sha256'], 'build_seconds': 100,
                'runner_seconds': 100, 'download_bytes': 100, 'download_count': 1}
    estimates = {'schema': e.ESTIMATES, 'rows': [baseline]}
    assert e.ci24_report(n, estimates=estimates)['savings']['saved_runner_seconds'] is None
    estimates['rows'].append(deepcopy(baseline))
    with pytest.raises(ValueError): e.ci24_report(n, estimates=estimates)
    estimates['rows'] = [{**baseline, 'origin_sha256': '0'*64}]
    with pytest.raises(ValueError): e.ci24_report(n, estimates=estimates)


def test_detailed_projection_revoked_on_new_observation(tmp_path):
    from io import StringIO
    from rich.console import Console
    from devtool.lifecycle_live import LifecycleLiveProjection, ci24_display
    from devtool.native_lifecycle_events import LifecycleObservation
    from devtool.core.events.bus import EventBus
    from tests.test_tlo_m33_lifecycle_plan import plan, flags
    n = campaign()
    obs = LifecycleObservation(plan(tmp_path, args=flags(action='lifecycle', approve_apply=True, approve_remote=True)), bus=EventBus())
    view = LifecycleLiveProjection(obs, enabled=True, console=Console(file=StringIO(), width=120, height=40))
    obs.presentation = view
    view.start()
    try:
        with obs, ci24_display(repository=n['repository'], source_sha=n['source_sha'], pr_number=7):
            ci24_presentation.observed(n, receipt=n)
            snapshot = view.data['ci24_observation']
            assert '23 reused' in snapshot['efficiency_summary']
            assert 'unknown' in snapshot['efficiency_savings']
            invalid = {**n, 'ci_verified': False, 'invalidation': CI24ShardInvalidation({2: 'EVIDENCE_EXPIRED'}, [1,*range(3,25)]).plan}
            ci24_presentation.observed(n, receipt=invalid)
            assert snapshot['efficiency_status'] == 'INVALIDATED'
            assert 'EVIDENCE_EXPIRED: 1' in snapshot['efficiency_reasons']
            ci24_presentation.observed(n, run={'id': 77, 'run_attempt': 2, 'workflow_id': 42, 'status': 'in_progress', 'head_sha': n['source_sha'], 'repository': n['repository']})
            assert not any(key.startswith('efficiency_') for key in snapshot)
    finally:
        view.close()


def test_estimates_pin_and_native_pending_exit(tmp_path, monkeypatch, capsys):
    root = tmp_path/'repo'; root.mkdir(); out = tmp_path/'out'; out.mkdir(mode=0o700)
    path = out/'estimates.json'; path.write_text(json.dumps({'schema': e.ESTIMATES, 'rows': []}))
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    assert e._load_estimates(path, digest)['rows'] == []
    n = campaign(); n['ci_verified'] = False
    calls = []
    monkeypatch.setattr(e, '_observe_ci24', lambda *a: calls.append(1) or n)
    args = ['--repo', str(root), '--output', str(out/'report.json'), '--estimates', str(path)]
    assert e.main(args+['--estimates-sha256', '0'*64, 'ci24', '--pr-number', '7']) == 2
    assert not calls and not (out/'report.json').exists()
    assert e.main(args+['--estimates-sha256', digest, 'ci24', '--pr-number', '7']) == 3
    assert len(calls) == 1 and 'PENDING_OR_UNVERIFIED' in capsys.readouterr().out


def test_verified_shard_redistribution():
    n = campaign()
    n['verification']['shard_provenance']['2']['origin']['shard'] = 1
    report = e.ci24_report(n)
    assert report['units'][1]['origin']['shard'] == 1
    assert report['units'][1]['current']['shard'] == 2


from test_qre08_ci24_shard_reuse import setup as shard_setup  # noqa: E402,F401
from test_qre08_ci24_shard_reuse import test_mixed_24_shard_campaign_through_native_receiver as mixed_campaign  # noqa: E402


def test_native_receiver_provenance_projection(shard_setup, tmp_path, monkeypatch):
    actual = q._ci24_evaluate
    reports = []
    def observed(*args, **kwargs):
        result = actual(*args, **kwargs)
        native = {**campaign(), 'repository': shard_setup[3].repo, 'source_sha': shard_setup[2],
                  'tested_source_sha': shard_setup[2], 'verification': result}
        reports.append(e.ci24_report(native))
        return result
    monkeypatch.setattr(q, '_ci24_evaluate', observed)
    mixed_campaign(shard_setup, tmp_path, monkeypatch)
    assert len(reports) == 1
    assert reports[0]['counts']['reused'] == 22 and reports[0]['counts']['executed'] == 2
    assert len(reports[0]['verified_archives']) == 25
