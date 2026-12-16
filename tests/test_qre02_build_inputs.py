"""QRE02: reviewed, executable gate-specific inputs and v3 evidence boundaries."""
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from devtool import source_reuse as reuse
from test_eor13_source_reuse import BRANCH, IMAGE, IMAGE_ID, Provider, REPO, SLUG, WF, WORKFLOW, commit, git
from test_qre01_recursive_source import init, provider_objects, recursive_fixture  # noqa: F401


PROBE = b'Python 3.12.8\n'
ROLES = {'requirements.lock': 'dependency-lock', 'generated.py': 'generated-source',
         'fix.patch': 'patch', 'build.toml': 'build-config', 'vendor.dat': 'external-vendored',
         'toolchains.lock': 'toolchain-lock', 'version.txt': 'version-metadata'}
PATHS = ['src', *ROLES]


def inputs(paths=None, *, metadata='none'):
    return {'source_paths': list(PATHS if paths is None else paths), 'file_roles': deepcopy(ROLES),
            'environment': {'BUILD_MODE': 'checked', 'GRADLE_OPTS': '-Xmx1g'}, 'git_metadata': metadata,
            'toolchain_probes': [{'name': 'python', 'argv': ['python', '--version'], 'stdout_sha256': reuse.digest(PROBE)}]}


class BuildProvider(Provider):
    def __init__(self, f):
        super().__init__(f)
        self.trees = {}
        for sha in (f.base, f.head, f.tested, f.target):
            self.register(sha)

    def register(self, sha):
        identity, inventory, _ = provider_objects(self.f.root, sha)
        self.trees[identity] = inventory
        return identity

    def _get(self, path):
        if '/git/trees/' in path:
            identity = path.split('/git/trees/')[-1].split('?')[0]
            self.reads.append(path)
            if identity not in self.trees or self.trees[identity] is None:
                raise reuse.GitHubActionsError('Missing fixture tree')
            return deepcopy(self.trees[identity])
        return super()._get(path)


