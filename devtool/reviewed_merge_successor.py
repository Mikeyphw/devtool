"""Explicit successor reconciliation for an existing independently reviewed PR.

The historical reviewed-merge schema stays create-only. A successor requires an
exact second parent, a registered clean worktree, and an exact existing PR. Old
session journals are retained, not rebound. New qualification starts pending.
"""
from __future__ import annotations

from contextlib import ExitStack
import hashlib
from uuid import uuid4

from . import delivery_session as ds, launcher_v4_package as p
from .native_repository import candidate_worktree, identity, _ancestor
from .native_runtime_preflight import _git
from .single_run import SingleRunLock


def selected(binding):
    return binding.get('schema') == p.MERGE_SUCCESSOR_SCHEMA


def _pins(binding, *, predecessor=False):
    key = 'upstream' if predecessor else 'merge'
    return {'repository': binding['repository'], 'branch': binding['branch'],
            'source_sha': binding[key+'_commit'], 'source_tree': binding[key+'_tree']}


def checkout(primary, repo, binding):
    """Read-only exact target or reviewed predecessor, never arbitrary ancestor."""
    m = p.merge_binding(binding)
    p.require(selected(m), 'explicit successor binding required', code='REVIEWED_SUCCESSOR_RECONCILIATION_REQUIRED')
    actual = identity(repo, clean=True)
    from pathlib import Path
    for name in ('MERGE_HEAD','CHERRY_PICK_HEAD','REVERT_HEAD','rebase-merge','rebase-apply','sequencer','BISECT_LOG'):
        marker=Path(_git(repo,'rev-parse','--path-format=absolute','--git-path',name))
        p.require(not marker.exists() and not marker.is_symlink(),'unfinished Git operation requires reconciliation', code='REVIEWED_SUCCESSOR_RECONCILIATION_REQUIRED')
    previous = actual['source_sha'] == m['upstream_commit']
    expected = _pins(m, predecessor=previous)
    p.require(actual['repository'].casefold() == expected['repository'].casefold()
              and all(actual[k] == expected[k] for k in ('branch', 'source_sha', 'source_tree')),
              'reviewed successor checkout differs from both exact identities', code='REVIEWED_SUCCESSOR_RECONCILIATION_REQUIRED')
    p.require(candidate_worktree(primary, repo, expected, approved=False)['disposition'] == 'MATCHING',
              'reviewed successor worktree is not registered', code='REVIEWED_SUCCESSOR_RECONCILIATION_REQUIRED')
    p.require(_git(primary, 'rev-parse', '--path-format=absolute', '--git-common-dir') ==
              _git(repo, 'rev-parse', '--path-format=absolute', '--git-common-dir'),
              'reviewed successor Git store differs', code='REVIEWED_SUCCESSOR_RECONCILIATION_REQUIRED')
    return previous


def _roots():
    from .xdg import state_roots
    return tuple(dict.fromkeys(root/'delivery'/'sessions' for root in state_roots()))


