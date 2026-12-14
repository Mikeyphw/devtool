"""QRE39: read-only owner commit observation and independently reviewed adoption.

An exported observation is not authority. The separately pinned review must be
made by the trusted author after authenticating the original native evidence.
No Git fetch, reset, session import, package repin, apply or publication occurs.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import re
import sys

from . import launcher_v4_package as p
from .native_repository import identity
from .native_runtime_preflight import _git
from .launcher_v4_cumulative import native_receipt, review_lineage, verify_applied_prefix

OBS = 'devtool.owner-commit-observation.v1'
REVIEW = 'devtool.owner-commit-review.v1'
CODE = 'HISTORY_OWNER_ADOPTION_REFUSED'
RECEIPT_FIELDS = {'entry', 'milestone', 'source_commit', 'commit', 'tree', 'session_id',
                  'history_id', 'transaction_id', 'operation_id', 'artifact_sha256',
                  'native_apply_sha256', 'history_sha256', 'transaction_sha256'}


def need(condition, message):
    p.require(condition, message, code=CODE)


def expected_entry(package, commit):
    need(package.protocol == p.PROJECT_SCHEMA, 'owner adoption requires declarative predecessor')
    entry = package.entry()
    manifest, _ = package.native()
    return {'entry': entry['id'], 'milestone': entry['milestone'],
            'source_commit': manifest['source']['source_sha'], 'commit': commit, 'tree': entry['post_tree']}


def verify_git(repo, expected, source):
    p.token(expected['commit'], p.GIT, 'owner commit')
    need(_git(repo, 'rev-list', '--parents', '-n', '1', expected['commit']) ==
         expected['commit']+' '+expected['source_commit'], 'owner commit direct parent differs')
    need(_git(repo, 'rev-parse', expected['commit']+'^{tree}') == expected['tree'] and
         _git(repo, 'rev-parse', expected['source_commit']+'^{tree}') == source['source_tree'],
         'owner commit or predecessor tree differs')


def observe(repo: Path, package: p.Package) -> dict:
    """Inspect an actual clean owner checkout and original native receipts."""
    from .artifacts import load_history
    from .delivery_session import inventory, status
    from .native_interfaces import execution_inventory
    from .native_interruption import _inspect
    before = identity(repo, clean=True)
    manifest, _ = package.native()
    source = manifest['source']
    need(before['repository'].casefold() == source['repository'].casefold() and
         before['branch'] == source['branch'], 'owner repository or branch differs')
    expected = expected_entry(package, before['source_sha'])
    verify_git(repo, expected, source)
    review_lineage(repo, package)
    prefix = verify_applied_prefix(repo, package)
    rows = inventory(repo)
    history = load_history(repo, strict=True)
    need(len(history) <= 10000, 'owner native history exceeds discovery bound')
    for row in rows:
        need(row.get('source_binding') in ('matching', 'drifted') and
             status(row['id'], inspect_git=False).get('resumable') is True,
             'owner native session unresolved or bound to another worktree')
    # The existing canonical interfaces are the source of native state.
    overlay, pending = _inspect(repo)
    need(not overlay['active_transactions'] and not pending, 'owner native recovery required')
    execution = execution_inventory(repo)
    need(not execution['reservations'] and execution['validation_session_id'] is None and
         all(row.get('status') in ('succeeded', 'failed', 'cancelled', 'blocked', 'skipped')
             for row in execution['runs']), 'owner has unresolved execution state')
    receipt = native_receipt(repo, package, expected, rows, history)
    for prior in (prefix or {}).get('verified_prefix', []):
        need(all(receipt[key] != prior[key] for key in ('session_id', 'history_id', 'transaction_id', 'operation_id')),
             'owner receipt reuses historical native identity')
    need(identity(repo, clean=True) == before, 'owner checkout changed during observation')
    need(native_receipt(repo, package, expected, inventory(repo), load_history(repo, strict=True)) == receipt,
         'owner receipt changed during observation')
    after_overlay, after_pending = _inspect(repo)
    need(not after_overlay['active_transactions'] and not after_pending and execution_inventory(repo) == execution,
         'owner execution inventory changed during observation')
    return {'schema': OBS, 'package_sha256': package.digest, 'identity': before,
            'receipt': receipt, 'snapshot_only': True, 'replay_authorized': False}


def verify_adoption(repo: Path, package: p.Package, config: dict, *, observation_path: Path,
                    observation_sha256: str, review_path: Path, review_sha256: str,
                    qualification_path: Path, artifact_path: Path) -> dict:
    """Authenticate reviewed evidence bytes and bind a new authoring preimage.

    The review pin must come from the independent reviewer, not the export.
    The qualification file is retained evidence, not a new qualification verdict.
    """
    raw = p.pinned_read(observation_path, observation_sha256, limit=p.MAX_JSON)
    observation = p.obj(p.strict_json(raw), {'schema', 'package_sha256', 'identity', 'receipt',
                        'snapshot_only', 'replay_authorized'}, 'owner observation')
    review = p.obj(p.strict_json(p.pinned_read(review_path, review_sha256, limit=p.MAX_JSON)),
                   {'schema', 'decision', 'observation_sha256', 'package_sha256',
                    'qualification_sha256', 'owner_root', 'revoked_sha256', 'successor_commit',
                    'successor_tree', 'successor_entry', 'successor_milestone'}, 'owner review')
    need(observation['schema'] == OBS and observation['snapshot_only'] is True and
         observation['replay_authorized'] is False and review['schema'] == REVIEW and
         review['decision'] == 'ADOPT' and review['observation_sha256'] == observation_sha256 and
         review['package_sha256'] == observation['package_sha256'] == package.digest,
         'owner review, observation or predecessor binding differs')
    proof = p.token(review['qualification_sha256'], p.SHA, 'qualification evidence digest')
    qualification = p.strict_json(p.pinned_read(qualification_path, proof, limit=p.MAX_JSON))
    revoked = review['revoked_sha256']
    need(isinstance(revoked, list) and len(revoked) <= 10000 and
         all(isinstance(x, str) and p.SHA.fullmatch(x) for x in revoked), 'invalid reviewed revocation roster')
    owner = p.obj(observation['identity'], {'repository', 'branch', 'source_sha', 'source_tree', 'root'}, 'owner identity')
    p.token(owner['repository'], p.REPO, 'owner repository')
    p.token(owner['source_sha'], p.GIT, 'owner commit')
    p.token(owner['source_tree'], p.GIT, 'owner tree')
    need(isinstance(owner['branch'], str), 'invalid owner branch')
    receipt = p.obj(observation['receipt'], RECEIPT_FIELDS, 'owner native receipt')
    manifest, payload = package.native()
    source = manifest['source']
    expected = expected_entry(package, owner['source_sha'])
    need(all(receipt[k] == value for k, value in expected.items()) and
         owner['source_tree'] == expected['tree'] and
         owner['repository'].casefold() == source['repository'].casefold() == config['repository'].casefold() and
         owner['branch'] == source['branch'] == config['branch'] and
         owner['source_sha'] == config['base_commit'] and owner['source_tree'] == config['base_tree'] and
         isinstance(owner['root'], str) and owner['root'].startswith('/') and owner['root'] == review['owner_root'],
         'owner receipt, worktree, repository, branch or successor preimage differs')
    need(isinstance(receipt['session_id'], str) and re.fullmatch('[0-9a-f]{32}', receipt['session_id']) and
         all(isinstance(receipt[k], str) and 1 <= len(receipt[k]) <= 128 and
             re.fullmatch('[A-Za-z0-9_.-]+', receipt[k]) for k in ('history_id', 'transaction_id', 'operation_id')),
         'invalid owner receipt identities')
    pins = [p.token(receipt[k], p.SHA, k) for k in RECEIPT_FIELDS if k.endswith('_sha256')]
    need(not set([observation_sha256, package.digest, proof, *pins]).intersection(revoked),
         'owner evidence revoked')
    # A reviewed arbitrary file is not evidence of a native apply. Require the
    # original correlated successful Launcher result, matching the independently
    # observed session and native apply projection byte-for-byte.
    inner = qualification.get('native') or {}
    session = (inner.get('data') or {}).get('session') or {}
    applied = session.get('native_apply') or {}
    from .execution_identity import validate
    execution = validate(qualification.get('execution_identity'))
    native_execution = validate((inner.get('data') or {}).get('execution_identity'))
    need(qualification.get('schema') == 'devtool.launcher-result.v1' and
         qualification.get('native_result_verified') is True and qualification.get('native_correlation_verified') is True and
         qualification.get('action') in ('apply', 'lifecycle') and qualification.get('ok') is True and
         type(qualification.get('exit_code')) is int and qualification['exit_code'] == 0 and
         type(qualification.get('process_exit')) is int and qualification['process_exit'] == 0 and
         qualification.get('package_sha256') == package.digest and
         inner.get('schema') == 'devtool.launcher-native.v1' and inner.get('ok') is True and
         type(inner.get('exit_code')) is int and inner['exit_code'] == 0 and
         inner.get('package_sha256') == package.digest and inner.get('action') == qualification['action'] and
         execution['package_sha256'] == package.digest and
         all(native_execution.get(key) == value for key, value in execution.items()) and
         all(key in native_execution for key in ('runtime_commit', 'runtime_tree', 'cli_sha256')) and
         session.get('id') == receipt['session_id'] and session.get('head_sha') == expected['commit'] and
         session.get('repo_root') == owner['root'] and session.get('repository') == source['repository'] and
         session.get('head') == source['branch'] and session.get('base') == manifest['delivery']['base'] and
         (session.get('overlay') or {}).get('sha256') == receipt['artifact_sha256'] and
         p.sha(p.canonical(applied)) == receipt['native_apply_sha256'] and
         all(applied.get(key) == receipt[key] for key in ('history_id', 'transaction_id', 'operation_id', 'artifact_sha256')),
         'original correlated native apply result differs')
    from .launcher_v4_native import verify_native_artifact
    verify_native_artifact(artifact_path, receipt['artifact_sha256'], manifest, payload)
    need(all(review['successor_'+key] == config[field] for key, field in (
        ('commit', 'post_commit'), ('tree', 'post_tree'), ('entry', 'entry'), ('milestone', 'milestone'))),
        'review does not authorize this successor identity')
    before = identity(repo, clean=True)
    need(before['repository'].casefold() == owner['repository'].casefold() and before['branch'] == owner['branch'] and
         before['source_sha'] == config['post_commit'] and before['source_tree'] == config['post_tree'],
         'authoring checkout differs from reviewed successor')
    verify_git(repo, expected, source)
    need(_git(repo, 'rev-list', '--parents', '-n', '1', before['source_sha']) ==
         before['source_sha']+' '+owner['source_sha'], 'successor is not direct child of actual owner commit')
    need(identity(repo, clean=True) == before, 'authoring checkout changed during review')
    return {'schema': 'devtool.owner-commit-adoption.v1', 'observation_sha256': observation_sha256,
            'review_sha256': review_sha256, 'qualification_sha256': proof, 'package_sha256': package.digest,
            'source_commit': owner['source_sha'], 'source_tree': owner['source_tree'],
            'successor_commit': before['source_sha'], 'replay_authorized': False,
            'native_apply_authorized': False, 'qualification_granted': False}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--package', type=Path, required=True)
    parser.add_argument('--sha256', required=True)
    args = parser.parse_args(argv)
    try:
        sys.stdout.buffer.write(p.canonical(observe(args.repo, p.load(args.package, args.sha256))))
        return 0
    except (ValueError, RuntimeError, OSError, KeyError, TypeError) as exc:
        print('Owner observation refused: '+type(exc).__name__, file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
