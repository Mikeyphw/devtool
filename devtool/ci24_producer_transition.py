"""Independent prepublication review of exact CI24 producer successors.

Staging is operator approval of data, not provider admission or CI evidence.
Only the normal receiver can admit the actual published successor. Policy
schema, route identities, producer paths and evidence obligations stay fixed.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
from pathlib import Path
import stat
import sys
import tempfile

from . import ci24_receiver as r
from .actions_dispatch import _durable_record
from .native_repository import identity
from .native_source_identity import git_bytes
from .launcher_v4_package import pinned_read

SCHEMA = 'devtool.ci24-producer-transition.v1'
FIELDS = ('schema repository repository_id base_source base_tree base_review_sha256 '
          'post_tree policy_sha256 producers minimum_roster minimum_supplements minimum_active')


def _parent(root, source, base):
    return git_bytes(root, 'rev-list', '--parents', '-n', '1', source).decode().strip() == source+' '+base


def _record(root, base, provider, tree, roster, supp, pins, active):
    return {'schema': SCHEMA, 'repository': provider.repository,
            'repository_id': provider.policy['repository_id'], 'base_source': base,
            'base_tree': r._tree(root, base), 'base_review_sha256': r.digest(r.canonical(provider.review)),
            'post_tree': tree, 'policy_sha256': provider.review['policy_sha256'],
            'producers': pins, 'minimum_roster': roster, 'minimum_supplements': supp,
            'minimum_active': sorted(active)}


def _prospective(root, base, provider, payload, deleted, tree):
    r.require(isinstance(provider, r.Profile), 'producer transition requires admitted v2 provider')
    r.require(isinstance(tree, str) and r.GIT.fullmatch(tree), 'invalid successor tree')
    changed = set(payload) | set(deleted)
    r.require(not set(payload).intersection(deleted), 'conflicting payload and deletion roster')
    r.require(r.DECLARATION not in changed, 'policy changes need separate review')
    r.require(not set(provider.review['producers']).intersection(deleted), 'producer deletion needs separate review')
    # QRE producer pin evolution has its own review and is not admitted here.
    r.require('config/ci24-shard-reuse.json' not in changed, 'shard reuse policy changes need separate review')
    roster, supp, pins, active = r._policy(root, base, provider.repository, provider.policy,
                                          payload=payload, deleted=set(deleted))
    r.require(pins != provider.review['producers'], 'no changed producer bytes to review')
    r._minimum_coverage(roster, supp, active, {'minimum_roster': provider.roster,
        'minimum_supplements': provider.supplemental_rosters, 'minimum_active': list(provider.active)})
    return _record(root, base, provider, tree, roster, supp, pins, active)


def _base_provider(root, base, repository):
    from .ci24_profiles import select
    provider = select(root, base, repository)
    r.require(isinstance(provider, r.Profile), 'producer transition requires admitted v2 provider')
    return provider


def _from_commit(root, base, source, provider):
    from .launcher_v4_author import committed_delta
    r.require(_parent(root, source, base), 'producer transition requires exact direct-child commit')
    inventory, payload = committed_delta(root, base, source)
    deleted = {row['path'] for row in inventory if row['action'] == 'delete'}
    return _prospective(root, base, provider, payload, deleted, r._tree(root, source))


def candidate(root, base):
    """Generate data for separate review; does not write or admit anything."""
    actual = identity(root, clean=True)
    r.require(isinstance(base, str) and r.GIT.fullmatch(base), 'invalid transition base')
    provider = _base_provider(root, base, actual['repository'])
    result = _from_commit(root, base, actual['source_sha'], provider)
    r.require(identity(root, clean=True) == actual, 'source changed during producer review')
    return result


def _path(root, repository, base, tree):
    r.require(isinstance(base, str) and r.GIT.fullmatch(base) and isinstance(tree, str) and r.GIT.fullmatch(tree),
              'invalid transition source identity')
    admitted = r._review_path(root, repository)
    return admitted.with_name(admitted.stem+'-transition-'+base+'-'+tree+'.json')


def _admission(review, source):
    return {'schema': 2, 'repository': review['repository'], 'repository_id': review['repository_id'],
            'source': source, 'tree': review['post_tree'], 'policy_sha256': review['policy_sha256'],
            'producers': review['producers'], 'minimum_roster': review['minimum_roster'],
            'minimum_supplements': review['minimum_supplements'], 'minimum_active': review['minimum_active'],
            'predecessor_sha256': review['base_review_sha256']}


def _current(root, provider, review):
    """Allow the current predecessor or the exact already-promoted successor."""
    current = r._load_review(r._review_path(root, provider.repository))
    if r.digest(r.canonical(current)) == review['base_review_sha256']:
        return False
    source = current.get('source')
    r.require(isinstance(source, str) and r.GIT.fullmatch(source) and _parent(root, source, review['base_source']),
              'stale producer transition predecessor')
    r.exact(current, _admission(review, source), 'stale producer transition predecessor')
    r.require(r._tree(root, source) == review['post_tree'], 'admitted successor tree differs')
    return True


def stage(root, path, sha256, *, approved=False):
    """Persist an independently pinned review outside the consumer checkout.

    The owner may be at the base before receiving the overlay. In that case
    bytes are verified against the exact prospective tree at native preflight.
    """
    r.require(approved is True, 'explicit producer transition approval required')
    r.require(not path.resolve().is_relative_to(root.resolve()), 'review must be independent of consumer checkout')
    review = r.obj(pinned_read(path, sha256, limit=r.MAX))
    r.keys(review, FIELDS)
    actual = identity(root, clean=True)
    base = review['base_source']; tree = review['post_tree']
    target = _path(root, actual['repository'], base, tree)
    provider = _base_provider(root, base, actual['repository'])
    expected = _record(root, base, provider, tree, review['minimum_roster'],
                       review['minimum_supplements'], review['producers'], review['minimum_active'])
    r.exact(review, expected, 'review repository, predecessor or policy differs')
    pins = review['producers']
    r.require(isinstance(pins, dict) and set(pins) == set(provider.review['producers'])
              and all(isinstance(v, str) and r.HEX.fullmatch(v) for v in pins.values())
              and pins != provider.review['producers'], 'reviewed producer roster or digest differs')
    r.require(isinstance(review['minimum_roster'], dict) and isinstance(review['minimum_supplements'], dict)
              and isinstance(review['minimum_active'], list), 'invalid reviewed inventory')
    r._minimum_coverage(review['minimum_roster'], review['minimum_supplements'], review['minimum_active'],
                        {'minimum_roster': provider.roster, 'minimum_supplements': provider.supplemental_rosters,
                         'minimum_active': list(provider.active)})
    present = actual['source_sha'] != base
    if present:
        r.exact(review, _from_commit(root, base, actual['source_sha'], provider), 'review does not bind exact successor')
    else:
        r.require(actual['source_tree'] == review['base_tree'], 'review base tree differs')
    r.require(identity(root, clean=True) == actual, 'source changed during producer review staging')
    admitted = r._review_path(root, provider.repository)
    fd = os.open(admitted.with_suffix('.lock'), os.O_RDWR | os.O_CREAT | os.O_NONBLOCK | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    with os.fdopen(fd, 'rb+') as lock:
        st = os.fstat(lock.fileno())
        r.require(stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o077, 'unsafe policy lock')
        fcntl.flock(lock, fcntl.LOCK_EX)
        promoted = _current(root, provider, review)
        if target.exists() or target.is_symlink():
            r.exact(r._load_review(target), review, 'conflicting staged producer review')
        else:
            r.require(not promoted, 'cannot retroactively stage an admitted successor')
            _durable_record(target, review)
        r.exact(r._load_review(target), review, 'staged producer review readback differs')
    return {'status': 'PRODUCER_REVIEW_STAGED', 'review_sha256': r.digest(r.canonical(review)),
            'post_tree': tree, 'postimage_verified': present, 'provider_admitted': promoted,
            'hosted_qualified': False, 'release_qualified': False}


def validate(root, base, provider, payload, *, deleted=frozenset(), tree=None):
    """Existing guard or explicitly reviewed exact prospective tree (no writes)."""
    if not (set(payload) | set(deleted)).intersection(dict(provider.pins)):
        return r.validate_transition(root, base, provider, payload, deleted=deleted), False
    r.require(tree is not None, 'policy or producer changes need separate review')
    expected = _prospective(root, base, provider, payload, deleted, tree)
    target = _path(root, provider.repository, base, tree)
    r.require(target.exists() or target.is_symlink(), 'policy or producer changes need separate review')
    review = r._load_review(target)
    r.exact(review, expected, 'staged producer review does not bind exact prospective source')
    _current(root, provider, review)
    return expected['minimum_roster'], True


def verify_package(root, manifest, payload, provider, deleted, *, tree=None):
    """Recompute postimage in native isolated object storage before deferral."""
    if (set(payload) | set(deleted)).intersection(dict(provider.pins)):
        r.require(isinstance(manifest.get('inventory'), list), 'producer review requires complete native inventory')
        rows = manifest['inventory']
        r.require(len(rows) == len({row['path'] for row in rows})
                  and set(payload) == {row['path'] for row in rows if row['action'] != 'delete'}
                  and set(deleted) == {row['path'] for row in rows if row['action'] == 'delete'},
                  'producer review inventory differs from payload')
        from .launcher_v4_native import derive_post_tree
        derived = derive_post_tree(root, manifest, payload)
        r.require(tree is None or tree == derived, 'reviewed producer postimage tree differs')
        tree = derived
    return validate(root, manifest['source']['source_sha'], provider, payload, deleted=deleted, tree=tree)


def pending(root, source, repository):
    """Find only an exact direct-child staged transition; no provider admission."""
    # Do not alter historical/legacy observation when no staged review exists.
    parent = r.state_dir()/'ci24-reviewed-policies'
    if not parent.exists() and not parent.is_symlink():
        return None
    prefix = r.digest(repository.casefold().encode())+'-transition-'
    if not any(p.name.startswith(prefix) for p in parent.iterdir()):
        return None
    parents = git_bytes(root, 'rev-list', '--parents', '-n', '1', source).decode().strip().split()
    if len(parents) != 2:
        return None
    base = parents[1]; tree = r._tree(root, source)
    path = _path(root, repository, base, tree)
    if not path.exists() and not path.is_symlink():
        return None
    provider = _base_provider(root, base, repository)
    review = r._load_review(path)
    r.exact(review, _from_commit(root, base, source, provider), 'staged producer review does not bind actual source')
    return review, _current(root, provider, review)


def promote(root, source, repository, client, *, pr_number, branch):
    """Admit after authenticated exact PR and remote commit/workflow observation.

    Approval is inherited only from the immutable staged review, never from
    package bytes or a CI run. Reuse the normal receiver's full admission.
    """
    found = pending(root, source, repository)
    if found is None:
        return None
    review, already = found
    if already:
        return {'status': 'ALREADY_ADMITTED', 'hosted_qualified': False}
    from .qualification_workflows import _ci24_pr_binding
    actual = identity(root, clean=True)
    r.require(actual['source_sha'] == source and actual['branch'] == branch and actual['repository'].casefold() == repository.casefold(),
              'producer promotion source drift')
    _ci24_pr_binding(client, repository, pr_number, source, branch)
    data = r.canonical(_admission(review, source))
    # Receiver independently verifies the actual committed source, policy,
    # every producer, authenticated remote tree, active workflows and lineage.
    with tempfile.TemporaryDirectory(prefix='devtool-ci24-producer-admission-') as temp:
        path = Path(temp)/'review.json'
        path.write_bytes(data)
        result = r.admit(root, source, repository, client, path, r.digest(data), approved=True)
    r.require(identity(root, clean=True) == actual, 'producer promotion source drift')
    return {**result, 'hosted_qualified': False}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest='command', required=True)
    review = sub.add_parser('review'); review.add_argument('--repo', type=Path, required=True); review.add_argument('--base', required=True)
    approve = sub.add_parser('stage'); approve.add_argument('--repo', type=Path, required=True); approve.add_argument('--review', type=Path, required=True); approve.add_argument('--review-sha256', required=True); approve.add_argument('--approve-policy', action='store_true', required=True)
    args = ap.parse_args(argv)
    try:
        result = candidate(args.repo.resolve(), args.base) if args.command == 'review' else stage(args.repo.resolve(), args.review, args.review_sha256, approved=args.approve_policy)
        print(json.dumps(result, sort_keys=True, indent=2))
        return 0
    except (RuntimeError, ValueError, TypeError, KeyError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