@pytest.fixture
def make(tmp_path, monkeypatch):
    def factory(*, changed=None, metadata='none', full=False, paths=None, roles=None):
        root = init(tmp_path/'repo')
        wf = root/WF; wf.parent.mkdir(parents=True); wf.write_bytes(WORKFLOW)
        (root/'src').mkdir(); (root/'src'/'main.py').write_text('x = 1\n')
        for path in ROLES:
            (root/path).write_text(path + '\n')
        (root/'README.md').write_text('base docs\n')
        gate = {'id': 'source', 'workflow_id': 42, 'workflow_name': 'Source CI', 'workflow_path': WF,
                'workflow_sha256': reuse.digest(WORKFLOW), 'job': 'Capsule', 'step': 'Source gate', 'image': IMAGE,
                'image_id': IMAGE_ID, 'producer_sha256': reuse.producer_sha256(), 'argv': ['pytest', '-q'],
                'scope': 'linux/amd64', 'input_contract': reuse.FINGERPRINT_CONTRACT, 'submodules': [],
                'build_inputs': inputs(['*'] if full else paths, metadata=metadata)}
        if roles is not None:
            gate['build_inputs']['file_roles'] = roles
        policy_path = root/reuse.POLICY; policy_path.parent.mkdir()
        policy_path.write_text(json.dumps({'schema_version': 1, 'repository': SLUG, 'repository_id': 99,
                                           'base_branch': BRANCH, 'gates': [gate]}))
        base = commit(root, 'reviewed base')
        git(root, 'checkout', '-b', 'feature'); (root/'src'/'main.py').write_text('x = 2\n')
        head = commit(root, 'head'); identity = git(root, 'rev-parse', 'HEAD^{tree}')
        target = git(root, 'commit-tree', identity, '-p', base, '-p', head, '-m', 'actual')
        tested_tree = identity
        if changed:
            (root/changed).write_text('changed input\n')
            sha = commit(root, 'fixture synthetic merge content')
            tested_tree = git(root, 'rev-parse', sha + '^{tree}')
        tested = git(root, 'commit-tree', tested_tree, '-p', base, '-p', head, '-m', 'synthetic')
        f = SimpleNamespace(root=root, tmp=tmp_path, base=base, head=head, target=target, tested=tested,
                            tree=identity, tested_tree=tested_tree, gate=gate, calls=[], probe=PROBE)
        f.policy = reuse.load_policy(root, base, head, SLUG, 99, BRANCH)
        f.binding = {'repository': SLUG, 'base': BRANCH, 'base_sha': base, 'head_sha': head, 'source_tree': identity, 'number': 7}
        f.proof = {'repository_id': 99, 'merge_commit': target}
        f.push_policy = {'required': {'Source CI': 42, 'Other': 43}}
        f.evidence = {'runs': [{'workflow_id': 42, 'run_id': 102, 'attempt': 1}]}
        f.api = BuildProvider(f)

        def download(client, slug, aid, output, expected, expected_size):
            location = client.artifact_download_location(slug, aid)
            raw = Path(location).read_bytes(); output.write_bytes(raw)
            output.chmod(0o600)
            if reuse.digest(raw) != expected or len(raw) != expected_size:
                output.unlink()
                raise reuse.RecoveryArchiveCorrupt("fixture archive differs")
            return {"archive_bytes": len(raw)}
        monkeypatch.setattr('devtool.actions_artifacts.recover_archive', download)
        monkeypatch.setenv('DEVTOOL_XDG_DIR', str(tmp_path/'proof-state'))
        monkeypatch.setattr(reuse, 'capsule_image', lambda g: IMAGE_ID)
        actual = subprocess.run

        def record(args):
            assert args[1] == 'run' and '--read-only' in args and '--pull=never' in args
            assert args[args.index('--network') + 1] == 'none'
            assert args[args.index('--platform') + 1] == 'linux/amd64'
            assert args[args.index('--user') + 1] == '65534:65534'
            assert 'GH_TOKEN' not in ' '.join(args)
            env = {args[i+1].split('=', 1)[0]: args[i+1].split('=', 1)[1] for i, arg in enumerate(args) if arg == '--env'}
            assert env['BUILD_MODE'] == 'checked' and env['GRADLE_OPTS'] == '-Xmx1g'
            assert 'AMBIENT_UNREVIEWED' not in env
            mount = args[args.index('--mount')+1]
            snapshot = Path(mount.split(',')[1].removeprefix('source='))
            assert not list(snapshot.rglob('.git'))
            if not full:
                assert not (snapshot/'README.md').exists()
                assert not (snapshot/'.github').exists()
                assert not (snapshot/'config').exists()
                for path in gate['build_inputs']['source_paths']:
                    assert (snapshot/path).exists()
            f.calls.append({'argv': args[args.index(IMAGE_ID)+1:], 'env': env,
                            'paths': sorted(p.relative_to(snapshot).as_posix() for p in snapshot.rglob('*'))})

        def run(args, **kwargs):
            if args[0] != 'docker':
                return actual(args, **kwargs)
            record(args)
            assert kwargs['timeout'] == 1800
            return subprocess.CompletedProcess(args, 0)

        def probe(args, timeout):
            record(args)
            assert timeout == 120
            return f.probe

        monkeypatch.setattr(subprocess, 'run', run)
        monkeypatch.setattr(reuse, 'bounded_probe', probe)
        monkeypatch.setenv('AMBIENT_UNREVIEWED', 'must not leak')
        event_path = tmp_path/'event.json'
        event_path.write_text(json.dumps({'number': 7, 'pull_request': {'base': {'sha': base, 'ref': BRANCH, 'repo': REPO},
                                                                     'head': {'sha': head, 'ref': 'feature', 'repo': REPO}}}))

        def host(event):
            output = tmp_path/event/'source-reuse.json'; output.parent.mkdir(exist_ok=True)
            sha = f.tested if event == 'pull_request' else f.target
            git(root, 'checkout', '--detach', sha)
            ref = 'refs/pull/7/merge' if event == 'pull_request' else 'refs/heads/main'
            env = {'GITHUB_REPOSITORY': SLUG, 'GITHUB_REPOSITORY_ID': '99', 'GITHUB_SHA': sha, 'GITHUB_EVENT_NAME': event,
                   'RUNNER_OS': 'Linux', 'RUNNER_ARCH': 'X64', 'GITHUB_RUN_ID': '101' if event == 'pull_request' else '102',
                   'GITHUB_RUN_ATTEMPT': '1', 'GITHUB_WORKFLOW_REF': SLUG+'/'+WF+'@'+ref, 'GITHUB_REF': ref,
                   'GITHUB_EVENT_PATH': str(event_path)}
            result = reuse.hosted(root, gate['id'], output, env, f.api)
            assert result == json.loads(output.read_text())
            f.api.put(result['run_id'], result)
            return result
        f.host = host
        f.observe = lambda: reuse.observe(root, f.api, f.binding, f.proof, f.push_policy, f.evidence)
        return f
    return factory


