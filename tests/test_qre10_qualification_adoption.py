"""Actual Git, workflow compiler and receipt paths; provider/capsule fixtures."""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from devtool import qualification_adoption as a, source_reuse as s
from test_eor13_source_reuse import commit, git, BRANCH, SLUG, WF
import test_qre03_workflow_graph as graphs


@pytest.fixture
def adoption(tmp_path, monkeypatch):
    def factory(*, changed_inputs=False, config=None, artifact=False):
        def build(*, configure=None, change=None):
            def reviewed_commit(root, message):
                if message == 'reviewed':
                    p = root/s.POLICY
                    row = json.loads(p.read_text())
                    row['schema_version'] = 3
                    for gate in row['gates']:
                        gate.update(reuse_mode='fresh-only', allow_failed_original=False, qualification_needs=[])
                        if changed_inputs and gate['id'] == 'integration':
                            gate['build_inputs']['git_metadata'] = 'commit'
                    if config:
                        config(row)
                    if configure:
                        configure(row)
                    p.write_text(json.dumps(row))
                    workflows = [{'name': 'Source CI', 'workflow_id': 42}, {'name': 'Lint CI', 'workflow_id': 43}]
                    pr = {'schema_version': 1, 'repository': SLUG, 'base_branch': BRANCH, 'event': 'pull_request',
                          'required_workflows': workflows, 'release_qualification': 'separate'}
                    (root/a.PR_POLICY).write_text(json.dumps(pr))
                    (root/a.PUSH_POLICY).write_text(json.dumps({**pr, 'event': 'push', 'excluded_pr_workflows': []}))
                return commit(root, message)
            monkeypatch.setattr(graphs, 'commit', reviewed_commit)
            return graphs.build_repo(tmp_path, monkeypatch, change=change)
        if artifact:
            from test_qre06_artifact_reuse import configured
            f = configured(build, monkeypatch)
        else:
            f = build()
        # Native provider read-only interface; original fixture stores catalog as a dictionary.
        class Catalog(dict):
            def __call__(self, repository):
                assert repository == SLUG
                return deepcopy(list(self.values()))
        f.api.workflows = Catalog(f.api.workflows)
        get = f.api._get
        f.classic = {'enabled': False, 'required_status_checks': {'enforcement_level': 'off', 'contexts': [], 'checks': []}}
        f.rules = []
        def provider_get(path):
            if path.endswith('/branches/main'):
                return {'name': BRANCH, 'commit': {'sha': f.api.branch}, 'protected': bool(f.rules or f.classic['enabled']), 'protection': deepcopy(f.classic)}
            if '/rulesets/' in path:
                return {'id': int(path.rsplit('/',1)[1]), 'enforcement': 'active', 'bypass_actors': [],
                        'rules': [{'type': rule['type'], 'parameters': rule.get('parameters')} for rule in f.rules], 'conditions': {}}
            return get(path)
        f.api._get = provider_get
        def read_rules(client, method, path):
            assert client is f.api and method == 'GET' and path.endswith('/rules/branches/main')
            return deepcopy(f.rules)
        monkeypatch.setattr(a, 'request_json', read_rules)
        f.args = (f.root, f.api, SLUG, 99, BRANCH, f.target)
        f.review = {'gates': [{k: deepcopy(g[k]) for k in a.REVIEW_FIELDS | ({'artifact_outputs'} if 'artifact_outputs' in g else set())} for g in f.policy['gates']],
                    'reusable_workflows': [graphs.CHILD, graphs.NESTED]}
        return f
    return factory


def fresh(f):
    for gid in f.gates:
        assert f.host(gid, 'pull_request')['mode'] == 'executed'
        assert f.host(gid, 'push')['mode'] == 'executed'
    git(f.root, 'checkout', '--detach', f.head)


def test_candidate_audit_native_graph_and_no_activation(adoption):
    f = adoption()
    git(f.root, 'checkout', '--detach', f.target)
    pre = git(f.root, 'rev-parse', 'HEAD')
    observed = a.audit(*f.args)
    assert observed['required_push'] == {'Source CI': 42, 'Lint CI': 43}
    assert observed['required_pr'] == observed['required_push']
    rows = {x['path']: x for x in observed['workflow_inventory']}
    assert rows[WF]['state'] == 'CANDIDATE_REVIEW_REQUIRED'
    assert rows[graphs.CHILD]['state'] == 'REUSABLE_WORKFLOW_REVIEW_REQUIRED'
    assert any(j['state'] == 'NATIVE_CAPSULE_REVIEW_REQUIRED' for j in rows[WF]['jobs'])
    result = a.candidate(*f.args, f.review)
    assert result['qualification_granted'] is False and result['mutation_authorized'] is False
    assert all(g['reuse_mode'] == 'fresh-only' for g in result['policy']['gates'])
    assert result['policy_sha256'] == s.digest(a.encode(result['policy']))
    assert git(f.root, 'rev-parse', 'HEAD') == pre and not git(f.root, 'status', '--porcelain')
    assert s.digest(s.blob(f.root, f.target, s.POLICY)) == result['existing_policy_sha256']


