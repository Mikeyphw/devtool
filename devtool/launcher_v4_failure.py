"""Bounded, read-only diagnosis of a package's original native apply failure.

The native RUN catalog, history and transaction remain authoritative. Nothing
in this module authorizes a retry, rolls back a transaction or changes a receipt.
Only fixed classifications, checked identities and source-checked test names
may leave the private evidence store; never copy command output or exceptions.
"""
from __future__ import annotations

import ast
from datetime import datetime
import os
from pathlib import Path
import re
import subprocess

from .launcher_v4_package import require, sha
from .native_interruption import _catalog, _inspect
from .native_repository import identity
from .preallocation_recovery import _json, _read, original_scaffold
from .launcher_validation_contract import validation_execution_mode
from .run_recovery import _verified_archived_rollback
from .test_runstore import _receipt_root, _repo_key, valid_canonical_test_run_receipt
from .transactions import transaction_root

_RUN = re.compile(r'[0-9a-f]{32}\Z')
_TX = re.compile(r'[0-9]{8}T[0-9]{6}Z-[0-9a-f]{12}\Z')
_TEST = re.compile(r'^FAILED (tests/[A-Za-z0-9_./-]+\.py)::((?:[A-Za-z_][A-Za-z0-9_]*::)*test_[A-Za-z0-9_]+)(?:\[([A-Za-z0-9_.-]{1,60})\])?(?:\s+- |\s*$)')
_ANSI = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]')
_FAILURES = frozenset({'test_failure', 'dependency_failure', 'platform_failure',
                       'preflight_failure', 'artifact_failure', 'command_failure',
                       'command_timeout', 'environment_failure', 'cleanup_failure',
                       'validation_failure', 'network_timeout'})
_ACTIONS = frozenset({'apply-overlay', 'artifact-validation', 'artifact-test:launcher-profile-local',
                      'validation-contract', 'git-add', 'git-commit', 'apply-rollback',
                      'apply-verification', 'git-index-reconcile'})
_ERRORS = (OSError, ValueError, RuntimeError, TypeError, KeyError, AttributeError, OverflowError, subprocess.SubprocessError)


def _record(path: Path, limit: int) -> tuple[dict, str]:
    require(path.is_absolute() and path.resolve(strict=True) == path
            and not any(p.is_symlink() for p in (path, *path.parents)),
            'unsafe native diagnostic evidence')
    raw = _read(path, limit)
    return _json(raw), sha(raw)


def run_snapshot(repo: Path) -> frozenset[str] | None:
    """Observe RUN identities before dispatch; never substitute an old failure."""
    try:
        return frozenset(_catalog(repo).runs)
    except _ERRORS:
        return None


def _time(row: dict) -> float:
    value = datetime.fromisoformat(row['created_at'])
    require(value.tzinfo is not None, 'invalid diagnostic RUN timestamp')
    return value.timestamp()


def _match(repo: Path, manifest: dict, payload: dict, row: dict):
    """Reuse the native operation-id-to-scaffold binding, not filename recency."""
    from .launcher_v4_native import verify_native_artifact
    from .launcher_validation_contract import MAX_NATIVE_RECOVERY_ARCHIVE_BYTES
    from .preallocation_recovery import PreallocationRefusal
    source = manifest['source']
    try:
        path = original_scaffold(repo, launcher_name=manifest['name'], source_sha=source['source_sha'],
                          commit_message=manifest['delivery']['commit_message'],
                          validation_mode=validation_execution_mode(manifest['plan']),
                          operation_id=row['operation_id'])
    except PreallocationRefusal as exc:
        if str(exc) == 'PREALLOCATION_ORIGINAL_SCAFFOLD_UNPROVEN':
            return None
        raise
    # A dirty current checkout must not hide historical evidence. The
    # native recovery path still performs its stronger current-state gate.
    require(path.resolve(strict=True) == path and not any(p.is_symlink() for p in (path, *path.parents)), 'unsafe native scaffold')
    raw = _read(path, MAX_NATIVE_RECOVERY_ARCHIVE_BYTES)
    digest = sha(raw)
    meta = verify_native_artifact(path, digest, manifest, payload)
    require(_read(path, MAX_NATIVE_RECOVERY_ARCHIVE_BYTES) == raw, 'scaffold changed during diagnosis')
    return path, digest, meta


def _history(repo: Path, run: str, artifact: Path, digest: str) -> tuple[dict, str]:
    from .artifacts import operation_history_entries_dir
    import hashlib
    # Native history's ID includes the CLI command spelling, which for the
    # apply overlay route may be apply-overlay. Accept only one exact record.
    directory = operation_history_entries_dir(repo)
    require(directory.resolve(strict=True) == directory, 'unsafe history directory')
    entries = []
    for command in ('apply', 'apply-overlay'):
        hid = hashlib.sha256(f'{run}\0{digest}\0{command}'.encode()).hexdigest()[:32]
        path = directory / (hid + '.json')
        if path.exists():
            item, pin = _record(path, 8 * 1024 * 1024)
            require(item.get('history_id') == hid, 'native history ID differs')
            entries.append((item, pin))
    require(len(entries) == 1, 'original native history absent or ambiguous')
    item, pin = entries[0]
    require(item.get('operation_id') == run and item.get('artifact') == str(artifact)
            and item.get('sha256') == digest and item.get('type') == 'overlay'
            and item.get('status') in ('failed', 'rolled-back') and not item.get('commit_hash'),
            'native failure history binding differs')
    require(_RUN.fullmatch(str(item.get('history_id') or '')), 'native history identity invalid')
    return item, pin