def fingerprint(f, sha, gate=None, *, policy=None):
    gate = gate or f.gate
    policy = policy or f.policy
    identity, inventory = reuse.local_tree_inventory(f.root, sha)
    recursive = reuse.recursive_manifest_digest(SLUG, 99, identity, [])
    return reuse.build_input_fingerprint(policy, gate, sha, identity, inventory, recursive)


@pytest.mark.parametrize('changed', [None, 'README.md'])
def test_pr_push_reuse_actual_projection_and_native_revalidation(make, changed):
    f = make(changed=changed)
    first, second = f.host('pull_request'), f.host('push')
    assert first['schema'] == second['schema'] == reuse.FINGERPRINT_SCHEMA
    assert first['fingerprint_algorithm'] == reuse.FINGERPRINT_ALGORITHM
    assert first['build_input_sha256'] == second['build_input_sha256'] == fingerprint(f, f.target)
    assert first['mode'] == 'executed' and second['mode'] == 'reused'
    assert second['original']['tested_source_sha'] == first['source_sha'] == f.tested
    assert second['original']['source_tree'] == first['source_tree'] == f.tested_tree
    assert second['source_tree'] == f.tree
    assert second['original']['recursive_source_sha256'] == first['recursive_source_sha256']
    assert [c['argv'] for c in f.calls] == [['python', '--version'], ['pytest', '-q'], ['python', '--version']]
    if changed:
        assert first['source_tree'] != second['source_tree']
        assert first['recursive_source_sha256'] != second['recursive_source_sha256']
    decision = f.observe()
    assert decision['qualified'] and decision['gates'][0]['state'] == 'INPUT_EQUIVALENT_REUSED'
    assert decision['gates'][0]['build_input_sha256'] == first['build_input_sha256']


@pytest.mark.parametrize('changed', ['src/main.py', *ROLES])
def test_selected_input_changes_force_fresh_execution(make, changed):
    f = make(changed=changed)
    first, second = f.host('pull_request'), f.host('push')
    assert first['build_input_sha256'] != second['build_input_sha256']
    assert second['mode'] == 'executed' and 'original' not in second
    assert len(f.calls) == 4 and f.observe()['qualified']


def test_commit_metadata_is_actual_environment_and_invalidates_same_tree(make):
    f = make(metadata='commit')
    first, second = f.host('pull_request'), f.host('push')
    assert first['source_tree'] == second['source_tree']
    assert first['build_input_sha256'] != second['build_input_sha256'] and second['mode'] == 'executed'
    assert all(c['env']['DEVTOOL_SOURCE_COMMIT'] == f.tested for c in f.calls[:2])
    assert all(c['env']['DEVTOOL_SOURCE_COMMIT'] == f.target for c in f.calls[2:])
    assert all(c['env']['DEVTOOL_SOURCE_TREE'] == f.tree for c in f.calls)
    assert f.observe()['qualified']


