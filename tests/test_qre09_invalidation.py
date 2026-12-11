"""QRE09: typed rejection at real native boundaries and minimal fallback."""
from copy import deepcopy

import pytest

from devtool import source_reuse as reuse, ci24_shard_reuse as shards
from devtool import ci24_receiver as receiver, qualification_workflows as workflows
from devtool.github_actions import GitHubActionsError, GitHubResourceUnavailable
from test_eor13_source_reuse import fixture  # noqa: F401
from test_qre04_partial_qualification import make, by_id, remove_proof  # noqa: F401
from tests.test_qre08_ci24_shard_reuse import setup  # noqa: F401
from tests.test_ci24_receiver import archive_bytes, xml


@pytest.mark.parametrize('fault,reason', [
    ('missing', 'EVIDENCE_MISSING'), ('expired', 'EVIDENCE_EXPIRED'),
    ('deadline', 'EVIDENCE_EXPIRED'), ('ambiguous', 'EVIDENCE_AMBIGUOUS'),
    ('digest', 'EVIDENCE_CORRUPT'), ('provider', 'PROVIDER_UNAVAILABLE'),
    ('metadata-race', 'EVIDENCE_CHANGED'), ('identity', 'IDENTITY_CHANGED'),
])
def test_source_candidate_fallback_explained(fixture, monkeypatch, fault, reason):
    f = fixture
    f.host('pull_request')
    diagnostics = {}
    hosted = reuse.hosted
    monkeypatch.setattr(reuse, 'hosted', lambda *a, **kw: hosted(*a, **kw, diagnostics=diagnostics))
    if fault == 'missing':
        f.api.records.clear()
    elif fault == 'ambiguous':
        f.api.extra_artifact = True
    elif fault == 'digest':
        f.api.bad_digest = True
    elif fault == 'identity':
        f.api.rows[101]['head_repository']['id'] = 101
    elif fault == 'provider':
        monkeypatch.setattr(f.api, 'commit_pull_requests', lambda *a: (_ for _ in ()).throw(GitHubResourceUnavailable('PRIVATE TOKEN')))
    else:
        original = f.api.get_artifact
        reads = []
        def get_artifact(slug, rid):
            result = original(slug, rid)
            if rid == 101:
                reads.append(rid)
                if fault == 'expired':
                    result['expired'] = True
                elif fault == 'deadline':
                    result['expires_at'] = '2000-01-01T00:00:00Z'
                elif len(reads) > 1:
                    result['created_at'] = '2000-01-01T00:00:00Z'
            return result
        monkeypatch.setattr(f.api, 'get_artifact', get_artifact)
    row = f.host('push')
    assert row['mode'] == 'executed' and 'original' not in row
    assert 'invalidation' not in row  # historical proof unchanged
    assert f.calls == [f.tested, f.target]
    assert diagnostics == {'schema': reuse.INVALIDATION_SCHEMA, 'gate': 'source',
                           'decision': 'FRESH_QUALIFIED', 'reason': reason, 'dispatch_authorized': False}
    assert 'PRIVATE TOKEN' not in str(diagnostics)


def test_readback_transitive_root_and_independent_recovery(make):
    def configure(policy):
        gates = by_id(policy)
        gates['unit']['qualification_needs'] = ['lint']
        gates['lint']['qualification_needs'] = ['integration']
    f = make(configure=configure)
    for event in ('pull_request', 'push'):
        for gid in f.gates:
            f.host(gid, event)
    aid, proof = remove_proof(f, 'integration', 'pull_request')
    outcome = f.observe(); plan = outcome['invalidation']
    rows = {row['gate']: row for row in plan['gates']}
    assert outcome['qualified'] is False and plan['dispatch_authorized'] is False
    assert plan['fresh_required'] == ['integration']
    assert plan['workflows'] == [{'workflow_id': f.gates['integration']['workflow_id'], 'affected_gates': ['integration']}]
    assert rows['integration']['reason'] == 'EVIDENCE_MISSING'
    for gid in ('unit', 'lint'):
        assert rows[gid]['decision'] == 'PRESERVE_VERIFIED'
        assert rows[gid]['blocked_by_root'] == ['integration'] and not rows[gid]['satisfied']
    assert all('original' not in row for row in outcome['gates'] if row['gate'] == 'integration')
    # Recover the exact original bytes without repeating the unaffected gates.
    f.api.artifacts[aid] = proof
    assert f.observe()['qualified'] and not f.observe()['invalidation']['fresh_required']
    assert len(f.calls) == 3