def _test_source(repo: Path, manifest: dict, payload: dict, module: str, name: str, parameter: str | None) -> bool:
    """Require the test to exist in the reviewed source and selected local test roster."""
    from .native_runtime_preflight import _git
    from .native_source_identity import git_bytes
    require(all(p not in ('', '.', '..') for p in module.split('/')), 'unsafe diagnostic test path')
    tests = manifest['plan']['validation'].get('tests', [])
    selectors = [v for t in tests if isinstance(t, dict) and isinstance(t.get('command'), list)
                 for v in t['command'] if isinstance(v, str) and v.startswith('tests/')]
    node = module + '::' + name
    if not any(s == module or node == s or node.startswith(s + '::') or
               (parameter is not None and s == node + '[' + parameter + ']') for s in selectors):
        return False
    if module in payload:
        raw = payload[module]
    else:
        source = manifest['source']['source_sha']
        result = _git(repo, 'ls-tree', source, '--', module).splitlines()
        if len(result) != 1 or result[0].split('\t', 1)[-1] != module or result[0].split()[0] not in ('100644', '100755'):
            return False
        blob = result[0].split()[2]
        if int(_git(repo, 'cat-file', '-s', blob)) > 1024 * 1024:
            return False
        raw = git_bytes(repo, 'cat-file', 'blob', blob)
    if len(raw) > 1024 * 1024:
        return False
    try:
        tree = ast.parse(raw)
    except (SyntaxError, ValueError):
        return False
    body = tree.body
    parts = name.split('::')
    for part in parts[:-1]:
        matches = [n for n in body if isinstance(n, ast.ClassDef) and n.name == part]
        if len(matches) != 1:
            return False
        body = matches[0].body
    functions = [n for n in body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == parts[-1]]
    return len(functions) == 1


def _test_evidence(repo: Path, manifest: dict, payload: dict, run: str, artifact: Path, execution_root: Path) -> dict:
    receipt, pin = _record(_receipt_root() / _repo_key(execution_root) / (run + '.json'), 8 * 1024 * 1024)
    require(valid_canonical_test_run_receipt(receipt) and receipt['run_id'] == run
            and receipt['repository'] == str(execution_root), 'test receipt binding differs')
    operations = receipt['operations']
    require(len(operations) <= 128, 'diagnostic test operation bound')
    matches = [o for o in operations if o.get('name') == 'artifact-test:launcher-profile-local']
    require(len(matches) == 1, 'original test operation unavailable')
    op = matches[0]; counts = op['counts']
    require(all(type(counts.get(k)) is int and 0 <= counts[k] <= 10**7 for k in ('passed', 'failed', 'skipped', 'total'))
            and counts['failed'] > 0 and counts['total'] == counts['passed'] + counts['failed'] + counts['skipped'],
            'canonical failure counts invalid')
    out = {'test_receipt_sha256': pin, 'tests_passed': counts['passed'],
           'tests_failed': counts['failed'], 'tests_skipped': counts['skipped']}
    # The canonical receipt binds the log location, not its bytes. Report a
    # source-checked observation only; never promote it to an authenticated
    # testcase receipt or use it to permit replay. No dynamic parameter text.
    try:
        from .logstore import state_dir
        log = Path(op['log_path'])
        expected = Path(os.environ.get('DEVTOOL_LOG_DIR') or state_dir() / 'logs').expanduser().absolute()
        require(log.is_absolute() and log.parent == expected and log.resolve(strict=True) == log
                and not any(p.is_symlink() for p in (log, *log.parents)), 'unsafe original native log')
        raw = _read(log, 16 * 1024 * 1024)
        text = _ANSI.sub('', raw.decode('utf-8', 'replace'))
        start, end = text.split('--- devtool run final ---', 1)
        binding = [f'Devtool run id: {run}', f'Devtool repository: {repo}', f'Devtool artifact: {artifact}']
        require(all(b in start[:4096].splitlines() and b in end.splitlines() for b in binding)
                and 'Devtool status: failed' in end.splitlines(), 'original log identity differs')
        rows = []
        for line in start.splitlines():
            match = _TEST.match(line)
            if match:
                module, name, parameter = match.groups()
                if _test_source(repo, manifest, payload, module, name, parameter):
                    rows.append(module + '::' + name)
        names = list(dict.fromkeys(rows))
        if len(names) == 1 and counts['failed'] == 1:
            out['failed_test'] = names[0]
            out['log_sha256'] = sha(raw)
    except _ERRORS + (UnicodeError,):
        pass
    return out


