"""Native, bounded interruption recovery for a single exact worktree.

Uses only RUN/transaction authorities and their existing execution locks.  A
recovery pass never applies an overlay or creates a delivery session. A
frontend must still verify the exact pre/postimage and native delivery binding.
"""
from __future__ import annotations

from .launcher_validation_contract import MAX_NATIVE_RECOVERY_ARCHIVE_BYTES

from pathlib import Path
import hashlib
import json
import subprocess
import os
import re
import zipfile
import uuid
from typing import Any

from .core_runtime import private_run_root
from .overlay.recovery import overlay_recovery_plan, _regular_json
from .run_recovery import plan, reconcile
from .run_store import RunCatalog
from .single_run import SingleRunLock
from .transactions import (transaction_root, transaction_execution_root, resumable_result_publication,
                           resume_transaction_result_publication, rollback_transaction)
from .validation_sessions import load_active_session
from .reservations import active_reservations

TERMINAL = frozenset({'succeeded', 'failed', 'cancelled', 'blocked', 'skipped', 'interrupted'})
_ROLLBACK = frozenset({'explicit_rollback_preflight_clear', 'retry_preflight_clear'})


def _catalog(repo: Path) -> RunCatalog:
    root = private_run_root(repo)
    if root.is_symlink() or (root / 'catalog.json').is_symlink():
        raise RuntimeError('Unsafe RUN catalog')
    catalog = RunCatalog.open(root, create=False)
    if len(catalog.runs) > 10000:
        raise RuntimeError('RUN catalog exceeds bounded recovery inventory')
    return catalog


