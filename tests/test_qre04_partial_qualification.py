"""QRE04: independent gate receipts, fresh-only decisions and dependency closure.

Use the unchanged QRE03 real Git and provider/ZIP fixtures. The policy mutation
occurs before the fixture's reviewed base commit, never in production readback.
"""
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from devtool import source_reuse as reuse
from test_eor13_source_reuse import commit
import test_qre03_workflow_graph as graph_tests


@pytest.fixture
def make(tmp_path, monkeypatch):
    def factory(*, configure=None, change=None):
        def reviewed_commit(root, message):
            if message == 'reviewed':
                path = root / reuse.POLICY
                policy = json.loads(path.read_text())
                policy['schema_version'] = 3
                for gate in policy['gates']:
                    gate.update(reuse_mode='equivalent', allow_failed_original=False, qualification_needs=[])
                if configure:
                    configure(policy)
                path.write_text(json.dumps(policy))
            return commit(root, message)
        monkeypatch.setattr(graph_tests, 'commit', reviewed_commit)
        return graph_tests.build_repo(tmp_path, monkeypatch, change=change)
    return factory


def by_id(policy):
    return {g['id']: g for g in policy['gates']}


def decisions(observed):
    return {g['gate']: g for g in observed['partial_qualification']['gates']}


def all_runs(f):
    prior = {gid: f.host(gid, 'pull_request') for gid in f.gates}
    target = {gid: f.host(gid, 'push') for gid in f.gates}
    return prior, target


def job(f, name, event='pull_request', workflow=42):
    rid = f.api.ids[workflow, event]
    return next(j for j in f.api.jobs[rid] if j['name'] == name)


def remove_proof(f, gid, event):
    gate = f.gates[gid]
    rid = f.api.ids[gate['workflow_id'], event]
    label = reuse.artifact_name(gate, rid, 1)
    aid = next(k for k, v in f.api.artifacts.items() if v[:2] == (rid, label))
    return aid, f.api.artifacts.pop(aid)


def fail_original(f, *, name='Test integration'):
    rid = f.api.ids[42, 'pull_request']
    f.api.rows[rid]['conclusion'] = 'failure'
    job(f, name)['conclusion'] = 'failure'
    if name == 'Prepare':
        for child in ('Test unit', 'Test integration', 'Consume'):
            job(f, child)['conclusion'] = 'skipped'
    elif name.startswith('Test '):
        job(f, 'Consume')['conclusion'] = 'skipped'
    return rid


def test_reviewed_mixed_reuse_fresh_and_changed_fingerprint(make):
    def configure(p):
        g = by_id(p)
        g['integration']['build_inputs']['git_metadata'] = 'commit'
        g['lint']['reuse_mode'] = 'fresh-only'
    f = make(configure=configure)
    prior, target = all_runs(f)
    assert all(r['schema'] == reuse.PARTIAL_SCHEMA for r in [*prior.values(), *target.values()])
    assert {k: r['mode'] for k, r in target.items()} == {'unit': 'reused', 'integration': 'executed', 'lint': 'executed'}
    assert prior['unit']['build_input_sha256'] == target['unit']['build_input_sha256']
    assert prior['integration']['build_input_sha256'] != target['integration']['build_input_sha256']
    assert f.calls == [(f.tested, k) for k in f.gates] + [(f.target, 'integration'), (f.target, 'lint')]
    result = f.observe()
    assert result['qualified'] and result['partial_qualification']['qualified']
    assert [g['decision'] for g in result['partial_qualification']['gates']] == ['REUSED_VERIFIED', 'FRESH_QUALIFIED', 'FRESH_QUALIFIED']
    assert result['partial_qualification']['fresh_required'] == []
    assert [g['reason'] for g in result['partial_qualification']['gates']] == [
        'VERIFIED_EQUIVALENT_INPUTS', 'CURRENT_CAPSULE_EXECUTED', 'REVIEWED_FRESH_ONLY']
    assert f.observe() == result


def test_fresh_only_does_not_discover_or_revalidate_original(make, monkeypatch):
    f = make(configure=lambda p: by_id(p)['unit'].update(reuse_mode='fresh-only'))
    f.host('unit', 'pull_request')
    def unexpected(*args, **kwargs):
        raise AssertionError('Fresh-only gate tried to discover original run')
    monkeypatch.setattr(reuse, 'verify_original', unexpected)
    receipt = f.host('unit', 'push')
    assert receipt['mode'] == 'executed' and 'original' not in receipt
    assert decisions(f.observe())['unit']['decision'] == 'FRESH_QUALIFIED'


