"""QRE26: real Git ancestry, provider artifacts and producer/observer round trips."""
from copy import deepcopy
import json

import pytest

from devtool import source_reuse as s
from test_eor13_source_reuse import BRANCH, REPO, SLUG, WF, commit, git
from test_qre02_build_inputs import BuildProvider, make  # noqa: F401


class HistoryProvider(BuildProvider):
    def __init__(self, f):
        super().__init__(f)
        self.pr_catalog = {7: self.pr}
        self.commit_overrides = {}
        self.duplicate = None

    def _get(self, path):
        if '/git/commits/' in path:
            sha = path.rsplit('/', 1)[1]
            self.reads.append(path)
            if sha in self.commit_overrides:
                return deepcopy(self.commit_overrides[sha])
            return {'sha': sha, 'tree': {'sha': git(self.f.root, 'rev-parse', sha + '^{tree}')},
                    'parents': [{'sha': p} for p in git(self.f.root, 'show', '-s', '--format=%P', sha).split()]}
        if '/pulls/' in path:
            self.reads.append(path)
            return deepcopy(self.pr_catalog[int(path.rsplit('/', 1)[1])])
        return super()._get(path)

    def commit_pull_requests(self, slug, source):
        assert slug == SLUG
        return [{'number': n} for n, p in self.pr_catalog.items() if p['merge_commit_sha'] == source]

    def exact_workflow_runs(self, slug, wid, sha, branch, *, event):
        assert slug == SLUG and wid == 42
        rows = [deepcopy(r) for r in self.rows.values() if (r['head_sha'], r['head_branch'], r['event']) == (sha, branch, event)]
        return rows * (2 if sha == self.duplicate else 1)

    def add(self, rid, event, sha, branch, *, number=None, base=None):
        self.rows[rid] = deepcopy(self.rows[101 if event == 'pull_request' else 102])
        self.rows[rid].update(id=rid, event=event, head_sha=sha, head_branch=branch,
                              pull_requests=[] if number is None else [{'number': number, 'head': {'sha': sha},
                                                                        'base': {'ref': BRANCH, 'sha': base}}])
        self.jobs[rid] = deepcopy(self.jobs[102]); self.jobs[rid][0].update(id=rid+1000, run_id=rid)


def hosted(f, sha, rid, event, *, base=None, head=None, number=7, branch='feature', attempt=1):
    git(f.root, 'checkout', '--detach', sha)
    event_path = f.tmp/f'event-{rid}.json'
    event_path.write_text(json.dumps({'number': number, 'pull_request': {'base': {'sha': base, 'ref': BRANCH, 'repo': REPO},
                                                                       'head': {'sha': head, 'ref': branch, 'repo': REPO}}}))
    ref = f'refs/pull/{number}/merge' if event == 'pull_request' else 'refs/heads/main'
    env = {'GITHUB_REPOSITORY': SLUG, 'GITHUB_REPOSITORY_ID': '99', 'GITHUB_SHA': sha, 'GITHUB_EVENT_NAME': event,
           'RUNNER_OS': 'Linux', 'RUNNER_ARCH': 'X64', 'GITHUB_RUN_ID': str(rid), 'GITHUB_RUN_ATTEMPT': str(attempt),
           'GITHUB_WORKFLOW_REF': SLUG+'/'+WF+'@'+ref, 'GITHUB_REF': ref, 'GITHUB_EVENT_PATH': str(event_path)}
    output = f.tmp/f'proof-{rid}-{attempt}'/'source-reuse.json'; output.parent.mkdir()
    result = s.hosted(f.root, 'source', output, env, f.api)
    f.api.put(rid, result)
    return result