def test_full_source_identity_does_not_ignore_docs(make):
    f = make(changed='README.md', full=True)
    first, second = f.host('pull_request'), f.host('push')
    assert first['build_input_sha256'] != second['build_input_sha256'] and second['mode'] == 'executed'


@pytest.mark.parametrize('field,value', [('argv', ['pytest', '-x']), ('image_id', 'sha256:'+'a'*64),
                                         ('image', 'fixture/image@sha256:'+'a'*64), ('scope', 'linux/arm64'),
                                         ('workflow_sha256', 'd'*64), ('producer_sha256', 'e'*64)])
def test_execution_identity_changes_fingerprint(make, field, value):
    f = make(); g = deepcopy(f.gate); g[field] = value
    assert fingerprint(f, f.target, g) != fingerprint(f, f.target)


@pytest.mark.parametrize('field,value', [('environment', {'BUILD_MODE': 'optimized'}),
                                         ('toolchain_probes', [{'name': 'python', 'argv': ['python', '--version'], 'stdout_sha256': 'e'*64}]),
                                         ('file_roles', {**ROLES, 'version.txt': 'build-config'}),
                                         ('source_paths', ['*'])])
def test_reviewed_build_contract_changes_fingerprint(make, field, value):
    f = make(); g = deepcopy(f.gate); g['build_inputs'][field] = value
    assert fingerprint(f, f.target, g) != fingerprint(f, f.target)


@pytest.mark.parametrize('fault', ['missing', 'extra', 'glob', 'overlap', 'duplicate', 'outside', 'missing-role-selection', 'bad-role',
                                   'secret', 'ambient', 'loader', 'reserved', 'interpolation', 'non-string', 'metadata',
                                   'empty-probes', 'unbound-probe', 'duplicate-probe', 'bad-probe-command'])
def test_policy_refuses_ambiguous_or_ambient_inputs(make, fault):
    f = make(); gate = deepcopy(f.gate); row = gate['build_inputs']
    if fault == 'missing': row.pop('source_paths')
    elif fault == 'extra': row['network'] = 'unrestricted'
    elif fault == 'glob': row['source_paths'] = ['src/*']
    elif fault == 'overlap': row['source_paths'].append('src/main.py')
    elif fault == 'duplicate': row['source_paths'].append('src')
    elif fault == 'outside': row['source_paths'].append('../private')
    elif fault == 'missing-role-selection': row['source_paths'].remove('requirements.lock')
    elif fault == 'bad-role': row['file_roles']['requirements.lock'] = 'unchecked'
    elif fault == 'secret': row['environment']['API_TOKEN'] = 'value'
    elif fault == 'ambient': row['environment']['GITHUB_SHA'] = 'x'
    elif fault == 'loader': row['environment']['LD_PRELOAD'] = 'x'
    elif fault == 'reserved': row['environment']['HOME'] = '/src'
    elif fault == 'interpolation': row['environment']['BUILD_MODE'] = '${HOST_ENV}'
    elif fault == 'non-string': row['environment']['BUILD_MODE'] = 1
    elif fault == 'metadata': row['git_metadata'] = 'mutable-tags'
    elif fault == 'empty-probes': row['toolchain_probes'] = []
    elif fault == 'unbound-probe': row['toolchain_probes'][0]['stdout_sha256'] = 'latest'
    elif fault == 'duplicate-probe': row['toolchain_probes'].append(deepcopy(row['toolchain_probes'][0]))
    elif fault == 'bad-probe-command': row['toolchain_probes'][0]['argv'] = ['bad\0arg']
    with pytest.raises(reuse.GitHubActionsError):
        reuse.reviewed_build_inputs(gate)


