"""Native impact planning over exact Git/provider evidence."""
from copy import deepcopy

import pytest

from devtool import qualification_impact as impact
from devtool import source_reuse as s
from test_eor13_source_reuse import BRANCH, SLUG
from test_qre26_historical_source_reuse import build_history, hosted, make  # noqa: F401


def open_pr(f):
    f.api.branch = f.base
    f.api.pr_catalog[7].update(state='open', merged=False, merge_commit_sha=f.tested)
    f.api.pr_catalog[7]['base']['sha'] = f.base
    return f


def plan(f):
    return impact.plan(f.root, f.api, SLUG, 99, BRANCH, f.tested, pr_number=7)


def assert_not_authority(report):
    assert not report['qualified'] and not report['skip_authorized'] and not report['dispatch_authorized']
    assert report['plan_sha256'] == s.graph_hash({k: v for k, v in report.items() if k != 'plan_sha256'})


def test_unchanged_inputs_reuse_before_run_exists(make):
    f = open_pr(build_history(make()))
    row = f.api.rows.pop(101)
    result = plan(f)
    assert_not_authority(result)
    assert result['state'] == 'PLANNED', result
    assert result['source_impact'] == 'OUTSIDE_REVIEWED_GATE_INPUTS'
    gate = result['gates'][0]
    assert gate['impact'] == 'UNCHANGED' and gate['decision'] == 'REUSE', gate
    assert gate['origin']['run_id'] == 90 and not f.calls
    f.api.rows[101] = row
    f.api.records[90].write_bytes(b'corrupt')
    pr = hosted(f, f.tested, 101, 'pull_request', base=f.base, head=f.head)
    assert pr['mode'] == 'executed'


@pytest.mark.parametrize('fault,reason', [('inputs', 'INPUTS_CHANGED'), ('failure', 'EXECUTION_NOT_SUCCESSFUL'),
                                         ('missing', 'EVIDENCE_MISSING'), ('self-review', 'POLICY_CHANGED')])
def test_fresh_fallback(make, fault, reason):
    f = open_pr(build_history(make(), root_input_change=fault == 'inputs',
                              candidate_change='self-review' if fault == 'self-review' else None))
    f.api.rows.pop(101)
    if fault == 'failure':
        f.api.rows[92]['conclusion'] = 'failure'
    if fault == 'missing':
        f.api.records.pop(90)
    result = plan(f); assert_not_authority(result)
    assert result['state'] == 'PLANNED', result
    gate = result['gates'][0]
    assert gate['decision'] == 'EXECUTE' and gate['reason'] == reason, gate
    assert gate['origin'] is None and not f.calls
    if fault == 'inputs':
        assert gate['impact'] == 'CHANGED'


@pytest.mark.parametrize('status,conclusion,decision', [('queued', None, 'OBSERVE'), ('in_progress', None, 'OBSERVE'),
    ('completed', 'success', 'EXECUTE'), ('completed', 'failure', 'EXECUTE'), ('completed', 'cancelled', 'EXECUTE')])
def test_current_run_takes_precedence(make, status, conclusion, decision):
    f = open_pr(build_history(make()))
    f.api.rows[101].update(status=status, conclusion=conclusion)
    result = plan(f); assert_not_authority(result)
    assert result['gates'][0]['decision'] == decision
    assert result['gates'][0]['origin'] is None and not f.calls


def test_provider_race_invalidates_plan(make, monkeypatch):
    f = open_pr(build_history(make()))
    row = f.api.rows.pop(101)
    original = s.reuse_candidate
    def appear(*args, **kwargs):
        result = original(*args, **kwargs)
        f.api.rows[101] = row
        return result
    monkeypatch.setattr(s, 'reuse_candidate', appear)
    result = plan(f); assert_not_authority(result)
    assert result['gates'][0]['decision'] == 'EXECUTE'
    assert result['gates'][0]['reason'] == 'EVIDENCE_CHANGED' and result['gates'][0]['origin'] is None


def test_moved_base_refuses_entire_plan(make):
    f = open_pr(build_history(make())); f.api.branch = f.anchor
    result = plan(f); assert_not_authority(result)
    assert result['state'] == 'REFUSED' and not result['gates']


def test_direct_push_plan(make):
    f = build_history(make()); f.api.branch = f.head
    result = impact.plan(f.root, f.api, SLUG, 99, BRANCH, f.head)
    assert_not_authority(result)
    assert result['gates'][0]['decision'] == 'REUSE', result