def _journal_rows(repo, binding, folders):
    """Validate a single linear immutable source generation chain, not just a head."""
    current = ds._identity(repo, head=binding['branch'], base=binding['base_branch'])
    rows = {}
    count = 0
    for folder in folders:
        if not folder.exists() and not folder.is_symlink():
            continue
        ds._directory(folder, create=False)
        for path in sorted(folder.glob('*.json')):
            count += 1
            p.require(count <= 1024, 'reviewed successor session inventory exceeds bound', code='REVIEWED_SUCCESSOR_RECONCILIATION_REQUIRED')
            row = ds._read(path)
            if row['repository'].casefold() != binding['repository'].casefold() or row['head'] != binding['branch']:
                continue
            p.require(row['id'] not in rows, 'ambiguous reviewed successor session identity', code='REVIEWED_SUCCESSOR_RECONCILIATION_REQUIRED')
            p.require(row['repo_root'] == current['repo_root'] and row['git_dir'] == current['git_dir']
                      and row['base'] == binding['base_branch']
                      and all(str(row.get(k, '')).casefold() == binding['repository'].casefold()
                              for k in ('head_repository', 'base_repository')),
                      'reviewed successor session worktree or repository differs', code='REVIEWED_SUCCESSOR_RECONCILIATION_REQUIRED')
            rows[row['id']] = row
    if not rows:
        return None
    p.require(len(rows) <= 128, 'reviewed successor lineage exceeds bound', code='REVIEWED_SUCCESSOR_RECONCILIATION_REQUIRED')
    historical = set()
    for row in rows.values():
        if not selected(row.get('reviewed_merge') or {}):
            p.require('reviewed_predecessor' not in row, 'unbound successor session lineage', code='REVIEWED_SUCCESSOR_RECONCILIATION_REQUIRED')
            continue
        m = p.merge_binding(row['reviewed_merge'])
        link = row.get('reviewed_predecessor')
        p.require(isinstance(link, dict) and set(link) == {'session_id', 'sha256', 'head_sha'}
                  and row['head_sha'] == m['merge_commit'] and link['head_sha'] == m['upstream_commit'],
                  'invalid reviewed successor session lineage', code='REVIEWED_SUCCESSOR_RECONCILIATION_REQUIRED')
        if link['session_id'] is None:
            p.require(link['sha256'] is None, 'invalid empty predecessor receipt', code='REVIEWED_SUCCESSOR_RECONCILIATION_REQUIRED')
            continue
        old = rows.get(link['session_id'])
        p.require(old is not None and old['integrity_sha256'] == link['sha256']
                  and old['head_sha'] == link['head_sha'] and old['id'] not in historical
                  and _ancestor(repo, old['head_sha'], row['head_sha']),
                  'reviewed successor historical journal changed or forked', code='REVIEWED_SUCCESSOR_RECONCILIATION_REQUIRED')
        historical.add(old['id'])
    tails = [row for key, row in rows.items() if key not in historical]
    p.require(len(tails) == 1, 'ambiguous reviewed successor session lineage', code='REVIEWED_SUCCESSOR_RECONCILIATION_REQUIRED')
    tail = tails[0]
    if tail['head_sha'] == binding['merge_commit']:
        p.require(tail.get('reviewed_merge') == binding, 'existing successor binding differs', code='REVIEWED_SUCCESSOR_RECONCILIATION_REQUIRED')
        return tail
    p.require(tail['head_sha'] == binding['upstream_commit'], 'session does not bind exact reviewed predecessor', code='REVIEWED_SUCCESSOR_RECONCILIATION_REQUIRED')
    p.require(ds._intents_terminal_and_valid(tail['intents'])
              and all(c.get('phase') == 'confirmed' for c in tail.get('check_publications', []))
              and not any(i.get('operation') == 'pr_merge' for i in tail['intents'])
              and not tail.get('release_qualified'), 'unresolved or terminal merge predecessor session requires reconciliation', code='REVIEWED_SUCCESSOR_RECONCILIATION_REQUIRED')
    p.require(tail.get('pr') is None or tail['pr'].get('number') == binding['predecessor_pr'],
              'historical predecessor PR identity differs', code='REVIEWED_SUCCESSOR_RECONCILIATION_REQUIRED')
    # Historical ordinary sessions could start without a pinned base SHA.
    # Their verified PR observation is a separately persisted source/base
    # identity. Do not rewrite the historical journal or infer its base from
    # current main, the merge candidate, or a live PR alone.
    base_sha = tail.get('base_sha')
    if base_sha is None and 'reviewed_merge' not in tail:
        pr = tail.get('pr')
        exact_pr = isinstance(pr, dict) and all(pr.get(key) == value for key, value in {
            'number': binding['predecessor_pr'], 'head_sha': binding['upstream_commit'],
            'head': binding['branch'], 'base': binding['base_branch'],
            'url': f"https://github.com/{tail['repository']}/pull/{binding['predecessor_pr']}",
            'head_repository': tail['head_repository'], 'base_repository': tail['base_repository'],
        }.items()) and type(pr.get('number')) is int
        push_key = f"{tail['repository']}:refs/heads/{tail['head']}:{tail['head_sha']}"
        pr_key = hashlib.sha256(f"{tail['base_repository']}:{tail['base']}:{tail['head_repository']}:{tail['head']}:{tail['head_sha']}".encode()).hexdigest()
        push_proven = any(i.get('operation') == 'push' and i.get('state') == 'confirmed'
                          and i.get('key_sha256') == hashlib.sha256(push_key.encode()).hexdigest()
                          and i.get('evidence') == {'head_sha': binding['upstream_commit']}
                          for i in tail['intents'])
        pr_proven = any(i.get('operation') == 'pr_create' and i.get('state') == 'confirmed'
                        and i.get('key_sha256') == hashlib.sha256(pr_key.encode()).hexdigest()
                        and isinstance(i.get('evidence'), dict)
                        and type(i['evidence'].get('pr_number')) is int
                        and i['evidence'] == {'head_sha': binding['upstream_commit'],
                                              'pr_number': binding['predecessor_pr']}
                        for i in tail['intents'])
        p.require(exact_pr and tail.get('remote_verified') is True and push_proven and pr_proven,
                  'legacy predecessor requires exact saved PR and confirmed push/PR evidence',
                  code='REVIEWED_SUCCESSOR_RECONCILIATION_REQUIRED')
        base_sha = pr.get('base_sha')
        # A legacy PR base must belong to both reviewed histories. Do not
        # accept a current-main-only object as a historical source base.
        p.require(isinstance(base_sha, str) and p.GIT.fullmatch(base_sha)
                  and _ancestor(repo, base_sha, binding['upstream_commit']),
                  'legacy predecessor PR base is not a proven source ancestor',
                  code='REVIEWED_SUCCESSOR_RECONCILIATION_REQUIRED')
    p.require(isinstance(base_sha, str) and p.GIT.fullmatch(base_sha)
              and _ancestor(repo, base_sha, binding['base_commit']),
              'historical predecessor base is not a proven ancestor', code='REVIEWED_SUCCESSOR_RECONCILIATION_REQUIRED')
    return tail


