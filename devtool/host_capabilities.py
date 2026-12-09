"""Native host observation and portable, exclusive publication primitives.

A capability being exposed by Python is not proof that a filesystem permits
it. Publication requires no hard links and verifies bytes before acceptance.
"""
from __future__ import annotations

from .native_refusal import ClassifiedRefusal

import errno
import hashlib
import importlib.util
import os
from pathlib import Path
import stat
import shutil
import subprocess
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


class ValidationPythonUnavailable(ClassifiedRefusal, RuntimeError):
    """Fixed diagnostic; never expose subprocess output or environment values."""


# The child must run the interpreter selected by the declared python3 argv,
# not the launcher's potentially different interpreter. Isolated startup
# prevents a candidate or PYTHONPATH from supplying fake dependency modules.
_VALIDATION_PYTHON_PROBE = """import contextlib, importlib, json, os, sys
if sys.version_info < (3, 11):
    sys.exit(3)
missing, broken = [], []
with open(os.devnull, 'w') as sink, contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
    import unittest
    for name in sys.argv[1:]:
        try:
            importlib.import_module(name)
        except ModuleNotFoundError as exc:
            (missing if exc.name == name else broken).append(name)
        except Exception:
            broken.append(name)
print(json.dumps({'missing': missing, 'broken': broken}, separators=(',', ':')))
"""


def probe_validation_python(dependencies: list[str]) -> dict[str, list[str]]:
    """One bounded actual child probe of the reviewed local Python roster.

    No tests, project imports, dependency installation or cache. A later
    native apply rechecks current capability; committed continuation does not
    need this probe. Discovery/availability alone is not test acceptance.
    """
    from .launcher_v4_package import DEPENDENCIES, strict_json

    if (not isinstance(dependencies, list) or
            any(type(name) is not str or name not in DEPENDENCIES for name in dependencies)
            or len(set(dependencies)) != len(dependencies)):
        raise ValidationPythonUnavailable('invalid validation Python dependency roster', code='VALIDATION_INVALID_VALIDATION_PYTHON_DEPENDENCY_ROSTER')
    executable = shutil.which('python3')
    if not executable or not Path(executable).is_absolute():
        raise ValidationPythonUnavailable('required local validation Python unavailable', code='VALIDATION_PYTHON_UNAVAILABLE')
    try:
        result = subprocess.run([executable, '-I', '-B', '-c', _VALIDATION_PYTHON_PROBE, *dependencies],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=15, check=False)
        if result.returncode != 0 or len(result.stdout) > 4096:
            raise ValueError('probe failed')
        data = strict_json(result.stdout)
        if (type(data) is not dict or set(data) != {'missing', 'broken'} or
                any(type(data[k]) is not list for k in data)):
            raise ValueError('probe shape')
        observed = data['missing'] + data['broken']
        if (any(type(name) is not str or name not in dependencies for name in observed)
                or len(set(observed)) != len(observed)):
            raise ValueError('probe roster')
    except (OSError, subprocess.SubprocessError, ValueError, UnicodeError):
        raise ValidationPythonUnavailable('required local validation Python probe failed', code='VALIDATION_PYTHON_PROBE_FAILED') from None
    return data


def _discover_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError, OSError):
        return False