def build_history(f, *, root_event='push', candidate_change=None, root_input_change=False):
    root = f.root; old_base = f.base; old_head = f.head; old_tested = f.tested
    old_tree = f.tree
    anchor = (f.target if root_event == 'pull_request' else
              git(root, 'commit-tree', old_tree, '-p', old_base, '-m', 'historical executed push'))
    f.api = HistoryProvider(f)
    api = f.api
    api.register(anchor)
    if root_event == 'pull_request':
        api.pr_catalog[6] = {**deepcopy(api.pr), 'number': 6, 'merge_commit_sha': anchor,
                             'head': {'ref': 'previous', 'sha': old_head, 'repo': REPO}}
        api.pr_catalog.pop(7)
        api.add(90, 'pull_request', old_head, 'previous', number=6, base=old_base)
        first = hosted(f, old_tested, 90, 'pull_request', base=old_base, head=old_head, number=6, branch='previous')
        api.add(91, 'push', anchor, BRANCH)
        api.rows[102]['head_sha'] = old_base
        api.branch = anchor
        anchor_row = hosted(f, anchor, 91, 'push')
        assert anchor_row['mode'] == 'reused'
    else:
        api.add(90, 'push', anchor, BRANCH)
        first = hosted(f, anchor, 90, 'push')
    assert first['mode'] == 'executed'
    git(root, 'checkout', '--detach', anchor)
    cfg = {'schema': s.HISTORY_SCHEMA, 'repository': SLUG, 'repository_id': 99, 'base_branch': BRANCH,
           'policy_sha256': f.policy['sha256'], 'roots': {'source': {'commit': anchor, 'event': root_event}}}
    if root_event == 'pull_request':
        cfg['roots']['source']['pr_number'] = 6
    (root/s.HISTORY_POLICY).write_text(json.dumps(cfg))
    base = commit(root, 'independent prior-base history review'); api.register(base)
    api.add(92, 'push', base, BRANCH)
    enrolled = hosted(f, base, 92, 'push'); assert enrolled['mode'] == 'executed'
    git(root, 'checkout', '--detach', base)
    (root/'README.md').write_text('successive PR infrastructure only\n')
    if root_input_change:
        (root/'src'/'main.py').write_text('x = 99\n')
    if candidate_change == 'self-review':
        cfg['roots']['source']['commit'] = base
        (root/s.HISTORY_POLICY).write_text(json.dumps(cfg))
    elif candidate_change == 'remove':
        (root/s.HISTORY_POLICY).unlink()
    head = commit(root, 'second feature'); tree = git(root, 'rev-parse', head+'^{tree}')
    tested = git(root, 'commit-tree', tree, '-p', base, '-p', head, '-m', 'second synthetic merge')
    target = git(root, 'commit-tree', tree, '-p', base, '-p', head, '-m', 'second actual merge')
    f.base, f.head, f.tree, f.tested, f.target = base, head, tree, tested, target
    for sha in (head, tested, target): api.register(sha)
    api.add(101, 'pull_request', head, 'feature', number=7, base=base)
    api.add(102, 'push', target, BRANCH)
    api.pr_catalog[7] = {**deepcopy(api.pr), 'merge_commit_sha': target,
                         'head': {'ref': 'feature', 'sha': head, 'repo': REPO}}
    api.branch = target
    f.binding.update(base_sha=base, head_sha=head, source_tree=tree)
    f.proof.update(merge_commit=target)
    f.anchor = anchor; f.first = first
    f.calls.clear()
    return f


@pytest.mark.parametrize('root_event', ['push', 'pull_request'])
def test_successive_pr_and_native_merge_reuse_direct_historical_root(make, root_event):
    f = build_history(make(), root_event=root_event)
    pr = hosted(f, f.tested, 101, 'pull_request', base=f.base, head=f.head)
    assert pr['mode'] == 'reused'
    assert pr['source_tree'] != f.first['source_tree']
    assert pr['original']['run_id'] == 90 and pr['original']['historical_commit'] == f.anchor
    assert pr['original']['historical_event'] == root_event
    push = hosted(f, f.target, 102, 'push')
    assert push['mode'] == 'reused' and push['original']['historical_original'] == pr['original']
    assert all(c['argv'] == ['python', '--version'] for c in f.calls)
    observed = f.observe()
    assert observed['qualified'], observed
    assert observed['gates'][0]['original']['historical_original'] == pr['original']
    f.api.records[90].write_bytes(b'bad zip')
    assert not f.observe()['qualified']


