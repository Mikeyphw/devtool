"""Admit an independently reviewed two-parent Git merge to native delivery.

This is not an overlay or a merge engine. It accepts only a committed, clean
feature worktree, binds both parents and all three trees, and delegates to the
canonical delivery journal. GitHub delivery remains in delivery session push,
pr and ci; no package-controlled code or shell commands are evaluated here.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
from pathlib import Path
import sys
import tempfile
from uuid import uuid4
from typing import Any

from . import launcher_v4_package as p
from .native_repository import candidate_worktree, identity
from .native_runtime_preflight import _git, _regular_root
from .native_source_identity import separate
from .single_run import SingleRunLock
from .host_capabilities import canonical_host_path

SCHEMA = p.MERGE_BINDING_SCHEMA
FIELDS = p.MERGE_FIELDS


def normalize(value: Any) -> dict:
    return p.merge_binding(value)


def load(path: Path, digest: str) -> dict:
    return normalize(p.strict_json(p.pinned_read(path, digest, limit=p.MAX_JSON)))


def verify_checkout(repo: Path, binding: dict) -> dict:
    m = normalize(binding)
    actual = identity(repo, clean=True)
    p.require(actual['repository'].casefold() == m['repository'].casefold()
              and actual['branch'] == m['branch'] and actual['source_sha'] == m['merge_commit']
              and actual['source_tree'] == m['merge_tree'], 'reviewed merge worktree identity differs', code='MERGE_PROOF_REVIEWED_MERGE_WORKTREE_IDENTITY_DIFFERS')
    verify_objects(repo, m)
    return actual


def verify_objects(repo: Path, binding: dict) -> None:
    m = normalize(binding)
    for key in ('branch', 'base_branch'):
        _git(repo, 'check-ref-format', 'refs/heads/' + m[key])
    p.require(_git(repo, 'rev-parse', '--is-shallow-repository') == 'false', 'shallow merge history refused', code='MERGE_PROOF_SHALLOW_MERGE_HISTORY_REFUSED')
    # A graft can affect ancestry even when GIT_NO_REPLACE_OBJECTS is set.
    grafts = Path(_git(repo, 'rev-parse', '--path-format=absolute', '--git-path', 'info/grafts'))
    p.require(not grafts.exists() and not grafts.is_symlink(), 'grafted merge history refused', code='MERGE_PROOF_GRAFTED_MERGE_HISTORY_REFUSED')
    p.require(not _git(repo, 'for-each-ref', '--format=%(refname)', 'refs/replace'), 'replacement objects refused', code='MERGE_PROOF_REPLACEMENT_OBJECTS_REFUSED')
    for name in ('base', 'upstream', 'merge'):
        commit = m[name+'_commit']
        p.require(_git(repo, 'cat-file', '-t', commit) == 'commit'
                  and _git(repo, 'rev-parse', commit+'^{tree}') == m[name+'_tree'],
                  'reviewed '+name+' object/tree differs', code='MERGE_PROOF_REVIEWED_OBJECT_TREE_DIFFERS')
    p.require(_git(repo, 'rev-list', '--parents', '-n', '1', m['merge_commit']).split()
              == [m['merge_commit'], m['base_commit'], m['upstream_commit']],
              'reviewed merge parent order or count differs', code='MERGE_PROOF_REVIEWED_MERGE_PARENT_ORDER_OR_COUNT_DIFFERS')
    # Confirm raw immutable commit parents independently of revision traversal.
    raw = _git(repo, 'cat-file', '-p', m['merge_commit']).split('\n\n', 1)[0].splitlines()
    p.require([line[7:] for line in raw if line.startswith('parent ')]
              == [m['base_commit'], m['upstream_commit']], 'raw merge parent identity differs', code='MERGE_PROOF_RAW_MERGE_PARENT_IDENTITY_DIFFERS')
    if m['schema'] == p.MERGE_SUCCESSOR_SCHEMA:
        from .milestone_ledger import reviewed_successor_continuity
        reviewed_successor_continuity(repo,m)
    else:
        # Historical create-only readers remain unchanged for nonpartitioned
        # repositories. A partitioned source must pass the independent reader
        # policy even when the requested branch does not yet exist.
        from .partition_publication import reviewed_merge
        reviewed_merge(repo, m)


@contextmanager
def reviewed_bundle_objects(root: Path, binding: dict, bundle: Path, digest: str):
    """Verify exact bundle and graph in a disposable object store before mutation.

    The selected repository's objects are read through Git alternates. No refs,
    index, checkout or objects in that repository are created by diagnosis.
    """
    m = normalize(binding)
    root = _regular_root(root, 'merge source repository')
    actual = identity(root, clean=False, branch_required=False)
    p.require(actual['repository'].casefold() == m['repository'].casefold(), 'merge source origin differs', code='MERGE_PROOF_MERGE_SOURCE_ORIGIN_DIFFERS')
    p.require(_git(root, 'rev-parse', '--is-shallow-repository') == 'false', 'shallow merge source refused', code='MERGE_PROOF_SHALLOW_MERGE_SOURCE_REFUSED')
    grafts = Path(_git(root, 'rev-parse', '--path-format=absolute', '--git-path', 'info/grafts'))
    p.require(not grafts.exists() and not grafts.is_symlink(), 'grafted merge source refused', code='MERGE_PROOF_GRAFTED_MERGE_SOURCE_REFUSED')
    p.require(not _git(root, 'for-each-ref', '--format=%(refname)', 'refs/replace'), 'replacement objects refused', code='MERGE_PROOF_REPLACEMENT_OBJECTS_REFUSED')
    p.require(_git(root, 'rev-parse', m['base_commit']+'^{tree}') == m['base_tree'], 'reviewed base tree differs', code='MERGE_PROOF_REVIEWED_BASE_TREE_DIFFERS')
    alternate = Path(_git(root, 'rev-parse', '--path-format=absolute', '--git-path', 'objects'))
    p.require(alternate.is_dir() and not any(c in str(alternate) for c in '\r\n'), 'unsafe alternate object path', code='MERGE_PROOF_UNSAFE_ALTERNATE_OBJECT_PATH')
    raw = p.pinned_read(bundle, digest, limit=p.MAX_MEMBER)
    with tempfile.TemporaryDirectory(prefix='devtool-reviewed-merge-proof-') as folder:
        scratch = Path(folder); snapshot = scratch/'source.bundle'; snapshot.write_bytes(raw)
        isolated = scratch/'objects.git'; isolated.mkdir()
        _git(isolated, 'init', '--bare', '--template=', timeout=30)
        (isolated/'objects/info/alternates').write_text(str(alternate)+'\n',encoding='utf-8')
        expected = m['merge_commit']+' refs/heads/'+m['branch']
        p.require(_git(isolated,'bundle','list-heads',str(snapshot)) == expected, 'bundle must advertise only the reviewed merge branch', code='MERGE_PROOF_BUNDLE_MUST_ADVERTISE_ONLY_THE_REVIEWED_MERGE_BRANCH')
        _git(isolated, 'bundle', 'verify', str(snapshot), timeout=90)
        p.require(_git(isolated,'bundle','unbundle',str(snapshot),timeout=180) == expected, 'imported bundle head differs', code='MERGE_PROOF_IMPORTED_BUNDLE_HEAD_DIFFERS')
        verify_objects(isolated,m)
        p.require(identity(root,clean=False,branch_required=False) == actual, 'merge source changed during review', code='MERGE_PROOF_MERGE_SOURCE_CHANGED_DURING_REVIEW')
        yield isolated


def import_successor_objects(root: Path, binding: dict, bundle: Path, digest: str) -> None:
    """Import only the independently checked Git object bundle, never refs."""
    from .reviewed_merge_successor import selected
    m = normalize(binding)
    p.require(selected(m), 'explicit reviewed successor required', code='REVIEWED_SUCCESSOR_RECONCILIATION_REQUIRED')
    raw = p.pinned_read(bundle, digest, limit=p.MAX_MEMBER)
    with tempfile.TemporaryDirectory(prefix='devtool-successor-import-') as directory:
        snapshot = Path(directory)/'source.bundle'
        snapshot.write_bytes(raw)
        with reviewed_bundle_objects(root, m, snapshot, digest):
            pass
        expected = m['merge_commit']+' refs/heads/'+m['branch']
        with SingleRunLock(root, command='native-reviewed-successor-import', run_id=uuid4().hex):
            _git(root, 'bundle', 'verify', str(snapshot), timeout=90)
            p.require(_git(root, 'bundle', 'unbundle', str(snapshot), timeout=180) == expected,
                      'reviewed successor imported bundle head differs', code='REVIEWED_SUCCESSOR_RECONCILIATION_REQUIRED')
            verify_objects(root, m)


def prepare(repo: Path, destination: Path, binding: dict, bundle: Path, digest: str) -> dict:
    """Import an exact Git object bundle, then use native worktree preparation.

    The import creates no refs; original checkout/index/branch remain untouched.
    The native repository lock protects object import and native preparation
    independently reconciles an already-created feature worktree after a crash.
    """
    from .qualification_reservations import output_lock
    destination = canonical_host_path(destination)
    with output_lock(destination):
        return _prepare(repo, destination, binding, bundle, digest)


def _prepare(repo: Path, destination: Path, binding: dict, bundle: Path, digest: str) -> dict:
    m = normalize(binding)
    from .reviewed_merge_successor import selected
    p.require(not selected(m), 'reviewed successor requires unified native lifecycle', code='REVIEWED_SUCCESSOR_RECONCILIATION_REQUIRED')
    root = _regular_root(repo, 'merge source repository')
    actual = identity(root, clean=False, branch_required=False)
    p.require(actual['repository'].casefold() == m['repository'].casefold(), 'merge source origin differs', code='MERGE_PROOF_MERGE_SOURCE_ORIGIN_DIFFERS')
    p.require(separate(root, destination) and destination.parent.is_dir() and not any(
        x.is_symlink() for x in (destination, *destination.parents)), 'unsafe merge worktree destination', code='MERGE_PROOF_UNSAFE_MERGE_WORKTREE_DESTINATION')
    raw = p.pinned_read(bundle, digest)
    pin = {'repository': m['repository'], 'branch': m['branch'],
           'source_sha': m['merge_commit'], 'source_tree': m['merge_tree']}
    with tempfile.TemporaryDirectory(prefix='devtool-reviewed-merge-') as directory:
        snapshot = Path(directory) / 'source.bundle'
        snapshot.write_bytes(raw)
        expected = m['merge_commit']+' refs/heads/'+m['branch']
        p.require(_git(root, 'bundle', 'list-heads', str(snapshot)) == expected,
                  'bundle must advertise only the reviewed merge branch', code='MERGE_PROOF_BUNDLE_MUST_ADVERTISE_ONLY_THE_REVIEWED_MERGE_BRANCH')
        _git(root, 'bundle', 'verify', str(snapshot), timeout=90)
        # Refuse mismatching previously created worktrees before object import.
        if destination.exists():
            observed = verify_checkout(destination, m)
            result = candidate_worktree(root, destination, pin, approved=False)
            p.require(result['disposition'] == 'MATCHING', 'existing merge worktree is not registered', code='MERGE_PROOF_EXISTING_MERGE_WORKTREE_IS_NOT_REGISTERED')
            return {'disposition': 'MATCHING', 'imported': False, 'current': observed,
                    'bundle_sha256': digest, 'reviewed_merge': m}
        with SingleRunLock(root, command='native-reviewed-merge-import', run_id=uuid4().hex):
            p.require(identity(root, clean=False, branch_required=False) == actual, 'merge source changed before import', code='MERGE_PROOF_MERGE_SOURCE_CHANGED_BEFORE_IMPORT')
            # Reject unsafe graph features before importing even when a parent
            # object is absent from this repository. No remote transport occurs.
            p.require(_git(root, 'rev-parse', '--is-shallow-repository') == 'false', 'shallow merge source refused', code='MERGE_PROOF_SHALLOW_MERGE_SOURCE_REFUSED')
            grafts = Path(_git(root, 'rev-parse', '--path-format=absolute', '--git-path', 'info/grafts'))
            p.require(not grafts.exists() and not grafts.is_symlink(), 'grafted merge source refused', code='MERGE_PROOF_GRAFTED_MERGE_SOURCE_REFUSED')
            p.require(not _git(root, 'for-each-ref', '--format=%(refname)', 'refs/replace'), 'replacement objects refused', code='MERGE_PROOF_REPLACEMENT_OBJECTS_REFUSED')
            _git(root, 'bundle', 'verify', str(snapshot), timeout=90)
            # unbundle writes objects only, no FETCH_HEAD, branch or tag update.
            p.require(_git(root, 'bundle', 'unbundle', str(snapshot), timeout=180) == expected,
                      'imported bundle head differs', code='MERGE_PROOF_IMPORTED_BUNDLE_HEAD_DIFFERS')
            verify_objects(root, m)
    result = candidate_worktree(root, destination, pin, approved=True)
    p.require(result['disposition'] == 'MATCHING', 'merge candidate preparation did not finish', code='MERGE_PROOF_MERGE_CANDIDATE_PREPARATION_DID_NOT_FINISH')
    observed = verify_checkout(destination, m)
    return {'disposition': 'MATCHING', 'imported': True, 'current': observed,
            'bundle_sha256': digest, 'reviewed_merge': m}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=('plan', 'prepare', 'start'))
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--manifest', type=Path, required=True)
    parser.add_argument('--sha256', required=True)
    parser.add_argument('--approve-session', action='store_true')
    parser.add_argument('--approve-prepare', action='store_true')
    parser.add_argument('--bundle', type=Path)
    parser.add_argument('--bundle-sha256')
    parser.add_argument('--worktree', type=Path)
    args = parser.parse_args(argv)
    try:
        p.require(args.approve_session == (args.operation == 'start'), 'session creation requires explicit approval', code='MERGE_PROOF_SESSION_CREATION_REQUIRES_EXPLICIT_APPROVAL')
        manifest = load(args.manifest, args.sha256)
        preparation = args.operation == 'prepare'
        p.require(args.approve_prepare == preparation and all(bool(x) == preparation for x in
                  (args.bundle, args.bundle_sha256, args.worktree)), 'preparation requires explicit approval, worktree and bundle pins', code='MERGE_PROOF_PREPARATION_REQUIRES_EXPLICIT_APPROVAL_WORKTREE_AND_BUNDLE_PINS')
        if preparation:
            result = prepare(args.repo, args.worktree, manifest, args.bundle, args.bundle_sha256)
            print(json.dumps(result, sort_keys=True))
            return 0
        from .delivery_session import plan, start
        options = {'base': manifest['base_branch'], 'head': manifest['branch'],
                   'base_sha': manifest['base_commit'], 'reviewed_merge': manifest}
        result = (plan if args.operation == 'plan' else start)(args.repo, **options)
        print(json.dumps(result, sort_keys=True))
        return 0
    except (ValueError, RuntimeError, OSError) as exc:
        print('REVIEWED_MERGE_REFUSED: '+p.refusal_line(p.refusal_details(exc,'reviewed-merge')), file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
