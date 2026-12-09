"""Native receipt continuity across real Git worktrees and process exit."""
from copy import deepcopy
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from devtool import ci24_receipts as r, qualification_workflows as q
from devtool.actions_dispatch import _durable_record
from devtool.github_actions import GitHubActionsError
from tests.test_qualification_workflows import PrApi, FakeApi, fake_artifacts, SLUG


def git(root, *args):
    return subprocess.check_output(['git', '-C', str(root), *args], text=True).strip()


@pytest.fixture
def source(tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path / 'state'))
    monkeypatch.setenv('DEVTOOL_XDG_DIR', str(tmp_path / 'custom'))
    root = tmp_path / 'repo'
    root.mkdir()
    git(root, 'init', '-b', 'feature/source')
    git(root, 'config', 'user.name', 'Test')
    git(root, 'config', 'user.email', 'test@example.invalid')
    git(root, 'remote', 'add', 'origin', 'https://github.com/Mikeyphw/devtool.git')
    (root / 'file').write_text('source\n')
    git(root, 'add', 'file')
    git(root, 'commit', '-m', 'source')
    head = git(root, 'rev-parse', 'HEAD')
    tree = git(root, 'rev-parse', 'HEAD^{tree}')
    other = tmp_path / 'other'
    git(root, 'worktree', 'add', '--force', str(other), 'feature/source')
    monkeypatch.setattr(q.ci24_profiles, 'bind', lambda *a: None)
    monkeypatch.setattr(q.ci24_profiles, 'verify_devtool_roster', lambda *a: None)
    return root, other, head, tree


def store(source, *, second=False):
    root, other, head, tree = source
    return r.Store(other if second else root, head, 'feature/source', SLUG, tree)


def record(source, run_id=1234, pr=None):
    root, _, head, _ = source
    return dict(schema=1, kind='ci24', repository=SLUG, repo_root=str(root),
                source_sha=head, branch='feature/source', workflow=q.WORKFLOW,
                workflow_id=42, event='workflow_dispatch' if pr is None else 'pull_request',
                pr_number=pr, run_id=run_id, state='DISPATCHED_UNOBSERVED',
                request_id='a'*32, run_correlated=True, qualified_release=False)


def legacy(s, row, base):
    path = base / 'qualification-workflows' / r.digest(row['repo_root'].encode())[:20] / (s.head+'-ci24.json')
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _durable_record(path, row)
    return path


def test_manual_and_two_prs_across_real_worktrees(source, tmp_path, monkeypatch):
    root, other, head, _ = source
    manual = FakeApi(head)
    calls = []
    def dispatch(*args, **kw):
        if kw.get('execute'):
            calls.append(1)
        return dict(pre_dispatch_sha=head, workflow_id=42, workflow_path='.github/workflows/'+q.WORKFLOW,
                    request_id='c'*32, run_id=1234)
    monkeypatch.setattr(q, 'dispatch_workflow', dispatch)
    q.ci24_start(root, client=manual, slug=SLUG)
    fake_artifacts(monkeypatch, tmp_path, head)
    class MultiPr(PrApi):
        def _get(self, path):
            number = int(path.rsplit('/', 1)[-1])
            row = super()._get('/pulls/9')
            return {**row, 'number':number, 'head':{**row['head'], 'sha':head}}
        def get_run(self, slug, rid):
            row = super().get_run(slug, rid)
            row['pull_requests'][0]['number'] = rid - 2000
            return row
    api = MultiPr()
    api.sha = api.pr_sha = head
    api.rows = [2009, 2010]
    for number in (9,10):
        q.ci24_adopt_pr(other, pr_number=number, client=api, slug=SLUG)
        result = q.ci24_resume(root, pr_number=number, client=api, slug=SLUG)
        assert result['ci_verified'] and result['run_id'] == 2000+number
    assert q.ci24_resume(other, explicit_run_id=1234, client=manual, slug=SLUG)['ci_verified']
    assert calls == [1]
    with pytest.raises(GitHubActionsError, match='Ambiguous'):
        q.ci24_resume(root, client=manual, slug=SLUG)
    status = q.qualify_status(other)
    assert status['ci24'] == 'AMBIGUOUS_CONTEXTS'
    assert {row['run_id'] for row in status['ci24_contexts']} == {1234,2009,2010}
    assert all(row['last_recorded_only'] for row in status['ci24_contexts'])
    with pytest.raises(GitHubActionsError, match='NEVER dispatch twice'):
        q.ci24_start(other, client=manual, slug=SLUG)
    assert calls == [1]
    moved = tmp_path/'relocated'
    git(root, 'worktree', 'move', str(other), str(moved))
    assert q.ci24_resume(moved, pr_number=9, client=api, slug=SLUG)['ci_verified']