def test_missing_one_original_receipt_executes_only_affected_gate(make):
    f = make()
    for gid in f.gates:
        f.host(gid, 'pull_request')
    remove_proof(f, 'integration', 'pull_request')
    target = {gid: f.host(gid, 'push') for gid in f.gates}
    assert {k: r['mode'] for k, r in target.items()} == {'unit': 'reused', 'integration': 'executed', 'lint': 'reused'}
    assert f.calls[-1] == (f.target, 'integration') and len(f.calls) == 4
    assert f.observe()['qualified']


def test_dependency_failure_preserves_valid_receipts_without_qualification(make):
    def configure(p):
        g = by_id(p)
        g['lint']['qualification_needs'] = ['integration']
        g['unit']['qualification_needs'] = ['lint']
    f = make(configure=configure)
    all_runs(f)
    aid, saved = remove_proof(f, 'integration', 'push')
    observation = f.observe()
    partial = observation['partial_qualification']; rows = decisions(observation)
    assert not observation['qualified'] and not partial['qualified']
    assert partial['fresh_required'] == ['integration']
    assert partial['blocked_by_dependencies'] == ['unit', 'lint']
    assert rows['unit']['decision'] == rows['lint']['decision'] == 'REUSED_VERIFIED'
    assert rows['unit']['blocked_by'] == ['lint'] and rows['lint']['blocked_by'] == ['integration']
    assert not rows['unit']['satisfied'] and not rows['lint']['satisfied']
    f.api.artifacts[aid] = saved
    assert f.observe()['qualified']
    assert len(f.calls) == 3


def test_unrelated_missing_target_receipt_preserves_sibling_evidence(make):
    f = make()
    all_runs(f)
    remove_proof(f, 'integration', 'push')
    observation = f.observe(); rows = decisions(observation)
    assert not observation['qualified']
    assert rows['unit']['satisfied'] and rows['lint']['satisfied']
    assert not rows['integration']['satisfied']
    assert observation['partial_qualification']['fresh_required'] == ['integration']
    assert observation['partial_qualification']['blocked_by_dependencies'] == []


def test_explicit_failed_original_admission_preserves_failure(make):
    f = make(configure=lambda p: [g.update(allow_failed_original=True) for g in p['gates']])
    for gid in f.gates:
        f.host(gid, 'pull_request')
    rid = fail_original(f)
    target = {gid: f.host(gid, 'push') for gid in f.gates}
    assert target['unit']['mode'] == 'reused' and target['integration']['mode'] == 'executed'
    assert target['unit']['original']['workflow_conclusion'] == 'failure'
    assert target['unit']['original']['run_id'] == rid
    assert f.api.rows[rid]['conclusion'] == 'failure'
    observation = f.observe()
    assert observation['qualified'] and observation['gates'][0]['original']['workflow_conclusion'] == 'failure'
    assert observation['gates'][0]['workflow_conclusion'] == 'success'
    assert f.api.rows[rid]['conclusion'] == 'failure'


@pytest.mark.parametrize('fault', ['not-reviewed', 'failed-dependency', 'failed-selected', 'cancelled-run', 'ambiguous-failure',
                                  'unknown-sibling-skip', 'wrong-run-job', 'selected-proof-upload', 'wrong-attempt', 'inconsistent-child'])
def test_failed_original_requires_independent_complete_gate_evidence(make, fault):
    def configure(p):
        by_id(p)['unit']['allow_failed_original'] = fault != 'not-reviewed'
    f = make(configure=configure)
    f.host('unit', 'pull_request')
    rid = fail_original(f, name={'failed-dependency': 'Prepare', 'failed-selected': 'Test unit'}.get(fault, 'Test integration'))
    if fault == 'cancelled-run':
        f.api.rows[rid]['conclusion'] = 'cancelled'
    elif fault == 'ambiguous-failure':
        job(f, 'Test integration')['conclusion'] = job(f, 'Consume')['conclusion'] = 'success'
    elif fault == 'unknown-sibling-skip':
        job(f, 'Parallel')['conclusion'] = 'skipped'
    elif fault == 'wrong-run-job':
        job(f, 'Parallel')['run_id'] = 999
    elif fault == 'selected-proof-upload':
        job(f, 'Test unit')['steps'][1]['conclusion'] = 'failure'
    elif fault == 'wrong-attempt':
        job(f, 'Parallel')['run_attempt'] = 2
    elif fault == 'inconsistent-child':
        job(f, 'Consume')['conclusion'] = 'success'
    assert f.host('unit', 'push')['mode'] == 'executed'
    assert f.calls[-1] == (f.target, 'unit')