def _inspect(repo: Path, preallocation: dict | None = None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    overlay = overlay_recovery_plan(repo)
    if (overlay.get('marker_issues') or overlay.get('life', {}).get('catalog') not in {'read_only', 'absent'}
            or overlay.get('read_only') is not True):
        raise RuntimeError('Untrusted native recovery inventory')
    pending = [plan(repo, rid, preallocation=preallocation if preallocation and preallocation.get("run_id") == rid else None) for rid, row in _catalog(repo).runs.items()
               if row.get('status') not in TERMINAL]
    if any(p['owner'] != 'dead' for p in pending):
        raise RuntimeError('Live or unproven RUN owner; recovery refused')
    return overlay, pending


def _bound_active(repo: Path, overlay: dict, pending: list[dict], manifests: tuple[str, ...], result_tree: str) -> tuple[dict, dict, Path, str]:
    rows = overlay['active_transactions']
    if len(rows) != 1:
        raise RuntimeError('Automatic recovery requires a single exact active transaction')
    tx = rows[0]
    txid = tx['transaction_id']
    owners = [p for p in pending if p['transaction_intents'] == [txid]]
    if (len(owners) != 1 or len(pending) != 1 or owners[0]['dispatch_state'] != 'dispatched'
            or tx['owner_live'] is not False):
        raise RuntimeError('Unproven original RUN/transaction ownership')
    path = transaction_root(repo) / txid / 'transaction.json'
    if path.parent.is_symlink() or path.parent.parent.is_symlink():
        raise RuntimeError('Unsafe transaction directory')
    journal = _regular_json(path)
    if (journal.get('origin_run_id') != owners[0]['run_id'] or journal.get('transaction_id') != txid
            or journal.get('repo_root') != str(repo)):
        raise RuntimeError('Original transaction identity mismatch')
    if manifests:
        artifact = Path(journal.get('artifact', ''))
        if (artifact.is_symlink() or not artifact.is_file() or artifact.stat().st_size > MAX_NATIVE_RECOVERY_ARCHIVE_BYTES):
            raise RuntimeError('Original scoped artifact unavailable')
        try:
            with zipfile.ZipFile(artifact) as archive:
                members = [i for i in archive.infolist() if i.filename == '.devtool-artifact.json']
                if (len(members) != 1 or members[0].file_size > 256 * 1024
                        or sum(i.file_size for i in archive.infolist()) > 32 * 1024 * 1024):
                    raise ValueError('Unsafe recovery artifact inventory')
                manifest = json.loads(archive.read(members[0]))
                if manifest_scope(manifest) not in manifests:
                    raise RuntimeError('Active transaction outside reviewed artifact scope')
            from .artifacts import validate_artifact
            if not validate_artifact(repo, artifact, check_source_state=False).ok:
                raise RuntimeError('Original artifact integrity refused')
        except (zipfile.BadZipFile, KeyError, TypeError) as exc:
            raise RuntimeError('Original scoped artifact invalid') from exc
    # A resumable validation session has its own lifecycle and may include
    # host-forbidden Gradle tasks. Never roll it back or run it blindly.
    if load_active_session(repo) is not None:
        raise RuntimeError('Native validation session requires its bound continuation')
    if tx['classification'] in _ROLLBACK and not tx['blockers']:
        action = 'rollback'
    elif (tx['classification'] == 'publication_preflight_clear' and not tx['blockers']
          and resumable_result_publication(path) is not None):
        execution = transaction_execution_root(journal)
        env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
        env.update(GIT_NO_REPLACE_OBJECTS='1', GIT_OPTIONAL_LOCKS='0')
        def git(*args: str) -> str:
            return subprocess.check_output(['git', '-C', str(execution), *args],
                                           env=env, text=True, timeout=15).strip()
        policy = journal.get('commit_policy') or {}
        start = (journal.get('git_state') or {}).get('initial_head') or ''
        commit = policy.get('result_commit') or ''
        if (policy.get('mode') != 'new' or policy.get('published_rewrite')
                or git('rev-list', '--parents', '-n', '1', commit) != commit+' '+start
                or git('status', '--porcelain', '--untracked-files=all')):
            raise RuntimeError('Sealed result commit topology or cleanliness refused')
        if result_tree and git('rev-parse', 'HEAD^{tree}') != result_tree:
            raise RuntimeError('Sealed result outside reviewed postimage; preserve for native continuation')
        action = 'resume-publication'
    else:
        raise RuntimeError('Native transaction preflight did not establish safe recovery')
    return tx, owners[0], path, action


def manifest_scope(manifest: dict) -> str:
    """Pin exact manifest semantics, independent of equivalent GitHub transports."""
    from .launcher_contract_v3 import canonical_remote
    value = dict(manifest)
    repository = dict(value['repository'])
    repository['remote'] = canonical_remote(repository['remote']).casefold()
    value['repository'] = repository
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def recover(repo: Path, *, approved: bool = False, manifests: tuple[str, ...] = (), result_tree: str = '', preallocation: dict | None = None,
            expected_run_id: str | None = None, expected_plan_sha256: str | None = None) -> dict[str, Any]:
    """Review or recover a single interrupted transaction, then reconcile RUNs.

    Mutation requires explicit approval and repeats the exact native plan while
    holding the existing native transaction reservation. Completed publication
    is not replay permission; unresolved history/session proof remains a veto.
    """
    repo = repo.resolve(strict=True)
    if len(manifests) > 8 or any(not re.fullmatch(r'[a-f0-9]{64}', x) for x in manifests):
        raise ValueError('Exact recovery artifact manifest digest required')
    if result_tree and not re.fullmatch(r'[a-f0-9]{40}', result_tree):
        raise ValueError('Exact recovery postimage tree required')
    if manifests and not result_tree:
        raise ValueError('Scoped recovery requires an exact postimage tree')
    if expected_run_id is not None:
        if not re.fullmatch(r'[0-9a-f]{32}',expected_run_id) or not isinstance(expected_plan_sha256,str) or not re.fullmatch(r'[0-9a-f]{64}',expected_plan_sha256):
            raise ValueError('Exact scoped RUN and plan digest required')
    elif expected_plan_sha256 is not None:
        raise ValueError('RUN scope required for plan digest')
    overlay, pending = _inspect(repo, preallocation)
    if expected_run_id is not None and (len(pending)!=1 or pending[0]['run_id']!=expected_run_id
                                        or pending[0]['plan_sha256']!=expected_plan_sha256):
        raise RuntimeError('Scoped native RUN plan changed before recovery')
    actions = []
    if overlay['active_transactions']:
        tx, owner, path, action = _bound_active(repo, overlay, pending, manifests, result_tree)
        if not approved:
            return {'ready': False, 'action': action, 'transaction_id': tx['transaction_id'],
                    'run_id': owner['run_id'], 'mutation_performed': False}
        recovery_id = uuid.uuid4().hex
        with SingleRunLock(repo, command='native-interruption-recovery', run_id=recovery_id,
                           owned_transaction_id=tx['transaction_id']):
            fresh = _inspect(repo, preallocation)
            tx2, owner2, path2, action2 = _bound_active(repo, *fresh, manifests, result_tree)
            if (tx2, owner2, path2, action2) != (tx, owner, path, action):
                raise RuntimeError('Native recovery plan changed under execution reservation')
            previous_run = os.environ.get('DEVTOOL_RUN_ID')
            os.environ['DEVTOOL_RUN_ID'] = recovery_id
            try:
                result = (rollback_transaction(path, reason='approved native interruption recovery')
                          if action == 'rollback' else resume_transaction_result_publication(path))
            finally:
                if previous_run is None:
                    os.environ.pop('DEVTOOL_RUN_ID', None)
                else:
                    os.environ['DEVTOOL_RUN_ID'] = previous_run
            if result is None or result.returncode != 0:
                raise RuntimeError('Native recovery failed; retained transaction requires review')
            actions.append({'action': action, 'transaction_id': tx['transaction_id'],
                            'run_id': owner['run_id'], 'native_returncode': result.returncode})
        overlay, pending = _inspect(repo, preallocation)
    if expected_run_id is not None and any(p['run_id']!=expected_run_id for p in pending):
        raise RuntimeError('Unreviewed RUN appeared during scoped recovery')
    if overlay['active_transactions'] or load_active_session(repo) is not None or active_reservations(repo):
        raise RuntimeError('Native reservation/session remains active or uncertain')
    # Preflight the entire remaining inventory before retiring any row. The
    # canonical reconciliation rechecks the digest and reservation per write.
    if any(not p['retirement_eligible'] for p in pending):
        from .preallocation_recovery import PreallocationRefusal
        reasons = [p.get('refusal_code') for p in pending if p.get('refusal_code')]
        if reasons:
            raise PreallocationRefusal(reasons[0])
        raise RuntimeError('Native terminal effect or dispatch evidence remains unproven')
    if not approved:
        return {'ready': not pending, 'action': 'reconcile' if pending else 'none',
                'run_ids': [p['run_id'] for p in pending], 'mutation_performed': False}
    for p in pending:
        done = reconcile(repo, p['run_id'], expected_plan_sha256=p['plan_sha256'],
                         preallocation=preallocation if preallocation and preallocation.get('run_id') == p['run_id'] else None)
        if done.get('reconciled') is not True:
            raise RuntimeError('Native RUN reconciliation failed')
        action = {'action': 'reconcile', 'run_id': p['run_id'], 'effect': p['native_effect']}
        if p.get('preallocation_proof'):
            action['preallocation_proof'] = p['preallocation_proof']
        actions.append(action)
    overlay, pending = _inspect(repo, preallocation)
    if overlay['active_transactions'] or pending or active_reservations(repo) or load_active_session(repo) is not None:
        raise RuntimeError('Native state changed after recovery')
    return {'ready': True, 'actions': actions, 'mutation_performed': bool(actions),
            'replay_authorized': False}
