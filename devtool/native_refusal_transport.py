"""Private diagnostic-only handoff for the reviewed legacy native CLI route.

No parsing of terminal prose or target-produced output. A child publishes a
bounded, registered projection only when its actual invocation ends nonzero.
The caller still owns the exit status and all execution/recovery decisions.
Historical runtimes without this protocol remain usable and unclassified.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import tempfile

from .native_refusal import describe, verified_projection, typed_projection, specific_child_projection
from .host_capabilities import publish_atomic_noreplace

SCHEMA = 'devtool.native-child-diagnostic.v1'
ENV = 'DEVTOOL_NATIVE_DIAGNOSTIC_HANDOFF'
LIMIT = 8192
_HEX = re.compile(r'[0-9a-f]{64}\Z')


def _digest(argv):
    return hashlib.sha256(json.dumps(list(argv), ensure_ascii=True, separators=(',', ':')).encode()).hexdigest()


def _decode(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError('duplicate diagnostic key')
            result[key] = value
        return result
    if len(raw) > LIMIT:
        raise ValueError('diagnostic bound')
    return json.loads(raw, object_pairs_hook=pairs, parse_constant=lambda _: (_ for _ in ()).throw(ValueError('nonfinite diagnostic')))


def _private_dir(path):
    info = path.lstat()
    return (path.is_absolute() and path.resolve(strict=True) == path
            and stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
            and not info.st_mode & 0o077)


@dataclass(frozen=True)
class Offer:
    path: Path
    nonce: str
    argv_sha256: str
    parent_pid: int

    def binding(self):
        return {'schema': SCHEMA, 'nonce': self.nonce,
                'argv_sha256': self.argv_sha256, 'parent_pid': self.parent_pid}

    def read(self, rc):
        if type(rc) is not int or not 0 < rc <= 255:
            return None
        try:
            if not _private_dir(self.path.parent):
                return None
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, 'rb') as stream:
                info = os.fstat(stream.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                        or info.st_nlink != 1 or info.st_mode & 0o077 or not 0 < info.st_size <= LIMIT):
                    return None
                raw = stream.read(LIMIT + 1)
                after = os.fstat(stream.fileno())
                if len(raw) != info.st_size or (info.st_size, info.st_mtime_ns, info.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                    return None
            value = _decode(raw)
            expected = {**self.binding(), 'exit_code': rc}
            if (type(value) is not dict or set(value) != {*expected, 'diagnostic'}
                    or any(type(value[k]) is not type(v) or value[k] != v for k, v in expected.items())):
                return None
            return verified_projection(value['diagnostic'])
        except (OSError, ValueError, TypeError, UnicodeError, RecursionError):
            return None


@contextmanager
def child_offer(argv, env, runtime):
    """Only direct, selected Devtool CLI children receive a fresh capability.

    Strip ambient offers even for commands not participating in the protocol.
    Creation failure is diagnostic unavailability, not an execution failure.
    """
    env = dict(env)
    env.pop(ENV, None)
    if (runtime is None or list(argv[:4]) != [sys.executable, '-B', '-m', 'devtool']
            or not (Path(runtime) / 'devtool/native_refusal_transport.py').is_file()):
        yield env, None
        return
    try:
        temp = tempfile.TemporaryDirectory(prefix='devtool-child-diagnostic-')
    except OSError:
        yield env, None
        return
    try:
        path = Path(temp.name).resolve() / 'result.json'
        offer = Offer(path, secrets.token_hex(32), _digest(argv[4:]), os.getpid())
        env[ENV] = json.dumps({**offer.binding(), 'path': str(path)}, separators=(',', ':'))
        yield env, offer
    finally:
        # A diagnostic cleanup failure must not mask the primary result.
        try:
            temp.cleanup()
        except OSError:
            pass


@dataclass
class Invocation:
    offer: Offer
    projection: dict | None = None
    ambiguous: bool = False

    def record(self, projection):
        checked = verified_projection(projection)
        if checked is None:
            return
        if self.ambiguous:
            return
        if self.projection is None:
            self.projection = checked
            return
        previous = self.projection
        if previous == checked:
            return
        old_specific = specific_child_projection(previous) is not None
        new_specific = specific_child_projection(checked) is not None
        if old_specific != new_specific:
            # A generic wrapper cannot erase or conflict with an independently
            # verified cause; a subsequent specific cause can refine a wrapper.
            if new_specific:
                self.projection = checked
            return
        if not old_specific:
            # Multiple non-specific records establish no cause.
            self.projection = describe('NATIVE_CHILD_FAILED')
            return
        if checked['code'] == previous['code']:
            old_causes, new_causes = previous['causes'], checked['causes']
            if new_causes[:len(old_causes)] == old_causes:
                self.projection = checked
                return
            if old_causes[:len(new_causes)] == new_causes:
                return
        # Conflicting specific observations are permanently ambiguous within
        # this invocation, not resolved by chronology or a generic wrapper.
        self.ambiguous = True

    def finish(self, rc):
        if type(rc) is not int or not 0 < rc <= 255:
            return
        diagnostic = (self.projection if not self.ambiguous else None) or describe('NATIVE_CHILD_FAILED')
        value = {**self.offer.binding(), 'exit_code': rc, 'diagnostic': diagnostic}
        try:
            if not _private_dir(self.offer.path.parent):
                return
            raw = (json.dumps(value, sort_keys=True, allow_nan=False) + '\n').encode()
            # Publish only after the complete record has been flushed. The
            # atomic no-replace primitive does not depend on Python hard links.
            staged = self.offer.path.with_name('pending.json')
            fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            try:
                with os.fdopen(fd, 'wb') as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                publish_atomic_noreplace(staged, self.offer.path)
            finally:
                staged.unlink(missing_ok=True)
        except (OSError, ValueError):
            # Never replace a pre-existing result or mask the actual child exit.
            pass


_active: ContextVar[Invocation | None] = ContextVar('native_child_diagnostic', default=None)


def _accept(raw, argv):
    try:
        value = _decode(raw.encode())
        if type(value) is not dict or set(value) != {'schema', 'nonce', 'argv_sha256', 'parent_pid', 'path'}:
            return None
        if (value['schema'] != SCHEMA or type(value['nonce']) is not str or not _HEX.fullmatch(value['nonce'])
                or value['argv_sha256'] != _digest(argv) or type(value['parent_pid']) is not int
                or value['parent_pid'] != os.getppid() or type(value['path']) is not str):
            return None
        path = Path(value['path'])
        if path.name != 'result.json' or not path.parent.name.startswith('devtool-child-diagnostic-') or not _private_dir(path.parent):
            return None
        if path.exists() or path.is_symlink():
            return None
        return Invocation(Offer(path, value['nonce'], value['argv_sha256'], value['parent_pid']))
    except (OSError, ValueError, TypeError, UnicodeError, RecursionError):
        return None


@contextmanager
def invocation(argv):
    # Consume the capability before any target validation, hooks or children.
    # Nested invocations without a fresh offer cannot overwrite the parent.
    raw = os.environ.pop(ENV, None)
    state = _accept(raw, argv) if raw else None
    token = _active.set(state)
    try:
        yield state
    finally:
        _active.reset(token)


def record(projection):
    state = _active.get()
    if state is not None:
        state.record(projection)


def record_code(code):
    if _active.get() is not None:
        record(describe(code))


def record_exception(exc):
    if _active.get() is None:
        return
    # Recognize typed origins and explicitly verified child receipts, not
    # user-controlled error strings or arbitrary exception attributes.
    from .launcher_contract_v3 import NativeCommandRefused
    from .launcher_v4_package import refusal_details
    try:
        if isinstance(exc, NativeCommandRefused):
            projection = verified_projection(refusal_details(exc, 'native-child').get('diagnostic'))
        else:
            projection = typed_projection(exc)
            if projection is None:
                # A reviewed typed cause can survive an older untyped wrapper.
                seen = {id(exc)}
                current = exc
                for _ in range(4):
                    current = current.__cause__ or (None if current.__suppress_context__ else current.__context__)
                    if current is None or id(current) in seen:
                        break
                    seen.add(id(current))
                    projection = typed_projection(current)
                    if projection is not None:
                        break
            if projection is None:
                code = ('NATIVE_EXECUTION_TIMED_OUT' if isinstance(exc, TimeoutError) else
                        'NATIVE_OS_OPERATION_FAILED' if isinstance(exc, OSError) else 'UNCLASSIFIED_REFUSAL')
                projection = describe(code)
        record(projection)
    except (ValueError, TypeError, AttributeError, KeyError):
        # Malformed exception metadata cannot change the original outcome.
        record_code('UNCLASSIFIED_REFUSAL')


def record_operations(results, exit_code):
    """Classify terminal native results, never their command text or logs."""
    if _active.get() is None or not exit_code:
        return
    if exit_code == 130:
        record_code('NATIVE_EXECUTION_INTERRUPTED')
        return
    from .models import OperationResult
    codes = {
        'artifact_failure': 'NATIVE_APPLY_NONPASSING',
        'validation_failure': 'NATIVE_LOCAL_VALIDATION_NONPASSING',
        'artifact_test_failure': 'NATIVE_LOCAL_TEST_NONPASSING',
        'test_failure': 'NATIVE_LOCAL_TEST_NONPASSING',
        'dependency_failure': 'NATIVE_LOCAL_DEPENDENCY_NONPASSING',
        'platform_failure': 'NATIVE_LOCAL_PLATFORM_NONPASSING',
        'command_timeout': 'NATIVE_EXECUTION_TIMED_OUT',
        'network_timeout': 'NATIVE_EXECUTION_TIMED_OUT',
    }
    observed = []
    for result in results:
        if (isinstance(result, OperationResult) and result.returncode != 0
                and not result.skipped and result.name != 'apply-rollback'):
            code = codes.get(result.failure_kind, 'NATIVE_CHILD_FAILED')
            if code not in observed:
                observed.append(code)
    if observed:
        state = _active.get()
        # A typed terminal refusal is more precise than the result category.
        if state.projection is None:
            record(describe(observed[0], causes=observed[1:5]))
