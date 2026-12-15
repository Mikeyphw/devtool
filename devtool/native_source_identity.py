"""Shared read-only Git identity and runtime inventory attestation.

Trust selection remains the caller's responsibility. A clean Git status alone
is not a byte-level proof (skip-worktree and assume-unchanged can conceal edits).
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import os
from pathlib import Path
import stat
import subprocess
from typing import Iterator

from . import native_runtime_preflight as preflight

_CACHE: ContextVar[dict | None] = ContextVar('native_source_inventory', default=None)
_MAX_FILES = 8192
_MAX_BYTES = 128 * 1024 * 1024


@contextmanager
def observation_scope() -> Iterator[None]:
    """One invocation only. Never reuse an observation across mutation gates."""
    token = _CACHE.set({})
    try:
        yield
    finally:
        _CACHE.reset(token)


def separate(left: Path, right: Path) -> bool:
    a, b = left.resolve(), right.resolve()
    return not (a.is_relative_to(b) or b.is_relative_to(a))


def git_bytes(root: Path, *args: str, offline: bool = False, input_bytes: bytes | None = None) -> bytes:
    env = preflight._git_env()
    if offline:
        # A missing promisor object is a refusal, never a hidden network fetch.
        # The empty protocol whitelist also covers older Git versions that do
        # not recognize GIT_NO_LAZY_FETCH.
        env.update(GIT_NO_LAZY_FETCH='1', GIT_ALLOW_PROTOCOL='',
                   GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull)
    try:
        result = subprocess.run([preflight._trusted_git_binary(), '-c',
            'core.fsmonitor=false', '-c', 'core.hooksPath=/dev/null',
            '-C', str(root), *args], env=env,
            input=input_bytes, capture_output=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise preflight.NativePreflightError('Runtime Git inventory unavailable', code='RUNTIME_GIT_INVENTORY_UNAVAILABLE') from exc
    if result.returncode:
        raise preflight.NativePreflightError('Runtime Git inventory refused', code='RUNTIME_GIT_INVENTORY_REFUSED')
    return result.stdout


def _signature(path: Path) -> tuple[int, ...]:
    info = path.lstat()
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns)


def runtime_inventory(root: Path, commit: str, *, mutation: bool = False) -> dict[str, str]:
    """Verify all tracked package bytes, and reject extra importable files.

    Cache only within an explicit observation scope, after rechecking directory
    membership and inode/stat signatures. Mutation callers always rehash.
    """
    root = preflight._regular_root(root, 'runtime')
    preflight._sha(commit, 'runtime inventory commit')
    if preflight._git(root, 'rev-parse', 'HEAD') != commit:
        raise preflight.NativePreflightError('Runtime source changed before inventory', code='RUNTIME_INVENTORY_MISMATCH')
    cache = _CACHE.get()
    key = (str(root), commit)
    cached = cache.get(key) if cache is not None and not mutation else None
    blobs: dict[str, str] = {}
    for raw in git_bytes(root, 'ls-tree', '-r', '-z', commit, '--', 'devtool').split(b'\0'):
        if not raw:
            continue
        meta, name = raw.split(b'\t', 1)
        mode, kind, blob = meta.decode('ascii').split()
        rel = os.fsdecode(name)
        if kind != 'blob' or mode not in ('100644', '100755') or not rel.startswith('devtool/'):
            raise preflight.NativePreflightError('Unsupported runtime inventory entry', code='RUNTIME_UNSUPPORTED_RUNTIME_INVENTORY_ENTRY')
        blobs[rel] = preflight._sha(blob, 'runtime blob')
    if not blobs or len(blobs) > _MAX_FILES:
        raise preflight.NativePreflightError('Runtime inventory exceeds file budget or is empty', code='RUNTIME_INVENTORY_EXCEEDS_FILE_BUDGET_OR_IS_EMPTY')
    signatures = {}
    total = 0
    def walk_error(exc: OSError) -> None:
        raise preflight.NativePreflightError('Runtime inventory directory unavailable', code='RUNTIME_INVENTORY_DIRECTORY_UNAVAILABLE') from exc
    for directory, dirs, files in os.walk(root/'devtool', followlinks=False, onerror=walk_error):
        folder = Path(directory)
        if folder.is_symlink():
            raise preflight.NativePreflightError('Runtime package contains symlink directory', code='RUNTIME_PACKAGE_CONTAINS_SYMLINK_DIRECTORY')
        for name in dirs:
            child = folder/name
            if child.is_symlink():
                raise preflight.NativePreflightError('Runtime package contains symlink directory', code='RUNTIME_PACKAGE_CONTAINS_SYMLINK_DIRECTORY')
        # Cached bytecode is not part of the committed source inventory. Native
        # children use a fresh private cache prefix rather than reading it.
        if '__pycache__' in dirs:
            dirs.remove('__pycache__')
        for name in files:
            path = folder/name
            rel = path.relative_to(root).as_posix()
            if rel not in blobs:
                raise preflight.NativePreflightError('Untracked runtime package entry: '+rel, code='RUNTIME_INVENTORY_MISMATCH')
            signature = _signature(path)
            if not stat.S_ISREG(signature[2]):
                raise preflight.NativePreflightError('Nonregular runtime package entry: '+rel, code='RUNTIME_INVENTORY_MISMATCH')
            signatures[rel] = signature
            total += signature[3]
            if total > _MAX_BYTES:
                raise preflight.NativePreflightError('Runtime inventory exceeds byte budget', code='RUNTIME_INVENTORY_EXCEEDS_BYTE_BUDGET')
    if signatures.keys() != blobs.keys():
        raise preflight.NativePreflightError('Runtime inventory missing committed entries', code='RUNTIME_INVENTORY_MISSING_COMMITTED_ENTRIES')
    if cached != (blobs, signatures):
        for rel, blob in blobs.items():
            path = root/rel
            flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
            fd = os.open(path, flags)
            with os.fdopen(fd, 'rb') as stream:
                start = os.fstat(stream.fileno())
                data = stream.read(signatures[rel][3]+1)
                end = os.fstat(stream.fileno())
            expected = signatures[rel]
            if ((start.st_dev,start.st_ino,start.st_size,start.st_mtime_ns,start.st_ctime_ns) !=
                (end.st_dev,end.st_ino,end.st_size,end.st_mtime_ns,end.st_ctime_ns)
                or _signature(path) != expected or len(data) != expected[3]
                or hashlib.sha1(b'blob '+str(len(data)).encode()+b'\0'+data).hexdigest() != blob):
                raise preflight.NativePreflightError('Runtime working bytes differ from committed blob: '+rel, code='RUNTIME_INVENTORY_MISMATCH')
    if preflight._git(root, 'rev-parse', 'HEAD') != commit:
        raise preflight.NativePreflightError('Runtime source changed during inventory', code='RUNTIME_INVENTORY_MISMATCH')
    if cache is not None:
        cache[key] = (blobs, signatures)
    return blobs