@pytest.mark.parametrize('fault', ['unknown-workflow','missing-gate','wrong-job','missing-input','missing-reusable', 'untrusted-env','duplicate-gate','remove-dependency'])
def test_candidate_refuses_unreviewed_changes(adoption, fault):
    def configure(policy):
        policy['gates'][1]['qualification_needs'] = ['unit']
    f = adoption(config=configure)
    git(f.root, 'checkout', '--detach', f.target)
    row = f.review['gates'][0]
    if fault == 'unknown-workflow': row['workflow_path'] = '.github/workflows/sign.yml'
    elif fault == 'missing-gate': f.review['gates'].pop()
    elif fault == 'wrong-job': row['job'] = 'not reviewed'
    elif fault == 'missing-input': row['build_inputs']['source_paths'] = ['absent'] ; row['build_inputs']['file_roles'] = {}
    elif fault == 'missing-reusable': f.review['reusable_workflows'].pop()
    elif fault == 'untrusted-env': row['build_inputs']['environment']['GH_TOKEN'] = 'not allowed'
    elif fault == 'duplicate-gate': f.review['gates'].append(deepcopy(row))
    elif fault == 'remove-dependency': f.review['gates'][1]['qualification_needs'] = []
    with pytest.raises(s.ERRORS):
        a.candidate(*f.args, f.review)
    assert not git(f.root, 'status', '--porcelain')


def test_shadow_fresh_match_and_activation_candidate(adoption):
    f = adoption(changed_inputs=True)
    fresh(f)
    report = a.shadow(*f.args, 7)
    assert report['fresh_qualification_verified'] is True and report['reuse_activated'] is False
    assert {x['gate']: x['state'] for x in report['gates']} == {'unit':'SHADOW_MATCH','integration':'FRESH_REQUIRED','lint':'SHADOW_MATCH'}
    digest = s.digest(a.encode(report))
    result = a.activation_candidate(*f.args, 7, ['unit','lint'], expected_shadow=digest)
    assert {g['id']: g['reuse_mode'] for g in result['policy']['gates']} == {'unit':'equivalent','integration':'fresh-only','lint':'equivalent'}
    assert result['reuse_activated'] is False and result['qualification_granted'] is False
    assert s.digest(result['rollback_policy_json'].encode()) == result['rollback_sha256']
    assert all(g['reuse_mode'] == 'fresh-only' for g in result['rollback_policy']['gates'])
    with pytest.raises(s.ERRORS):
        a.activation_candidate(*f.args, 7, ['integration'], expected_shadow=digest)
    assert not git(f.root, 'status', '--porcelain')


def test_shadow_refuses_failed_target(adoption):
    f = adoption()
    fresh(f)
    f.api.rows[f.api.ids[42,'push']]['conclusion'] = 'failure'
    with pytest.raises(s.ERRORS):
        a.shadow(*f.args, 7)


def test_shadow_missing_original_preserves_fresh_verdict(adoption):
    f = adoption()
    fresh(f)
    run = f.api.ids[42,'pull_request']
    name = s.artifact_name(f.gates['unit'],run,1)
    aid = next(i for i, row in f.api.artifacts.items() if row[:2] == (run,name))
    del f.api.artifacts[aid]
    result = a.shadow(*f.args, 7)
    assert result['fresh_qualification_verified']
    assert result['gates'][0]['state'] == 'FRESH_REQUIRED'
    assert result['gates'][0]['reason'] == 'EVIDENCE_MISSING'
    assert result['gates'][1]['state'] == 'SHADOW_MATCH'


