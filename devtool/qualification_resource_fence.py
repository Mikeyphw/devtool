"""Optional Linux kernel fence for the closed guest backend.

This is defense in depth, not native qualification or a hostile-code sandbox.
The reviewed interpreter enforces reads; seccomp additionally denies host
mutation and named IPC/network operations. The only worker file descriptors
are the input/output pipes and the read-only pinned executable.
"""
import ctypes as c
import errno
import fcntl
import hashlib
import os
from pathlib import Path
import sys
import sysconfig
import stat

POLICY = 'linux-shared-resource-fence-v1'
# Block named/shared kernel resources and filesystem mutations, including
# alternate syscall interfaces which would bypass the ordinary open checks.
DENIED = tuple('''socket socketcall socketpair connect bind listen accept accept4
sendto sendmsg sendmmsg recvmsg recvmmsg shutdown
shmget shmat shmdt shmctl semget semop semtimedop semctl msgget msgsnd msgrcv msgctl ipc
mq_open mq_unlink mq_timedsend mq_timedreceive mq_notify mq_getsetattr
creat openat2 truncate ftruncate fallocate unlink unlinkat rename renameat renameat2
mkdir mkdirat rmdir link linkat symlink symlinkat mknod mknodat
chmod fchmod fchmodat fchmodat2 chown fchown lchown fchownat utime utimes futimesat utimensat
setxattr lsetxattr fsetxattr removexattr lremovexattr fremovexattr
mount umount2 pivot_root move_mount open_tree fsopen fsconfig fsmount mount_setattr
io_uring_setup io_uring_enter io_uring_register
ptrace process_vm_readv process_vm_writev pidfd_getfd pidfd_send_signal
kill tkill tgkill bpf perf_event_open keyctl add_key request_key
flock unshare setns userfaultfd memfd_create memfd_secret
'''.split())


def digest(path):
    with open(path, 'rb') as stream:
        h = hashlib.sha256()
        for data in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(data)
        return h.hexdigest()


def identity():
    if not sys.platform.startswith('linux'):
        raise OSError('resource fence requires Linux')
    multiarch = sysconfig.get_config_var('MULTIARCH') or ''
    candidates = (Path('/usr/lib') / multiarch / 'libseccomp.so.2',
                  Path('/lib') / multiarch / 'libseccomp.so.2',
                  Path('/usr/lib64/libseccomp.so.2'), Path('/usr/lib/libseccomp.so.2'))
    for candidate in candidates:
        if candidate.is_file():
            path = candidate.resolve(strict=True)
            return {'policy': POLICY, 'library': str(path), 'library_sha256': digest(path),
                    'kernel_release': os.uname().release, 'machine': os.uname().machine}
    raise OSError('reviewed system libseccomp unavailable')


class Comparison(c.Structure):
    _fields_ = [('arg', c.c_uint), ('op', c.c_int), ('datum_a', c.c_uint64), ('datum_b', c.c_uint64)]


