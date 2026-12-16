"""QRE01: real recursive Git object/checkouts and provider/capsule boundary tests."""
from base64 import b64encode
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from devtool import source_reuse as reuse
from test_eor13_source_reuse import BRANCH, IMAGE, IMAGE_ID, Provider, REPO, SLUG, WF, WORKFLOW, commit, git

MID = 'fixture/middle'
LEAF = 'fixture/leaf'
ROSTER = [
    {'path': 'deps/middle', 'repository': MID, 'repository_id': 100},
    {'path': 'deps/middle/vendor/leaf', 'repository': LEAF, 'repository_id': 101},
]
LFS = b'large pinned fixture\0\xff'
EXECUTE = reuse.execute_capsule


def init(path):
    path.mkdir()
    git(path, 'init', '-b', BRANCH)
    git(path, 'config', 'user.name', 'fixture')
    git(path, 'config', 'user.email', 'fixture@example.invalid')
    return path


def pointer(data):
    return f'version https://git-lfs.github.com/spec/v1\noid sha256:{hashlib.sha256(data).hexdigest()}\nsize {len(data)}\n'.encode()


def provider_objects(root, commit_id):
    """Provider fixture comes from Git, not the production tree verifier."""
    tree_id = git(root, 'rev-parse', commit_id + '^{tree}')
    data = subprocess.check_output(['git', '-C', str(root), 'ls-tree', '-r', '-t', '-l', '-z', commit_id])
    entries = []
    blobs = {}
    for raw in data.split(b'\0'):
        if not raw:
            continue
        info, filename = raw.split(b'\t', 1)
        mode, kind, sha, size = info.decode().split()
        row = {'path': filename.decode(), 'mode': mode, 'type': kind, 'sha': sha}
        if kind == 'blob':
            row['size'] = int(size)
            if row['path'] == '.gitmodules':
                content = subprocess.check_output(['git', '-C', str(root), 'cat-file', 'blob', sha])
                blobs[sha] = {'sha': sha, 'encoding': 'base64', 'size': len(content), 'content': b64encode(content).decode()}
        entries.append(row)
    return tree_id, {'sha': tree_id, 'truncated': False, 'tree': entries}, blobs


class RecursiveProvider(Provider):
    def __init__(self, f):
        super().__init__(f)
        self.objects = {}
        self.refresh(SLUG, f.root, f.target, 99)
        self.refresh(MID, f.middle, f.mid_sha, 100)
        self.refresh(LEAF, f.leaf, f.leaf_sha, 101)

    def refresh(self, slug, root, sha, rid):
        identity, inventory, blobs = provider_objects(root, sha)
        self.objects[f'/repos/{slug}'] = {'id': rid, 'full_name': slug}
        self.objects[f'/repos/{slug}/git/trees/{identity}?recursive=1'] = inventory
        parents = git(root, 'show', '-s', '--format=%P', sha).split()
        if slug != SLUG:
            self.objects[f'/repos/{slug}/git/commits/{sha}'] = {'sha': sha, 'tree': {'sha': identity}, 'parents': [{'sha': p} for p in parents]}
        for oid, blob in blobs.items():
            self.objects[f'/repos/{slug}/git/blobs/{oid}'] = blob

    def _get(self, path):
        if path in self.objects:
            self.reads.append(path)
            row = self.objects[path]
            if row is None:
                raise reuse.GitHubActionsError('Provider object unavailable')
            return deepcopy(row)
        return super()._get(path)