@pytest.mark.parametrize('fault', ['dirty','wrong-branch','bad-repository','missing-protection','drift'])
def test_audit_refuses_unsafe_identity(adoption, fault, monkeypatch):
    f = adoption()
    git(f.root, 'checkout', '--detach', f.target)
    args = list(f.args)
    if fault == 'dirty': (f.root/'README.md').write_text('modified')
    elif fault == 'wrong-branch': f.api.branch = f.base
    elif fault == 'bad-repository': args[3] = 100
    elif fault == 'missing-protection': f.classic = {}
    else:
        read = a.request_json
        calls = []
        def drift(*args):
            calls.append(1)
            if len(calls) == 2:
                f.rules.append({'type':'deletion','ruleset_id':1})
            return read(*args)
        monkeypatch.setattr(a, 'request_json', drift)
    with pytest.raises(s.ERRORS):
        a.audit(*args)


def test_protection_hash_includes_ruleset_conditions_and_bypass(adoption):
    f = adoption()
    f.rules.append({'type':'deletion','ruleset_id':1})
    original = a.protection(f.api, SLUG, BRANCH, f.target)
    get = f.api._get
    def changed(path):
        row = get(path)
        if '/rulesets/' in path:
            row['bypass_actors'] = [{'actor_id':1, 'actor_type':'Team', 'bypass_mode':'always'}]
        return row
    f.api._get = changed
    assert original != a.protection(f.api, SLUG, BRANCH, f.target)


def test_fresh_only_executor_still_refuses_original(adoption):
    f = adoption()
    with pytest.raises(s.ERRORS):
        s.verify_original(f.api, f.policy, f.gates['unit'], {}, f.gates['unit']['image_id'])


def test_review_file_and_cli_refusal(tmp_path, monkeypatch, capsys):
    p = tmp_path/'review.json'
    p.write_text('{"gates":[],"gates":[]}')
    with pytest.raises(s.ERRORS):
        a.review_file(p)
    alias = tmp_path/'symlink.json'; alias.symlink_to(p)
    with pytest.raises(s.ERRORS):
        a.review_file(alias)
    monkeypatch.setattr(a, 'resolve_token', lambda: 'private-token')
    monkeypatch.setattr(a, 'GitHubActionsClient', lambda token: None)
    assert a.main(['candidate','--repo',SLUG,'--repository-id','99','--branch',BRANCH,'--source','a'*40]) == 1
    assert 'private-token' not in capsys.readouterr().out


@pytest.mark.parametrize('removed', [a.PR_POLICY, a.PUSH_POLICY])
def test_audit_missing_policies_is_discovery_not_enrollment(adoption, removed):
    f = adoption()
    git(f.root, 'checkout', '--detach', f.target)
    (f.root/removed).unlink()
    source = commit(f.root, 'policy absent')
    f.api.branch = source
    f.api.register(source)
    params = (*f.args[:-1], source)
    observed = a.audit(*params)
    assert observed['policy_inventory_ready'] is False
    assert observed['qualification_granted'] is False
    assert any(row['state'] == 'POLICY_REVIEW_REQUIRED' for row in observed['workflow_inventory'])
    with pytest.raises(s.ERRORS):
        a.candidate(*params, f.review)


def test_candidate_initial_enrollment_without_existing_policy(adoption):
    f = adoption()
    git(f.root, 'checkout', '--detach', f.target)
    (f.root/s.POLICY).unlink()
    source = commit(f.root, 'new enrollment review')
    f.api.branch = source
    f.api.register(source)
    result = a.candidate(*f.args[:-1], source, f.review)
    assert result['existing_policy_sha256'] is None
    assert s.load_policy(f.root, source, source, SLUG, 99, BRANCH) is None
    # Candidate bytes alone are not an enrollment. Even after committing the
    # candidate, the original base cannot admit it until separately reviewed.
    (f.root/s.POLICY).write_bytes(a.encode(result['policy']))
    proposed = commit(f.root, 'proposed policy')
    with pytest.raises(s.ERRORS):
        s.load_policy(f.root, source, proposed, SLUG, 99, BRANCH)
    assert s.load_policy(f.root, proposed, proposed, SLUG, 99, BRANCH) is not None


def test_rollback_without_original_evidence_and_idempotent(adoption):
    def configure(policy):
        policy['gates'][0].update(reuse_mode='equivalent', allow_failed_original=True)
        policy['gates'][1]['qualification_needs'] = ['unit']
    f = adoption(config=configure)
    git(f.root, 'checkout', '--detach', f.target)
    result = a.rollback_candidate(*f.args)
    assert not result['already_fresh_only'] and not result['mutation_authorized']
    original = s.strict_json(s.blob(f.root, f.target, s.POLICY))
    assert original['gates'][0]['reuse_mode'] == 'equivalent'
    for gate in original['gates']:
        gate.update(reuse_mode='fresh-only', allow_failed_original=False)
    assert result['policy'] == original
    (f.root/s.POLICY).write_bytes(a.encode(result['policy']))
    source = commit(f.root, 'reviewed rollback')
    f.api.branch = source; f.api.register(source)
    again = a.rollback_candidate(*f.args[:-1], source)
    assert again['already_fresh_only'] and again['policy_sha256'] == result['policy_sha256']


