"""Native host observation and portable, exclusive publication primitives.

A capability being exposed by Python is not proof that a filesystem permits
it. Publication requires no hard links and verifies bytes before acceptance.
"""
from __future__ import annotations

import hashlib
import importlib.util
import os
from pathlib import Path
import stat
import sys
import tempfile
from typing import Any

from .host_context import detect_host_context
from .process_identity import observe_process, process_start_token, boot_token


class PublicationError(OSError):
    pass


def file_digest(path: Path) -> str:
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def canonical_host_path(value: str | Path) -> Path:
    """Accept only Android's positively observed system-owned /data/data alias.

    All other symlink/traversal checks belong to the caller's path policy.
    """
    path = Path(value).expanduser().absolute()
    alias, real = Path('/data/data'), Path('/data/user/0')
    if alias not in path.parents or '..' in path.parts:
        return path
    host = detect_host_context()
    if host.termux and not host.inside_chroot:
        try:
            if alias.is_symlink() and alias.lstat().st_uid in (0, 1000) and alias.resolve(strict=True) == real and alias.samefile(real):
                return real / path.relative_to(alias)
        except OSError:
            pass
    return path


def observe() -> dict[str, Any]:
    """Read-only capability evidence, not an assertion of device acceptance."""
    return {'host': detect_host_context().to_dict(),
            'interpreter': {'path': sys.executable, 'version': list(sys.version_info[:3]),
                            'executable': os.access(sys.executable, os.X_OK)},
            'dependencies': {name: importlib.util.find_spec(name) is not None
                             for name in ('rich', 'yaml', 'textual', 'pytest')},
            'process_ownership': observe_process(os.getpid(), process_start_token(os.getpid()), boot_token()),
            'hardlink_api': callable(getattr(os, 'link', None)),
            'hardlink_filesystem': 'UNPROBED',
            'publication_protocol': 'exclusive-create-fsync-verify',
            'atomic_full_file_visibility': False,
            'device_qualified': False}


def publish_exclusive(source: Path, destination: Path, expected: str, *,
                      preserve_failed: bool = False, sync_directory: bool = True) -> None:
    """Reserve destination without clobber, verify exact inode and digest.

    An interruption may leave a partial file; it is never accepted by this
    function or automatically replaced by a later attempt. Normal failure
    cleanup is limited to the exact inode exclusively created by this call.
    """
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(destination, flags, 0o600)
    own = os.fstat(fd)
    try:
        checksum = hashlib.sha256()
        output = os.fdopen(fd, 'wb')
        fd = -1
        with output, source.open('rb') as original:
            if not stat.S_ISREG(own.st_mode) or own.st_nlink != 1:
                raise PublicationError('Exclusive output is not a regular single-link inode')
            for block in iter(lambda: original.read(1024 * 1024), b''):
                output.write(block); checksum.update(block)
            output.flush(); os.fsync(output.fileno())
        actual = destination.lstat()
        if (not stat.S_ISREG(actual.st_mode) or actual.st_nlink != 1 or
                (actual.st_dev, actual.st_ino) != (own.st_dev, own.st_ino) or
                stat.S_IMODE(actual.st_mode) & 0o077 or
                checksum.hexdigest() != expected or file_digest(destination) != expected):
            raise PublicationError('Published output checksum or exclusive identity verification failed')
        if sync_directory and os.name == 'posix':
            directory = os.open(destination.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if not preserve_failed:
            try:
                current = destination.lstat()
                if (current.st_dev, current.st_ino) == (own.st_dev, own.st_ino):
                    destination.unlink()
            except FileNotFoundError:
                pass
        raise


def probe_publication(directory: Path) -> dict[str, Any]:
    """Explicit positive probe confined to an owned private directory.

    It tests actual filesystem operations; no implicit probe on a status read.
    """
    directory = canonical_host_path(directory)
    if (directory != directory.resolve(strict=True) or not directory.is_dir() or
            any(p.is_symlink() for p in (directory,*directory.parents)) or
            directory.stat().st_uid != os.geteuid() or directory.stat().st_mode & 0o077 or
            str(directory).startswith(('/sdcard/', '/storage/', '/mnt/media_rw/'))):
        raise PublicationError('Capability probe requires an existing private owned directory')
    result = {'hardlink': 'UNSUPPORTED', 'atomic_replace': False,
              'exclusive_publication': False, 'directory_fsync': False}
    with tempfile.TemporaryDirectory(prefix='devtool-capability-',dir=directory) as scratch:
        root=Path(scratch); original=root/'source'; original.write_bytes(b'capability proof')
        linked=root/'link'
        link=getattr(os,'link',None)
        if callable(link):
            try:
                link(original,linked)
                result['hardlink']='VERIFIED' if original.samefile(linked) else 'UNVERIFIED'
            except OSError:
                result['hardlink']='REFUSED'
        staged=root/'stage'; staged.write_bytes(b'new')
        old=root/'old'; old.write_bytes(b'old')
        os.replace(staged,old)
        result['atomic_replace']=old.read_bytes()==b'new' and not staged.exists()
        dest=root/'exclusive'
        publish_exclusive(original,dest,file_digest(original))
        try:
            publish_exclusive(original,dest,file_digest(original))
        except FileExistsError:
            result['exclusive_publication']=dest.read_bytes()==original.read_bytes()
        fd=os.open(root,os.O_RDONLY)
        try:
            os.fsync(fd);result['directory_fsync']=True
        finally:
            os.close(fd)
    return result