def test_dependency_closure_keeps_independent_reuse():
    p = {'gates': [{'id': 'a', 'workflow_id': 1}, {'id': 'b', 'workflow_id': 2, 'qualification_needs': ['a']},
                   {'id': 'c', 'workflow_id': 3, 'qualification_needs': ['b']}]}
    rows = [{'gate': 'a', 'decision': 'EXECUTE'}, {'gate': 'b', 'decision': 'REUSE'}, {'gate': 'c', 'decision': 'OBSERVE'}]
    actual = impact.dependency_projection(p, deepcopy(rows))
    assert actual[1]['decision'] == 'REUSE' and actual[1]['fresh_prerequisites'] == ['a']
    assert actual[2]['pending_prerequisites'] == ['a', 'b'] and actual[2]['fresh_prerequisites'] == ['a']
    with pytest.raises(s.GitHubActionsError):
        impact.dependency_projection(p, rows[:-1])
    verified = deepcopy(rows)
    verified[0].update(decision='OBSERVE', current_evidence={'mode': 'executed'})
    observed = impact.dependency_projection(p, verified)
    assert observed[1]['pending_prerequisites'] == []
    assert observed[2]['pending_prerequisites'] == ['b']


@pytest.mark.parametrize('reused', [True, False])
def test_completed_current_receipt_is_independently_verified(make, reused):
    f = open_pr(build_history(make(), root_input_change=not reused))
    receipt = hosted(f, f.tested, 101, 'pull_request', base=f.base, head=f.head)
    assert (receipt['mode'] == 'reused') == reused
    result = plan(f); assert_not_authority(result)
    gate = result['gates'][0]
    assert gate['decision'] == 'OBSERVE' and gate['reason'] == 'CURRENT_EVIDENCE_VERIFIED', gate
    assert gate['current_evidence']['mode'] == receipt['mode']
    f.api.records[101].write_bytes(b'bad proof')
    gate = plan(f)['gates'][0]
    assert gate['decision'] == 'EXECUTE' and gate['current_evidence'] is None


def test_provider_commit_parent_mismatch_refuses_without_reading_gate_results(make):
    f = open_pr(build_history(make()))
    # A provider parent claim cannot replace the actual local Git object.
    f.api.commit_overrides[f.tested] = {'sha': f.tested, 'tree': {'sha': f.tree}, 'parents': [{'sha': f.head}]}
    result = plan(f)
    assert result['state'] == 'REFUSED' and result['gates'] == []


def test_real_graph_and_dependency_roster(tmp_path, monkeypatch):
    from test_qre03_workflow_graph import build_repo
    from test_eor13_source_reuse import git
    f = build_repo(tmp_path, monkeypatch)
    original = f.api._get

    def provider(path):
        if '/git/commits/' in path:
            sha = path.rsplit('/', 1)[-1]
            return {'sha': sha, 'tree': {'sha': git(f.root, 'rev-parse', sha + '^{tree}')},
                    'parents': [{'sha': p} for p in git(f.root, 'show', '-s', '--format=%P', sha).split()]}
        return original(path)

    monkeypatch.setattr(f.api, '_get', provider)
    for gid in f.gates:
        f.host(gid, 'pull_request')
        f.host(gid, 'push')
    before = list(f.calls)
    result = impact.plan(f.root, f.api, SLUG, 99, BRANCH, f.target)
    assert_not_authority(result)
    assert result['state'] == 'PLANNED', result
    assert set(result['observe']) == set(f.gates), result
    rows = {row['gate']: row for row in result['gates']}
    assert rows['unit']['execution_prerequisites'] == ['prepare']
    assert all(row['current_evidence']['mode'] == 'reused' for row in rows.values())
    assert f.calls == before
    # Change one gate's actual retained receipt; unaffected gate evidence survives.
    victim = rows['integration']['current_evidence']['artifact_id']
    f.api.artifacts[victim][2].write_bytes(b'bad archive')
    result = impact.plan(f.root, f.api, SLUG, 99, BRANCH, f.target)
    assert result['fresh_required'] == ['integration'], result
    assert set(result['observe']) == {'unit', 'lint'}
    assert f.calls == before


def test_cli_missing_token_refuses(monkeypatch, capsys, tmp_path):
    import json
    monkeypatch.delenv('GH_TOKEN', raising=False)
    assert impact.main(['--repo', str(tmp_path), '--repository', SLUG, '--repository-id', '99',
                        '--branch', BRANCH, '--source', 'a' * 40]) == 1
    assert json.loads(capsys.readouterr().out)['state'] == 'REFUSED'


def test_selective_local_and_hosted_identity_binding(make):
    from devtool import qualification_selective_invalidation as combined
    f = open_pr(build_history(make()))
    f.api.rows.pop(101)
    gates=[{'id':'source','paths':['src'],'requires':[],'resources':[],'profile':'native'}]
    binding={'repository':SLUG,'repository_id':99,'branch':BRANCH,'source':f.tested,'pr_number':7}
    result=combined.plan(f.root,f.base,f.tested,gates,gates,provider=f.api,hosted_binding=binding)
    assert result['hosted_plan']['reuse_candidates']==['source']
    assert result['local_gates'][0]['decision']=='EXECUTE'
    assert not result['local_gates'][0]['qualification_credit'] and not result['skip_authorized']
    from devtool import qualification_effective_inputs as e
    with pytest.raises(e.InputRefusal,match='HOSTED_SOURCE_MISMATCH'):
        combined.plan(f.root,f.base,f.tested,gates,gates,provider=f.api,hosted_binding={**binding,'source':f.head})
