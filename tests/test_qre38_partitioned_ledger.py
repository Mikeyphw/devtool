"""HF07: native partition history, migration, and exact Git integration."""
from __future__ import annotations

import copy

import pytest

from devtool import milestone_ledger as ledger, milestone_roadmap as roadmap
from devtool import milestone_partitions as parts
from tests.test_qre38_structured_ledger import migrated, put, review, paths
from tests.test_eor14_milestone_ledger import git, repo  # noqa: F401


@pytest.fixture
def enrolled(repo):
    doc = migrated(repo)
    raw = (repo / ledger.LEDGER).read_bytes()
    base = git(repo, 'rev-parse', 'HEAD')
    marker = {'schema': parts.SCHEMA, 'anchor_sha256': ledger.digest(raw), 'source_base': base}
    marker['review'] = review(repo, marker)
    put(repo, parts.MARKER, roadmap.canonical(marker))
    obs = ledger.check(repo, commit_paths=paths(repo))
    assert obs['partitioned'] and obs['record_count'] == len(doc['records'])
    git(repo, 'add', '.'); git(repo, 'commit', '-qm', 'Reviewed partition enrollment')
    assert ledger.check(repo, base=base, committed=True)['ledger_sha256'] == obs['ledger_sha256']
    return repo


def append(root, mid, *, issue=None):
    base = git(root, 'rev-parse', 'HEAD')
    raw = (root / ledger.LEDGER).read_bytes()
    files = parts.tree_files(root, base)
    current = parts.view(root, raw, files, lambda path: ledger.git_file(root, base, path), ancestor=base)
    row = copy.deepcopy(current['anchor']['records'][-1])
    row.update(current['effective']); row.update(milestone=mid, base=base, next=None)
    row['improvements'] = {'state': 'DEFERRED', 'reason': 'Serial shared improvements review'}
    for item in row['roadmap']:
        if item['id'] == mid:
            item['implementation'] = 'SOURCE_COMPLETE'
    if issue is not None:
        row['issues'].append(issue)
    path = 'tests/test_' + mid.lower() + '.py'
    content = b'def test_partition(): assert 2 + 2 == 4\n'
    put(root, path, content)
    row['regression'] = [{'path': path, 'sha256': ledger.digest(content), 'scope': 'Native partition fixture'}]
    entry = {'schema': parts.RECORD, 'anchor_sha256': current['marker']['anchor_sha256'],
             'predecessors': current['pins'], 'record': row}
    dest = parts.record_path(mid)
    put(root, dest, roadmap.canonical(entry))
    return dest, path, entry


def commit_append(root, mid, **kwargs):
    base = git(root, 'rev-parse', 'HEAD')
    dest, path, _ = append(root, mid, **kwargs)
    obs = ledger.check(root, commit_paths=[dest, path])
    assert obs['new_milestones'] == [mid] and not obs['acceptance_verified']
    payload = {name: (root / name).read_bytes() for name in (dest, path)}
    assert ledger.check(root, base=base, payload=payload)['ledger_sha256'] == obs['ledger_sha256']
    git(root, 'add', '.'); git(root, 'commit', '-qm', mid)
    assert ledger.check(root, base=base, committed=True)['ledger_sha256'] == obs['ledger_sha256']
    return git(root, 'rev-parse', 'HEAD')