def test_exact_legacy_duplicates_preserved_on_migration(source):
    s = store(source)
    row = record(source)
    paths = [legacy(s,row,base) for base in s.roots]
    originals = [path.read_bytes() for path in paths]
    assert originals[0] == originals[1]
    moved = store(source, second=True)
    with moved.locked():
        old = moved.select()
        assert not old.canonical and len(old.legacy) == 2
        saved = moved.save({**old.row, 'run_attempt':1, 'repository_id':81}, old)
        assert saved.canonical and len(saved.legacy) == 2
    assert [path.read_bytes() for path in paths] == originals
    assert s.select().path == saved.path
    _durable_record(paths[1], {**row, 'run_id':999})
    with pytest.raises(GitHubActionsError, match='Conflicting'):
        s.select()
    assert saved.path.exists()


def test_equal_v2_alias_retained_under_one_owner(source):
    s = store(source)
    with s.locked():
        saved = s.save(record(source),None)
    alias = s._scope(s.roots[1]) / saved.path.name
    shutil.copy2(saved.path, alias)
    original = alias.read_bytes()
    with s.locked():
        selected = s.select()
        advanced = s.save({**selected.row,'run_attempt':1},selected)
    assert advanced.path == saved.path and alias.read_bytes() == original
    assert s.select().row['run_attempt'] == 1
    alias.unlink()
    with pytest.raises(GitHubActionsError, match='alias changed or disappeared'):
        s.select()


@pytest.mark.parametrize('change', [{'run_id':999},{'run_attempt':2},{'workflow_id':99},{'repository_id':82}])
def test_binding_is_immutable(source,change):
    s = store(source)
    with s.locked():
        previous = s.save({**record(source),'run_attempt':1,'repository_id':81},None)
        before = previous.path.read_bytes()
        with pytest.raises(GitHubActionsError, match='binding conflict'):
            s.save({**previous.row,**change},previous)
        assert previous.path.read_bytes() == before
        with pytest.raises(GitHubActionsError, match='another receipt context'):
            s.save(record(source,pr=9),None)
        assert len(s.entries()) == 1


@pytest.mark.parametrize('mode',['symlink','permissions','hardlink','tamper'])
def test_invalid_receipt_is_not_mutated(source,tmp_path,mode):
    s = store(source)
    with s.locked():
        saved = s.save(record(source),None)
    path = saved.path
    if mode == 'symlink':
        target = tmp_path/'original.json'
        path.rename(target)
        path.symlink_to(target)
    elif mode == 'permissions':
        path.chmod(0o644)
    elif mode == 'hardlink':
        os.link(path,tmp_path/'hardlink')
    else:
        row = deepcopy(r.read(path)[1]);row['record']['run_id'] = 999
        _durable_record(path,row)
    before = path.read_bytes()
    with pytest.raises(GitHubActionsError):
        s.entries()
    assert path.read_bytes() == before


def test_cross_worktree_process_interruption_retains_lock_evidence(source):
    s = store(source)
    script = '''import sys, time\nfrom devtool.ci24_receipts import Store\ns = Store(*sys.argv[1:])\nwith s.locked():\n print('locked',flush=True)\n time.sleep(60)\n'''
    args = [str(s.root),s.head,s.branch,s.slug,s.tree]
    child = subprocess.Popen([sys.executable,'-c',script,*args],stdout=subprocess.PIPE,text=True,
                             cwd=Path(__file__).resolve().parents[1])
    try:
        import select
        assert select.select([child.stdout],[],[],10)[0]
        assert child.stdout.readline().strip() == 'locked'
        with pytest.raises(GitHubActionsError, match='active'):
            with store(source,second=True).locked():
                pytest.fail('concurrent lock granted')
    finally:
        child.kill(); child.wait(timeout=10);child.stdout.close()
    second = store(source,second=True)
    with second.locked():
        retained = list((second.active/'interrupted-locks').glob('*.json'))
        assert retained
        for path in retained:
            row = r.read(path)[1]
            assert row['owner']['pid'] == child.pid
            assert hashlib.sha256(bytes.fromhex(row['original_hex'])).hexdigest() == row['original_sha256']
        second.save(record(source),None)
    assert s.select().row['run_id'] == 1234


def test_unknown_legacy_lock_never_removed(source):
    s = store(source)
    path = s.roots[0]/'qualification-workflows'/r.digest(str(s.root).encode())[:20]/(s.head+'-ci24.lock')
    path.mkdir(mode=0o700,parents=True)
    path.parent.chmod(0o700)
    with pytest.raises(GitHubActionsError, match='inspect before resume'):
        with s.locked():
            pytest.fail('unknown legacy lock granted')
    assert path.is_dir() and list(path.iterdir()) == []
