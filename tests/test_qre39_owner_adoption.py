"""QRE39 owner adoption: exact native receipts and independently pinned review."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from devtool import launcher_v4_author as author, launcher_v4_package as p
from devtool import launcher_v4_owner_adoption as adoption
from devtool.launcher_v4_install import build
from tests.test_launcher_v4_declarative import (  # noqa: F401 -- fixture registration
    git, init, profile, runtime, target_for,
)

ROOT = Path(__file__).resolve().parents[1]


def next_config(repo, conf):
    cfg = copy.deepcopy(conf)
    cfg.update(base_commit=git(repo, 'rev-parse', 'HEAD'), base_tree=git(repo, 'rev-parse', 'HEAD^{tree}'),
               entry='two', milestone='M2', name='showcase-owner-successor')
    cfg['roadmap']['milestones'].append({'id': 'M2', 'title': 'Successor'})
    (repo/'value.txt').write_text('next\n')
    (repo/'tests/test_value.py').write_text("from pathlib import Path\ndef test_value():\n    assert Path('value.txt').read_text() == 'next\\n'\n")
    git(repo, 'add', '.'); git(repo, 'commit', '-m', 'next')
    cfg.update(post_commit=git(repo, 'rev-parse', 'HEAD'), post_tree=git(repo, 'rev-parse', 'HEAD^{tree}'))
    return cfg


def review_files(folder, old, observation, config, evidence, artifact):
    obs = folder/'owner-observation.json'; obs.write_bytes(p.canonical(observation))
    review = folder/'owner-review.json'
    review.write_bytes(p.canonical({'schema': adoption.REVIEW, 'decision': 'ADOPT',
        'observation_sha256': p.sha(obs.read_bytes()), 'package_sha256': old.digest,
        'qualification_sha256': p.sha(evidence.read_bytes()), 'owner_root': observation['identity']['root'],
        'revoked_sha256': [], 'successor_commit': config['post_commit'], 'successor_tree': config['post_tree'],
        'successor_entry': config['entry'], 'successor_milestone': config['milestone']}))
    return {'observation_path': obs, 'observation_sha256': p.sha(obs.read_bytes()), 'review_path': review,
            'review_sha256': p.sha(review.read_bytes()), 'qualification_path': evidence, 'artifact_path': artifact}


def rewrite_review(args, **changes):
    path = args['review_path']; original = json.loads(path.read_bytes()); original.update(changes)
    path.write_bytes(p.canonical(original)); args['review_sha256'] = p.sha(path.read_bytes())


def rewrite_observation(args, obs, *, repin=True):
    args['observation_path'].write_bytes(p.canonical(obs))
    if repin:
        args['observation_sha256'] = p.sha(args['observation_path'].read_bytes())
        rewrite_review(args, observation_sha256=args['observation_sha256'])


@pytest.fixture(scope='module')
def applied_owner(tmp_path_factory, runtime):
    """One real native apply is shared across read-only negative controls."""
    folder = tmp_path_factory.mktemp('owner-adoption')
    private = folder/'private'; init(private)
    (private/'tests').mkdir(); (private/'tests/test_value.py').write_text(
        "from pathlib import Path\ndef test_value():\n    assert Path('value.txt').read_text() == 'new\\n'\n")
    (private/'value.txt').write_text('old\n'); git(private, 'add', '.'); git(private, 'commit', '-m', 'base')
    git(private, 'switch', '-c', 'feature/reference')
    base, tree = git(private, 'rev-parse', 'HEAD'), git(private, 'rev-parse', 'HEAD^{tree}')
    (private/'value.txt').write_text('new\n'); git(private, 'add', '.'); git(private, 'commit', '-m', 'private author metadata')
    conf = {'schema': author.AUTHOR_SCHEMA, 'project': 'Private Showcase reference', 'repository': 'example/showcase-private',
            'branch': 'feature/reference', 'base_branch': 'main', 'base_commit': base, 'base_tree': tree,
            'post_commit': git(private, 'rev-parse', 'HEAD'), 'post_tree': git(private, 'rev-parse', 'HEAD^{tree}'),
            'runtime_commit': git(runtime, 'rev-parse', 'HEAD'), 'runtime_tree': git(runtime, 'rev-parse', 'HEAD^{tree}'),
            'entry': 'one', 'milestone': 'M1', 'roadmap': {'id': 'showcase-private', 'revision': '1',
            'milestones': [{'id': 'M1', 'title': 'Reference'}]}, 'name': 'showcase-owner-fixture',
            'commit_message': 'feat: actual owner commit', 'pr_title': 'Private reference', 'pr_body': '', 'validation': profile()}
    raw = author.author(private, runtime, conf); old = p.load_bytes(raw, p.sha(raw))
    archive = folder/'first.zip'; archive.write_bytes(raw)
    launcher = folder/'launcher.pyz'; launcher.write_bytes(build(ROOT))
    target = target_for(folder, private, conf)
    env = dict(os.environ, DEVTOOL_XDG_DIR=str(folder/'native-state'), XDG_STATE_HOME=str(folder/'state'),
               XDG_DATA_HOME=str(folder/'data'), PATH=str(Path(sys.executable).parent)+os.pathsep+os.environ['PATH'])
    result = subprocess.run([sys.executable, '-I', '-B', str(launcher), 'apply', '--package', str(archive),
        '--sha256', old.digest, '--repo', str(target), '--runtime', str(runtime), '--runtime-commit', conf['runtime_commit'],
        '--runtime-tree', conf['runtime_tree'], '--json', '--approve-apply'], env=env, capture_output=True, timeout=240)
    evidence = folder/'native-result.json'; evidence.write_bytes(result.stdout)
    (folder/'native-result.stderr').write_bytes(result.stderr)
    assert result.returncode == 0, (result.stdout, result.stderr)
    observed = json.loads(result.stdout); assert observed['native_result_verified']
    assert git(target, 'rev-parse', 'HEAD') != conf['post_commit']
    assert git(target, 'rev-parse', 'HEAD^{tree}') == conf['post_tree']
    return target, old, conf, evidence, Path(observed['native']['data']['session']['overlay']['path']), env


@pytest.fixture
def adoption_case(applied_owner, tmp_path, monkeypatch):
    owner, old, conf, evidence, artifact, env = applied_owner
    for key in ('DEVTOOL_XDG_DIR', 'XDG_STATE_HOME', 'XDG_DATA_HOME'):
        monkeypatch.setenv(key, env[key])
    obs = adoption.observe(owner, old)
    repo = tmp_path/'successor'; subprocess.run(['git', 'clone', '-q', str(owner), str(repo)], check=True)
    git(repo, 'remote', 'set-url', 'origin', 'https://github.com/example/showcase-private.git')
    git(repo, 'config', 'user.name', 'Successor author'); git(repo, 'config', 'user.email', 'fixture@example.invalid')
    cfg = next_config(repo, conf)
    args = review_files(tmp_path, old, obs, cfg, evidence, artifact)
    return owner, repo, old, cfg, obs, args, conf


def test_real_owner_commit_adoption(adoption_case, runtime):
    owner, repo, old, cfg, obs, args, private = adoption_case
    observed = adoption.verify_adoption(repo, old, cfg, **args)
    assert observed['source_commit'] != private['post_commit']
    assert observed['source_commit'] == git(owner, 'rev-parse', 'HEAD')
    assert not observed['replay_authorized'] and not observed['qualification_granted']
    raw = author.author(repo, runtime, cfg, predecessor=old, owner_adoption=args)
    new = p.load_bytes(raw, p.sha(raw))
    assert new.native()[0]['source']['source_sha'] == observed['source_commit']
    assert new.previous == old.digest
    assert all(new.members[k] == v for k, v in old.members.items() if k.startswith('payloads/'))
    assert author.author(repo, runtime, cfg, predecessor=old, owner_adoption=args) == raw
    assert git(owner, 'rev-parse', 'HEAD') == obs['identity']['source_sha']
    assert not git(owner, 'status', '--porcelain')


@pytest.mark.parametrize('fault', ['unreviewed', 'wrong-parent', 'wrong-tree', 'wrong-receipt', 'wrong-artifact',
    'wrong-branch', 'wrong-repository', 'wrong-root', 'missing-object', 'revoked', 'other-successor',
    'intervening', 'wrong-package', 'wrong-proof', 'wrong-history'])
def test_adoption_refuses(adoption_case, fault):
    owner, repo, old, cfg, obs, args, private = adoption_case
    before = git(owner, 'rev-parse', 'HEAD')
    if fault == 'unreviewed':
        obs['receipt']['history_id'] = 'f'*32; rewrite_observation(args, obs, repin=False)
    elif fault == 'wrong-parent':
        obs['receipt']['source_commit'] = private['post_commit']; rewrite_observation(args, obs)
    elif fault == 'wrong-tree':
        obs['identity']['source_tree'] = 'a'*40; rewrite_observation(args, obs)
    elif fault == 'wrong-receipt':
        obs['receipt']['commit'] = private['post_commit']; rewrite_observation(args, obs)
    elif fault == 'wrong-artifact':
        obs['receipt']['artifact_sha256'] = 'f'*64; rewrite_observation(args, obs)
    elif fault == 'wrong-branch':
        obs['identity']['branch'] = 'feature/other'; rewrite_observation(args, obs)
    elif fault == 'wrong-repository':
        obs['identity']['repository'] = 'example/other'; rewrite_observation(args, obs)
    elif fault == 'wrong-root':
        obs['identity']['root'] = '/other/worktree'; rewrite_observation(args, obs)
    elif fault == 'missing-object':
        cfg['base_commit'] = obs['identity']['source_sha'] = obs['receipt']['commit'] = '1'*40; rewrite_observation(args, obs)
    elif fault == 'revoked':
        rewrite_review(args, revoked_sha256=[obs['receipt']['transaction_sha256']])
    elif fault == 'other-successor':
        cfg['entry'] += '-foreign'
    elif fault == 'intervening':
        git(repo, 'commit', '--allow-empty', '-m', 'intervening')
        cfg['post_commit'] = git(repo, 'rev-parse', 'HEAD'); rewrite_review(args, successor_commit=cfg['post_commit'])
    elif fault == 'wrong-package':
        rewrite_review(args, package_sha256='b'*64)
    elif fault == 'wrong-history':
        obs['receipt']['history_id'] = 'b'*32; rewrite_observation(args, obs)
    elif fault == 'wrong-proof':
        rewrite_review(args, qualification_sha256='c'*64)
    with pytest.raises((ValueError, RuntimeError)):
        adoption.verify_adoption(repo, old, cfg, **args)
    assert git(owner, 'rev-parse', 'HEAD') == before
    assert not git(owner, 'status', '--porcelain')


def test_copied_tree_cannot_export_owner_receipt(adoption_case, tmp_path):
    owner, _, old, _, _, _, _ = adoption_case
    copied = tmp_path/'copied'; subprocess.run(['git', 'clone', '-q', str(owner), str(copied)], check=True)
    git(copied, 'remote', 'set-url', 'origin', 'https://github.com/example/showcase-private.git')
    with pytest.raises((ValueError, RuntimeError)):
        adoption.observe(copied, old)
