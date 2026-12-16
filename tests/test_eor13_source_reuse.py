"""Source-only reuse: real Git objects and ZIPs; provider/container boundary fixtures."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from devtool import source_reuse as reuse
from devtool.github_actions import GitHubActionsError

CAPSULE_EXECUTE = reuse.execute_capsule

SLUG = 'fixture/source'
REPO = {'id': 99, 'full_name': SLUG}
BRANCH = 'main'
WF = '.github/workflows/source.yml'
IMAGE = 'registry.example/source@sha256:' + 'a' * 64
IMAGE_ID = 'sha256:' + 'b' * 64
WORKFLOW = b'''name: Source CI
on:
  push:
    branches: [main]
  pull_request:
    branches: [main]
permissions:
  contents: read
  actions: read
  pull-requests: read
jobs:
  capsule:
    name: Capsule
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
      - name: Source gate
        run: python3 -I -B -m devtool.source_reuse --gate source --proof "$RUNNER_TEMP/source-reuse.json"
        env:
          GH_TOKEN: ${{ github.token }}
      - uses: actions/upload-artifact@bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb
        with:
          name: devtool-source-reuse-source-${{ github.run_id }}-${{ github.run_attempt }}
          path: ${{ runner.temp }}/source-reuse.json
          if-no-files-found: error
'''


def git(root, *args):
    return subprocess.check_output(['git', '-C', str(root), *args], text=True).strip()


def commit(root, message):
    git(root, 'add', '.'); git(root, 'commit', '-m', message)
    return git(root, 'rev-parse', 'HEAD')


class Provider:
    def __init__(self, f):
        self.f = f; self.rows = {}; self.jobs = {}; self.records = {}; self.branch = f.target
        self.merge_parents = [f.base, f.head]; self.test_parents = [f.base, f.head]
        self.pr = {'number': 7, 'state': 'closed', 'merged': True, 'merge_commit_sha': f.target,
                   'base': {'ref': BRANCH, 'repo': REPO}, 'head': {'ref': 'feature', 'sha': f.head, 'repo': REPO}}
        self.wf = {'id': 42, 'name': 'Source CI', 'path': WF, 'state': 'active'}
        self.prs = [{'number': 7}]; self.pr_run_ids = [101]; self.push_run_ids = [102]; self.expired = False
        self.reads = []; self.extra_artifact = False; self.bad_digest = False
        for event, rid, sha, branch in [('pull_request', 101, f.head, 'feature'), ('push', 102, f.target, BRANCH)]:
            self.rows[rid] = {'id': rid, 'run_attempt': 1, 'workflow_id': 42, 'name': 'Source CI', 'path': WF, 'event': event,
                              'head_sha': sha, 'head_branch': branch, 'status': 'completed', 'conclusion': 'success',
                              'repository': deepcopy(REPO), 'head_repository': deepcopy(REPO),
                              'pull_requests': [{'number': 7, 'head': {'sha': f.head}, 'base': {'ref': BRANCH, 'sha': f.base}}] if event == 'pull_request' else []}
            self.jobs[rid] = [{'id': rid + 1000, 'name': 'Capsule', 'run_id': rid, 'run_attempt': 1, 'status': 'completed', 'conclusion': 'success',
                               'steps': [{'name': 'Source gate', 'status': 'completed', 'conclusion': 'success'}]}]
    def _get(self, path):
        self.reads.append(path)
        if path == '/repos/' + SLUG: return deepcopy(REPO)
        if path.endswith('/pulls/7'): return deepcopy(self.pr)
        if path.endswith('/branches/main'): return {'commit': {'sha': self.branch}}
        if '/git/commits/' in path:
            sha = path.rsplit('/', 1)[1]
            parents = self.merge_parents if sha == self.f.target else self.test_parents
            return {'sha': sha, 'tree': {'sha': git(self.f.root, 'rev-parse', sha + '^{tree}')}, 'parents': [{'sha': p} for p in parents]}
        raise AssertionError(path)
    def workflow(self, slug, wid):
        assert slug == SLUG and wid == '42'; return deepcopy(self.wf)
    def commit_pull_requests(self, slug, source):
        assert slug == SLUG and source == self.f.target; return deepcopy(self.prs)
    def exact_workflow_runs(self, slug, wid, sha, branch, *, event):
        assert slug == SLUG and wid == 42
        assert (sha, branch) == ((self.f.head, 'feature') if event == 'pull_request' else (self.f.target, BRANCH))
        return [deepcopy(self.rows[r]) for r in (self.pr_run_ids if event == 'pull_request' else self.push_run_ids)]
    def get_run(self, slug, rid):
        assert slug == SLUG; return deepcopy(self.rows[rid])
    def run_attempt_jobs(self, slug, rid, attempt):
        assert slug == SLUG and attempt == 1; return deepcopy(self.jobs[rid])
    def put(self, rid, record):
        path = self.f.tmp / f'{rid}.zip'
        with ZipFile(path, 'w') as archive: archive.writestr('source-reuse.json', json.dumps(record))
        self.records[rid] = path
    def run_artifacts(self, slug, rid):
        assert slug == SLUG
        rows = [{'id': rid, 'name': reuse.artifact_name(self.f.gate, rid, 1)}] if rid in self.records else []
        return rows * (2 if self.extra_artifact else 1)
    def get_artifact(self, slug, rid):
        assert slug == SLUG
        data = self.records[rid].read_bytes()
        return {'id': rid, 'name': reuse.artifact_name(self.f.gate, rid, 1), 'size_in_bytes': len(data),
                'expired': self.expired, 'digest': 'sha256:' + ('f'*64 if self.bad_digest else hashlib.sha256(data).hexdigest()),
                'workflow_run': {'id': rid, 'head_sha': self.rows[rid]['head_sha'], 'run_attempt': 1}}
    def artifact_download_location(self, slug, rid):
        assert slug == SLUG; return str(self.records[rid])


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    root = tmp_path/'repo'; root.mkdir(); git(root, 'init', '-b', BRANCH)
    git(root, 'config', 'user.name', 'fixture'); git(root, 'config', 'user.email', 'fixture@example.invalid')
    wf = root/WF; wf.parent.mkdir(parents=True); wf.write_bytes(WORKFLOW)
    gate = {'id': 'source', 'workflow_id': 42, 'workflow_name': 'Source CI', 'workflow_path': WF,
            'workflow_sha256': reuse.digest(WORKFLOW), 'job': 'Capsule', 'step': 'Source gate', 'image': IMAGE, 'image_id': IMAGE_ID,
            'producer_sha256': reuse.producer_sha256(), 'argv': ['pytest', '-q'], 'scope': 'linux/amd64', 'input_contract': 'reviewed-tree-only-offline-no-clock-history-event-or-secrets-v1'}
    policy_file = root/reuse.POLICY; policy_file.parent.mkdir()
    policy_file.write_text(json.dumps({'schema_version': 1, 'repository': SLUG, 'repository_id': 99, 'base_branch': BRANCH, 'gates': [gate]}))
    (root/'source').write_text('base'); base = commit(root, 'base')
    git(root, 'checkout', '-b', 'feature'); (root/'source').write_text('feature'); head = commit(root, 'feature')
    identity = git(root, 'rev-parse', 'HEAD^{tree}')
    tested = git(root, 'commit-tree', identity, '-p', base, '-p', head, '-m', 'synthetic')
    target = git(root, 'commit-tree', identity, '-p', base, '-p', head, '-m', 'actual')
    f = SimpleNamespace(root=root, tmp=tmp_path, base=base, head=head, tested=tested, target=target, tree=identity, gate=gate)
    f.policy = reuse.load_policy(root, base, head, SLUG, 99, BRANCH)
    f.binding = {'repository': SLUG, 'base': BRANCH, 'base_sha': base, 'head_sha': head, 'source_tree': identity, 'number': 7}
    f.proof = {'repository_id': 99, 'merge_commit': target}
    f.push_policy = {'required': {'Source CI': 42, 'Other': 43}}
    f.evidence = {'runs': [{'workflow_id': 42, 'run_id': 102, 'attempt': 1}, {'workflow_id': 43, 'run_id': 500, 'attempt': 1}]}
    f.api = Provider(f)
    def download(client, slug, aid, output, expected, expected_size):
        location = client.artifact_download_location(slug, aid)
        data = Path(location).read_bytes(); output.write_bytes(data)
        output.chmod(0o600)
        if reuse.digest(data) != expected or len(data) != expected_size:
            output.unlink()
            raise reuse.RecoveryArchiveCorrupt("fixture archive differs")
        return {"archive_bytes": len(data)}
    monkeypatch.setattr('devtool.actions_artifacts.recover_archive', download)
    monkeypatch.setenv('DEVTOOL_XDG_DIR', str(tmp_path/'proof-state'))
    f.calls = []
    monkeypatch.setattr(reuse, 'capsule_image', lambda g: IMAGE_ID)
    monkeypatch.setattr(reuse, 'execute_capsule', lambda *args: f.calls.append(args[1]))
    f.env = {'GITHUB_REPOSITORY': SLUG, 'GITHUB_REPOSITORY_ID': '99', 'GITHUB_SHA': tested, 'GITHUB_EVENT_NAME': 'pull_request',
             'RUNNER_OS': 'Linux', 'RUNNER_ARCH': 'X64', 'GITHUB_RUN_ID': '101', 'GITHUB_RUN_ATTEMPT': '1', 'GITHUB_WORKFLOW_REF': SLUG+'/'+WF+'@refs/pull/7/merge', 'GITHUB_REF': 'refs/pull/7/merge'}
    event = tmp_path/'event.json'; event.write_text(json.dumps({'number': 7, 'pull_request': {'base': {'sha': base, 'ref': BRANCH, 'repo': REPO}, 'head': {'sha': head, 'ref': 'feature', 'repo': REPO}}}))
    f.env['GITHUB_EVENT_PATH'] = str(event)
    def host(event):
        path = tmp_path/event; path.mkdir(exist_ok=True); output = path/'source-reuse.json'
        env = dict(f.env)
        if event == 'push':
            env.update(GITHUB_SHA=target, GITHUB_EVENT_NAME='push', GITHUB_RUN_ID='102', GITHUB_WORKFLOW_REF=SLUG+'/'+WF+'@refs/heads/main', GITHUB_REF='refs/heads/main')
        git(root, 'checkout', '--detach', env['GITHUB_SHA'])
        result = reuse.hosted(root, gate['id'], output, env, f.api)
        assert json.loads(output.read_text()) == result
        f.api.put(result['run_id'], result)
        return result
    f.host = host
    f.observe = lambda: reuse.observe(root, f.api, f.binding, f.proof, f.push_policy, f.evidence)
    return f


def test_pr_then_push_reuses_only_one_capsule_and_revalidates(fixture):
    f = fixture; first = f.host('pull_request'); second = f.host('push')
    assert first['mode'] == 'executed' and second['mode'] == 'reused'
    assert f.calls == [f.tested] and second['original']['tested_source_sha'] == f.tested
    result = f.observe(); assert result['qualified'] and result['gates'][0]['state'] == 'TREE_EQUIVALENT_REUSED'
    assert f.observe() == result
    f.api.rows[101]['conclusion'] = 'failure'
    assert f.observe()['gates'][0]['state'] == 'FRESH_VALIDATION_REQUIRED'


@pytest.mark.parametrize('fault', ['missing', 'failed', 'rerun', 'expired', 'digest', 'foreign', 'association', 'wrong-base', 'wrong-parents', 'squash', 'rebase', 'branch-moved', 'duplicate-run', 'duplicate-artifact', 'wrong-job', 'skipped', 'proof-image', 'proof-policy', 'proof-tree', 'proof-mode', 'no-pr', 'ambiguous-pr'])
def test_original_evidence_fault_runs_fresh(fixture, fault):
    f = fixture; first = f.host('pull_request'); api = f.api
    if fault == 'missing': api.records.clear()
    elif fault == 'failed': api.rows[101]['conclusion'] = 'failure'
    elif fault == 'rerun': api.rows[101]['run_attempt'] = 2
    elif fault == 'expired': api.expired = True
    elif fault == 'digest': api.bad_digest = True
    elif fault == 'foreign': api.rows[101]['head_repository']['id'] = 100
    elif fault == 'association': api.rows[101]['pull_requests'] = []
    elif fault == 'wrong-base': api.rows[101]['pull_requests'][0]['base']['sha'] = f.head
    elif fault == 'wrong-parents': api.test_parents.reverse()
    elif fault == 'squash': api.merge_parents = [f.base]
    elif fault == 'rebase': api.merge_parents = [f.head]
    elif fault == 'branch-moved': api.branch = f.head
    elif fault == 'duplicate-run': api.pr_run_ids = [101, 101]
    elif fault == 'duplicate-artifact': api.extra_artifact = True
    elif fault == 'wrong-job': api.jobs[101][0]['name'] = 'Wrong'
    elif fault == 'skipped': api.jobs[101][0]['steps'][0]['conclusion'] = 'skipped'
    elif fault == 'proof-image': api.put(101, {**first, 'image_id': 'sha256:'+'c'*64})
    elif fault == 'proof-policy': api.put(101, {**first, 'policy_sha256': 'c'*64})
    elif fault == 'proof-tree': api.put(101, {**first, 'source_tree': 'c'*40})
    elif fault == 'proof-mode': api.put(101, {**first, 'mode': 'reused'})
    elif fault == 'no-pr': api.prs = []
    elif fault == 'ambiguous-pr': api.prs = [{'number': 7}, {'number': 8}]
    result = f.host('push'); assert result['mode'] == 'executed' and f.calls == [f.tested, f.target]


def test_fresh_receipt_does_not_require_prior_pr(fixture):
    f = fixture; result = f.host('push'); assert result['mode'] == 'executed'
    out = f.observe(); assert out['qualified'] and out['gates'][0]['state'] == 'EXACT_COMMIT_QUALIFIED'
    f.api.records.clear(); assert not f.observe()['qualified']


@pytest.mark.parametrize('fault', ['policy-change', 'workflow-change', 'new-policy', 'foreign-policy', 'wrong-workflow-trigger', 'unpinned-action', 'unsupported-input'])
def test_policy_requires_prior_review(fixture, fault):
    f = fixture; root=f.root; policy=root/reuse.POLICY
    if fault == 'policy-change': policy.write_text(policy.read_text()+'\n')
    elif fault == 'workflow-change': (root/WF).write_bytes(WORKFLOW+b'\n')
    elif fault == 'new-policy':
        policy.unlink(); old=commit(root, 'without policy'); git(root,'checkout','feature'); (root/reuse.POLICY).write_text(json.dumps({'schema_version':1,'repository':SLUG,'repository_id':99,'base_branch':BRANCH,'gates':[f.gate]})); new=commit(root,'new policy')
        with pytest.raises(GitHubActionsError): reuse.load_policy(root,old,new,SLUG,99,BRANCH)
        return
    elif fault == 'foreign-policy':
        with pytest.raises(GitHubActionsError): reuse.load_policy(root,f.base,f.head,SLUG,100,BRANCH)
        return
    else:
        doc=json.loads(policy.read_text())
        if fault == 'wrong-workflow-trigger': raw=WORKFLOW.replace(b'branches: [main]',b'branches: [other]',1)
        elif fault == 'unpinned-action': raw=WORKFLOW.replace(b'@aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',b'@v4')
        else: raw=WORKFLOW; doc['gates'][0]['input_contract']='commit-dependent'
        (root/WF).write_bytes(raw); doc['gates'][0]['workflow_sha256']=reuse.digest(raw); policy.write_text(json.dumps(doc)); new=commit(root,'unreviewed contract')
        with pytest.raises(GitHubActionsError): reuse.load_policy(root,new,new,SLUG,99,BRANCH)
        return
    new=commit(root,'changed policy');
    with pytest.raises(GitHubActionsError): reuse.load_policy(root,f.base,new,SLUG,99,BRANCH)


def test_policy_absent_returns_none(fixture):
    f=fixture; (f.root/reuse.POLICY).unlink(); new=commit(f.root,'legacy'); assert reuse.load_policy(f.root,new,new,SLUG,99,BRANCH) is None


def test_snapshot_is_exact_and_ignores_worktree_edits(fixture):
    f=fixture; (f.root/'source').write_text('local tampering'); (f.root/'untracked').write_text('not included')
    dest=f.tmp/'snapshot';dest.mkdir();reuse.source_snapshot(f.root,f.head,dest)
    assert (dest/'source').read_text()=='feature' and not (dest/'untracked').exists() and not (dest/'.git').exists()
    assert (dest/'source').stat().st_mtime==0


@pytest.mark.parametrize('fault',['symlink','archive-ignore','archive-subst','gitlink'])
def test_snapshot_refuses_unsupported_tree(fixture,fault):
    f=fixture; root=f.root
    if fault=='symlink': (root/'link').symlink_to('source')
    elif fault=='archive-ignore': (root/'.gitattributes').write_text('source export-ignore\n')
    elif fault=='archive-subst':
        (root/'source').write_text('$Format:%H$'); (root/'.gitattributes').write_text('source export-subst\n')
    else:
        git(root,'update-index','--add','--cacheinfo','160000',f.head,'submodule')
    if fault=='gitlink':
        git(root,'commit','-m','unsupported'); new=git(root,'rev-parse','HEAD')
    else:
        new=commit(root,'unsupported')
    dest=f.tmp/'snapshot';dest.mkdir()
    with pytest.raises(GitHubActionsError):reuse.source_snapshot(root,new,dest)


def test_push_roster_and_exact_evidence_are_not_bypassed(fixture):
    f=fixture; f.host('push'); f.push_policy['required']={'Other':43};assert not f.observe()['qualified']
    f.push_policy['required']['Source CI']=42;f.evidence['runs']=[];assert not f.observe()['qualified']


def test_failed_capsule_never_publishes_receipt(fixture,monkeypatch):
    f=fixture
    def fail(*args): raise subprocess.CalledProcessError(1,['docker'])
    monkeypatch.setattr(reuse,'execute_capsule',fail)
    with pytest.raises(subprocess.CalledProcessError):f.host('push')
    assert not (f.tmp/'push'/'source-reuse.json').exists()


def test_mandatory_receipt_upload(fixture):
    raw = WORKFLOW.replace(b'if-no-files-found: error', b'if-no-files-found: warn')
    with pytest.raises(GitHubActionsError):
        reuse.validate_workflow(raw, fixture.gate, BRANCH)


def test_real_capsule_command_boundary(fixture, monkeypatch):
    original = subprocess.run
    observed = []
    def execute(args, **kwargs):
        if args[0] != 'docker':
            return original(args, **kwargs)
        observed.append(args)
        assert args[1] == 'run'
        assert '--read-only' in args and '--pull=never' in args
        assert args[args.index('--network') + 1] == 'none'
        assert args[args.index('--user') + 1] == '65534:65534'
        assert args[-3:] == [IMAGE_ID, 'pytest', '-q']
        mount = args[args.index('--mount') + 1]
        path = Path(mount.split(',')[1].removeprefix('source='))
        assert (path/'source').read_text() == 'feature'
        assert not (path/'.git').exists()
        assert 'GH_TOKEN' not in ' '.join(args)
        return subprocess.CompletedProcess(args, 0)
    monkeypatch.setattr(subprocess, 'run', execute)
    CAPSULE_EXECUTE(fixture.root, fixture.head, fixture.gate, IMAGE_ID)
    assert len(observed) == 1


def test_native_postmerge_keeps_push_and_reuse_independent(fixture, monkeypatch):
    from devtool import delivery_pr_merge, delivery_postmerge_policy
    f = fixture
    f.host('pull_request'); f.host('push')
    required = {'Source CI': 42}
    monkeypatch.setattr(delivery_pr_merge, 'load_policy', lambda *a, **k: SimpleNamespace(workflow_ids=required))
    monkeypatch.setattr(delivery_postmerge_policy, 'load_push_policy', lambda *a, **k: {'required': required})
    def observe():
        return delivery_pr_merge._postmerge(f.api, f.binding, f.proof, f.root)
    result = observe()
    assert result['push_workflows_verified'] and result['postmerge_policy_qualified']
    assert result['source_reuse']['gates'][0]['state'] == 'TREE_EQUIVALENT_REUSED'
    f.api.rows[101]['conclusion'] = 'failure'
    result = observe()
    assert result['push_workflows_verified'] and not result['postmerge_policy_qualified']
    f.api.push_run_ids = []
    result = observe()
    assert not result['push_workflows_verified'] and not result['postmerge_policy_qualified']


from devtool.actions_artifacts import recover_archive as _native_proof_recover


def test_qre42_source_proof_resumes_partial_transfer(fixture, monkeypatch):
    from test_actions_04_artifact_retrieval import InterruptedResponse, Response, Opener
    from devtool.github_actions import GitHubActionsError
    f = fixture; expected_record = f.host('pull_request')
    api = f.api; run = api.get_run(SLUG, 101)
    data = api.records[101].read_bytes(); cut = len(data) // 2
    monkeypatch.setattr('devtool.actions_artifacts.recover_archive', _native_proof_recover)
    api.artifact_download_location = lambda *_: 'https://objects.githubusercontent.com/proof'
    api.timeout = 2; api._opener = Opener(InterruptedResponse(data[:cut]))
    with pytest.raises(GitHubActionsError, match='interrupted'):
        reuse.proof_record(api, f.policy, f.gate, run)
    stage, = (f.tmp/'proof-state'/'proof-transfers-v1').glob('.download-*.part')
    assert stage.read_bytes() == data[:cut]
    response = Response(data[cut:]); response.status = 206
    response.headers = {'Content-Range': f'bytes {cut}-{len(data)-1}/{len(data)}'}
    api._opener = Opener(response)
    result, evidence = reuse.proof_record(api, f.policy, f.gate, run)
    assert result == expected_record and evidence['artifact_sha256'] == reuse.digest(data)
    assert api._opener.requests[0].get_header('Range') == f'bytes={cut}-'
    assert not stage.exists()


def test_qre42_unsafe_proof_storage_refuses_without_transfer(fixture):
    from devtool.github_actions import GitHubActionsError
    f = fixture; f.host('pull_request')
    folder = f.tmp/'proof-state'/'proof-transfers-v1'
    folder.mkdir(parents=True, exist_ok=True); folder.chmod(0o755)
    try:
        with pytest.raises(GitHubActionsError, match='Unsafe proof transfer directory'):
            reuse.proof_record(f.api, f.policy, f.gate, f.api.get_run(SLUG, 101))
        assert not list(folder.iterdir())
    finally:
        folder.chmod(0o700)