@pytest.mark.parametrize('fault', ['wrong', 'oversized'])
def test_probe_refusal_never_publishes_or_executes_gate(make, fault):
    f = make(); f.probe = b'wrong' if fault == 'wrong' else b'x'*(reuse.MAX_PROBE_OUTPUT+1)
    with pytest.raises(reuse.GitHubActionsError): f.host('pull_request')
    assert len(f.calls) == 1 and not (f.tmp/'pull_request'/'source-reuse.json').exists()


@pytest.mark.parametrize('fault', ['digest', 'algorithm', 'schema', 'original-digest', 'original-tree', 'provider-truncated'])
def test_native_readback_rejects_forged_v3_evidence(make, fault):
    f = make(); f.host('pull_request'); push = f.host('push')
    if fault == 'digest': push['build_input_sha256'] = 'a'*64
    elif fault == 'algorithm': push['fingerprint_algorithm'] = 'unknown'
    elif fault == 'schema': push['schema'] = reuse.RECURSIVE_SCHEMA
    elif fault == 'original-digest': push['original']['build_input_sha256'] = 'a'*64
    elif fault == 'original-tree': push['original']['source_tree'] = 'b'*40
    elif fault == 'provider-truncated': f.api.trees[f.tree]['truncated'] = True
    f.api.put(102, push)
    assert not f.observe()['qualified']


@pytest.mark.parametrize('path', [WF, reuse.POLICY])
def test_excluded_workflow_or_policy_change_cannot_admit_original(make, path):
    f = make(changed=path)
    # Even though the gate projection is unchanged, altered producer authority
    # must never be admitted. Test provider revalidation directly as well as PR refusal.
    with pytest.raises(reuse.ERRORS): f.host('pull_request')
    identity = f.tested_tree
    with pytest.raises(reuse.GitHubActionsError):
        reuse.provider_build_inputs(f.root, f.api, f.policy, f.gate, f.tested, identity)


def test_missing_selected_input_refuses_before_execution(make):
    f = make(paths=['not-present'], roles={})
    with pytest.raises(reuse.GitHubActionsError): f.host('pull_request')
    assert not f.calls


def test_projection_rejects_symlink_to_excluded_source(make):
    f = make(); (f.root/'src'/'docs').symlink_to('../README.md')
    sha = commit(f.root, 'link to excluded file')
    identity, modules = reuse.recursive_checkout(f.root, sha, f.gate, parent_repository=SLUG)
    recursive = reuse.recursive_manifest_digest(SLUG, 99, identity, modules)
    dest = f.tmp/'projection'; dest.mkdir()
    with pytest.raises(reuse.GitHubActionsError):
        reuse.source_snapshot(f.root, sha, dest, f.gate, recursive_policy=f.policy, expected_digest=recursive)


def test_recursive_gitlink_projection_preserves_actual_lfs_and_nested_sources(recursive_fixture):  # noqa: F811
    f = recursive_fixture
    gate = deepcopy(f.gate); gate['input_contract'] = reuse.FINGERPRINT_CONTRACT
    gate['build_inputs'] = inputs(['deps/middle']); gate['build_inputs']['file_roles'] = {}
    expected = f.provider(); dest = f.tmp/'projected'; dest.mkdir()
    reuse.source_snapshot(f.root, f.head, dest, gate, recursive_policy=f.policy, expected_digest=expected)
    assert not (dest/'source').exists() and not (dest/'root-link').exists()
    assert (dest/'deps/middle/vendor/leaf/leaf.txt').read_text() == 'leaf\n'
    assert (dest/'deps/middle/vendor/leaf/link').read_text() == 'leaf\n'
    assert not list(dest.rglob('.git'))


def test_fingerprint_refuses_legacy_record_shape(make):
    f = make()
    with pytest.raises(reuse.GitHubActionsError):
        reuse.record_binding(f.policy, f.gate, f.target, f.tree, IMAGE_ID, 102, 1, 'push', 'a'*64)
    legacy = deepcopy(f.gate); legacy['input_contract'] = reuse.RECURSIVE_CONTRACT
    with pytest.raises(reuse.GitHubActionsError):
        reuse.record_binding(f.policy, legacy, f.target, f.tree, IMAGE_ID, 102, 1, 'push', 'a'*64, 'b'*64)