def observe() -> dict[str, Any]:
    """Read-only capability evidence, not an assertion of device acceptance."""
    return {'host': detect_host_context().to_dict(),
            'interpreter': {'path': sys.executable, 'version': list(sys.version_info[:3]),
                            'executable': os.access(sys.executable, os.X_OK)},
            'dependencies': {name: _discover_module(name)
                             for name in ('rich', 'yaml', 'textual', 'pytest')},
            'dependency_observation': 'MODULE_DISCOVERY_ONLY',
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



def _rename_noreplace(directory_fd: int, source: str, destination: str) -> None:
    """Use the native Linux/Android no-clobber rename operation when exposed.

    Python may omit os.link on Android. Do not fall back to replacing rename
    or guess a platform-specific syscall number. Missing libc/kernel/filesystem
    support is an explicit capability failure, not publication permission.
    """
    try:
        import ctypes
        rename = ctypes.CDLL(None, use_errno=True).renameat2
    except (ImportError, AttributeError, OSError):
        raise OSError(errno.ENOSYS, 'atomic no-replace rename unavailable') from None
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int,
                       ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    if rename(directory_fd, os.fsencode(source), directory_fd, os.fsencode(destination), 1) != 0:
        error = ctypes.get_errno() or errno.EIO
        raise OSError(error, os.strerror(error))


def publish_atomic_noreplace(source: Path, destination: Path) -> None:
    """Publish an already flushed private regular file without exposing partial bytes.

    Both paths must share one private owned directory. Native no-replace rename
    is preferred; an available exclusive link is a compatibility fallback on
    platforms lacking renameat2. Never use ordinary replacing rename. No
    unsupported capability may mask the caller's primary operation outcome.
    """
    if source.parent != destination.parent or source == destination:
        raise PublicationError(errno.EINVAL, 'atomic publication requires distinct siblings')
    directory = os.open(source.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    published = False
    own = None
    try:
        parent = os.fstat(directory)
        own = os.stat(source.name, dir_fd=directory, follow_symlinks=False)
        if (parent.st_uid != os.geteuid() or parent.st_mode & 0o077
                or not stat.S_ISREG(own.st_mode) or own.st_uid != os.geteuid()
                or own.st_nlink != 1 or own.st_mode & 0o077):
            raise PublicationError(errno.EPERM, 'unsafe atomic publication input')
        try:
            _rename_noreplace(directory, source.name, destination.name)
            published = True
        except OSError as exc:
            if exc.errno not in (errno.ENOSYS, errno.EOPNOTSUPP, errno.EINVAL):
                raise
            link = getattr(os, 'link', None)
            if not callable(link):
                raise PublicationError(errno.ENOSYS, 'no atomic no-replace file publication capability') from exc
            link(source.name, destination.name, src_dir_fd=directory, dst_dir_fd=directory,
                 follow_symlinks=False)
            published = True
            os.unlink(source.name, dir_fd=directory)
        actual = os.stat(destination.name, dir_fd=directory, follow_symlinks=False)
        if ((actual.st_dev, actual.st_ino) != (own.st_dev, own.st_ino)
                or not stat.S_ISREG(actual.st_mode) or actual.st_nlink != 1
                or actual.st_uid != os.geteuid() or actual.st_mode & 0o077):
            raise PublicationError(errno.EIO, 'atomic publication identity differs')
        os.fsync(directory)
    except BaseException:
        if published and own is not None:
            # Only remove the exact inode this invocation published. Never
            # overwrite or unlink a competing previously retained receipt.
            try:
                actual = os.stat(destination.name, dir_fd=directory, follow_symlinks=False)
                if (actual.st_dev, actual.st_ino) == (own.st_dev, own.st_ino):
                    os.unlink(destination.name, dir_fd=directory)
                    os.fsync(directory)
            except OSError:
                pass
        raise
    finally:
        os.close(directory)


def probe_publication(directory: Path) -> dict[str, Any]:
    """Explicit positive probe confined to an owned private directory.

    It tests actual filesystem operations; no implicit probe on a status read.
    """
    directory = canonical_host_path(directory)
    if (directory != directory.resolve(strict=True) or not directory.is_dir() or
            any(p.is_symlink() for p in (directory,*directory.parents)) or
            not callable(getattr(os, 'geteuid', None)) or directory.stat().st_uid != os.geteuid() or
            directory.stat().st_mode & 0o077 or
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
        try:
            os.replace(staged,old)
            result['atomic_replace']=old.read_bytes()==b'new' and not staged.exists()
        except OSError:
            pass
        dest=root/'exclusive'
        try:
            publish_exclusive(original,dest,file_digest(original))
            try:
                publish_exclusive(original,dest,file_digest(original))
            except FileExistsError:
                result['exclusive_publication']=dest.read_bytes()==original.read_bytes()
        except OSError:
            pass
        try:
            fd=os.open(root,os.O_RDONLY)
            try:
                os.fsync(fd);result['directory_fsync']=True
            finally:
                os.close(fd)
        except OSError:
            pass
    return result