def install(library, expected):
    if digest(library) != expected:
        raise OSError('resource fence library changed')
    lib = c.CDLL(library, use_errno=True)
    lib.seccomp_init.argtypes = [c.c_uint32]; lib.seccomp_init.restype = c.c_void_p
    lib.seccomp_release.argtypes = [c.c_void_p]; lib.seccomp_release.restype = None
    lib.seccomp_syscall_resolve_name.argtypes = [c.c_char_p]; lib.seccomp_syscall_resolve_name.restype = c.c_int
    lib.seccomp_rule_add_array.argtypes = [c.c_void_p, c.c_uint32, c.c_int, c.c_uint, c.POINTER(Comparison)]
    lib.seccomp_rule_add_array.restype = c.c_int
    lib.seccomp_load.argtypes = [c.c_void_p]; lib.seccomp_load.restype = c.c_int
    ctx = lib.seccomp_init(0x7fff0000)  # SCMP_ACT_ALLOW
    if not ctx:
        raise OSError('resource fence init failed')
    try:
        def rule(name, comparison=None, required=False):
            number = lib.seccomp_syscall_resolve_name(name.encode('ascii'))
            if number == -1:
                if required: raise OSError('resource fence syscall unavailable: ' + name)
                return
            result = lib.seccomp_rule_add_array(ctx, 0x00050000 | errno.EPERM, number,
                                                int(comparison is not None),
                                                c.byref(comparison) if comparison is not None else None)
            if result:
                raise OSError(-result, 'resource fence rule failed: ' + name)
        required_syscalls = {'socket', 'connect', 'bind', 'shmget', 'semget', 'msgget', 'mq_open',
                             'openat2', 'io_uring_setup', 'io_uring_enter', 'io_uring_register',
                             'unlinkat', 'renameat2', 'mkdirat', 'flock', 'ptrace', 'process_vm_writev',
                             'memfd_create'}
        for name in DENIED:
            rule(name, required=name in required_syscalls)
        rule("ioctl", Comparison(0, 6, 2, 0), required=True)  # only inherited stdio pipes
        flags = {os.O_WRONLY, os.O_RDWR, os.O_CREAT, os.O_TRUNC, os.O_APPEND,
                 getattr(os, 'O_TMPFILE', 0) & ~os.O_DIRECTORY} - {0}
        for name, index in (('open', 1), ('openat', 2)):
            for bit in sorted(flags):
                rule(name, Comparison(index, 7, bit, bit), required=name == 'openat')  # MASKED_EQ
        for command in {getattr(fcntl, n) for n in ('F_SETLK', 'F_SETLKW', 'F_OFD_SETLK', 'F_OFD_SETLKW', 'F_SETLEASE', 'F_SETOWN', 'F_SETOWN_EX', 'F_SETSIG') if hasattr(fcntl, n)}:
            for name in ('fcntl', 'fcntl64'):
                rule(name, Comparison(1, 4, command, 0))  # EQ
        if digest(library) != expected:
            raise OSError('resource fence library changed')
        if lib.seccomp_load(ctx):
            raise OSError('resource fence kernel admission failed')
        libc = c.CDLL(None, use_errno=True)
        if libc.prctl(21, 0, 0, 0, 0) != 2 or libc.prctl(39, 0, 0, 0, 0) != 1:
            raise OSError('resource fence kernel state not enforced')
    finally:
        lib.seccomp_release(ctx)


def seal_bootstrap_descriptors(executable):
    """The guarded launch owns three pipes and one pinned ELF executable.

    Reject every other live inherited handle, including pipes and sockets.
    The executable stays open until exec resolves it, then closes in-kernel.
    """
    prefix = '/proc/self/fd/'
    if not executable.startswith(prefix) or not executable[len(prefix):].isdecimal():
        raise OSError('READ_FENCE_PINNED_EXEC_REQUIRED')
    fd = int(executable[len(prefix):])
    if fd < 3 or not stat.S_ISREG(os.fstat(fd).st_mode) or fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE != os.O_RDONLY:
        raise OSError('READ_FENCE_PINNED_EXEC_REQUIRED')
    for i in range(3):
        if not stat.S_ISFIFO(os.fstat(i).st_mode):
            raise OSError('READ_FENCE_STDIO_PIPE_REQUIRED')
    for name in os.listdir('/proc/self/fd'):
        other = int(name)
        if other in (0, 1, 2, fd):
            continue
        try:
            os.fstat(other)
        except OSError as exc:
            if exc.errno == errno.EBADF:
                continue  # fd for listdir was closed by Python
            raise
        raise OSError('READ_FENCE_UNREVIEWED_DESCRIPTOR')
    os.set_inheritable(fd, False)


if __name__ == '__main__':
    library, expected, executable, *argv = sys.argv[1:]
    if executable == '--strict-read-bootstrap':
        executable = argv.pop(0)
        seal_bootstrap_descriptors(executable)
    install(library, expected)
    os.execve(executable, argv, os.environ)