def test_bounded_probe_real_process_stdout_and_limit():
    assert reuse.bounded_probe([sys.executable, '-c', 'print("version")'], 5) == b'version\n'
    # A real process writing more than the limit is stopped, not buffered or
    # accepted as a partial output digest.
    with pytest.raises(reuse.GitHubActionsError, match='exceeds limit'):
        reuse.bounded_probe([sys.executable, '-c', 'import sys;sys.stdout.buffer.write(b"x"*1048576)'], 5)


def test_bounded_probe_real_process_timeout_and_nonzero():
    with pytest.raises(subprocess.TimeoutExpired):
        reuse.bounded_probe([sys.executable, '-c', 'import time;time.sleep(5)'], 0.1)
    with pytest.raises(subprocess.CalledProcessError) as failure:
        reuse.bounded_probe([sys.executable, '-c', 'raise SystemExit(7)'], 5)
    assert failure.value.returncode == 7


def test_bounded_probe_exact_limit_and_stderr_isolation():
    command = f'import sys;sys.stdout.buffer.write(b"x"*{reuse.MAX_PROBE_OUTPUT});sys.stderr.write("not version")'
    assert reuse.bounded_probe([sys.executable, '-c', command], 5) == b'x'*reuse.MAX_PROBE_OUTPUT


def test_nested_selected_role_and_ancestor_tree_fingerprints(recursive_fixture):  # noqa: F811
    f = recursive_fixture
    gate = deepcopy(f.gate); gate['input_contract'] = reuse.FINGERPRINT_CONTRACT
    selected = 'deps/middle/vendor/leaf/leaf.txt'
    gate['build_inputs'] = inputs([selected]); gate['build_inputs']['file_roles'] = {selected: 'external-vendored'}
    policy_path = f.root/reuse.POLICY
    doc = json.loads(policy_path.read_text()); doc['gates'] = [gate]; policy_path.write_text(json.dumps(doc))
    sha = commit(f.root, 'reviewed v3 nested selection')
    policy = reuse.load_policy(f.root, sha, sha, SLUG, 99, BRANCH)
    identity = git(f.root, 'rev-parse', sha+'^{tree}')
    f.api.refresh(SLUG, f.root, sha, 99)
    recursive, original = reuse.verified_build_inputs(f.root, f.api, policy, gate, sha, identity)
    dest = f.tmp/'nested-only'; dest.mkdir()
    reuse.source_snapshot(f.root, sha, dest, gate, recursive_policy=policy, expected_digest=recursive)
    assert (dest/selected).read_text() == 'leaf\n'
    assert sorted(p.relative_to(dest).as_posix() for p in dest.rglob('*') if p.is_file()) == [selected]
    assert not (dest/'deps/middle/middle.txt').exists()
    inventory, modules = reuse.provider_recursive_inventory(f.root, f.api, policy, gate, identity)
    for index in range(len(modules)):
        altered = deepcopy(modules); altered[index]['tree'] = 'a'*40
        other = reuse.recursive_manifest_digest(SLUG, 99, identity, altered)
        assert reuse.build_input_fingerprint(policy, gate, sha, identity, inventory, other, modules=altered) != original
    # Even when selected file bytes and the root tree are unchanged, an
    # inconsistent provider mapping of a child commit is not equivalent.
    key = '/repos/fixture/leaf/git/commits/'+f.leaf_sha
    git(f.leaf, 'config', 'user.name', 'fixture'); git(f.leaf, 'config', 'user.email', 'fixture@example.invalid')
    (f.leaf/'extra').write_text('provider inconsistent mapping')
    alternate = commit(f.leaf, 'alternate child tree')
    new_tree, new_inventory, _ = provider_objects(f.leaf, alternate)
    git(f.leaf, 'checkout', '--detach', f.leaf_sha)
    # Checkout leaves the fixture's materialized LFS payload unchanged because
    # the LFS pointer is unchanged between commits.
    f.api.objects['/repos/fixture/leaf/git/trees/'+new_tree+'?recursive=1'] = new_inventory
    f.api.objects[key]['tree']['sha'] = new_tree
    assert reuse.provider_build_inputs(f.root, f.api, policy, gate, sha, identity)[1] != original
    with pytest.raises(reuse.ERRORS):
        reuse.verified_build_inputs(f.root, f.api, policy, gate, sha, identity)