def preview(repo, binding):
    """Snapshot only; no journal or lock is allocated during diagnosis."""
    tail = _journal_rows(repo, binding, _roots())
    return ds._public(tail) if tail and tail['head_sha'] == binding['merge_commit'] else None


def _no_active_work(repo):
    from .native_interfaces import execution_inventory
    from .overlay.recovery import overlay_recovery_plan
    plan = overlay_recovery_plan(repo)
    p.require(not plan['active_transactions'] and not plan['marker_issues'],
              'active transaction or marker requires native reconciliation', code='REVIEWED_SUCCESSOR_RECONCILIATION_REQUIRED')
    inv = execution_inventory(repo)
    p.require(not inv['reservations'] and inv['validation_session_id'] is None,
              'active work or validation requires native reconciliation', code='REVIEWED_SUCCESSOR_RECONCILIATION_REQUIRED')
    p.require(not any(r.get('status') in ('STARTED', 'RUNNING', 'started', 'running')
                      and not r.get('completed_at') for r in inv['runs']),
              'active RUN requires native reconciliation', code='REVIEWED_SUCCESSOR_RECONCILIATION_REQUIRED')


def admit(primary, repo, binding, bundle, digest, *, approved):
    """One locked native fast-forward + fresh linked session, retryable by readback.

    A crash after Git advances but before the journal write is reconciled only
    against the exact merge checkout and still-terminal predecessor journal.
    """
    from . import native_merge_delivery as md
    from .qualification_reservations import output_lock
    m = p.merge_binding(binding)
    p.require(approved, 'reviewed successor requires explicit preparation, apply and recovery approvals', code='REVIEWED_SUCCESSOR_RECONCILIATION_REQUIRED')
    # Initial read-only gates precede state creation.
    checkout(primary, repo, m)
    _journal_rows(repo, m, _roots())
    _no_active_work(repo)
    roots = _roots()
    with output_lock(repo), SingleRunLock(repo, command='native-reviewed-merge-successor', run_id=uuid4().hex), ExitStack() as stack:
        for folder in sorted(roots, key=str):
            stack.enter_context(ds._locked(folder))
        old = _journal_rows(repo, m, roots)
        previous = checkout(primary, repo, m)
        if old and old['head_sha'] == m['merge_commit']:
            p.require(not previous, 'successor session exists at predecessor checkout', code='REVIEWED_SUCCESSOR_RECONCILIATION_REQUIRED')
            md.verify_checkout(repo, m)
            return {'disposition': 'MATCHING', 'imported': False, 'current': identity(repo),
                    'session': ds._public(old), 'operation_replayed': False}
        with md.reviewed_bundle_objects(primary, m, bundle, digest):
            pass
        if previous:
            # Import objects without changing refs, then use a non-force local
            # fast-forward to the exact independently reviewed two-parent object.
            md.import_successor_objects(primary, m, bundle, digest)
            p.require(checkout(primary, repo, m), 'predecessor changed before fast-forward', code='REVIEWED_SUCCESSOR_RECONCILIATION_REQUIRED')
            md.verify_objects(repo, m)
            _git(repo, '-c', 'submodule.recurse=false', '-c', 'merge.autostash=false',
                 'merge', '--ff-only', '--no-overwrite-ignore', m['merge_commit'], timeout=90)
        md.verify_checkout(repo, m)
        # plan rechecks exact Git, repository, and policy bindings; no old CI or
        # release evidence is copied into the new generation.
        inspected = ds.plan(repo, base=m['base_branch'], head=m['branch'], base_sha=m['base_commit'], reviewed_merge=m)
        record = ds._new_session_record(inspected)
        record['reviewed_predecessor'] = {'session_id': old['id'] if old else None,
                                          'sha256': old['integrity_sha256'] if old else None,
                                          'head_sha': m['upstream_commit']}
        record['events'].append({'kind': 'reviewed_successor_admitted', 'at': ds._utc(),
                                 'predecessor_sha': m['upstream_commit']})
        path = ds._path(roots[0], record['id'])
        p.require(not path.exists() and not path.is_symlink(), 'delivery session ID collision', code='REVIEWED_SUCCESSOR_RECONCILIATION_REQUIRED')
        ds._write(path, record)
        return {'disposition': 'MATCHING', 'imported': previous, 'current': identity(repo),
                'session': ds._public(record), 'operation_replayed': False}