def test_rollback_rejects_unreviewed_provider_drift(adoption):
    f = adoption()
    git(f.root, 'checkout', '--detach', f.target)
    f.api.workflows[42]['state'] = 'disabled_manually'
    with pytest.raises(s.ERRORS):
        a.rollback_candidate(*f.args)


def test_additive_workflow_bootstrap_retains_existing_required_policies(adoption):
    f = adoption()
    git(f.root, 'checkout', '--detach', f.target)
    for path in (a.PR_POLICY, a.PUSH_POLICY):
        doc = json.loads((f.root/path).read_text())
        doc['required_workflows'] = [r for r in doc['required_workflows'] if r['workflow_id'] != 43]
        (f.root/path).write_text(json.dumps(doc))
    # New workflow registered but not yet a mandatory PR or push check. Only
    # additive policy proposals are permitted; original obligations remain.
    (f.root/s.POLICY).unlink()
    source = commit(f.root, 'registered optional shadow workflow')
    f.api.branch = source; f.api.register(source)
    result = a.candidate(*f.args[:-1], source, f.review)
    assert result['required_roster_additions'] == [{'name':'Lint CI', 'workflow_id':43}]
    for path, item in result['required_policy_candidates'].items():
        assert item['policy']['required_workflows'] == [
            {'name':'Source CI','workflow_id':42}, {'name':'Lint CI','workflow_id':43}]
        assert item['sha256'] == s.digest(a.encode(item['policy']))
        assert json.loads((f.root/path).read_text())['required_workflows'] == [{'name':'Source CI','workflow_id':42}]
    assert not result['mutation_authorized'] and not git(f.root,'status','--porcelain')


def test_migration_cannot_replace_existing_gate_command(adoption):
    f = adoption()
    git(f.root, 'checkout', '--detach', f.target)
    f.review['gates'][0]['argv'] = ['true']
    with pytest.raises(s.ERRORS):
        a.candidate(*f.args, f.review)


def test_shadow_rejects_stale_activation_hash(adoption):
    f = adoption()
    fresh(f)
    with pytest.raises(s.ERRORS):
        a.activation_candidate(*f.args, 7, ['unit'], expected_shadow='a'*64)


@pytest.mark.parametrize('changed', [False, True])
def test_shadow_requires_exact_artifact_bytes(adoption, changed):
    f = adoption(artifact=True)
    for gid in f.gates:
        assert f.host(gid, 'pull_request')['mode'] == 'executed'
    if changed:
        f.payload['app.apk'] = b'different but valid fresh output'
    for gid in f.gates:
        assert f.host(gid, 'push')['mode'] == 'executed'
    git(f.root, 'checkout', '--detach', f.head)
    result = a.shadow(*f.args, 7)
    row = next(r for r in result['gates'] if r['gate'] == 'lint')
    assert result['fresh_qualification_verified'] and not result['reuse_activated']
    assert row['state'] == ('FRESH_REQUIRED' if changed else 'SHADOW_MATCH')
    if changed:
        assert row['reason'] == 'INPUTS_CHANGED'


def test_native_cli_all_adoption_routes(adoption, monkeypatch, capsys):
    f = adoption()
    monkeypatch.chdir(f.root)
    monkeypatch.setattr(a, 'resolve_token', lambda: 'test-token')
    monkeypatch.setattr(a, 'GitHubActionsClient', lambda token: f.api)
    args = ['--repo', SLUG, '--repository-id', '99', '--branch', BRANCH, '--source', f.target]
    review = f.tmp/'review.json'; review.write_bytes(a.encode(f.review))
    git(f.root, 'checkout', '--detach', f.target)
    def run(operation, *extra):
        assert a.main([operation, *args, *extra]) == 0
        row = json.loads(capsys.readouterr().out)
        assert row['mode'] == operation and not row['mutation_authorized'] and not row['qualification_granted']
        return row
    run('audit'); run('candidate', '--review', str(review)); run('rollback-candidate')
    fresh(f)
    shadow = run('shadow', '--pr', '7')
    review.write_bytes(a.encode(['unit']))
    run('activation-candidate', '--pr', '7', '--review', str(review), '--shadow-sha256', s.digest(a.encode(shadow)))
    assert not git(f.root, 'status', '--porcelain')
