"""Bounded, read-only diagnostic index over existing producer-owned evidence.

This is not a receipt verifier, recovery authority, retention engine, or another
journal. Never associate records by timestamps, artifact name or package hash.
Only explicit identities are projected; old carrier receipts can remain unlinked.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, replace
import hashlib
import json
import os
from pathlib import Path
import re
import stat

from .execution_identity import validate as validate_identity
from .native_refusal import result_diagnostic
from .xdg import state_dir, state_home

MAX_SCAN = 2048
MAX_RECORD = 8 * 1024 * 1024
MAX_TOTAL = 32 * 1024 * 1024
MAX_PREFIX = 16 * 1024
_HEX32 = re.compile(r'[0-9a-f]{32}\Z')
_HEX64 = re.compile(r'[0-9a-f]{64}\Z')
_TX = re.compile(r'[0-9]{8}T[0-9]{6}Z-[0-9a-f]{12}\Z')
_RUN = re.compile(r'(?:[0-9a-f]{32}|native-lifecycle-[0-9a-f]{32})\Z')
_NAME = re.compile(r'[A-Za-z0-9_.-]{1,255}\Z')


def _matches(value, pattern):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _object(value):
    return value if isinstance(value, dict) else {}


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate JSON key')
        result[key] = value
    return result


def _invalid_constant(_):
    raise ValueError('nonfinite JSON')


def _json(raw):
    return _object(json.loads(raw, object_pairs_hook=_unique, parse_constant=_invalid_constant))


def _identity(value):
    try:
        return validate_identity(value)
    except (TypeError, ValueError):
        return {}


@dataclass(frozen=True, slots=True)
class IndexRecord:
    path: Path
    layer: str
    kind: str
    mtime: float
    size: int
    identities: tuple[tuple[str, str], ...] = ()
    state: str = 'unlinked'
    selectable: bool = False
    related_paths: tuple[Path, ...] = ()
    diagnostic_code: str | None = None
    diagnostic_stage: str | None = None

    @property
    def correlation_id(self):
        return dict(self.identities).get('correlation_id', '')


@dataclass(frozen=True, slots=True)
class LogIndex:
    records: tuple[IndexRecord, ...]
    diagnostics: tuple[str, ...]


def index_state_home() -> Path | None:
    """An explicit native state override is an isolation boundary.

    The optional explicit *state home* grants cross-layer discovery only, not
    authority to write there. Relative paths never trigger a cwd scan.
    """
    explicit = os.environ.get('DEVTOOL_LOG_INDEX_STATE_HOME', '').strip()
    if explicit:
        path = Path(explicit).expanduser()
        if not path.is_absolute():
            raise ValueError('DEVTOOL_LOG_INDEX_STATE_HOME must be absolute')
        # Refuse aliases at/below this explicitly selected root.
        if path.resolve(strict=False) != path:
            raise ValueError('unsafe log index state home')
        return path
    if os.environ.get('DEVTOOL_XDG_DIR', '').strip():
        return None
    return state_home()


@contextmanager
def _directory(path: Path):
    """Walk directories using no-follow descriptors; never race via symlink parents."""
    if not path.is_absolute() or '..' in path.parts:
        raise ValueError('unsafe directory path')
    read_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    # Android allows searching system-owned ancestors without allowing their
    # directory entries to be read. Keep those descriptors traversal-only;
    # the final producer directory must still be readable and no-follow.
    walk_flags = getattr(os, 'O_PATH', os.O_RDONLY) | os.O_DIRECTORY | os.O_NOFOLLOW
    parts = path.parts[1:]
    fd = os.open(path.anchor, walk_flags if parts else read_flags)
    try:
        for index, component in enumerate(parts):
            flags = read_flags if index == len(parts) - 1 else walk_flags
            child = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def cross_layer_native_state() -> Path | None:
    """A known native sibling only; do not follow substituted directories."""
    try:
        home = index_state_home()
        if home is not None:
            root = home/'devtool'/'launcher-native'
            with _directory(root) as fd:
                if os.fstat(fd).st_uid == os.geteuid():
                    return root
    except (OSError, ValueError, RuntimeError):
        pass
    return None


def _identities(identity=None, **extra):
    result = {}
    value = _identity(identity)
    for key in ('correlation_id', 'launcher_invocation_id', 'carrier_invocation_id',
                'carrier_job_id', 'package_sha256'):
        if key in value:
            result[key] = value[key]
    for key, item in extra.items():
        if key in ('provider_run_id', 'provider_attempt', 'provider_workflow_id', 'provider_repository_id'):
            if type(item) is int and 0 < item < 10**19:
                result[key] = str(item)
        elif _matches(item, _HEX64 if key.endswith('sha256') else _RUN if key == 'run_id' else _TX if key == 'transaction_id' else _HEX32):
            result[key] = item
    return tuple(sorted(result.items()))


def _native_refs(value):
    """Fixed known result envelopes, not recursive extraction of arbitrary data."""
    data = _object(value)
    session = _object(data.get('session'))
    apply = _object(session.get('native_apply')) or _object(data.get('native_apply'))
    observation = _object(data.get('observation'))
    ci24 = _object(observation.get('ci24')) or _object(data.get('ci24'))
    if not ci24 and data.get('event') == 'pull_request':
        ci24 = data
    execution = _object(data.get('execution_ref')) or _object(data.get('execution'))
    sid = session.get('id') or session.get('session_id') or data.get('session_id')
    if data.get('session_id') not in (None, sid):
        sid = None
    run = ci24.get('run_id')
    attempt = ci24.get('run_attempt')
    provider = {}
    if type(run) is int and run > 0 and type(attempt) is int and attempt > 0:
        provider = {'provider_run_id': run, 'provider_attempt': attempt,
                    'provider_workflow_id': ci24.get('workflow_id'),
                    'provider_repository_id': ci24.get('repository_id')}
    return {'session_id': sid, 'run_id': execution.get('run_id'),
            'transaction_id': apply.get('transaction_id'), 'history_id': apply.get('history_id'), **provider}


def _canonical_digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


class _Reader:
    def __init__(self):
        self.remaining = MAX_TOTAL
        self.remaining_entries = MAX_SCAN * 4
        self.diagnostics = set()
        self.launcher_receipts = {}

    def scan(self, directory, *, directories=False, pattern=_NAME):
        found = []
        if self.remaining_entries <= 0:
            self.diagnostics.add("global-directory-scan-limit")
            return found
        try:
            with _directory(directory) as fd, os.scandir(fd) as entries:
                for i, entry in enumerate(entries):
                    if self.remaining_entries <= 0:
                        self.diagnostics.add("global-directory-scan-limit")
                        break
                    self.remaining_entries -= 1
                    if i >= MAX_SCAN:
                        self.diagnostics.add('directory-scan-limit')
                        break
                    if not _matches(entry.name, pattern):
                        continue
                    if entry.is_symlink():
                        self.diagnostics.add('unsafe-record-link')
                        continue
                    if (entry.is_dir(follow_symlinks=False) if directories else entry.is_file(follow_symlinks=False)):
                        found.append(directory / entry.name)
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            self.diagnostics.add('directory-unavailable')
        return sorted(found)

    def read(self, path, *, prefix=False, private=True):
        """Read regular same-owner records only, with no device/FIFO or link reads."""
        try:
            with _directory(path.parent) as parent:
                info = os.fstat(parent)
                if private and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
                    raise ValueError('unsafe producer directory')
                named = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                if not stat.S_ISREG(named.st_mode) or named.st_nlink != 1:
                    raise ValueError('unsafe record type')
                fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
                with os.fdopen(fd, 'rb') as stream:
                    before = os.fstat(stream.fileno())
                    if ((named.st_dev, named.st_ino) != (before.st_dev, before.st_ino)
                            or not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
                            or before.st_uid != os.geteuid()
                            or (private and before.st_mode & 0o077)):
                        raise ValueError('unsafe producer record')
                    limit = MAX_PREFIX if prefix else MAX_RECORD
                    count = min(before.st_size, limit) if prefix else before.st_size
                    if count > limit or count > self.remaining:
                        self.diagnostics.add('metadata-read-limit')
                        return None
                    raw = stream.read(count)
                    self.remaining -= len(raw)
                    after = os.fstat(stream.fileno())
                    current = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                    if ((before.st_dev, before.st_ino) != (current.st_dev, current.st_ino)
                            or len(raw) != count or after.st_size < count
                            or (not prefix and (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns))):
                        raise ValueError('record changed during read')
                    return raw, after
        except (OSError, ValueError):
            self.diagnostics.add('unsafe-or-unreadable-record')
            return None

    def record(self, path, layer, kind, *, prefix=False, private=True, selectable=False):
        value = self.read(path, prefix=prefix, private=private)
        if value is None:
            return None
        raw, info = value
        return IndexRecord(path, layer, kind, info.st_mtime, info.st_size, selectable=selectable), raw

    def launcher(self, path):
        value = self.record(path, 'launcher', 'transcript', prefix=True, selectable=True)
        if value is None:
            return []
        row, raw = value
        try:
            if b'\n' not in raw:
                raise ValueError('incomplete start record')
            start = _json(raw.split(b'\n', 1)[0])
            digest = start.get('package_sha256')
            if start.get('event') != 'start' or not _matches(digest, _HEX64):
                raise ValueError('unrecognized transcript start')
            identity = _identity(start.get('execution_identity'))
            if ('execution_identity' in start and not identity) or (identity and identity['package_sha256'] != digest):
                raise ValueError('contradictory start identity')
            row = replace(row, identities=_identities(identity, package_sha256=digest), state='completion-unconfirmed')
        except (ValueError, TypeError, RecursionError):
            self.diagnostics.add('invalid-launcher-start')
            return []
        receipt = path.with_suffix('.receipt.json')
        if not receipt.exists() and not receipt.is_symlink():
            return [row]
        value = self.record(receipt, 'launcher', 'receipt')
        if value is None:
            return [row]
        reference, raw = value
        try:
            result = _json(raw)
            if (result.get('schema') != 'devtool.launcher-result.v1'
                    or result.get('transcript') != str(path)
                    or result.get('package_sha256') != digest
                    or result.get('action') != start.get('action')
                    or ('execution_identity' in result and not _identity(result['execution_identity']))
                    or _identity(result.get('execution_identity')) != identity):
                raise ValueError('receipt binding differs')
            native = _object(result.get('native'))
            data = _object(native.get('data'))
            native_identity = _identity(data.get('execution_identity'))
            verified = (native.get('schema') == 'devtool.launcher-native.v1'
                        and native.get('package_sha256') == digest
                        and native.get('action') == start.get('action')
                        and type(native.get('exit_code')) is int
                        and native.get('exit_code') == result.get('exit_code')
                        and result.get('native_result_verified') is True)
            linked = (verified and identity and native_identity and all(native_identity.get(k) == v for k, v in identity.items())
                      and result.get('native_correlation_verified') is True)
            refs = _native_refs(data) if verified and (linked or not identity) else {}
            state = 'receipt-recorded' if linked else 'receipt-unlinked'
            diagnostic = result_diagnostic(result) if (linked or not identity or not result.get('native_result_verified')) else None
            diagnostic_fields = ({'diagnostic_code':diagnostic['code'],'diagnostic_stage':diagnostic['stage']} if diagnostic else {})
            reference = replace(reference, identities=_identities(identity, package_sha256=digest, **refs),
                                state=state, related_paths=(path,), **diagnostic_fields)
            self.launcher_receipts[str(path)] = (_canonical_digest(result), reference)
            return [replace(row, state=state, related_paths=(receipt,), **diagnostic_fields), reference]

        except (ValueError, TypeError, RecursionError):
            self.diagnostics.add('launcher-receipt-binding-mismatch')
            return [row, replace(reference, state='binding-mismatch')]

    def native(self, path):
        value = self.record(path, 'native', 'log', prefix=True, private=False, selectable=True)
        if value is None:
            # Existing explicit/bridge log locations remain discoverable even
            # if metadata cannot be read under our UID or scan budget. Never
            # infer a correlation from an inaccessible record.
            try:
                info = path.lstat()
                if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    return IndexRecord(path, 'native', 'log', info.st_mtime, info.st_size,
                                       state='metadata-unavailable', selectable=True)
            except OSError:
                pass
            return None
        row, raw = value
        # Never read arbitrary process stdout for correlation. The fixed
        # producer header precedes the first status line, with bounded length.
        lines = raw.decode('utf-8', errors='replace').splitlines()
        if not lines or lines[0] != '--- devtool run start ---':
            return row
        fields = {}
        complete = False
        for line in lines[1:33]:
            if line.startswith('Devtool status:'):
                complete = True
                break
            for prefix, key in (('Devtool run id: ', 'run_id'), ('Devtool correlation id: ', 'correlation_id')):
                if line.startswith(prefix):
                    if key in fields:
                        return row
                    fields[key] = line[len(prefix):]
        if complete and _matches(fields.get('run_id'), _RUN):
            refs = [('run_id', fields['run_id'])]
            if _matches(fields.get('correlation_id'), _HEX32):
                refs.append(('correlation_id', fields['correlation_id']))
            return replace(row, identities=tuple(refs), state='header-recorded')
        return row

    def runner(self, path):
        value = self.record(path, 'ordenator', 'runner-receipt')
        if value is None:
            return None
        row, raw = value
        try:
            doc = _json(raw)
            if doc.get('schema') != 'agent.ordenator.runner-output.v1':
                raise ValueError('unknown runner receipt')
            projected = _object(doc.get('result'))
            outer = _identity(doc.get('execution_identity'))
            inner = _identity(projected.get('execution_identity'))
            if (('execution_identity' in doc and not outer)
                    or ('execution_identity' in projected and not inner)
                    or (outer and inner and outer != inner)):
                raise ValueError('runner identity conflict')
            identity = outer or inner
            if identity.get('carrier_sha256') not in (None, doc.get('artifact_sha256')):
                raise ValueError('runner artifact identity conflict')
            # Historical allowlisted projections carry no correlation. Their
            # explicit native identifiers remain useful, but are not a join.
            launcher = _object(projected.get('native')) if projected.get('schema') == 'agent.ordenator.result.v1' else projected
            native = _object(launcher.get('native')) if launcher.get('schema') == 'devtool.launcher-result.v1' else launcher
            refs = _native_refs(_object(native.get('data'))) if native.get('schema') == 'devtool.launcher-native.v1' else {}
            return replace(row, identities=_identities(identity, carrier_sha256=doc.get('artifact_sha256'), **refs),
                           state='receipt-recorded' if identity else 'receipt-unlinked')
        except (ValueError, TypeError, RecursionError):
            self.diagnostics.add('invalid-runner-receipt')
            return None

    def carrier_report(self, path):
        value = self.record(path, 'ordenator', 'carrier-report')
        if value is None:
            return None
        row, raw = value
        try:
            doc = _json(raw)
            if doc.get('schema') != 'agent.ordenator.result.v1' or doc.get('artifact_sha256') != path.parent.name:
                raise ValueError('carrier report identity differs')
            ids = _identities(carrier_sha256=doc.get('artifact_sha256'), inner_sha256=doc.get('inner_sha256'))
            native = _object(doc.get('native'))
            target = native.get('transcript')
            if not isinstance(target, str) or len(target) > 4096:
                target = ''
            # Only an already enumerated, validated Launcher receipt is a
            # candidate. Never open a path supplied by the report itself.
            known = self.launcher_receipts.get(target)
            carrier_identity = _identity(doc.get('execution_identity'))
            native_identity = _identity(native.get('execution_identity'))
            bound = (bool(carrier_identity) and carrier_identity == native_identity and
                     carrier_identity.get('carrier_sha256') == doc['artifact_sha256'] and
                     doc.get('carrier_correlation_verified') is True)
            legacy = 'execution_identity' not in doc and doc.get('native_result_verified') is True
            if (known and doc.get('native_durable_receipt_verified') is True
                    and (bound or legacy) and known[0] == _canonical_digest(native)):
                ref = known[1]
                return replace(row, identities=tuple(sorted({**dict(ids), **dict(ref.identities)}.items())),
                               related_paths=(ref.path, *ref.related_paths), state='launcher-receipt-linked')
            return replace(row, identities=ids, state='launcher-receipt-unlinked')
        except (ValueError, TypeError, RecursionError):
            self.diagnostics.add('invalid-carrier-report')
            return None

    def tmux(self, directory):
        # The job contains argv. Never display/copy it or follow its socket/cwd.
        value = self.record(directory/'job.json', 'ordenator', 'tmux-job')
        if value is None:
            return []
        row, raw = value
        try:
            job = _json(raw)
            digest = hashlib.sha256(raw).hexdigest()
            runner = job.get('runner_sha256')
            if job.get('schema') != 'agent.ordenator.tmux-job.v1' or job.get('id') != directory.name or not _matches(runner, _HEX64):
                raise ValueError('invalid tmux job')
            ids = _identities(carrier_job_id=directory.name)
            row = replace(row, identities=ids, state='completion-unconfirmed')
            legacy, current = directory/'result.json', directory/'completion'/'receipt.json'
            paths = [p for p in (legacy, current) if p.exists() or p.is_symlink()]
            if len(paths) > 1:
                raise ValueError('ambiguous tmux receipt')
            if not paths:
                return [row]
            value = self.record(paths[0], 'ordenator', 'tmux-completion')
            if value is None:
                return [row]
            receipt, result_raw = value
            result = _json(result_raw)
            if (result.get('schema') != 'agent.ordenator.tmux-result.v1' or result.get('id') != directory.name
                    or result.get('job_sha256') != digest or result.get('runner_sha256') != runner
                    or type(result.get('exit_code')) is not int or not 0 <= result['exit_code'] <= 255):
                raise ValueError('tmux receipt binding differs')
            return [replace(row, state='completion-recorded'), replace(receipt, identities=ids, state='completion-recorded')]
        except (ValueError, TypeError, RecursionError):
            self.diagnostics.add('tmux-receipt-binding-mismatch')
            return [replace(row, state='binding-mismatch')]

    def lifecycle(self, directory):
        path = directory/'execution-events.jsonl'
        if not path.exists() and not path.is_symlink():
            return None
        value = self.record(path, 'native', 'lifecycle-journal', prefix=True, private=False)
        if value is None:
            return None
        row, raw = value
        try:
            if b'\n' not in raw:
                raise ValueError('incomplete start record')
            start = _json(raw.split(b'\n', 1)[0])
            metadata = _object(_object(start.get('metadata')).get('invocation_metadata'))
            if start.get('event_type') != 'run.started' or start.get('run_id') != directory.name:
                raise ValueError('invalid lifecycle start')
            return replace(row, identities=_identities(metadata.get('execution_identity'), run_id=directory.name), state='start-recorded')
        except (ValueError, TypeError, RecursionError):
            self.diagnostics.add('invalid-lifecycle-start')
            return None

    def lifecycle_history(self, directory):
        path = directory/'execution.json'
        if not path.exists() and not path.is_symlink():
            return None
        value = self.record(path, 'native', 'lifecycle-history', private=False)
        if value is None:
            return None
        row, raw = value
        try:
            doc = _json(raw)
            execution = _object(doc.get('execution'))
            metadata = _object(execution.get('invocation_metadata'))
            if (doc.get('schema_version') != 1 or doc.get('kind') != 'devtool.execution.snapshot'
                    or doc.get('run_id') != directory.name or execution.get('run_id') != directory.name):
                raise ValueError('invalid lifecycle history')
            return replace(row, identities=_identities(metadata.get('execution_identity'), run_id=directory.name), state='snapshot-recorded')
        except (ValueError, TypeError, RecursionError):
            self.diagnostics.add('invalid-lifecycle-history')
            return None


def native_log_reference(path: Path) -> IndexRecord | None:
    return _Reader().native(path)


def read_log_index(native_paths=()) -> LogIndex:
    """Return a current snapshot. Missing/rotated refs disappear, never mutate evidence."""
    reader = _Reader()
    by_path = {}

    def add(rows):
        for row in rows:
            if row is not None:
                by_path[row.path] = row

    # Native listing already obeys explicit bridge/log override and Android
    # fallback policy. It remains the only active-tail authority.
    for path in native_paths:
        add([reader.native(Path(path))])
    try:
        home = index_state_home()
    except (ValueError, OSError, RuntimeError):
        home = None
        reader.diagnostics.add('invalid-index-state-home')
    native_roots = [state_dir()]
    if home is not None:
        native_roots.append(home/'devtool'/'launcher-native')
        launcher_dir = home/'devtool'/'launcher-v4'/'logs'
        launcher_files = reader.scan(launcher_dir, pattern=re.compile(r'invocation-[A-Za-z0-9_-]+(?:\.jsonl|\.receipt\.json)\Z'))
        transcripts = {p for p in launcher_files if p.suffix == '.jsonl'}
        for path in sorted(transcripts):
            add(reader.launcher(path))
        for path in launcher_files:
            if path.name.endswith('.receipt.json') and path.with_name(path.name.removesuffix('.receipt.json')+'.jsonl') not in transcripts:
                value = reader.record(path, 'launcher', 'receipt')
                if value is not None:
                    add([replace(value[0], state='transcript-missing')])
                    reader.diagnostics.add('launcher-transcript-missing')
        for directory in reader.scan(home/'ordenator'/'reports', directories=True, pattern=_HEX64):
            for path in reader.scan(directory, pattern=re.compile(r'result-[A-Za-z0-9_-]+\.json\Z')):
                add([reader.carrier_report(path)])
        for path in reader.scan(home/'ordenator'/'runner-results', pattern=re.compile(r'result-[A-Za-z0-9_-]+\.json\Z')):
            add([reader.runner(path)])
        for directory in reader.scan(home/'ordenator'/'tmux', directories=True, pattern=_HEX32):
            add(reader.tmux(directory))
    for root in dict.fromkeys(native_roots):
        # Explicit native projection overrides are honored only when absolute.
        raw = os.environ.get('DEVTOOL_EXECUTION_PROJECTION_DIR') or os.environ.get('DEVTOOL_EXEC_PROJECTION_DIR')
        directory = Path(raw).expanduser() if raw else root/'execution'
        if not directory.is_absolute():
            reader.diagnostics.add('relative-projection-root-ignored')
            continue
        for child in reader.scan(directory, directories=True, pattern=re.compile(r'native-lifecycle-[0-9a-f]{32}\Z')):
            add([reader.lifecycle(child)])
        history_raw = os.environ.get('DEVTOOL_EXECUTION_HISTORY_DIR') or os.environ.get('DEVTOOL_EXEC_HISTORY_DIR')
        history = Path(history_raw).expanduser() if history_raw else root/'history'
        if not history.is_absolute():
            reader.diagnostics.add('relative-history-root-ignored')
            continue
        for child in reader.scan(history, directories=True, pattern=re.compile(r'native-lifecycle-[0-9a-f]{32}\Z')):
            add([reader.lifecycle_history(child)])
    records = tuple(sorted(by_path.values(), key=lambda row: (row.mtime, str(row.path))))
    return LogIndex(records, tuple(sorted(reader.diagnostics)))
