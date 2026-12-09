"""Proof-only recovery of an interrupted launcher apply before transaction intent.

The caller supplies a reviewed original launcher binding, not an instruction to
execute it. Every observable effect is rechecked under native reservation before
RUN retirement. Missing proof is a refusal, never absence inferred from a log.
"""
from __future__ import annotations

from .launcher_validation_contract import MAX_NATIVE_RECOVERY_ARCHIVE_BYTES
from .native_refusal import ClassifiedRefusal, SPECS

import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
from typing import Any
from zipfile import ZipFile, BadZipFile


class PreallocationRefusal(ClassifiedRefusal, RuntimeError):
    """Stable, non-secret native reason for a rejected proof."""

    def __init__(self, message):
        code = message if type(message) is str and message.startswith('PREALLOCATION_') and message in SPECS else None
        super().__init__(message, code=code)


def _need(ok: bool, code: str) -> None:
    if not ok:
        raise PreallocationRefusal(code)


def _hex(value: object, length: int) -> bool:
    return isinstance(value, str) and re.fullmatch(rf'[0-9a-f]{{{length}}}', value) is not None


def _json(raw: bytes) -> dict[str, Any]:
    def unique(pairs):
        result = {}
        for key, value in pairs:
            _need(key not in result, 'PREALLOCATION_DUPLICATE_JSON')
            result[key] = value
        return result
    result = json.loads(raw, object_pairs_hook=unique,
                        parse_constant=lambda _: (_ for _ in ()).throw(PreallocationRefusal('PREALLOCATION_NONFINITE_JSON')))
    _need(isinstance(result, dict), 'PREALLOCATION_INVALID_JSON')
    return result