@pytest.mark.parametrize('fault', ['self-review', 'remove', 'inputs', 'failed', 'retry', 'duplicate', 'missing', 'foreign', 'wrong-parent', 'root-reused'])
def test_history_refuses_and_executes_fresh(make, fault):
    f = build_history(make(), candidate_change=fault if fault in ('self-review','remove') else None,
                      root_input_change=fault == 'inputs')
    if fault == 'failed': f.api.rows[92]['conclusion'] = 'failure'
    elif fault == 'retry': f.api.rows[92]['run_attempt'] = 2
    elif fault == 'duplicate': f.api.duplicate = f.anchor
    elif fault == 'missing': f.api.records.pop(90)
    elif fault == 'foreign': f.api.rows[90]['head_repository']['id'] = 888
    elif fault == 'wrong-parent':
        raw = f.api._get(f'/repos/{SLUG}/git/commits/{f.base}')
        raw['parents'] = [{'sha': f.head}]; f.api.commit_overrides[f.base] = raw
    elif fault == 'root-reused':
        f.api.put(90, {**f.first, 'mode': 'reused', 'original': {}})
    pr = hosted(f, f.tested, 101, 'pull_request', base=f.base, head=f.head)
    assert pr['mode'] == 'executed' and 'original' not in pr
    assert any(c['argv'] == ['pytest', '-q'] for c in f.calls)


def test_direct_push_can_reuse_historical_execution(make):
    f = build_history(make())
    f.api.add(103, 'push', f.head, BRANCH)
    result = hosted(f, f.head, 103, 'push')
    assert result['mode'] == 'reused' and result['original']['run_id'] == 90


def test_current_retry_requires_execution(make):
    f = build_history(make())
    result = hosted(f, f.tested, 101, 'pull_request', base=f.base, head=f.head, attempt=2)
    assert result['mode'] == 'executed'


def test_current_competing_execution_forces_fresh(make):
    f = build_history(make())
    f.api.add(104, 'pull_request', f.head, 'feature', number=7, base=f.base)
    f.api.rows[104]['conclusion'] = 'failure'
    assert hosted(f, f.tested, 101, 'pull_request', base=f.base, head=f.head)['mode'] == 'executed'


def test_revoked_history_root_forces_fresh(make, monkeypatch):
    f = build_history(make())
    original = s.check_trust
    from devtool.qualification_trust import tokens
    def check(policy, gate, *evidence):
        if ('run_attempt', '90:1') in tokens(*evidence):
            raise s.ReuseInvalidation('EVIDENCE_REVOKED', 'Historical root revoked')
        original(policy, gate, *evidence)
    monkeypatch.setattr(s, 'check_trust', check)
    assert hosted(f, f.tested, 101, 'pull_request', base=f.base, head=f.head)['mode'] == 'executed'


def test_original_run_locator_retained_in_efficiency_and_registry(make):
    from devtool import qualification_efficiency as efficiency, qualification_registry as registry, qualification_trust as trust
    f = build_history(make())
    pr = hosted(f, f.tested, 101, 'pull_request', base=f.base, head=f.head)
    hosted(f, f.target, 102, 'push')
    obs = f.observe(); assert obs['qualified']
    native = {'schema': 'devtool.delivery-pr-merge.v1', **f.binding, 'merge': f.proof, 'source_reuse': obs}
    report = efficiency.source_report(native)
    assert report['units'][0]['origin']['run_id'] == 90
    facets = registry.facets(native)
    assert ('historical_commit', f.anchor, '/source_reuse/gates/0/original/historical_original/historical_commit') in facets
    refs = registry._artifact_refs(native)
    assert {r[0] for r in refs} == {90, 92, 101, 102}
    edges = list(trust.edges('a'*64, {'native_receipt': native, 'native_receipt_sha256': 'b'*64}))
    assert any(('digest',pr['original']['artifact_sha256']) in inputs and
               ('digest',obs['gates'][0]['original']['artifact_sha256']) in outputs for inputs,outputs in edges)


def test_actual_merge_history_review_must_match_tested_review(make):
    f = build_history(make())
    pr = hosted(f, f.tested, 101, 'pull_request', base=f.base, head=f.head)
    assert pr['mode'] == 'reused'
    git(f.root,'checkout','--detach',f.target)
    (f.root/s.HISTORY_POLICY).unlink()
    commit(f.root,'different merge resolution')
    tree = git(f.root,'rev-parse','HEAD^{tree}')
    target = git(f.root,'commit-tree',tree,'-p',f.base,'-p',f.head,'-m','merge changed review')
    f.api.register(target);f.api.branch=target
    f.api.pr_catalog[7]['merge_commit_sha']=target;f.api.rows[102]['head_sha']=target
    result = hosted(f,target,102,'push')
    assert result['mode']=='executed'
