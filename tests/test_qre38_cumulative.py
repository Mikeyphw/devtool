"""QRE38 incremental native orchestration and fail-closed lineage controls."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from devtool import launcher_v4_author as author, launcher_v4_package as p
from devtool import launcher_v4_cumulative as cumulative
from devtool.launcher_v4_install import build
from tests.test_launcher_v4_declarative import (  # noqa: F401 -- fixture registration
    git, reference, runtime, target_for,
)

ROOT = Path(__file__).resolve().parents[1]


def successor(repo, config, old, runtime, *, fail=False):
    conf = copy.deepcopy(config)
    conf.update(base_commit=git(repo, 'rev-parse', 'HEAD'),
                base_tree=git(repo, 'rev-parse', 'HEAD^{tree}'),
                entry='two', milestone='M2', name='showcase-increment-two')
    conf['roadmap']['milestones'].append({'id': 'M2', 'title': 'Second milestone'})
    conf['commit_message'] = 'feat: second increment' + (' negative control' if fail else '')
    (repo/'value.txt').write_text('second\n')
    (repo/'tests/test_value.py').write_text(
        'from pathlib import Path\ndef test_value():\n'
        f'    assert Path("value.txt").read_text() == {("wrong" if fail else "second") + chr(10)!r}\n')
    git(repo, 'add', '.'); git(repo, 'commit', '-m', conf['commit_message'])
    conf.update(post_commit=git(repo, 'rev-parse', 'HEAD'), post_tree=git(repo, 'rev-parse', 'HEAD^{tree}'))
    raw = author.author(repo, runtime, conf, predecessor=old)
    return p.load_bytes(raw, p.sha(raw)), conf, raw


def test_lineage_exact_direct_child_and_historical_bytes(reference, runtime):
    repo, conf = reference
    raw = author.author(repo, runtime, conf); old = p.load_bytes(raw, p.sha(raw))
    new, second, _ = successor(repo, conf, old, runtime)
    assert cumulative.review_lineage(repo, new) == [
        {'entry': 'one', 'milestone': 'M1', 'source_commit': conf['base_commit'],
         'commit': conf['post_commit'], 'tree': conf['post_tree']}]
    assert second['base_commit'] == conf['post_commit']
    assert all(new.members[name] == value for name, value in old.members.items() if name.startswith('payloads/'))


def test_intervening_same_tree_commit_refuses(reference, runtime):
    repo, conf = reference
    raw = author.author(repo, runtime, conf); old = p.load_bytes(raw, p.sha(raw))
    git(repo, 'commit', '--allow-empty', '-m', 'unrelated intervening commit')
    with pytest.raises(p.PackageError, match='exact direct native commit'):
        successor(repo, conf, old, runtime)


def test_gap_or_repeat_refuses(reference, runtime):
    repo, conf = reference
    raw = author.author(repo, runtime, conf); old = p.load_bytes(raw, p.sha(raw))
    conf['roadmap']['milestones'].append({'id': 'gap', 'title': 'Intervening milestone'})
    with pytest.raises(p.PackageError, match='without gaps or repeats'):
        successor(repo, conf, old, runtime)


def test_no_receipt_no_advance(reference, runtime, monkeypatch, tmp_path):
    repo, conf = reference
    raw = author.author(repo, runtime, conf); old = p.load_bytes(raw, p.sha(raw))
    new, second, _ = successor(repo, conf, old, runtime)
    target = tmp_path/'copied-tree'; subprocess.run(['git', 'clone', '-q', str(repo), str(target)], check=True)
    git(target, 'remote', 'set-url', 'origin', 'https://github.com/'+conf['repository']+'.git')
    git(target, 'switch', '-C', conf['branch'], second['base_commit'])
    monkeypatch.setenv('DEVTOOL_XDG_DIR', str(tmp_path/'empty-state'))
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path/'empty-xdg'))
    with pytest.raises(p.PackageError, match='predecessor session missing'):
        cumulative.verify_applied_prefix(target, new)
    assert git(target, 'rev-parse', 'HEAD') == second['base_commit']
    assert not git(target, 'status', '--porcelain')


def test_real_two_increment_native_lifecycle(reference, runtime, tmp_path):
    """Two native commits, a separate failing successor, and no apply replay."""
    repo, conf = reference
    first_raw = author.author(repo, runtime, conf); first = p.load_bytes(first_raw, p.sha(first_raw))
    first_archive = tmp_path/'first.zip'; first_archive.write_bytes(first_raw)
    executable = tmp_path/'launcher.pyz'; executable.write_bytes(build(ROOT))
    target = target_for(tmp_path, repo, conf)
    env = dict(os.environ, DEVTOOL_XDG_DIR=str(tmp_path/'native-state'),
               XDG_STATE_HOME=str(tmp_path/'state'), XDG_DATA_HOME=str(tmp_path/'data'),
               PATH=str(Path(sys.executable).parent)+os.pathsep+os.environ['PATH'])

    def invoke(action, archive, *flags, successful=True):
        argv = [sys.executable, '-I', '-B', str(executable), action, '--package', str(archive),
                '--sha256', p.sha(archive.read_bytes()), '--repo', str(target), '--runtime', str(runtime),
                '--runtime-commit', conf['runtime_commit'], '--runtime-tree', conf['runtime_tree'], '--json', *flags]
        result = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=240)
        (tmp_path/f'{action}-{archive.stem}-{len(list(tmp_path.glob("*.observation")))}.observation').write_text(result.stdout+'\n'+result.stderr)
        assert (result.returncode == 0) == successful, (result.stdout, result.stderr)
        observation = json.loads(result.stdout)
        assert observation['native_result_verified'], observation
        return observation['native']['data']

    one = invoke('apply', first_archive, '--approve-apply')['session']
    first_commit = git(target, 'rev-parse', 'HEAD')
    assert one['head_sha'] == first_commit and one['remote_verified'] is False
    assert git(target, 'rev-parse', 'HEAD^{tree}') == conf['post_tree']

    def make_second(name, *, fail):
        checkout = tmp_path/name
        subprocess.run(['git', 'clone', '-q', str(target), str(checkout)], check=True)
        git(checkout, 'remote', 'set-url', 'origin', 'https://github.com/example/showcase-private.git')
        git(checkout, 'config', 'user.name', 'Fixture author'); git(checkout, 'config', 'user.email', 'fixture@example.invalid')
        new, cfg, raw = successor(checkout, conf, first, runtime, fail=fail)
        archive = tmp_path/(name+'.zip'); archive.write_bytes(raw)
        assert cfg['base_commit'] == first_commit
        assert all(new.members[k] == v for k, v in first.members.items() if k.startswith('payloads/'))
        return archive, cfg

    transition = ('--approve-transition', '--predecessor', str(first_archive))
    failure, _ = make_second('failing', fail=True)
    refused = invoke('apply', failure, '--approve-apply', *transition, successful=False)
    assert refused.get('apply_failure'), refused
    assert git(target, 'rev-parse', 'HEAD') == first_commit
    assert git(target, 'rev-parse', 'HEAD^{tree}') == conf['post_tree']
    assert not git(target, 'status', '--porcelain')
    success, cfg = make_second('success', fail=False)
    two = invoke('apply', success, '--approve-apply', *transition)
    second = two['session']
    assert git(target, 'rev-parse', 'HEAD^') == first_commit
    assert git(target, 'rev-parse', 'HEAD^{tree}') == cfg['post_tree']
    assert first_commit != second['head_sha'] and not second['remote_verified']
    for key in ('history_id', 'transaction_id', 'operation_id'):
        assert one['native_apply'][key] != second['native_apply'][key]
    assert one['id'] != second['id']
    assert two['cumulative']['verified_prefix'][0]['session_id'] == one['id']
    assert first_archive.read_bytes() == first_raw
    continued = invoke('lifecycle', success, *transition)
    assert continued['operation'] == 'continued' and not continued['operation_replayed']
    assert continued['session']['id'] == second['id']
    # Outer launcher refuses historical mutation before native invocation.
    result = subprocess.run([sys.executable, '-I', '-B', str(executable), 'apply', '--package', str(success),
                             '--sha256', p.sha(success.read_bytes()), '--repo', str(target), '--runtime', str(runtime),
                             '--runtime-commit', conf['runtime_commit'], '--runtime-tree', conf['runtime_tree'],
                             '--json', '--entry', 'one', '--approve-apply', *transition], env=env,
                            capture_output=True, text=True, timeout=60)
    assert result.returncode != 0
    assert git(target, 'rev-parse', 'HEAD') == second['head_sha'] and not git(target, 'status', '--porcelain')