@pytest.fixture
def recursive_fixture(tmp_path, monkeypatch):
    seed = init(tmp_path/'leaf-seed')
    (seed/'leaf.txt').write_text('leaf\n')
    (seed/'asset').write_bytes(pointer(LFS))
    (seed/'run.sh').write_text('#!/bin/sh\nexit 0\n')
    (seed/'run.sh').chmod(0o755)
    (seed/'link').symlink_to('leaf.txt')
    (seed/'.gitignore').write_text('ignored\n')
    leaf_sha = commit(seed, 'leaf')
    mid_seed = init(tmp_path/'middle-seed')
    (mid_seed/'middle.txt').write_text('middle\n')
    git(mid_seed, '-c', 'protocol.file.allow=always', 'submodule', 'add', str(seed), 'vendor/leaf')
    git(mid_seed, 'config', '-f', '.gitmodules', 'submodule.vendor/leaf.url', '../leaf.git')
    mid_sha = commit(mid_seed, 'middle')
    root = init(tmp_path/'repo')
    git(root, '-c', 'protocol.file.allow=always', 'submodule', 'add', str(mid_seed), 'deps/middle')
    git(root, 'config', '-f', '.gitmodules', 'submodule.deps/middle.url', 'https://github.com/' + MID + '.git')
    middle = root/'deps/middle'
    git(middle, '-c', 'protocol.file.allow=always', '-c', 'submodule.vendor/leaf.url='+str(seed), 'submodule', 'update', '--init', '--recursive')
    leaf = middle/'vendor/leaf'
    git(middle, 'remote', 'set-url', 'origin', 'https://github.com/' + MID + '.git')
    git(leaf, 'remote', 'set-url', 'origin', 'https://github.com/' + LEAF + '.git')
    # Simulate a previously verified LFS checkout, not a pointer-only checkout.
    (leaf/'asset').write_bytes(LFS)
    (root/'root-link').symlink_to('deps/middle/vendor/leaf/leaf.txt')
    (root/'source').write_text('base')
    (root/'.gitattributes').write_text('source export-ignore\n')
    wf = root/WF
    wf.parent.mkdir(parents=True)
    wf.write_bytes(WORKFLOW)
    gate = {'id': 'source', 'workflow_id': 42, 'workflow_name': 'Source CI', 'workflow_path': WF,
            'workflow_sha256': reuse.digest(WORKFLOW), 'job': 'Capsule', 'step': 'Source gate',
            'image': IMAGE, 'image_id': IMAGE_ID, 'producer_sha256': reuse.producer_sha256(),
            'argv': ['pytest', '-q'], 'scope': 'linux/amd64', 'input_contract': reuse.RECURSIVE_CONTRACT,
            'submodules': deepcopy(ROSTER)}
    policy_file = root/reuse.POLICY
    policy_file.parent.mkdir()
    policy_file.write_text(json.dumps({'schema_version': 1, 'repository': SLUG, 'repository_id': 99, 'base_branch': BRANCH, 'gates': [gate]}))
    base = commit(root, 'base')
    git(root, 'checkout', '-b', 'feature')
    (root/'source').write_text('feature')
    head = commit(root, 'head')
    identity = git(root, 'rev-parse', 'HEAD^{tree}')
    tested = git(root, 'commit-tree', identity, '-p', base, '-p', head, '-m', 'synthetic')
    target = git(root, 'commit-tree', identity, '-p', base, '-p', head, '-m', 'actual')
    f = SimpleNamespace(root=root, tmp=tmp_path, base=base, head=head, tested=tested, target=target, tree=identity,
                        gate=gate, middle=middle, leaf=leaf, leaf_sha=leaf_sha, mid_sha=mid_sha, seed=seed)
    f.policy = reuse.load_policy(root, base, head, SLUG, 99, BRANCH)
    f.binding = {'repository': SLUG, 'base': BRANCH, 'base_sha': base, 'head_sha': head, 'source_tree': identity, 'number': 7}
    f.proof = {'repository_id': 99, 'merge_commit': target}
    f.push_policy = {'required': {'Source CI': 42, 'Other': 43}}
    f.evidence = {'runs': [{'workflow_id': 42, 'run_id': 102, 'attempt': 1}, {'workflow_id': 43, 'run_id': 500, 'attempt': 1}]}
    f.api = RecursiveProvider(f)
    def download(client, slug, aid, output, expected, expected_size):
        location = client.artifact_download_location(slug, aid)
        data = Path(location).read_bytes()
        output.write_bytes(data)
        output.chmod(0o600)
        if reuse.digest(data) != expected or len(data) != expected_size:
            output.unlink()
            raise reuse.RecoveryArchiveCorrupt("fixture archive differs")
        return {"archive_bytes": len(data)}
    monkeypatch.setattr('devtool.actions_artifacts.recover_archive', download)
    monkeypatch.setenv('DEVTOOL_XDG_DIR', str(tmp_path/'proof-state'))
    monkeypatch.setattr(reuse, 'capsule_image', lambda g: IMAGE_ID)
    f.calls = []
    actual_run = subprocess.run
    def run(args, **kwargs):
        if args[0] != 'docker':
            return actual_run(args, **kwargs)
        assert args[1] == 'run' and '--read-only' in args and args[args.index('--network') + 1] == 'none'
        mount = args[args.index('--mount') + 1]
        snapshot = Path(mount.split(',')[1].removeprefix('source='))
        assert (snapshot/'root-link').read_text() == 'leaf\n'
        assert (snapshot/'deps/middle/vendor/leaf/asset').read_bytes() == LFS
        assert not list(snapshot.rglob('.git'))
        f.calls.append(args)
        return subprocess.CompletedProcess(args, 0)
    monkeypatch.setattr(subprocess, 'run', run)
    event_path = tmp_path/'event.json'
    event_path.write_text(json.dumps({'number': 7, 'pull_request': {'base': {'sha': base, 'ref': BRANCH, 'repo': REPO}, 'head': {'sha': head, 'ref': 'feature', 'repo': REPO}}}))
    def host(event):
        folder = tmp_path/event
        folder.mkdir(exist_ok=True)
        output = folder/'source-reuse.json'
        source = tested if event == 'pull_request' else target
        git(root, 'checkout', '--detach', source)
        ref = 'refs/pull/7/merge' if event == 'pull_request' else 'refs/heads/main'
        env = {'GITHUB_REPOSITORY': SLUG, 'GITHUB_REPOSITORY_ID': '99', 'GITHUB_SHA': source, 'GITHUB_EVENT_NAME': event,
               'RUNNER_OS': 'Linux', 'RUNNER_ARCH': 'X64', 'GITHUB_RUN_ID': '101' if event == 'pull_request' else '102',
               'GITHUB_RUN_ATTEMPT': '1', 'GITHUB_WORKFLOW_REF': SLUG+'/'+WF+'@'+ref, 'GITHUB_REF': ref, 'GITHUB_EVENT_PATH': str(event_path)}
        result = reuse.hosted(root, gate['id'], output, env, f.api)
        assert json.loads(output.read_text()) == result
        f.api.put(result['run_id'], result)
        return result
    f.host = host
    f.observe = lambda: reuse.observe(root, f.api, f.binding, f.proof, f.push_policy, f.evidence)
    f.local = lambda: reuse.recursive_checkout(root, f.head, gate, parent_repository=SLUG)
    f.provider = lambda: reuse.provider_recursive_digest(root, f.api, f.policy, gate, f.tree)
    return f