def test_missing_exact_target_is_not_dispatch_authority(fixture):
    f = fixture
    f.host('push')
    f.evidence['runs'].clear()
    outcome = f.observe()
    assert not outcome['qualified']
    assert outcome['invalidation']['gates'][0]['reason'] == 'TARGET_EVIDENCE_MISSING'
    assert not outcome['invalidation']['dispatch_authorized']


@pytest.mark.parametrize('fault', ['missing','duplicate','cycle','unknown','foreign-workflow','foreign-state','untrusted-reason'])
def test_invalidation_projection_rejects_incomplete_or_unreviewed_inputs(fault):
    p = {'gates': [{'id': 'a', 'workflow_id': 1, 'qualification_needs': []},
                   {'id': 'b', 'workflow_id': 2, 'qualification_needs': ['a']}]}
    rows = [{'gate':'a','workflow_id':1,'state':'FRESH_VALIDATION_REQUIRED','invalidation':'EVIDENCE_MISSING'},
            {'gate':'b','workflow_id':2,'state':'INPUT_EQUIVALENT_REUSED'}]
    if fault == 'missing': rows.pop()
    elif fault == 'duplicate': rows[1] = rows[0].copy()
    elif fault == 'cycle': p['gates'][0]['qualification_needs'] = ['b']
    elif fault == 'unknown': p['gates'][0]['qualification_needs'] = ['missing']
    elif fault == 'foreign-workflow': rows[1]['workflow_id'] = 1
    elif fault == 'foreign-state': rows[1]['state'] = 'PASS'
    else: rows[0]['invalidation'] = 'secret provider message'
    with pytest.raises(GitHubActionsError):
        reuse.invalidation_plan(p, rows)


def test_unknown_exception_prose_is_not_a_reason():
    assert reuse.invalidation_reason(GitHubActionsError('EVIDENCE_EXPIRED secret')) == 'EVIDENCE_UNVERIFIABLE'
    with pytest.raises(ValueError):
        reuse.ReuseInvalidation('arbitrary provider text', 'private')


def test_ci24_candidate_expiry_forces_one_fresh_shard(setup, tmp_path, monkeypatch):
    root, _, _, api, _, profile, identity, _, catalog, *_ = setup
    catalog[2]['expires_at'] = '2000-01-01T00:00:00Z'
    calls = []
    def fresh(root, source, fingerprint, group, selected, row):
        calls.append(group)
        return {'unit-1.xml': xml(next(iter(group.values())))}
    monkeypatch.setattr(shards, 'fresh', fresh)
    affected = shards.produce(root, api, profile, identity, 3, tmp_path/'qre09-affected', [70])
    unaffected = shards.produce(root, api, profile, identity, 4, tmp_path/'qre09-unaffected', [70])
    assert affected['decision'] == 'FRESH_QUALIFIED' and affected['receipt']['origin'] is None
    assert affected['invalidation']['candidates'] == [{'run_id':70,'reason':'EVIDENCE_EXPIRED'}]
    assert unaffected['decision'] == 'REUSED_VERIFIED' and unaffected['invalidation']['candidates'] == []
    assert len(calls) == 1


