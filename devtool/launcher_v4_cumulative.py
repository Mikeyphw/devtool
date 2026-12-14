"""QRE38: read-only admission of an exact cumulative native increment.

No new executor or journal: the existing author, Git proof, native sessions,
recovery adapter and atomic apply retain their authority. Prior payloads are
immutable and receipts must originate in the same registered worktree.
"""
from __future__ import annotations

from pathlib import Path

from .launcher_v4_package import PROJECT_SCHEMA, Package, require
from .native_runtime_preflight import _git


def review_lineage(repo: Path, package: Package) -> list[dict]:
    """Resolve the exact direct-child commit of each completed entry.

    This proves source continuity only. Authoring may use a private source
    checkout; it does not prove the owner's native application or authorize it.
    """
    if package.protocol != PROJECT_SCHEMA or len(package.entries) < 2:
        return []
    ordered = [row['id'] for row in package.roadmap['milestones']]
    indexes = [ordered.index(row['milestone']) for row in package.entries]
    require(indexes == list(range(indexes[0], indexes[0] + len(indexes))),
            'cumulative registry must follow the reviewed roadmap without gaps or repeats',
            code='HISTORY_CUMULATIVE_MILESTONE_ORDER')
    prior = []
    for old, new in zip(package.entries, package.entries[1:]):
        before, _ = package.native(old['id'])
        after, _ = package.native(new['id'])
        source, successor = before['source'], after['source']
        start, end = source['source_sha'], successor['source_sha']
        require(source['repository'] == successor['repository']
                and source['branch'] == successor['branch']
                and before['delivery']['base'] == after['delivery']['base'],
                'cumulative repository, branch or base changed', code='HISTORY_CUMULATIVE_TARGET_CHANGED')
        require(_git(repo, 'rev-parse', start+'^{tree}') == source['source_tree']
                and _git(repo, 'rev-parse', end+'^{tree}') == old['post_tree']
                and successor['source_tree'] == old['post_tree'],
                'historic source tree differs', code='HISTORY_HISTORIC_SOURCE_TREE_DIFFERS')
        require(_git(repo, 'rev-list', '--parents', '-n', '1', end) == end+' '+start,
                'successor must bind the exact direct native commit; no intervening commit admitted',
                code='HISTORY_CUMULATIVE_DIRECT_PARENT_REQUIRED')
        prior.append({'entry': old['id'], 'milestone': old['milestone'],
                      'source_commit': start, 'commit': end, 'tree': old['post_tree']})
    return prior


def native_receipt(repo: Path, package: Package, expected: dict, rows: list, history: list) -> dict:
    """Verify the original completed native receipt, not merely a Git tree."""
    from .transactions import read_transaction_summary
    from .launcher_v4_native import session_for
    from .launcher_v4_recovery import committed_artifact
    matches = [row for row in rows if row.get('head_sha') == expected['commit']]
    require(len(matches) == 1, 'exact predecessor session missing or ambiguous; reconcile without replay',
            code='HISTORY_CUMULATIVE_RECEIPT_REQUIRED')
    row = session_for(repo, package, expected['entry'], matches[0]['id'])
    native = row['native_apply']
    manifest, payload = package.native(expected['entry'])
    artifact, digest = committed_artifact(repo, manifest, payload, expected['commit'])
    exact = [item for item in history if item.get('commit_hash') == expected['commit']]
    require(len(exact) == 1, 'ambiguous predecessor history',
            code='HISTORY_CUMULATIVE_RECEIPT_MISMATCH')
    item = exact[0]
    tx = item.get('transaction') or {}
    summary = read_transaction_summary(repo, native.get('transaction_id', ''))
    git_state = summary.get('git_state') or {}
    require(str(artifact) == row['overlay']['path'] and digest == row['overlay']['sha256']
            and item.get('artifact') == str(artifact) and item.get('sha256') == digest
            and item.get('history_id') == native.get('history_id')
            and item.get('operation_id') == native.get('operation_id')
            and tx.get('id') == native.get('transaction_id') and tx.get('status') == 'completed'
            and summary.get('transaction_id') == tx.get('id') and summary.get('status') == 'completed'
            and summary.get('repo_root') == str(repo.resolve())
            and summary.get('artifact') == str(artifact)
            and git_state.get('initial_head') == expected['source_commit']
            and git_state.get('applied_commit') == expected['commit']
            and (summary.get('commit_policy') or {}).get('result_commit') == expected['commit']
            and all(key not in native or native[key] == value for key, value in (
                ('source_commit', expected['source_commit']), ('result_parent', expected['source_commit']),
                ('result_commit', expected['commit']), ('result_tree', expected['tree']))),
            'predecessor receipt differs from native history or source',
            code='HISTORY_CUMULATIVE_RECEIPT_MISMATCH')
    ids = {'session_id': row['id'], **{key: native.get(key) for key in ('history_id', 'transaction_id', 'operation_id')}}
    require(all(isinstance(value, str) and value for value in ids.values()),
            'predecessor receipt identities missing', code='HISTORY_CUMULATIVE_RECEIPT_MISMATCH')
    from .launcher_v4_package import canonical, sha
    return {**expected, **ids, 'artifact_sha256': digest,
            'native_apply_sha256': sha(canonical(native)),
            'history_sha256': sha(canonical(item)), 'transaction_sha256': sha(canonical(summary))}


