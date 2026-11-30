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


def git_bytes(root: Path, *args: str) -> bytes:
    try:
        result = subprocess.run([preflight._trusted_git_binary(), '-c',
            'core.fsmonitor=false', '-c', 'core.hooksPath=/dev/null',
            '-C', str(root), *args], env=preflight._git_env(),
            capture_output=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise preflight.NativePreflightError('Runtime Git inventory unavailable') from exc
    if result.returncode:
        raise preflight.NativePreflightError('Runtime Git inventory refused')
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
        raise preflight.NativePreflightError('Runtime source changed before inventory')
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
            raise preflight.NativePreflightError('Unsupported runtime inventory entry')
        blobs[rel] = preflight._sha(blob, 'runtime blob')
    if not blobs or len(blobs) > _MAX_FILES:
        raise preflight.NativePreflightError('Runtime inventory exceeds file budget or is empty')
    signatures = {}
    total = 0
    def walk_error(exc: OSError) -> None:
        raise preflight.NativePreflightError('Runtime inventory directory unavailable') from exc
    for directory, dirs, files in os.walk(root/'devtool', followlinks=False, onerror=walk_error):
        folder = Path(directory)
        if folder.is_symlink():
            raise preflight.NativePreflightError('Runtime package contains symlink directory')
        for name in dirs:
            child = folder/name
            if child.is_symlink():
                raise preflight.NativePreflightError('Runtime package contains symlink directory')
        # Cached bytecode is not part of the committed source inventory. Native
        # children use a fresh private cache prefix rather than reading it.
        if '__pycache__' in dirs:
            dirs.remove('__pycache__')
        for name in files:
            path = folder/name
            rel = path.relative_to(root).as_posix()
            if rel not in blobs:
                raise preflight.NativePreflightError('Untracked runtime package entry: '+rel)
            signature = _signature(path)
            if not stat.S_ISREG(signature[2]):
                raise preflight.NativePreflightError('Nonregular runtime package entry: '+rel)
            signatures[rel] = signature
            total += signature[3]
            if total > _MAX_BYTES:
                raise preflight.NativePreflightError('Runtime inventory exceeds byte budget')
    if signatures.keys() != blobs.keys():
        raise preflight.NativePreflightError('Runtime inventory missing committed entries')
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
                raise preflight.NativePreflightError('Runtime working bytes differ from committed blob: '+rel)
    if preflight._git(root, 'rev-parse', 'HEAD') != commit:
        raise preflight.NativePreflightError('Runtime source changed during inventory')
    if cache is not None:
        cache[key] = (blobs, signatures)
    return blobs