def test_independent_gate_projections_do_not_share_global_source_fingerprint(make):
    f = make(changed='README.md')
    docs_gate = deepcopy(f.gate); docs_gate['id'] = 'docs'
    docs_gate['build_inputs'] = inputs(['README.md']); docs_gate['build_inputs']['file_roles'] = {}
    docs_policy = deepcopy(f.policy); docs_policy['workflow_git_blobs']['docs'] = docs_policy['workflow_git_blobs']['source']
    assert fingerprint(f, f.tested) == fingerprint(f, f.target)
    assert fingerprint(f, f.tested, docs_gate, policy=docs_policy) != fingerprint(f, f.target, docs_gate, policy=docs_policy)


def test_selected_executable_mode_changes_fingerprint(make):
    f = make(); (f.root/'src'/'main.py').chmod(0o755)
    sha = commit(f.root, 'mode change')
    assert fingerprint(f, sha) != fingerprint(f, f.target)


def test_missing_original_v3_evidence_falls_back_to_fresh(make):
    f = make(); f.host('pull_request'); f.api.records.pop(101)
    push = f.host('push')
    assert push['mode'] == 'executed' and len(f.calls) == 4 and f.observe()['qualified']


def test_v3_probe_cleanup_on_failure(tmp_path, monkeypatch):
    root = tmp_path/'source'; root.mkdir(); cidfile = tmp_path/'cid'; calls = []
    def broken(args, timeout):
        cidfile.write_text('a'*64)
        raise subprocess.TimeoutExpired(args, timeout)
    def cleanup(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0)
    monkeypatch.setattr(reuse, 'bounded_probe', broken)
    monkeypatch.setattr(subprocess, 'run', cleanup)
    with pytest.raises(subprocess.TimeoutExpired):
        reuse.run_capsule(root, cidfile, {'scope': 'linux/amd64'}, IMAGE_ID, ['python', '--version'],
                          reuse.CAPSULE_ENV, capture=True, timeout=0.1)
    assert calls == [['docker', 'rm', '-f', 'a'*64]]


def test_native_postmerge_v3_keeps_provider_push_and_reused_gate_independent(make, monkeypatch):
    from devtool import delivery_pr_merge, delivery_postmerge_policy
    f = make(changed='README.md')
    f.host('pull_request'); f.host('push')
    required = {'Source CI': 42}
    monkeypatch.setattr(delivery_pr_merge, 'load_policy', lambda *a, **k: SimpleNamespace(workflow_ids=required))
    monkeypatch.setattr(delivery_postmerge_policy, 'load_push_policy', lambda *a, **k: {'required': required})
    def observe():
        return delivery_pr_merge._postmerge(f.api, f.binding, f.proof, f.root)
    observed = observe()
    assert observed['push_workflows_verified'] and observed['postmerge_policy_qualified']
    assert observed['source_reuse']['gates'][0]['state'] == 'INPUT_EQUIVALENT_REUSED'
    f.api.rows[101]['conclusion'] = 'failure'
    observed = observe()
    assert observed['push_workflows_verified'] and not observed['postmerge_policy_qualified']
    f.api.push_run_ids = []
    observed = observe()
    assert not observed['push_workflows_verified'] and not observed['postmerge_policy_qualified']