def observe_failed_apply(repo: Path, manifest: dict, payload: dict, *,
                         before: frozenset[str] | None = None, fresh: bool = False) -> dict:
    """Return only bounded facts; absent, corrupt or conflicting evidence stays unknown."""
    unavailable = {'status': 'UNAVAILABLE', 'retry_authorized': False}
    try:
        repo = repo.resolve(strict=True)
        actual = identity(repo, clean=False)
        source = manifest['source']
        if (actual['repository'].casefold() != source['repository'].casefold() or
                actual['branch'] != source['branch'] or actual['source_sha'] != source['source_sha'] or
                actual['source_tree'] != source['source_tree']):
            return {'status': 'NO_MATCHING_PREIMAGE', 'retry_authorized': False}
        if fresh and before is None:
            return unavailable
        catalog = _catalog(repo)
        rows = [(rid, r) for rid, r in catalog.runs.items()
                if r.get('command_id') == 'apply' and r.get('repo_root') == str(repo)
                and (not fresh or rid not in before)]
        require(len(rows) <= 128, 'diagnostic apply roster exceeds bound')
        rows.sort(key=lambda item: _time(item[1]), reverse=True)
        for index, (rid, row) in enumerate(rows):
            require(_RUN.fullmatch(rid) and row.get('run_id') == rid, 'invalid native RUN identity')
            matched = _match(repo, manifest, payload, row)
            if matched is None:
                continue
            require(not (index + 1 < len(rows) and _time(rows[index + 1][1]) == _time(row)), 'ambiguous latest native RUN')
            if row.get('status') != 'failed' or row.get('dispatch_state') != 'terminal' or type(row.get('exit_code')) is not int or row['exit_code'] <= 0:
                return {'status': 'NO_TERMINAL_FAILURE', 'retry_authorized': False}
            artifact, digest, _ = matched
            item, history_pin = _history(repo, rid, artifact, digest)
            out = {'status': 'NATIVE_FAILURE_OBSERVED', 'run_id': rid, 'history_id': item['history_id'],
                   'history_sha256': history_pin, 'artifact_sha256': digest, 'native_exit': row['exit_code'],
                   'retry_authorized': False, 'rollback_current_verified': False, 'retry_preflight_ready': False}
            children = item.get('child_outcomes', [])
            require(isinstance(children, list) and len(children) <= 256, 'invalid child outcome roster')
            failed = next((c for c in children if c.get('skipped') is False and type(c.get('returncode')) is int and c['returncode'] != 0), {})
            out['failure_kind'] = failed.get('failure_kind') if failed.get('failure_kind') in _FAILURES else 'UNKNOWN'
            out['failed_action'] = failed.get('name') if failed.get('name') in _ACTIONS else 'UNKNOWN'
            execution_root = repo
            txid = (item.get('transaction') or {}).get('id', '')
            if _TX.fullmatch(txid):
                txroot = transaction_root(repo)
                tx, txpin = _record(txroot / 'history' / (txid + '.json'), 4 * 1024 * 1024)
                require(tx.get('transaction_id') == txid and tx.get('origin_run_id') == rid and
                        tx.get('repo_root') == str(repo) and tx.get('artifact') == str(artifact) and
                        row.get('transaction_intents') == [txid], 'original transaction binding differs')
                out['transaction_id'] = txid; out['transaction_sha256'] = txpin
                isolation = tx.get('isolation') or {}
                if isolation.get('effective') == 'worktree':
                    execution_root = txroot / txid / 'worktree'
                    require(isolation.get('primary_root') == str(repo) and
                            isolation.get('transaction_id') == txid and
                            isolation.get('execution_root') == tx.get('execution_root') == str(execution_root),
                            'test execution root binding differs')
                else:
                    require(tx.get('execution_root') == str(repo), 'test execution root binding differs')
                receipt = tx.get('rollback_receipt') or {}
                recorded = tx.get('status') == 'rolled-back' and receipt.get('verified') is True and receipt.get('state') == 'verified'
                out['rollback_receipt_recorded'] = recorded
                if recorded:
                    out['rollback_current_verified'] = _verified_archived_rollback(repo, txroot, txid, rid, row, tx, terminal_failure=True)
                if out['rollback_current_verified']:
                    try:
                        identity(repo, clean=True)
                        overlay, pending = _inspect(repo)
                        out['retry_preflight_ready'] = not pending and not overlay['active_transactions']
                    except _ERRORS:
                        pass
            if out['failure_kind'] == 'test_failure':
                try:
                    out.update(_test_evidence(repo, manifest, payload, rid, artifact, execution_root))
                except _ERRORS:
                    pass
            return out
        return {'status': 'NO_MATCHING_FAILURE', 'retry_authorized': False}
    except _ERRORS:
        return unavailable