def test_ci24_complete_inventory_reconciles_multiple_bad_shards(setup, tmp_path):
    root, _, target, api, _, profile, identity, record, *_ = setup
    archives = {}
    for n in range(1, 25):
        fingerprint, group, _, _ = shards.inputs(root, target, profile, n)
        files = {f'unit-{i+1}.xml': xml(group[unit]) for i, unit in enumerate(sorted(group))}
        row = shards._receipt(files, identity, group, n, fingerprint, None)
        if n in (2, 4): row['fingerprint'] = '0'*64
        files['receipt.json'] = receiver.canonical(row)
        path = tmp_path/f'qre09-campaign-{n}.zip'
        path.write_bytes(archive_bytes(files))
        archives[profile.shard_name(n, identity['run_id'], identity['run_attempt'])] = path
    path = tmp_path/'qre09-summary.zip'
    path.write_bytes(archive_bytes({'summary.json':b'{}'}))
    archives[profile.summary_name(identity['run_id'], identity['run_attempt'])] = path
    with pytest.raises(shards.CI24ShardInvalidation) as error:
        receiver.verify(root, target, profile, identity, archives, client=api)
    plan = error.value.plan
    assert plan['fresh_required'] == [2,4] and plan['aggregate_blocked'] and not plan['qualified']
    assert plan['failures'] == [{'shard':2,'reason':'EVIDENCE_CORRUPT'},{'shard':4,'reason':'EVIDENCE_CORRUPT'}]
    assert plan['independently_verified'] == [i for i in range(1,25) if i not in (2,4)]
    assert workflows._ci24_failure_code(error.value) == 'CI24_SHARD_REUSE_INVALIDATED'
    # Retained historic PASS is not a current PASS after failed revalidation.
    saved = {**record, 'state':'PASS_CI24_VERIFIED', 'last_observation': {'status':'FAILED','invalidation':plan, 'error_code':'CI24_SHARD_REUSE_INVALIDATED', 'run_id':record['run_id']}}
    public = workflows._public_ci(saved)
    assert not public['ci_verified'] and not public['tree_verified'] and public['invalidation'] == plan
    altered = deepcopy(plan); altered['dispatch_authorized'] = True
    saved['last_observation']['invalidation'] = altered
    assert 'invalidation' not in workflows._public_ci(saved)


@pytest.mark.parametrize('raw,reason', [
    ({'expired': True}, 'EVIDENCE_EXPIRED'),
    ({'expired': False, 'expires_at': '2000-01-01T00:00:00Z'}, 'EVIDENCE_EXPIRED'),
    ({'expired': False, 'expires_at': 'bad'}, 'EVIDENCE_UNVERIFIABLE'),
    ({'expired': False, 'expires_at': '2099-01-01T00:00:00'}, 'EVIDENCE_UNVERIFIABLE'),
    ({}, 'EVIDENCE_UNVERIFIABLE'),
])
def test_expiry_is_independently_checked(raw, reason):
    with pytest.raises(reuse.ReuseInvalidation) as error:
        reuse.check_artifact_deadline(raw)
    assert error.value.reason == reason


def test_ci24_failure_receipt_persists_plan_without_redispatch(tmp_path, monkeypatch):
    from tests.test_qualification_workflows import fixture_source, start, fake_artifacts, SHA, SLUG
    root = fixture_source(tmp_path, monkeypatch)
    api, _, requests = start(root, monkeypatch)
    fake_artifacts(monkeypatch, tmp_path)
    before = workflows.ci24_resume(root, client=api, slug=SLUG)
    assert before['ci_verified']
    error = shards.CI24ShardInvalidation({3: 'EVIDENCE_EXPIRED'}, [n for n in range(1, 25) if n != 3])
    actual = workflows._ci24_evaluate
    def reject(*a, **kw):
        raise error
    monkeypatch.setattr(workflows, '_ci24_evaluate', reject)
    with pytest.raises(shards.CI24ShardInvalidation):
        workflows.ci24_resume(root, client=api, slug=SLUG)
    saved = workflows._load(root, SHA, 'ci24')
    latest = saved['last_observation']
    assert saved['verification'] == before['verification']
    assert latest['invalidation'] == error.plan and latest['status'] == 'FAILED'
    assert not workflows._public_ci(saved)['ci_verified']
    assert workflows.qualify_status(root)['ci24_last_observation']['invalidation'] == error.plan
    assert saved['run_id'] == before['run_id'] and requests == [1]
    monkeypatch.setattr(workflows, '_ci24_evaluate', actual)
    after = workflows.ci24_resume(root, client=api, slug=SLUG)
    assert after['ci_verified'] and 'invalidation' not in after and requests == [1]