def test_recursive_snapshot_matches_provider_and_is_deterministic(recursive_fixture):
    f = recursive_fixture
    tree, modules = f.local()
    expected_modules = [{**ROSTER[0], 'commit': f.mid_sha, 'tree': git(f.middle, 'rev-parse', 'HEAD^{tree}')},
                        {**ROSTER[1], 'commit': f.leaf_sha, 'tree': git(f.leaf, 'rev-parse', 'HEAD^{tree}')}]
    assert tree == f.tree and sorted(modules, key=lambda row: row['path']) == expected_modules
    expected = hashlib.sha256(json.dumps({'schema': 'devtool.recursive-source.v1', 'repository': SLUG, 'repository_id': 99,
                                        'tree': tree, 'submodules': expected_modules}, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    assert f.provider() == expected
    snapshots = []
    for name, sha in [('one', f.tested), ('two', f.target)]:
        dest = f.tmp/name
        dest.mkdir()
        reuse.source_snapshot(f.root, sha, dest, f.gate, recursive_policy=f.policy, expected_digest=expected)
        rows = []
        for path in sorted(dest.rglob('*')):
            info = path.lstat()
            rows.append((path.relative_to(dest).as_posix(), info.st_mode, info.st_mtime_ns,
                         os.readlink(path) if path.is_symlink() else path.read_bytes() if path.is_file() else None))
        assert (dest/'source').read_text() == 'feature'  # not changed by export-ignore
        assert (dest/'deps/middle/vendor/leaf/run.sh').stat().st_mode & 0o777 == 0o755
        assert (dest/'deps/middle/vendor/leaf/link').is_symlink()
        assert (dest/'deps/middle/vendor/leaf/asset').read_bytes() == LFS
        assert not list(dest.rglob('.git'))
        snapshots.append(rows)
    assert snapshots[0] == snapshots[1] and all(row[2] == 0 for row in snapshots[0])


def test_pr_push_native_reuse_with_recursive_source(recursive_fixture):
    f = recursive_fixture
    first = f.host('pull_request')
    second = f.host('push')
    assert first['schema'] == second['schema'] == reuse.RECURSIVE_SCHEMA
    assert first['recursive_source_sha256'] == second['recursive_source_sha256'] == f.provider()
    assert first['mode'] == 'executed' and second['mode'] == 'reused' and len(f.calls) == 1
    assert second['original']['recursive_source_sha256'] == first['recursive_source_sha256']
    # The native observer authenticates provider objects; it must not fetch or mutate submodules.
    shutil.rmtree(f.middle)
    result = f.observe()
    assert result['qualified'] and result['gates'][0]['state'] == 'TREE_EQUIVALENT_REUSED'
    assert result['gates'][0]['recursive_source_sha256'] == first['recursive_source_sha256']
    assert not f.middle.exists()
    f.api.objects['/repos/' + LEAF]['id'] = 102
    assert not f.observe()['qualified']


@pytest.mark.parametrize('fault', ['missing', 'nested-missing', 'head', 'dirty', 'assume-unchanged', 'staged', 'ignored', 'untracked', 'mode', 'origin', 'symlink-root', 'symlink-metadata', 'lfs-pointer', 'lfs-tampered', 'symlink-changed'])
def test_local_checkout_refuses_unsafe_or_dirty_submodule(recursive_fixture, fault):
    f = recursive_fixture
    if fault == 'missing': shutil.rmtree(f.middle)
    elif fault == 'nested-missing': shutil.rmtree(f.leaf)
    elif fault == 'head':
        git(f.leaf, 'config', 'user.name', 'fixture'); git(f.leaf, 'config', 'user.email', 'fixture@example.invalid')
        git(f.leaf, 'commit', '--allow-empty', '-m', 'different HEAD')
    elif fault == 'dirty': (f.leaf/'leaf.txt').write_text('xxxx\n')
    elif fault == 'assume-unchanged':
        git(f.leaf, 'update-index', '--assume-unchanged', 'leaf.txt'); (f.leaf/'leaf.txt').write_text('xxxx\n')
    elif fault == 'staged':
        (f.leaf/'leaf.txt').write_text('xxxx\n'); git(f.leaf, 'add', 'leaf.txt'); (f.leaf/'leaf.txt').write_text('leaf\n')
    elif fault == 'ignored': (f.leaf/'ignored').write_text('extra')
    elif fault == 'untracked': (f.leaf/'extra').write_text('extra')
    elif fault == 'mode': (f.leaf/'run.sh').chmod(0o644)
    elif fault == 'origin': git(f.leaf, 'remote', 'set-url', 'origin', 'https://github.com/foreign/leaf.git')
    elif fault == 'symlink-root':
        shutil.rmtree(f.leaf); f.leaf.symlink_to(f.seed, target_is_directory=True)
    elif fault == 'symlink-metadata':
        (f.leaf/'.git').rename(f.leaf/'.git-real'); (f.leaf/'.git').symlink_to('.git-real')
    elif fault == 'lfs-pointer': (f.leaf/'asset').write_bytes(pointer(LFS))
    elif fault == 'lfs-tampered': (f.leaf/'asset').write_bytes(b'X'*len(LFS))
    elif fault == 'symlink-changed':
        (f.leaf/'link').unlink(); (f.leaf/'link').symlink_to('run.sh')
    with pytest.raises(reuse.ERRORS): f.local()


@pytest.mark.parametrize('fault', ['wrong-id', 'missing-commit', 'wrong-tree', 'truncated', 'omitted-entry', 'blob-tampered', 'duplicate-entry', 'missing-nested-review'])
def test_provider_refuses_incomplete_or_untrusted_recursive_identity(recursive_fixture, fault):
    f = recursive_fixture
    leaf_tree = git(f.leaf, 'rev-parse', 'HEAD^{tree}')
    mid_tree = git(f.middle, 'rev-parse', 'HEAD^{tree}')
    leaf_inventory = f.api.objects[f'/repos/{LEAF}/git/trees/{leaf_tree}?recursive=1']
    if fault == 'wrong-id': f.api.objects['/repos/' + LEAF]['id'] = 111
    elif fault == 'missing-commit': f.api.objects[f'/repos/{LEAF}/git/commits/{f.leaf_sha}'] = None
    elif fault == 'wrong-tree': f.api.objects[f'/repos/{LEAF}/git/commits/{f.leaf_sha}']['tree']['sha'] = mid_tree; f.api.objects[f'/repos/{LEAF}/git/trees/{mid_tree}?recursive=1'] = leaf_inventory
    elif fault == 'truncated': leaf_inventory['truncated'] = True
    elif fault == 'omitted-entry': leaf_inventory['tree'].pop()
    elif fault == 'blob-tampered':
        key = next(key for key in f.api.objects if key.startswith(f'/repos/{MID}/git/blobs/'))
        f.api.objects[key]['content'] = b64encode(b'forged').decode()
    elif fault == 'duplicate-entry': leaf_inventory['tree'].append(deepcopy(leaf_inventory['tree'][0]))
    elif fault == 'missing-nested-review': f.gate['submodules'].pop()
    with pytest.raises(reuse.GitHubActionsError): f.provider()


@pytest.mark.parametrize('fault', ['digest', 'schema', 'missing-binding'])
def test_recursive_original_receipt_fault_requires_fresh_execution(recursive_fixture, fault):
    f = recursive_fixture
    first = f.host('pull_request')
    if fault == 'digest': first['recursive_source_sha256'] = 'f'*64
    elif fault == 'schema': first['schema'] = reuse.SCHEMA
    else: first.pop('recursive_source_sha256')
    f.api.put(101, first)
    second = f.host('push')
    assert second['mode'] == 'executed' and len(f.calls) == 2 and f.observe()['qualified']


def test_dirty_submodule_cannot_publish_even_with_existing_receipt(recursive_fixture):
    f = recursive_fixture
    f.host('pull_request')
    (f.leaf/'leaf.txt').write_text('xxxx\n')
    with pytest.raises(reuse.ERRORS): f.host('push')
    assert not (f.tmp/'push'/'source-reuse.json').exists()
    assert len(f.calls) == 1


@pytest.mark.parametrize('target', ['/etc/passwd', '../escape', '.git/config', 'root-link', 'missing'])
def test_unsafe_snapshot_symlink_refused(recursive_fixture, target):
    f = recursive_fixture
    (f.root/'bad-link').symlink_to(target)
    sha = commit(f.root, 'unsafe link')
    with pytest.raises(reuse.GitHubActionsError):
        reuse.recursive_checkout(f.root, sha, f.gate, parent_repository=SLUG)


@pytest.mark.parametrize('url', ['file:///tmp/leaf', 'https://github.com.evil/fixture/leaf', 'https://user@github.com/fixture/leaf', 'https://github.com/fixture/leaf?x=1', '../../../outside'])
def test_unreviewed_submodule_urls_refused(url):
    with pytest.raises(reuse.GitHubActionsError): reuse.github_slug(url, MID)


def test_legacy_contract_still_refuses_recursive_gitlinks(recursive_fixture):
    f = recursive_fixture
    with pytest.raises(reuse.GitHubActionsError): reuse.source_entries(f.root, f.head)
    dest = f.tmp/'no-binding'
    dest.mkdir()
    with pytest.raises(reuse.GitHubActionsError): reuse.source_snapshot(f.root, f.head, dest, f.gate)
    assert not list(dest.iterdir())


def test_capsule_refuses_mismatched_recursive_binding(recursive_fixture):
    f = recursive_fixture
    with pytest.raises(reuse.GitHubActionsError):
        EXECUTE(f.root, f.head, f.gate, IMAGE_ID, recursive_policy=f.policy, expected_digest='a'*64)
    assert not f.calls


def test_missing_promisor_object_is_not_fetched(tmp_path):
    origin = init(tmp_path/'origin')
    (origin/'source').write_text('do not fetch')
    sha = commit(origin, 'source')
    blob = git(origin, 'rev-parse', sha+':source')
    git(origin, 'config', 'uploadpack.allowFilter', 'true')
    clone = tmp_path/'partial'
    subprocess.run(['git', '-c', 'protocol.file.allow=always', 'clone', '--filter=blob:none', '--no-checkout', origin.as_uri(), str(clone)], check=True, capture_output=True)
    before = git(clone, 'rev-list', '--objects', '--missing=print', 'HEAD')
    assert '?'+blob in before
    with pytest.raises(reuse.NativePreflightError): reuse.recursive_git(clone, 'cat-file', 'blob', blob)
    assert git(clone, 'rev-list', '--objects', '--missing=print', 'HEAD') == before


@pytest.mark.parametrize('url', ['https://github.com/fixture/leaf.git', 'git@github.com:fixture/leaf.git', 'ssh://git@github.com/fixture/leaf.git', '../leaf.git'])
def test_canonical_repository_identity(url):
    assert reuse.github_slug(url, MID) == LEAF


def test_effective_origin_rewrite_refused(recursive_fixture):
    f = recursive_fixture
    git(f.leaf, 'config', 'url.https://github.com/foreign/leaf.git.insteadOf', 'https://github.com/fixture/leaf.git')
    with pytest.raises(reuse.GitHubActionsError): f.local()


def test_changed_gitlink_commit_invalidates_even_when_child_tree_is_identical(recursive_fixture):
    f = recursive_fixture
    before = f.provider()
    old_tree = git(f.leaf, 'rev-parse', 'HEAD^{tree}')
    for repo in (f.leaf, f.middle):
        git(repo, 'config', 'user.name', 'fixture'); git(repo, 'config', 'user.email', 'fixture@example.invalid')
    git(f.leaf, 'commit', '--allow-empty', '-m', 'same bytes, different identity')
    leaf_sha = git(f.leaf, 'rev-parse', 'HEAD')
    assert leaf_sha != f.leaf_sha and git(f.leaf, 'rev-parse', 'HEAD^{tree}') == old_tree
    git(f.middle, 'add', 'vendor/leaf'); git(f.middle, 'commit', '-m', 'new leaf pin')
    mid_sha = git(f.middle, 'rev-parse', 'HEAD')
    git(f.root, 'add', 'deps/middle'); git(f.root, 'commit', '-m', 'new middle pin')
    sha = git(f.root, 'rev-parse', 'HEAD')
    new_tree = git(f.root, 'rev-parse', 'HEAD^{tree}')
    f.api.refresh(SLUG, f.root, sha, 99)
    f.api.refresh(MID, f.middle, mid_sha, 100)
    f.api.refresh(LEAF, f.leaf, leaf_sha, 101)
    after = reuse.verified_recursive_checkout(f.root, sha, f.api, f.policy, f.gate, new_tree)
    assert after != before and new_tree != f.tree


@pytest.mark.parametrize('fault', ['missing-roster', 'duplicate', 'bad-id', 'unsafe-path', 'legacy-extra', 'candidate-change'])
def test_recursive_policy_refuses_unreviewed_or_invalid_roster(recursive_fixture, fault):
    f = recursive_fixture
    path = f.root/reuse.POLICY
    doc = json.loads(path.read_text()); gate = doc['gates'][0]
    if fault == 'missing-roster': gate.pop('submodules')
    elif fault == 'duplicate': gate['submodules'].append(deepcopy(gate['submodules'][0]))
    elif fault == 'bad-id': gate['submodules'][0]['repository_id'] = True
    elif fault == 'unsafe-path': gate['submodules'][0]['path'] = '../outside'
    elif fault == 'legacy-extra': gate['input_contract'] = reuse.LEGACY_CONTRACT
    elif fault == 'candidate-change': gate['submodules'][0]['repository_id'] = 777
    path.write_text(json.dumps(doc)); sha = commit(f.root, 'policy change')
    with pytest.raises(reuse.GitHubActionsError):
        reuse.load_policy(f.root, f.base if fault == 'candidate-change' else sha, sha, SLUG, 99, BRANCH)