def test_unrelated_mandatory_step_failure_does_not_erase_other_gate(make):
    f = make()
    for gid in f.gates:
        f.host(gid, 'pull_request')
    job(f, 'Test integration')['steps'][1]['conclusion'] = 'skipped'
    assert f.host('unit', 'push')['mode'] == 'reused'
    assert f.host('integration', 'push')['mode'] == 'executed'
    assert f.host('lint', 'push')['mode'] == 'reused'
    assert f.observe()['qualified']


@pytest.mark.parametrize('event', ['pull_request', 'push'])
def test_successful_workflow_requires_all_mandatory_transfers(make, event):
    f = make()
    all_runs(f) if event == 'push' else f.host('unit', 'pull_request')
    job(f, 'Consume', event=event)['steps'][0]['conclusion'] = 'skipped'
    if event == 'pull_request':
        assert f.host('unit', 'push')['mode'] == 'executed'
    else:
        observation = f.observe()
        assert not observation['qualified']
        assert observation['partial_qualification']['fresh_required'] == ['unit', 'integration']
        assert decisions(observation)['lint']['satisfied']


def test_execution_dependencies_are_not_just_independent_siblings(make):
    def change(docs):
        # Make the lint gate depend on an auxiliary transfer within its own workflow.
        nested = docs[graph_tests.NESTED]['jobs']
        nested['produce'] = graph_tests.job('Produce', [{'name': 'Send', 'uses': 'actions/upload-artifact@' + graph_tests.PIN,
            'with': {'name': 'dependency', 'path': 'out', 'if-no-files-found': 'error'}}])
        nested['receive'] = graph_tests.job('Receive', [{'name': 'Get', 'uses': 'actions/download-artifact@' + graph_tests.PIN,
            'with': {'name': 'dependency', 'path': 'in'}}], needs='produce')
        nested['lint']['needs'] = 'receive'
    f = make(change=change)
    f.host('lint', 'pull_request')
    job(f, 'Call lint / Nested / Receive', workflow=43)['steps'][0]['conclusion'] = 'skipped'
    assert f.host('lint', 'push')['mode'] == 'executed'


@pytest.mark.parametrize('field,value', [('reuse_mode', 'unconditional'), ('allow_failed_original', 1),
                                         ('qualification_needs', ['unit']), ('qualification_needs', ['missing']),
                                         ('qualification_needs', ['lint', 'lint']), ('qualification_needs', ['lint', 'integration']),
                                         ('qualification_needs', 'lint'), ('qualification_needs', [1])])
def test_invalid_partial_policy_refused(make, field, value):
    with pytest.raises(reuse.GitHubActionsError):
        make(configure=lambda p: by_id(p)['unit'].update({field: value}))


def test_partial_policy_refuses_cycles_and_fresh_only_failure_permission(make):
    def cycle(p):
        g = by_id(p)
        g['unit']['qualification_needs'] = ['lint']
        g['lint']['qualification_needs'] = ['unit']
    with pytest.raises(reuse.GitHubActionsError, match='Cyclic qualification'):
        make(configure=cycle)


def test_fresh_only_cannot_allow_failed_original(make):
    with pytest.raises(reuse.GitHubActionsError):
        make(configure=lambda p: by_id(p)['unit'].update(reuse_mode='fresh-only', allow_failed_original=True))


@pytest.mark.parametrize('field,value', [('reuse_mode', 'fresh-only'), ('allow_failed_original', True),
                                         ('qualification_needs', ['lint']), ('schema', reuse.GRAPH_SCHEMA)])