def _read(path: Path, limit: int) -> bytes:
    # Never follow a symlink in a native-owned path. Canonical system/home
    # ancestors (including Termux's system aliases) have already been resolved.
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
    try:
        before = os.fstat(fd)
        _need(stat.S_ISREG(before.st_mode) and 0 < before.st_size <= limit,
              'PREALLOCATION_FILE_UNSAFE')
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            data = stream.read(limit + 1)
        after = os.fstat(fd)
        _need(len(data) == before.st_size and
              (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) ==
              (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns),
              'PREALLOCATION_FILE_CHANGED')
        return data
    finally:
        os.close(fd)


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _shape(proof: dict) -> None:
    fields = {'schema', 'run_id', 'record_sha256', 'operation_id', 'repository', 'branch',
              'source_sha', 'source_tree', 'launcher_name', 'manifest_scope', 'commit_message',
              'validation_mode', 'cleanup'}
    _need(isinstance(proof, dict) and set(proof) == fields and
          proof['schema'] == 'devtool.preallocation-binding.v1', 'PREALLOCATION_BINDING_INVALID')
    for name, size in [('run_id', 32), ('operation_id', 32), ('record_sha256', 64),
                       ('source_sha', 40), ('source_tree', 40), ('manifest_scope', 64)]:
        _need(_hex(proof[name], size), 'PREALLOCATION_BINDING_INVALID')
    for key, pattern in [('repository', r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+'),
                         ('branch', r'[A-Za-z0-9_./-]{1,200}'),
                         ('launcher_name', r'[A-Za-z0-9_.-]{1,120}')]:
        _need(isinstance(proof[key], str) and re.fullmatch(pattern, proof[key]) is not None
              and '..' not in proof[key], 'PREALLOCATION_BINDING_INVALID')
    _need(isinstance(proof['commit_message'], str) and 0 < len(proof['commit_message']) <= 1024
          and '\0' not in proof['commit_message'] and proof['validation_mode'] in {'full', 'static'},
          'PREALLOCATION_BINDING_INVALID')
    pins = proof['cleanup']
    _need(isinstance(pins, list) and 0 < len(pins) <= 16, 'PREALLOCATION_RECEIPT_ROSTER_INVALID')
    seen = set()
    for pin in pins:
        _need(isinstance(pin, dict) and set(pin) == {'attachment_id', 'sha256', 'receipt_id', 'result_count'}
              and _hex(pin['attachment_id'], 32) and _hex(pin['sha256'], 64)
              and isinstance(pin['receipt_id'], str) and re.fullmatch(r'cleanup-receipt:[0-9a-f]{32}', pin['receipt_id']) is not None
              and type(pin['result_count']) is int and 0 < pin['result_count'] <= 256
              and pin['attachment_id'] not in seen, 'PREALLOCATION_RECEIPT_ROSTER_INVALID')
        seen.add(pin['attachment_id'])


def original_scaffold(repo: Path, *, launcher_name: str, source_sha: str, commit_message: str,
                      validation_mode: str, operation_id: str) -> Path:
    """Find the exact native retained scaffold by the original operation identity."""
    # Use the same scaffold store and literal argv as the historical launcher.
    root = Path(os.environ.get('XDG_STATE_HOME') or str(Path.home()/'.local/state')).expanduser().absolute()/'devtool'/'launchers'
    from .host_capabilities import canonical_host_path
    canonical = canonical_host_path(root)
    _need(root.is_dir() and not root.is_symlink() and canonical.resolve() == canonical
          and root.stat().st_mode & 0o077 == 0, 'PREALLOCATION_SCAFFOLD_STORE_UNSAFE')
    prefix = launcher_name + '-' + source_sha[:12] + '-'
    matches = []
    for count, candidate in enumerate(root.iterdir(), 1):
        _need(count <= 4096, 'PREALLOCATION_SCAFFOLD_INVENTORY_LIMIT')
        if not re.fullmatch(re.escape(prefix) + r'[0-9a-f]{8}\.zip', candidate.name):
            continue
        flags = [] if validation_mode == 'full' else ['--static-validate']
        argv = ['--host', '--repo', str(repo), '--no-clipboard', 'apply', 'overlay', str(candidate),
                '--yes', '--commit', commit_message, '--commit-mode', 'new', *flags, '--keep-artifact']
        operation = _sha(json.dumps({'command': 'apply', 'argv': argv}, sort_keys=True,
                                    separators=(',', ':')).encode())[:32]
        if operation == operation_id:
            matches.append(candidate)
    _need(len(matches) == 1, 'PREALLOCATION_ORIGINAL_SCAFFOLD_UNPROVEN')
    return matches[0]


def _archive(repo: Path, proof: dict) -> dict:
    from .native_interruption import manifest_scope
    from .artifacts import validate_artifact
    candidate=original_scaffold(repo, launcher_name=proof['launcher_name'], source_sha=proof['source_sha'],
                                commit_message=proof['commit_message'], validation_mode=proof['validation_mode'],
                                operation_id=proof['operation_id'])
    raw = _read(candidate, MAX_NATIVE_RECOVERY_ARCHIVE_BYTES)
    with ZipFile(io.BytesIO(raw)) as archive:
        info = archive.infolist()
        names = [item.filename for item in info]
        _need(len(info) <= 4096 and len(names) == len(set(names)) and
              names.count('.devtool-artifact.json') == 1 and
              sum(item.file_size for item in info) <= 32*1024*1024 and
              archive.getinfo('.devtool-artifact.json').file_size <= 256*1024,
              'PREALLOCATION_SCAFFOLD_INVENTORY_INVALID')
        manifest = _json(archive.read('.devtool-artifact.json'))
    _need(manifest_scope(manifest) == proof['manifest_scope'] and
          manifest.get('schema_version') == 2 and manifest.get('base_contract_mode') == 'exact-tree' and
          manifest.get('base_commit') == proof['source_sha'] and manifest.get('base_tree') == proof['source_tree'] and
          validate_artifact(repo, candidate).ok and _read(candidate, MAX_NATIVE_RECOVERY_ARCHIVE_BYTES) == raw,
          'PREALLOCATION_SCAFFOLD_BINDING_MISMATCH')
    return {'sha256': _sha(raw), 'manifest_scope': proof['manifest_scope'], 'operation_id': proof['operation_id']}


def _verified_partial_cleanup(repo: Path, doc: dict, rows: list) -> bool:
    """Recognize only native local cleanup's protected no-op / absent outcomes.

    LIFE emits ``partial`` whenever at least one candidate is protected.
    That status alone proves nothing: verify the producer's complete action
    roster, receipt identity and deletion accounting. Never reinterpret failed,
    incomplete, opaque, remote, or evidence-invalidating cleanup as harmless.
    The original receipt and its protected status remain unchanged.
    """
    from .cleanup_lifecycle import _digest
    from .repository_identity import build_repository_identity

    if (set(doc) != {'receipt_id', 'plan_id', 'repository_id', 'scope', 'destination',
                     'status', 'results', 'reclaimed_bytes', 'invalidated_evidence_ids', 'tombstones'}
            or doc['status'] != 'partial'
            or not isinstance(doc['plan_id'], str)
            or not re.fullmatch(r'cleanup-plan:[0-9a-f]{32}', doc['plan_id'])
            or doc['repository_id'] != build_repository_identity(repo).fingerprint
            or type(doc['reclaimed_bytes']) is not int or doc['reclaimed_bytes'] < 0
            or not isinstance(doc['tombstones'], list)):
        return False
    payload = {k: doc[k] for k in ('plan_id', 'status', 'results', 'reclaimed_bytes')}
    if doc['receipt_id'] != 'cleanup-receipt:' + _digest(payload)[:32]:
        return False
    seen = set()
    resources = set()
    removed = {}
    reclaimed = 0
    protected = False
    for row in rows:
        if (not isinstance(row, dict) or set(row) != {'action_id', 'resource_id', 'path',
                'status', 'reclaimed_bytes', 'reason', 'postcondition'}
                or not isinstance(row['action_id'], str)
                or not re.fullmatch(r'cleanup:[0-9a-f]{32}', row['action_id'])
                or not isinstance(row['resource_id'], str)
                or not re.fullmatch(r'generated:[0-9a-f]{32}', row['resource_id'])
                or row['action_id'] in seen or row['resource_id'] in resources
                or not isinstance(row['path'], str) or not Path(row['path']).is_absolute()
                or '\0' in row['path'] or not isinstance(row['reason'], str)
                or type(row['reclaimed_bytes']) is not int or row['reclaimed_bytes'] < 0):
            return False
        seen.add(row['action_id'])
        resources.add(row['resource_id'])
        if row['status'] == 'protected':
            if row['reclaimed_bytes'] != 0 or row['postcondition'] != '' or not row['reason']:
                return False
            protected = True
        elif row['status'] == 'applied' and row['postcondition'] == 'absent':
            removed[row['action_id']] = (row['resource_id'], row['path'])
            reclaimed += row['reclaimed_bytes']
        else:
            return False
    tombstones = {}
    for tombstone in doc['tombstones']:
        if (not isinstance(tombstone, dict) or set(tombstone) != {'resource_id', 'candidate_id',
                'path', 'owner', 'provider', 'destination', 'reason', 'source_snapshot'}
                or not isinstance(tombstone['candidate_id'], str)
                or tombstone['candidate_id'] in tombstones
                or tombstone['destination'] != 'local'
                or tombstone['reason'] != 'cleanup-plan-applied'
                or not isinstance(tombstone['source_snapshot'], dict)):
            return False
        tombstones[tombstone['candidate_id']] = (tombstone['resource_id'], tombstone['path'])
    return protected and reclaimed == doc['reclaimed_bytes'] and tombstones == removed


def _receipts(repo: Path, catalog, proof: dict) -> list[dict]:
    from .storage_layout import cleanup_receipt_read_dirs
    from .host_capabilities import canonical_host_path
    allowed = {canonical_host_path(path) for path in cleanup_receipt_read_dirs(repo)}
    attached = {item.attachment_id: item for item in catalog.attachments.values()
                if item.run_id == proof['run_id']}
    _need(set(attached) == {pin['attachment_id'] for pin in proof['cleanup']}, 'PREALLOCATION_UNEXPECTED_ATTACHMENTS')
    result = []
    receipt_ids = set()
    for pin in proof['cleanup']:
        item = attached[pin['attachment_id']]
        path = Path(item.path)
        _need(item.kind == 'cleanup-receipt' and item.privacy == 'private' and
              item.state in {'created', 'pinned'} and item.materialized and item.remote_locator is None and
              item.sha256 == pin['sha256'] and canonical_host_path(path.parent) in allowed and
              canonical_host_path(path.parent).resolve() == canonical_host_path(path.parent) and
              path.name == pin['receipt_id'].replace(':', '-')+'.json', 'PREALLOCATION_RECEIPT_BINDING_MISMATCH')
        raw = _read(path, 1024*1024)
        _need(len(raw) == item.size and _sha(raw) == pin['sha256'], 'PREALLOCATION_RECEIPT_BYTES_MISMATCH')
        # Recompute the native attachment identity instead of trusting a label.
        from .run_store import AttachmentDescriptor
        _need(AttachmentDescriptor.from_file(run_id=proof['run_id'], path=path, kind='cleanup-receipt',
                    privacy='private').attachment_id == item.attachment_id, 'PREALLOCATION_RECEIPT_IDENTITY_MISMATCH')
        doc = _json(raw)
        rows = doc.get('results')
        _need(doc.get('receipt_id') == pin['receipt_id'] and doc['receipt_id'] not in receipt_ids and
              doc.get('scope') == 'user-global' and doc.get('destination') == 'local' and
              doc.get('invalidated_evidence_ids') == [] and
              isinstance(rows, list) and len(rows) == pin['result_count'] and
              ((doc.get('status') == 'applied' and
                all(isinstance(row, dict) and row.get('status') == 'applied' and
                    row.get('postcondition') == 'absent' for row in rows)) or
               _verified_partial_cleanup(repo, doc, rows)), 'PREALLOCATION_RECEIPT_EFFECT_UNPROVEN')
        receipt_ids.add(doc['receipt_id'])
        result.append(dict(pin))
    return sorted(result, key=lambda item: item['attachment_id'])


def _no_other_effects(repo: Path, run_id: str) -> None:
    from .artifacts import load_history
    from .reservations import _root_inventory, active_reservations, repo_key
    from .transactions import transaction_root, _repo_key
    from .validation_sessions import load_active_session, active_session_marker
    _need(not active_reservations(repo) and not active_session_marker(repo).is_symlink()
          and load_active_session(repo) is None, 'PREALLOCATION_RESERVATION_OR_VALIDATION_ACTIVE')
    _need(not any(row.get('operation_id') == run_id for row in load_history(repo, strict=True)),
          'PREALLOCATION_ARTIFACT_HISTORY_EXISTS')
    roots = {transaction_root(repo)} | {data/'transactions'/key for _, data in _root_inventory(repo)
                                      for key in {repo_key(repo), _repo_key(repo)}}
    count = 0
    for root in sorted(roots):
        directory = root/'history'
        _need(not root.is_symlink() and not directory.is_symlink(), 'PREALLOCATION_HISTORY_UNSAFE')
        if not directory.exists():
            continue
        _need(directory.is_dir(), 'PREALLOCATION_HISTORY_UNSAFE')
        for path in directory.glob('*.json'):
            count += 1
            _need(count <= 4096, 'PREALLOCATION_HISTORY_LIMIT')
            row = _json(_read(path, 4*1024*1024))
            _need(row.get('origin_run_id') != run_id and row.get('run_id') != run_id
                  and (row.get('git_recovery') or {}).get('exo_run_id') != run_id,
                  'PREALLOCATION_TRANSACTION_HISTORY_EXISTS')


def observe(repo: Path, catalog, row: dict, proof: dict) -> dict:
    """Return an exact proof for this row, or fail closed with a safe reason."""
    from .run_recovery import _digest
    try:
        _shape(proof)
        _need(row.get('run_id') == proof['run_id'] and row.get('operation_id') == proof['operation_id'] and
              _digest(row) == proof['record_sha256'] and row.get('command_id') == 'apply' and
              row.get('status') == 'running' and row.get('dispatch_state') == 'dispatched' and
              row.get('transaction_intents') == [] and 'exit_code' not in row and
              not row.get('native_recovery') and row.get('repo_root') == str(repo), 'PREALLOCATION_RUN_BINDING_MISMATCH')
        _need(not any(proof['run_id'] in (rel.parent_run_id, rel.child_run_id) for rel in catalog.relations.values()),
              'PREALLOCATION_UNEXPECTED_RELATIONS')
        from .native_repository import identity
        current = identity(repo, clean=True)
        _need(current['repository'].casefold() == proof['repository'].casefold() and
              all(current[key] == proof[key] for key in ('source_sha', 'source_tree', 'branch')),
              'PREALLOCATION_PREIMAGE_MISMATCH')
        _no_other_effects(repo, proof['run_id'])
        artifact = _archive(repo, proof)
        receipts = _receipts(repo, catalog, proof)
        return {'proof_sha256': _digest(proof), 'artifact': artifact, 'cleanup_receipts': receipts,
                'source_sha': proof['source_sha'], 'source_tree': proof['source_tree'],
                'transaction_allocated': False, 'acceptance_inferred': False}
    except PreallocationRefusal:
        raise
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, BadZipFile, subprocess.SubprocessError) as exc:
        raise PreallocationRefusal('PREALLOCATION_EVIDENCE_UNREADABLE') from exc