def test_disjoint_partition_merge(enrolled):
    root = enrolled; initial = git(root, 'rev-parse', 'HEAD')
    anchor = (root / ledger.LEDGER).read_bytes()
    left, right = root.parent / (root.name + '-left'), root.parent / (root.name + '-right')
    git(root, 'worktree', 'add', '-qb', 'left', str(left), initial)
    git(root, 'worktree', 'add', '-qb', 'right', str(right), initial)
    a = commit_append(left, 'QRE41'); b = commit_append(right, 'QRE43')
    git(left, 'merge', '--no-ff', '-m', 'Merge independent partitions', b)
    merge = git(left, 'rev-parse', 'HEAD')
    assert ledger.integration_continuity(root, left=a, right=b, merged=merge)['partitioned']
    observed = ledger.roadmap_plan(root, commit=merge)
    assert {x['id'] for x in observed['settled']} >= {'QRE41', 'QRE43'}
    assert [x['id'] for x in observed['ready']] == ['QRE42']
    assert not observed['dispatch_authorized'] and (left / ledger.LEDGER).read_bytes() == anchor
    final = commit_append(left, 'QRE42')
    assert len(ledger.roadmap_plan(root, commit=final)['partition_records']) == 3


@pytest.mark.parametrize('fault', ['wrong-base','foreign-status','anchor','improvements','missing-record','excluded',
                                  'missing-proof','extra','mode','wrong-anchor','stale-prior','evidence'])
def test_native_refusals(enrolled, fault):
    root = enrolled
    dest, path, entry = append(root, 'QRE41')
    if fault == 'wrong-base':
        entry['record']['base'] = '0'*40
    elif fault == 'foreign-status':
        next(x for x in entry['record']['roadmap'] if x['id']=='QRE43')['implementation'] = 'SOURCE_COMPLETE'
    elif fault == 'anchor':
        with (root / ledger.LEDGER).open('ab') as stream: stream.write(b' ')
    elif fault == 'improvements':
        with (root / ledger.IMPROVEMENTS).open('a') as stream: stream.write('unsafe shared update')
    elif fault == 'missing-record':
        (root / parts.MARKER).unlink()
    elif fault == 'missing-proof':
        marker = ledger.decode((root / parts.MARKER).read_bytes())
        (root / marker['review']['path']).unlink()
    elif fault == 'extra':
        put(root, parts.PREFIX+'unknown.json', b'{}')
    elif fault == 'mode':
        (root / dest).chmod(0o755)
    elif fault == 'wrong-anchor':
        entry['anchor_sha256'] = '0'*64
    elif fault == 'stale-prior':
        entry['predecessors'] = {parts.record_path('QRE43'): '0'*64}
    elif fault == 'evidence':
        put(root, path, b'changed')
    put(root, dest, roadmap.canonical(entry))
    before = git(root, 'rev-parse', 'HEAD')
    with pytest.raises((ValueError, RuntimeError, OSError)):
        ledger.check(root, commit_paths=[path] if fault=='excluded' else None)
    assert git(root, 'rev-parse', 'HEAD') == before


def test_concurrent_issue_conflict_refused(enrolled):
    root = enrolled; base = git(root, 'rev-parse', 'HEAD')
    left, right = root.parent / (root.name + '-left'), root.parent / (root.name + '-right')
    git(root, 'worktree', 'add', '-qb', 'left', str(left), base)
    git(root, 'worktree', 'add', '-qb', 'right', str(right), base)
    issue = {'id':'INC-01', 'state':'OPEN', 'reason':'Independent lane issue', 'next':'Review'}
    a = commit_append(left, 'QRE41', issue=issue)
    b = commit_append(right, 'QRE43', issue=dict(issue, reason='Other issue disposition'))
    git(left, 'merge', '--no-ff', '-m', 'Git clean but semantic conflict', b)
    with pytest.raises(ledger.LedgerError, match='Conflicting concurrent partition'):
        ledger.integration_continuity(root, left=a, right=b, merged=git(left, 'rev-parse', 'HEAD'))


def test_old_partition_cannot_be_rewritten_or_omitted(enrolled):
    root = enrolled
    commit_append(root, 'QRE41')
    append(root, 'QRE42')
    original = root / parts.record_path('QRE41')
    data = original.read_bytes()
    original.write_bytes(data + b' ')
    with pytest.raises(ledger.LedgerError, match='history changed'):
        ledger.check(root)
    original.unlink()
    with pytest.raises(ledger.LedgerError, match='history changed'):
        ledger.check(root)