def test_partial_receipt_tampering_invalidates_only_affected_gate(make, field, value):
    f = make()
    _, target = all_runs(f)
    f.api.put_gate(f.gates['unit'], {**target['unit'], field: value})
    observation = f.observe()
    assert not observation['qualified'] and observation['partial_qualification']['fresh_required'] == ['unit']
    assert decisions(observation)['integration']['satisfied'] and decisions(observation)['lint']['satisfied']


def test_forged_reuse_of_fresh_only_receipt_refused(make):
    f = make(configure=lambda p: by_id(p)['unit'].update(reuse_mode='fresh-only'))
    _, target = all_runs(f)
    forged = {**target['unit'], 'mode': 'reused', 'original': deepcopy(target['integration']['original'])}
    f.api.put_gate(f.gates['unit'], forged)
    assert f.observe()['partial_qualification']['fresh_required'] == ['unit']


def test_failed_target_workflow_never_qualifies_even_with_verified_sibling(make):
    f = make(configure=lambda p: [g.update(allow_failed_original=True) for g in p['gates']])
    all_runs(f)
    rid = f.api.ids[42, 'push']
    f.api.rows[rid]['conclusion'] = 'failure'
    job(f, 'Test integration', event='push')['conclusion'] = 'failure'
    job(f, 'Consume', event='push')['conclusion'] = 'skipped'
    observation = f.observe()
    assert not observation['qualified']
    assert observation['partial_qualification']['fresh_required'] == ['unit', 'integration']
    assert decisions(observation)['lint']['satisfied']


def test_original_conclusion_drift_during_readback_forces_fresh(make, monkeypatch):
    f = make(configure=lambda p: by_id(p)['unit'].update(allow_failed_original=True))
    f.host('unit', 'pull_request')
    rid = fail_original(f)
    get_run = f.api.get_run
    reads = 0
    def changed(slug, run_id):
        nonlocal reads
        row = get_run(slug, run_id)
        if run_id == rid:
            reads += 1
            if reads > 1:
                row['conclusion'] = 'success'
        return row
    monkeypatch.setattr(f.api, 'get_run', changed)
    assert f.host('unit', 'push')['mode'] == 'executed'


def test_native_postmerge_keeps_exact_push_and_partial_receipts_separate(make, monkeypatch):
    from devtool import delivery_pr_merge, delivery_postmerge_policy
    f = make()
    all_runs(f)
    required = f.push_policy['required']
    monkeypatch.setattr(delivery_pr_merge, 'load_policy', lambda *a, **k: SimpleNamespace(workflow_ids=required))
    monkeypatch.setattr(delivery_postmerge_policy, 'load_push_policy', lambda *a, **k: {'required': required})
    def observe():
        return delivery_pr_merge._postmerge(f.api, f.binding, f.proof, f.root)
    result = observe()
    assert result['push_workflows_verified'] and result['postmerge_policy_qualified']
    remove_proof(f, 'integration', 'push')
    result = observe()
    assert result['push_workflows_verified'] and not result['postmerge_policy_qualified']
    assert result['source_reuse']['partial_qualification']['fresh_required'] == ['integration']
    assert decisions(result['source_reuse'])['unit']['satisfied']
    f.api.rows[f.api.ids[42, 'push']]['conclusion'] = 'failure'
    result = observe()
    assert not result['push_workflows_verified'] and not result['postmerge_policy_qualified']
    assert decisions(result['source_reuse'])['lint']['satisfied']


def test_cli_preserves_historical_lines_and_distinguishes_blocked_evidence(make, capsys):
    from devtool.delivery_cli import _print_source_qualification
    f = make(configure=lambda p: by_id(p)['lint'].update(qualification_needs=['integration']))
    all_runs(f)
    remove_proof(f, 'integration', 'push')
    observed = f.observe()
    _print_source_qualification(observed)
    output = capsys.readouterr().out
    assert 'Source gate unit: INPUT_EQUIVALENT_REUSED' in output
    assert 'REUSED_VERIFIED · SATISFIED' in output
    assert 'Source gate lint: INPUT_EQUIVALENT_REUSED' in output
    assert 'REUSED_VERIFIED · NOT SATISFIED' in output
    assert 'Qualification prerequisites pending: integration' in output
    _print_source_qualification({'gates': [{'gate': 'historical', 'state': 'TREE_EQUIVALENT_REUSED'}]})
    assert capsys.readouterr().out == 'Source gate historical: TREE_EQUIVALENT_REUSED\n'