def verify_applied_prefix(repo: Path, package: Package) -> dict | None:
    """Reauthenticate each original native session and retained history artifact.

    A matching Git tree alone is insufficient. Historic sessions may be drifted
    solely because a verified successor was applied in this same worktree.
    Never adopt an owner commit, recover a transaction or issue a mutation here.
    """
    lineage = review_lineage(repo, package)
    if not lineage:
        return None
    from .artifacts import load_history
    from .delivery_session import inventory, status
    from .native_repository import identity
    before = identity(repo, clean=True)
    current, _ = package.native()
    source = current['source']
    require(before['repository'].casefold() == source['repository'].casefold() and before['branch'] == source['branch'],
            'cumulative target is not the original repository and branch', code='HISTORY_CUMULATIVE_TARGET_CHANGED')
    require(before['source_sha'] == source['source_sha'] or
            (before['source_tree'] == package.entry()['post_tree'] and
             _git(repo, 'rev-list', '--parents', '-n', '1', before['source_sha']) ==
             before['source_sha']+' '+source['source_sha']),
            'cumulative checkout is outside the reviewed current increment', code='CANDIDATE_SOURCE_MISMATCH')
    rows = inventory(repo)
    history = load_history(repo, strict=True)
    require(len(history) <= 10000, 'native history exceeds bounded discovery',
            code='HISTORY_NATIVE_HISTORY_EXCEEDS_BOUNDED_DISCOVERY')
    receipts = []
    seen = {key: set() for key in ('session_id', 'history_id', 'transaction_id', 'operation_id')}
    # Even a foreign or older unresolved mutation on this branch is not safe
    # to supersede. Use canonical session status without current-HEAD matching
    # to test the original journal's independent terminality.
    for row in rows:
        require(row.get('source_binding') != 'conflicting-worktree'
                and row.get('source_binding') in ('matching', 'drifted')
                and status(row['id'], inspect_git=False).get('resumable') is True,
                'cumulative session has an unresolved or conflicting operation',
                code='HISTORY_CUMULATIVE_SESSION_UNRESOLVED')
    for expected in lineage:
        verified = native_receipt(repo, package, expected, rows, history)
        ids = {key: verified[key] for key in seen}
        require(all(value not in seen[key] for key, value in ids.items()),
                'predecessor receipt identities reused', code='HISTORY_CUMULATIVE_RECEIPT_MISMATCH')
        for key, value in ids.items():
            seen[key].add(value)
        # Preserve the original QRE38 observation wire shape.
        receipts.append({**expected, **ids, 'artifact_sha256': verified['artifact_sha256']})
    require(identity(repo, clean=True) == before,
            'cumulative checkout changed during admission', code='HISTORY_CUMULATIVE_TARGET_CHANGED')
    return {'schema': 'devtool.cumulative-increment-observation.v1', 'package_sha256': package.digest,
            'predecessor_sha256': package.previous, 'current_entry': package.current,
            'verified_prefix': receipts, 'replay_authorized': False, 'snapshot_only': True,
            'hosted_acceptance': 'PENDING_EXTERNAL'}
