"""Common successor behavior with disposable real Git and installed-runner fixtures.

This is independent local qualification, not a declaration of common admission.
The exact predecessor authority must be supplied for the private campaign.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from devtool import launcher_v4_author as author
from test_eor18_carrier_successor import assets, invoke, sha  # noqa: F401
from test_launcher_v4_declarative import git, runtime  # noqa: F401
from tests.test_nls02_native_deletion import candidate as deletion


def outer_for(root, assets, raw):
    common, shared, _ = assets
    builder, foundation = (common / n for n in ('builder.pyz', 'foundation.pyz'))
    data = root / 'data.zip'
    data.write_bytes(raw)
    inner = root / 'inner.pyz'
    outer = root / 'QualifiedFixture.pyz'
    invoke(builder, 'create-inner', '--data', data, '--data-sha256', sha(data), '--shared', shared, '--output', inner)
    bind = ['--foundation', foundation, '--foundation-sha256', sha(foundation), '--inner-sha256', sha(inner)]
    invoke(builder, 'build', *bind, '--inner', inner, '--output', outer)
    invoke(builder, 'verify', *bind, '--artifact', outer, '--artifact-sha256', sha(outer))
    return outer


def env_for(root):
    return dict(os.environ, XDG_STATE_HOME=str(root / 'state'), XDG_DATA_HOME=str(root / 'data'),
                DEVTOOL_XDG_DIR=str(root / 'native-state'), TMPDIR=str(root),
                PATH=str(Path(sys.executable).parent) + os.pathsep + os.environ['PATH'])


def run_for(assets, outer, primary, target, runtime, env, *flags, rc=0, action='run'):
    candidate, _, _ = assets
    argv = [action, '--name', outer.name, '--sha256', sha(outer), '--downloads-dir', outer.parent,
            '--repo', target, '--runtime', runtime, '--json', *flags]
    if primary is not None:
        argv += ['--primary', primary]
    result = invoke(candidate / 'runner.pyz', *argv, env=env, rc=rc, timeout=180)
    return json.loads(result.stdout)


@pytest.mark.parametrize('fail', [False, True])
def test_common_deletion_apply_and_rollback(tmp_path, assets, runtime, fail):
    repo, config, gone, modified = deletion(tmp_path, runtime, count=1, mixed=True, fail=fail)
    outer = outer_for(tmp_path, assets, author.author(repo, runtime, config))
    git(repo, 'switch', 'main')
    git(repo, 'branch', '-f', config['branch'], config['base_commit'])
    target = tmp_path / 'target'
    git(repo, 'worktree', 'add', str(target), config['branch'])
    env = env_for(tmp_path)
    denied = run_for(assets, outer, repo, target, runtime, env, '--no-approve-all', rc=2)
    assert denied['carrier_correlation_verified']
    assert git(target, 'rev-parse', 'HEAD') == config['base_commit']
    args = ('--no-approve-remote', '--no-approve-recovery')
    first = run_for(assets, outer, repo, target, runtime, env, *args, rc=1 if fail else 0)
    assert first['carrier_correlation_verified'] and first['native_result_verified']
    if fail:
        assert git(target, 'rev-parse', 'HEAD') == config['base_commit']
        assert (target / gone[0]).read_bytes() == b'' and (target / gone[0]).stat().st_mode & 0o111
        assert all((target / n).read_bytes() == b'old\n' for n in modified)
        assert not git(target, 'status', '--porcelain')
        return
    head = git(target, 'rev-parse', 'HEAD')
    assert first['postimage_verified'] and git(target, 'rev-parse', 'HEAD^{tree}') == config['post_tree']
    assert all(not (target / n).exists() for n in gone)
    assert all((target / n).read_bytes() == b'new\n' for n in modified)
    again = run_for(assets, outer, repo, target, runtime, env, *args)
    a, b = (x['native']['native']['data'] for x in (first, again))
    assert a['session']['id'] == b['session']['id'] and b['operation_replayed'] is False
    assert git(target, 'rev-parse', 'HEAD') == head and not git(target, 'status', '--porcelain')
    assert not b['session']['remote_verified']


def test_common_reviewed_merge_exact_native_route(tmp_path, assets, runtime):
    source = tmp_path / 'source'; source.mkdir()
    git(source, 'init', '-b', 'main')
    git(source, 'config', 'user.name', 'Fixture'); git(source, 'config', 'user.email', 'fixture@example.invalid')
    git(source, 'remote', 'add', 'origin', 'https://github.com/example/fork.git')
    (source / 'gone').write_text('old'); (source / 'tool').write_text('tool')
    git(source, 'add', '.'); git(source, 'commit', '-m', 'root'); git(source, 'branch', 'upstream')
    (source / 'local').write_text('local'); git(source, 'add', '.'); git(source, 'commit', '-m', 'local')
    base = git(source, 'rev-parse', 'HEAD')
    git(source, 'switch', 'upstream'); (source / 'gone').unlink(); (source / 'tool').chmod(0o755)
    git(source, 'add', '-A'); git(source, 'commit', '-m', 'upstream change'); upstream = git(source, 'rev-parse', 'HEAD')
    git(source, 'switch', '-c', 'feature/merge', base); git(source, 'merge', '--no-ff', '-m', 'reviewed', upstream)
    post = git(source, 'rev-parse', 'HEAD')
    binding = {'schema': 'devtool.reviewed-merge.v1', 'repository': 'example/fork', 'branch': 'feature/merge', 'base_branch': 'main',
               'base_commit': base, 'base_tree': git(source, 'rev-parse', base + '^{tree}'),
               'upstream_commit': upstream, 'upstream_tree': git(source, 'rev-parse', upstream + '^{tree}'),
               'merge_commit': post, 'merge_tree': git(source, 'rev-parse', post + '^{tree}')}
    bundle = tmp_path / 'source.bundle'; git(source, 'bundle', 'create', str(bundle), 'refs/heads/feature/merge', '^' + base)
    config = {'schema': 'devtool.launcher-merge-author.v1', 'project': 'Common qualification merge', 'entry': 'one', 'milestone': 'M1',
              'roadmap': {'id': 'common', 'revision': '1', 'milestones': [{'id': 'M1', 'title': 'Reviewed merge'}]},
              'runtime_commit': git(runtime, 'rev-parse', 'HEAD'), 'runtime_tree': git(runtime, 'rev-parse', 'HEAD^{tree}'),
              'pr_title': 'Common qualification', 'pr_body': 'Local disposable qualification only.'}
    outer = outer_for(tmp_path, assets, author.author_reviewed_merge(source, runtime, config, binding, bundle, sha(bundle)))
    primary = tmp_path / 'primary'
    subprocess.run(['git', 'clone', '--no-local', '--single-branch', '--branch', 'main', str(source), str(primary)], check=True, capture_output=True)
    git(primary, 'remote', 'set-url', 'origin', 'https://github.com/example/fork.git')
    target = tmp_path / 'target'; env = env_for(tmp_path)
    assert subprocess.run(['git', '-C', str(primary), 'cat-file', '-e', post], capture_output=True).returncode != 0
    denied = run_for(assets, outer, primary, target, runtime, env, '--no-approve-all', rc=2)
    assert denied['carrier_correlation_verified'] and not target.exists()
    args = ('--no-approve-remote', '--no-approve-recovery')
    first = run_for(assets, outer, primary, target, runtime, env, *args)
    assert first['native_result_verified'] and first['carrier_correlation_verified'] and first['postimage_verified']
    assert git(target, 'rev-list', '--parents', '-n', '1', 'HEAD').split() == [post, base, upstream]
    assert not (target / 'gone').exists() and git(target, 'ls-tree', 'HEAD', 'tool').startswith('100755 ')
    again = run_for(assets, outer, primary, target, runtime, env, *args)
    a, b = (x['native']['native']['data'] for x in (first, again))
    assert a['session']['id'] == b['session']['id'] and b['operation_replayed'] is False
    assert not b['session']['remote_verified'] and git(target, 'rev-parse', 'HEAD') == post


@pytest.mark.parametrize('mode', ['install', 'wrong-digest', 'conflicting-rollback'])
def test_common_exact_runner_install_and_preservation(tmp_path, assets, mode):
    common, _, authority = assets
    old = authority / 'ordenator-runner-v4.1.9.pyz'
    home = tmp_path / 'home'; dest = home / '.local/bin/ordenator.pyz'; dest.parent.mkdir(parents=True, mode=0o700)
    downloads = tmp_path / 'downloads'; downloads.mkdir(mode=0o700)
    shutil.copyfile(old, dest); dest.chmod(0o600)
    new = downloads / 'ordenator-runner-v4.1.10.pyz'; shutil.copyfile(common / 'runner.pyz', new)
    backup = dest.parent / 'ordenator-v4.1.9.rollback.pyz'
    if mode == 'conflicting-rollback': backup.write_bytes(b'prior unrelated file')
    env = env_for(tmp_path); env['HOME'] = str(home)
    argv = ['run', '--name', new.name, '--sha256', '0'*64 if mode == 'wrong-digest' else sha(new),
            '--downloads-dir', downloads, '--install-runner']
    result = invoke(dest, *argv, env=env, rc=0 if mode == 'install' else 2)
    if mode != 'install':
        assert dest.read_bytes() == old.read_bytes()
        assert (backup.read_bytes() == b'prior unrelated file') if mode == 'conflicting-rollback' else not backup.exists()
        return
    assert 'UPGRADED' in result.stdout and dest.read_bytes() == new.read_bytes() and backup.read_bytes() == old.read_bytes()
    assert 'ALREADY_CURRENT' in invoke(dest, *argv, env=env).stdout
    assert invoke(dest, '--version', env=env).stdout.strip() == '4.1.10' and backup.read_bytes() == old.read_bytes()


def test_missing_hardlink_native_publication(tmp_path, monkeypatch):
    """Use the real no-replace filesystem operation with no Python link API."""
    from devtool import launcher_v4 as ui
    from devtool.native_refusal_transport import Invocation, Offer, _digest
    from devtool.native_refusal import describe
    monkeypatch.delattr(os, 'link', raising=False)
    t = ui.Transcript(tmp_path, 'apply', 'a'*64, tty=False)
    result = {'exit_code': 7, 'native_result_verified': True}
    t.close(result)
    saved = t.path.with_suffix('.receipt.json')
    assert json.loads(saved.read_text()) == result and saved.stat().st_nlink == 1
    root = tmp_path / 'devtool-child-diagnostic-actual'; root.mkdir(mode=0o700)
    offer = Offer(root / 'result.json', 'b'*64, _digest(['delivery']), os.getpid())
    invocation = Invocation(offer); invocation.record(describe('APPLY_APPROVAL_REQUIRED'))
    invocation.finish(2)
    assert offer.read(2) == describe('APPLY_APPROVAL_REQUIRED')
    before = offer.path.read_bytes(); invocation.finish(7)
    assert offer.path.read_bytes() == before and offer.read(7) is None
    assert not (root / 'pending.json').exists()


def test_atomic_publication_no_clobber_and_no_capability(tmp_path, monkeypatch):
    import errno
    from devtool import host_capabilities as host
    from devtool import launcher_v4 as ui
    monkeypatch.delattr(os, 'link', raising=False)
    root = tmp_path / 'private'; root.mkdir(mode=0o700)
    stage = root / 'staged'; stage.write_bytes(b'new'); stage.chmod(0o600)
    dest = root / 'receipt'; dest.write_bytes(b'prior'); dest.chmod(0o600)
    with pytest.raises(FileExistsError): host.publish_atomic_noreplace(stage, dest)
    assert dest.read_bytes() == b'prior' and stage.read_bytes() == b'new'
    # Missing both exclusive primitives is explicitly unavailable, never an
    # unsafe replacing rename or a changed native exit.
    def missing(*_): raise OSError(errno.ENOSYS, 'not supported')
    monkeypatch.setattr(host, '_rename_noreplace', missing)
    with pytest.raises(host.PublicationError): host.publish_atomic_noreplace(stage, root/'new')
    assert not (root/'new').exists() and stage.read_bytes() == b'new'
    t = ui.Transcript(tmp_path, 'apply', 'a'*64, tty=False)
    result = {'exit_code': 7, 'native_result_verified': True}
    ui._close_transcript(t, result)
    assert result['exit_code'] == 7 and result['transcript_incomplete']
    assert not t.path.with_suffix('.receipt.json').exists()


def test_atomic_publication_competing_processes(tmp_path):
    root = tmp_path / 'private'; root.mkdir(mode=0o700)
    for name in ('a', 'b'):
        path = root / name; path.write_text(name); path.chmod(0o600)
    code = ('import os,sys;from pathlib import Path;from devtool.host_capabilities import publish_atomic_noreplace;'
            'del os.link;source=Path(sys.argv[1]);dest=Path(sys.argv[2]);'
            'exec("try:\\n publish_atomic_noreplace(source,dest)\\nexcept FileExistsError:\\n raise SystemExit(3)")')
    children = [subprocess.Popen([sys.executable, '-B', '-c', code, str(root/name), str(root/'receipt')],
                                 cwd=Path(__file__).resolve().parents[1]) for name in ('a','b')]
    assert sorted(p.wait(timeout=15) for p in children) == [0, 3]
    winner = (root/'receipt').read_text(); assert winner in ('a','b')
    assert not (root/winner).exists() and (root/('b' if winner=='a' else 'a')).is_file()
