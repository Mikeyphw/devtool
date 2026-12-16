"""Ordinary publication reconciliation over real Git objects and a provider fixture."""
from copy import deepcopy
from pathlib import Path
import subprocess

import pytest

from devtool import qualification_published_source as published

REPO = 'fixture/project'
IDENT = {'full_name': REPO, 'id': 123}


def git(root, *args):
    return subprocess.check_output(['git', '-C', str(root), *args], text=True).strip()


class Provider:
    def __init__(self, root, base, head):
        self.root = root
        self.refs = {'main': base, 'feature/test': head}
        self.pr = {'number': 7, 'state': 'open', 'merged': False, 'merge_commit_sha': None,
                   'head': {'sha': head, 'ref': 'feature/test', 'repo': IDENT},
                   'base': {'sha': base, 'ref': 'main', 'repo': IDENT}}

    def _get(self, path):
        from urllib.parse import unquote
        prefix = '/repos/' + REPO
        assert path.startswith(prefix)
        part = path[len(prefix):]
        if not part:
            return dict(IDENT)
        if part == '/pulls/7':
            return deepcopy(self.pr)
        if part.startswith('/branches/'):
            return {'commit': {'sha': self.refs[unquote(part[10:])]}}
        if part.startswith('/git/commits/'):
            sha = part.split('/')[-1]
            return {'sha': sha, 'tree': {'sha': git(self.root, 'rev-parse', sha + '^{tree}')},
                    'parents': [{'sha': p} for p in git(self.root, 'rev-list', '--parents', '-n', '1', sha).split()[1:]]}
        raise KeyError(part)


@pytest.fixture
def setup(tmp_path):
    root = tmp_path / 'repo'; root.mkdir()
    git(root, 'init', '-q', '-b', 'main')
    git(root, 'config', 'user.name', 'Test'); git(root, 'config', 'user.email', 'test@example.invalid')
    git(root, 'remote', 'add', 'origin', 'https://github.com/' + REPO + '.git')
    (root / 'data').write_text('base'); git(root, 'add', '.'); git(root, 'commit', '-qm', 'base')
    base = git(root, 'rev-parse', 'HEAD'); git(root, 'checkout', '-qb', 'feature/test')
    (root / 'data').write_text('post'); git(root, 'commit', '-qam', 'planned')
    head = git(root, 'rev-parse', 'HEAD'); tree = git(root, 'rev-parse', 'HEAD^{tree}')
    api = Provider(root, base, head)
    args = {'repository': REPO, 'repository_id': 123, 'branch': 'feature/test', 'base_branch': 'main',
            'planned_commit': head, 'planned_tree': tree, 'predecessor': base, 'pr_number': 7}
    return root, api, args


def observe(setup):
    root, api, args = setup
    out = published.reconcile(root, api, **args)
    assert not out['qualified'] and not out['native_adopted'] and not out['skip_authorized']
    return out


def test_exact(setup):
    assert observe(setup)['state'] == 'UNCHANGED'


def test_metadata_equivalent(setup):
    root, api, args = setup
    sha = git(root, 'commit-tree', args['planned_tree'], '-p', args['predecessor'], '-m', 'owner metadata')
    api.refs['feature/test'] = api.pr['head']['sha'] = sha
    result = observe(setup)
    assert result['state'] == 'EQUIVALENT_DIRECT_CHILD'
    assert result['preimage']['commit'] == sha


def test_advanced_and_merged(setup):
    root, api, _ = setup
    git(root, 'commit', '--allow-empty', '-qm', 'advanced')
    head = git(root, 'rev-parse', 'HEAD'); api.refs['feature/test'] = api.pr['head']['sha'] = head
    assert observe(setup)['state'] == 'ADVANCED_KNOWN'
    git(root, 'checkout', '-q', 'main'); git(root, 'merge', '--no-ff', '-qm', 'merge', head)
    merge = git(root, 'rev-parse', 'HEAD'); git(root, 'commit', '--allow-empty', '-qm', 'later main')
    api.refs['main'] = git(root, 'rev-parse', 'HEAD')
    api.pr.update(state='closed', merged=True, merge_commit_sha=merge)
    result = observe(setup)
    assert result['state'] == 'ALREADY_INTEGRATED'
    assert result['preimage']['commit'] == api.refs['main']


@pytest.mark.parametrize('fault', ['repo', 'association', 'dirty', 'hidden', 'base-drift', 'missing', 'diverged', 'unmerged', 'false-merge'])
def test_refusals(setup, fault):
    root, api, args = setup
    if fault == 'repo': git(root, 'remote', 'set-url', 'origin', 'https://github.com/foreign/repo.git')
    if fault == 'association': api.pr['head']['ref'] = 'other'
    if fault == 'dirty': (root / 'data').write_text('dirty')
    if fault == 'hidden': git(root, 'update-index', '--assume-unchanged', 'data')
    if fault == 'base-drift': api.refs['main'] = args['planned_commit']
    if fault == 'missing': args['planned_commit'] = 'a' * 40
    if fault == 'diverged': api.refs['feature/test'] = api.pr['head']['sha'] = args['predecessor']
    if fault == 'unmerged': api.pr['state'] = 'closed'
    if fault == 'false-merge': api.pr.update(state='closed', merged=True, merge_commit_sha=args['predecessor'])
    assert observe(setup)['state'] == 'REFUSED'


def test_race(setup, monkeypatch):
    root, api, args = setup
    original = api._get
    reads = 0
    def get(path):
        nonlocal reads
        if path.endswith('/pulls/7'):
            reads += 1
            if reads == 2:
                api.pr['head']['ref'] = 'other'
        return original(path)
    monkeypatch.setattr(api, '_get', get)
    assert observe(setup)['state'] == 'REFUSED'
