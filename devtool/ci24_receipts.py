"""Versioned native CI24 receipt slots, independent of checkout location.

The slot reserves a repository/source/workflow/event/PR context before a run
exists. Once observed, the numeric workflow, repository, run and attempt are
immutable bindings. The slot is a locator, not qualification evidence. Only
the existing provider verifier may establish a current PASS.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from copy import deepcopy
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import uuid
from time import monotonic, sleep

from .actions_dispatch import _durable_record
from . import host_file_lock as fcntl
from .github_actions import GitHubActionsError, _slug
from .xdg import state_roots
from .process_identity import boot_token, observe_process, process_start_token

SCHEMA = 'devtool.ci24-receipt.v2'
SHA = re.compile(r'[a-f0-9]{40}\Z')
HEX = re.compile(r'[a-f0-9]{64}\Z')
LEGACY_DIR = re.compile(r'[a-f0-9]{20}\Z')
MAX_BYTES = 512 * 1024
MAX_CONTEXTS = 512
MAX_LEGACY_DIRS = 4096


class OperationActive(GitHubActionsError):
    """A live native observer owns the receipt; retry observation only."""


def require(ok, message):
    if not ok:
        raise GitHubActionsError(message)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def canonical(data):
    return json.dumps(data, sort_keys=True, separators=(',', ':'), ensure_ascii=False,
                      allow_nan=False).encode('utf-8')


def exists(path):
    return path.exists() or path.is_symlink()


def directory(path, *, create=False, private=True):
    if create and not exists(path):
        path.mkdir(mode=0o700, exist_ok=True, parents=True)
    if not exists(path):
        return False
    info = path.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
            and (not private or not info.st_mode & 0o077), 'Unsafe CI24 receipt directory')
    return True


def read(path):
    # No symlink or hard-link aliases, owner-only files and bounded strict JSON.
    before = path.lstat()
    require(stat.S_ISREG(before.st_mode), 'Unsafe CI24 receipt file')
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, 'O_NOFOLLOW', 0)), 'rb') as handle:
        info = os.fstat(handle.fileno())
        require((info.st_dev, info.st_ino) == (before.st_dev, before.st_ino) and stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                and info.st_nlink == 1 and not info.st_mode & 0o077
                and 0 < info.st_size <= MAX_BYTES, 'Unsafe CI24 receipt file')
        raw = handle.read(MAX_BYTES + 1)
    require(len(raw) <= MAX_BYTES, 'CI24 receipt exceeds bound')
    def pairs(items):
        result = {}
        for key, value in items:
            require(key not in result, 'Duplicate CI24 receipt key')
            result[key] = value
        return result
    try:
        row = json.loads(raw, object_pairs_hook=pairs,
                         parse_constant=lambda _: require(False, 'Nonfinite CI24 receipt value'))
    except (ValueError, UnicodeError) as exc:
        raise GitHubActionsError('Invalid CI24 receipt JSON') from exc
    require(isinstance(row, dict), 'Invalid CI24 receipt object')
    return raw, row


def positive(value):
    return type(value) is int and value > 0


def context(record, tree):
    event = record.get('event', 'workflow_dispatch')
    branch, workflow = record.get('branch'), record.get('workflow')
    number = record.get('pr_number')
    require(record.get('schema') == 1 and record.get('kind') == 'ci24'
            and isinstance(record.get('repository'), str)
            and isinstance(record.get('repo_root'), str) and Path(record['repo_root']).is_absolute()
            and record.get('source_tree', tree) == tree
            and isinstance(record.get('source_sha'), str) and SHA.fullmatch(record['source_sha'])
            and isinstance(tree, str) and SHA.fullmatch(tree)
            and isinstance(branch, str) and re.fullmatch(r'[A-Za-z0-9._/-]{1,128}', branch) and '..' not in branch
            and isinstance(workflow, str) and re.fullmatch(r'[A-Za-z0-9_.-]{1,128}\.ya?ml', workflow)
            and ((event == 'pull_request' and positive(number))
                 or (event == 'workflow_dispatch' and number is None)),
            'Existing CI24 receipt has incomplete or invalid context; inspect, NEVER dispatch twice')
    return dict(repository=_slug(record['repository']).casefold(), source_sha=record['source_sha'],
                source_tree=tree, branch=branch, workflow=workflow, event=event, pr_number=number)


def binding(record):
    reserved = record.get('reserved_request_id')
    require(reserved is None or (isinstance(reserved, str) and re.fullmatch(r'[a-f0-9]{32}', reserved)
            and record.get('request_id') == reserved and record.get('event') == 'workflow_dispatch'),
            'Invalid CI24 reserved dispatch request')
    verification = record.get('verification') or {}
    handoff = record.get('required_ci_handoff') or {}
    require(isinstance(verification, dict) and isinstance(handoff, dict), 'Invalid CI24 receipt evidence')
    def consistent(key, *values):
        values = [value for value in values if value is not None]
        require(all(positive(value) for value in values) and len(set(values)) <= 1,
                'CI24 receipt '+key+' conflict')
        return values[0] if values else None
    result = dict(repository_id=consistent('repository ID', record.get('repository_id'), verification.get('repository_id')),
                workflow_id=consistent('workflow ID', record.get('workflow_id'), handoff.get('workflow_id')),
                run_id=consistent('run ID', record.get('run_id'), verification.get('run_id'), handoff.get('run_id')),
                run_attempt=consistent('attempt', record.get('run_attempt'), verification.get('run_attempt'), handoff.get('run_attempt')))
    require(positive(result['workflow_id']) and (result['run_attempt'] is None or result['run_id'] is not None),
            'Incomplete CI24 workflow/run/attempt binding')
    return result


@dataclass
class Entry:
    path: Path
    row: dict
    slot: dict
    sha256: str
    legacy: dict[str, str]
    canonical: bool
    aliases: tuple[Path, ...] = ()
    retained_aliases: dict[str, str] | None = None


class Store:
    def __init__(self, root, head, branch, slug, tree):
        self.root = Path(root).resolve()
        self.head, self.branch, self.slug, self.tree = head, branch, _slug(slug).casefold(), tree
        require(SHA.fullmatch(head) and SHA.fullmatch(tree), 'Invalid CI24 source/tree identity')
        self.roots = state_roots()
        self.repo_key = digest(self.slug.encode())
        self.active = self._scope(self.roots[0])
        self.lock_owned = False

    def _scope(self, base):
        return base / 'ci24-receipts-v2' / self.repo_key / self.head

    def _scope_ready(self, base, *, create=False):
        current = base
        # The state root may contain public, unrelated data; only CI24-owned
        # descendants must be private. Reject symlink aliases at that boundary.
        require(not current.is_symlink(), 'Unsafe CI24 state root')
        for part in ('ci24-receipts-v2', self.repo_key, self.head):
            current = current / part
            if not directory(current, create=create):
                return False
        return True

    def _legacy_paths(self):
        total = 0
        for base in self.roots:
            parent = base / 'qualification-workflows'
            if not directory(parent, private=False):
                continue
            for folder in sorted(parent.iterdir()):
                total += 1
                require(total <= MAX_LEGACY_DIRS, 'CI24 historical receipt inventory exceeds bound')
                if not LEGACY_DIR.fullmatch(folder.name):
                    continue
                # A symlink can conceal a receipt or an interrupted lock.
                require(not folder.is_symlink(), 'Unsafe historical CI24 receipt directory')
                if not folder.is_dir():
                    continue
                yield folder / (self.head + '-ci24.json')

    def _legacy_entries(self):
        result = {}
        for path in self._legacy_paths():
            if not exists(path):
                continue
            directory(path.parent)
            raw, row = read(path)
            require(row.get('source_sha') == self.head and isinstance(row.get('repo_root'), str)
                    and Path(row['repo_root']).is_absolute()
                    and digest(row['repo_root'].encode())[:20] == path.parent.name,
                    'Historical CI24 receipt source/worktree identity mismatch')
            require(isinstance(row.get('repository'), str), 'Historical CI24 repository identity missing')
            if _slug(row['repository']).casefold() != self.slug:
                continue
            slot = context(row, self.tree)
            binding(row)
            key = digest(canonical(slot))
            previous = result.get(key)
            if previous:
                require(previous.sha256 == digest(raw), 'Conflicting canonical and legacy qualification receipts; no new dispatch')
                previous.legacy[str(path)] = digest(raw)
            else:
                result[key] = Entry(path, row, slot, digest(raw), {str(path): digest(raw)}, False)
        return result

    def entries(self):
        legacy = self._legacy_entries()
        groups = {}
        for base in self.roots:
            if not self._scope_ready(base):
                continue
            paths = sorted(self._scope(base).glob('*.json'))
            require(len(paths) <= MAX_CONTEXTS, 'CI24 receipt context inventory exceeds bound')
            for path in paths:
                require(HEX.fullmatch(path.stem), 'Invalid CI24 context filename')
                raw, envelope = read(path)
                row = envelope.get('record')
                require(envelope.get('schema') == SCHEMA and isinstance(row, dict), 'Invalid versioned CI24 receipt')
                integrity = envelope.get('envelope_sha256')
                require(isinstance(integrity, str) and integrity == digest(canonical(
                    {k: v for k, v in envelope.items() if k != 'envelope_sha256'})),
                    'CI24 versioned receipt envelope integrity mismatch')
                slot = context(row, self.tree)
                require(slot['repository'] == self.slug and slot['source_sha'] == self.head
                        and slot == envelope.get('context') and digest(canonical(slot)) == path.stem
                        and binding(row) == envelope.get('binding')
                        and digest(canonical(row)) == envelope.get('record_sha256'),
                        'CI24 versioned receipt identity/integrity mismatch')
                refs, aliases = envelope.get('legacy_receipts'), envelope.get('retained_aliases')
                for values in (refs, aliases):
                    require(isinstance(values, dict) and all(isinstance(k, str) and Path(k).is_absolute()
                            and isinstance(v, str) and HEX.fullmatch(v) for k, v in values.items()),
                            'Invalid historical receipt references')
                groups.setdefault(path.stem, []).append(Entry(path, row, slot, digest(raw), refs, True,
                                                             retained_aliases=aliases))
        found = {}
        for key, group in groups.items():
            # Equal bytes are a proven duplicate. When an owner has advanced,
            # its exact predecessor alias digest must still identify every
            # retained copy. Never pick latest mtime or merge differing proofs.
            if len({item.sha256 for item in group}) == 1:
                owner = group[0]
            else:
                owners = [item for item in group if all(item.retained_aliases.get(str(other.path)) == other.sha256
                          for other in group if other is not item)]
                require(len(owners) == 1, 'Conflicting versioned CI24 receipts; inspect before resume')
                owner = owners[0]
            others = {str(item.path): item.sha256 for item in group if item is not owner}
            require(all(others.get(k) == v for k, v in owner.retained_aliases.items()),
                    'Retained CI24 receipt alias changed or disappeared; inspect before resume')
            current_ids = binding(owner.row)
            for item in group:
                if item is not owner:
                    require(all(value is None or current_ids[k] == value for k, value in binding(item.row).items()),
                            'Retained CI24 receipt alias contradicts exact binding')
            owner.aliases = tuple(item.path for item in group if item is not owner)
            owner.retained_aliases = others
            old = legacy.pop(key, None)
            discovered = old.legacy if old else {}
            require(set(owner.legacy.values()) == set(discovered.values())
                    and all(k not in discovered or discovered[k] == v for k, v in owner.legacy.items()),
                    'Conflicting canonical and legacy qualification receipts; inspect before resume')
            # Existing legacy bytes remain untouched. A newly located exact
            # duplicate may be retained by digest, including state relocation.
            owner.legacy = {**owner.legacy, **discovered}
            found[key] = owner
        found.update(legacy)
        require(len(found) <= MAX_CONTEXTS, 'CI24 receipt context inventory exceeds bound')
        return list(found.values())

    def select(self, *, event=None, workflow=None, pr_number=None, run_id=None):
        rows = [item for item in self.entries() if item.slot['branch'] == self.branch
                and (event is None or item.slot['event'] == event)
                and (workflow is None or item.slot['workflow'] == workflow)
                and (pr_number is None or item.slot['pr_number'] == pr_number)]
        if run_id is not None and len(rows) > 1:
            exact = [item for item in rows if item.row.get('run_id') == run_id]
            # Explicit ID may resolve exactly one uncorrelated standalone slot;
            # it must never choose between multiple unknown dispatch outcomes.
            rows = exact or [item for item in rows if item.slot['event'] == 'workflow_dispatch'
                             and item.row.get('run_id') is None]
            require(bool(rows), 'Explicit CI24 run contradicts saved contexts')
        require(len(rows) <= 1, 'Ambiguous CI24 receipt contexts; select the exact PR or run ID')
        return rows[0] if rows else None

    @contextmanager
    def _scope_lock(self, base, deadline):
        self._scope_ready(base, create=True)
        path = self._scope(base) / '.operation.lock'
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NONBLOCK | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        try:
            info, current = os.fstat(fd), path.lstat()
            require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                    and info.st_nlink == 1 and not info.st_mode & 0o077
                    and (info.st_dev, info.st_ino) == (current.st_dev, current.st_ino),
                    'Unsafe CI24 operation lock')
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError as exc:
                    if monotonic() >= deadline:
                        raise OperationActive('CI24 receipt operation active; inspect before resume') from exc
                    sleep(min(0.05, max(0, deadline - monotonic())))
            yield
        finally:
            os.close(fd)

    def _lock_identity(self, path):
        return dict(schema='devtool.ci24-compat-lock.v2', repository=self.slug,
                    source_sha=self.head, source_tree=self.tree, lock=str(path))

    def _remove_compat_lock(self, path, raw):
        directory(path)
        require(list(path.iterdir()) == [path / 'owner.json']
                and read(path / 'owner.json')[0] == raw,
                'CI24 compatibility lock changed; inspect before resume')
        (path / 'owner.json').unlink()
        path.rmdir()

    @contextmanager
    def _compat_lock(self, path):
        identity = self._lock_identity(path)
        if exists(path):
            directory(path)
            marker = path / 'owner.json'
            require(exists(marker), 'Legacy qualification operation active or interrupted; inspect before resume')
            raw, owner = read(marker)
            require(all(owner.get(k) == v for k, v in identity.items())
                    and positive(owner.get('pid')) and isinstance(owner.get('start'), str)
                    and isinstance(owner.get('boot'), str) and isinstance(owner.get('nonce'), str)
                    and re.fullmatch(r'[a-f0-9]{32}', owner['nonce'])
                    and observe_process(owner['pid'], owner['start'], owner['boot']) == 'dead',
                    'Legacy qualification operation active or interrupted; inspect before resume')
            history = self.active / 'interrupted-locks'
            directory(history, create=True)
            retained = history / (digest(raw) + '.json')
            if not exists(retained):
                _durable_record(retained, {'owner': owner, 'original_sha256': digest(raw),
                                           'original_hex': raw.hex()})
            require(read(retained)[1].get('original_hex') == raw.hex(), 'Interrupted CI24 lock evidence mismatch')
            self._remove_compat_lock(path, raw)
        try:
            path.mkdir(mode=0o700)
        except FileExistsError as exc:
            raise GitHubActionsError('Legacy qualification operation active or interrupted; inspect before resume') from exc
        # A crash before the owner record becomes durable deliberately leaves
        # an unknown lock requiring inspection, never an inferred dead owner.
        _durable_record(path / 'owner.json', {**identity, 'pid': os.getpid(),
                        'start': process_start_token(os.getpid()), 'boot': boot_token(), 'nonce': uuid.uuid4().hex})
        raw, _ = read(path / 'owner.json')
        try:
            yield
        finally:
            self._remove_compat_lock(path, raw)

    @contextmanager
    def locked(self, *, wait=0):
        # Kernel locks release on process exit. Keep their inode stable and
        # serialize every repository/source context across known state roots.
        # Compatibility locks protect the historical per-worktree writers.
        require(type(wait) is int and 0 <= wait <= 30, 'Invalid CI24 lock wait bound')
        deadline = monotonic() + wait
        with ExitStack() as stack:
            for base in sorted(self.roots, key=str):
                stack.enter_context(self._scope_lock(base, deadline))
            paths = list(self._legacy_paths())
            current = {base / 'qualification-workflows' / digest(str(self.root).encode())[:20] / (self.head + '-ci24.json')
                       for base in self.roots}
            paths.extend(current)
            for path in sorted(set(paths)):
                lock = path.with_suffix('.lock')
                if path not in current and not exists(path) and not exists(lock):
                    continue
                directory(path.parent, create=True)
                stack.enter_context(self._compat_lock(lock))
            self.lock_owned = True
            try:
                yield self
            finally:
                self.lock_owned = False

    def save(self, record, previous):
        require(self.lock_owned, 'CI24 receipt write requires native context lock')
        row = deepcopy(record)
        slot = context(row, self.tree)
        require(slot['repository'] == self.slug and slot['source_sha'] == self.head and slot['branch'] == self.branch,
                'CI24 receipt context drift')
        key = digest(canonical(slot))
        entries = self.entries()
        current = next((item for item in entries if item.slot == slot), None)
        require((current is None and previous is None) or (current is not None and previous is not None
                and current.path == previous.path and current.sha256 == previous.sha256
                and current.legacy == previous.legacy and current.retained_aliases == previous.retained_aliases
                and current.aliases == previous.aliases),
                'CI24 receipt changed during native operation; inspect before resume')
        ids = binding(row)
        require(ids['run_id'] is None or not any(item.slot != slot and item.row.get('run_id') == ids['run_id']
                                               for item in entries), 'CI24 run already belongs to another receipt context')
        refs, aliases = {}, {}
        target = self.active / (key + '.json')
        if current:
            require(current.slot == slot, 'CI24 receipt context changed')
            old = binding(current.row)
            require(all(value is None or ids[k] == value for k, value in old.items()),
                    'CI24 receipt exact run/attempt/workflow/repository binding conflict; no rebind')
            reserved = current.row.get('reserved_request_id')
            if reserved is None and row.get('reserved_request_id') is not None:
                require(current.row.get('state') == 'PREFLIGHT_REJECTED'
                        and current.row.get('request_id') is None and old['run_id'] is None,
                        'CI24 cannot retrofit a dispatch request into a historical reservation')
            if reserved is not None:
                rejected = (row.get('state') == 'PREFLIGHT_REJECTED'
                            and row.get('rejected_request_id') == reserved
                            and row.get('request_id') is None and ids['run_id'] is None)
                require(rejected or (row.get('reserved_request_id') == reserved
                                     and row.get('request_id') == reserved),
                        'CI24 reserved dispatch request changed; no rebind')
            prior_reservation = current.row.get('execution_reservation')
            if prior_reservation is not None and not (
                    current.row.get('state') == 'PREFLIGHT_REJECTED'
                    and current.row.get('request_id') is None and current.row.get('run_id') is None):
                require(row.get('execution_reservation') == prior_reservation,
                        'CI24 execution reservation changed; no rebind')
            refs = current.legacy
            aliases = current.retained_aliases or {}
            if current.canonical:
                target = current.path
        envelope = dict(schema=SCHEMA, context=slot, binding=ids, record=row,
                        record_sha256=digest(canonical(row)), legacy_receipts=refs, retained_aliases=aliases)
        envelope['envelope_sha256'] = digest(canonical(envelope))
        require(len(canonical(envelope)) <= MAX_BYTES // 2, 'CI24 receipt exceeds safe write bound')
        _durable_record(target, envelope)
        saved = next(item for item in self.entries() if item.slot == slot)
        require(saved.path == target and saved.row == row, 'CI24 receipt durable readback mismatch')
        return saved
