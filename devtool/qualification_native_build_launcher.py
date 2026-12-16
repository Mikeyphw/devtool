"""Trusted, pre-exec launcher for the reviewed Linux native-build profile.

Runs as PID 1 of a new user/mount/PID/network/IPC/UTS namespace. No guest
code executes until the private root, capabilities and syscall policy are set.
The host Python bootstrap is trusted, not part of the native workload.
"""
import ctypes as c
import errno
import json
import os
import resource
import stat
import sys

POLICY = 'linux-native-build-isolation-v1'
MARKER = b'DEVTOOL_NATIVE_BUILD_KERNEL_OK_v1\n'
NAMESPACES = ('user', 'mnt', 'pid', 'net', 'ipc', 'uts')
CMAKE_NINJA = 'cmake-ninja-v1'
# Default-deny, including new kernel APIs. In particular no sockets, named IPC,
# ptrace, namespace creation, mount, keyring, io_uring or device management.
# Path syscalls operate only inside the private chroot. Scratch is noexec by default.
ALLOW = '''read write readv writev pread64 pwrite64 close close_range lseek
open openat stat lstat fstat newfstatat statx access faccessat faccessat2
readlink readlinkat getdents getdents64 getcwd chdir fchdir
mmap mprotect munmap mremap madvise brk arch_prctl
rt_sigaction rt_sigprocmask rt_sigreturn sigaltstack restart_syscall
set_tid_address set_robust_list rseq futex futex_waitv
getpid getppid gettid getuid geteuid getgid getegid getresuid getresgid getgroups
uname getrlimit prlimit64 getrusage times sysinfo sched_getaffinity sched_yield
clock_gettime clock_getres gettimeofday time nanosleep clock_nanosleep getrandom
exit exit_group execve wait4 waitid fork vfork
pipe pipe2 dup dup2 dup3 fcntl fcntl64 poll ppoll select pselect6
mkdir mkdirat rmdir unlink unlinkat rename renameat renameat2 link linkat symlink symlinkat
chmod fchmod fchmodat truncate ftruncate fsync fdatasync umask utimensat
statfs fstatfs getxattr lgetxattr fgetxattr listxattr llistxattr flistxattr
setsid getpgid getpgrp setpgid getsid kill tgkill tkill
'''.split()


class Comparison(c.Structure):
    _fields_ = [('arg', c.c_uint), ('op', c.c_int), ('datum_a', c.c_uint64), ('datum_b', c.c_uint64)]


def check(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def checked(result, name):
    if result != 0:
        raise OSError(c.get_errno(), name)


def install(lib, threads=False, build_system=None):
    lib.seccomp_init.argtypes = [c.c_uint32]; lib.seccomp_init.restype = c.c_void_p
    lib.seccomp_release.argtypes = [c.c_void_p]
    lib.seccomp_syscall_resolve_name.argtypes = [c.c_char_p]; lib.seccomp_syscall_resolve_name.restype = c.c_int
    lib.seccomp_rule_add_array.argtypes = [c.c_void_p, c.c_uint32, c.c_int, c.c_uint, c.POINTER(Comparison)]
    lib.seccomp_load.argtypes = [c.c_void_p]; lib.seccomp_load.restype = c.c_int
    ctx = lib.seccomp_init(0x00050000 | errno.EPERM)
    check(ctx, 'NATIVE_BUILD_SECCOMP_INIT')
    try:
        def rule(name, action=0x7fff0000, condition=None, required=False):
            number = lib.seccomp_syscall_resolve_name(name.encode('ascii'))
            if number < 0:
                check(not required, 'NATIVE_BUILD_SYSCALL_UNAVAILABLE:' + name)
                return
            result = lib.seccomp_rule_add_array(ctx, action, number, int(condition is not None),
                                                c.byref(condition) if condition is not None else None)
            check(result == 0, 'NATIVE_BUILD_SECCOMP_RULE:' + name)
        for name in ALLOW:
            rule(name, required=name in ('openat', 'execve', 'read', 'write', 'exit_group'))
        # Ordinary fork/vfork clone forms; no CLONE_PARENT, namespace
        # flags, or arbitrary clone3 structures. Threads are opt-in below. ENOSYS triggers
        # the normal glibc fallback from clone3 to clone.
        for flags in (17, 0x4111, 0x01200011, 0x01204111):
            rule('clone', condition=Comparison(0, 4, flags, 0), required=True)
        if threads:
            # Exact glibc pthread and Go runtime thread flags; no
            # CLONE_PARENT, namespace or user-selected combinations.
            for flags in (0x3d0f00, 0x50f00, 0xd0f00):
                rule('clone', condition=Comparison(0, 4, flags, 0), required=True)
        if threads or build_system == CMAKE_NINJA:
            # Local event notification on admitted descriptors, never named
            # IPC or a network connection. io_uring remains denied. Go uses
            # this even for ordinary file output.
            for name in 'epoll_create epoll_create1 epoll_ctl epoll_wait epoll_pwait epoll_pwait2 eventfd eventfd2 rt_sigpending'.split():
                rule(name)
        if build_system == CMAKE_NINJA:
            # FIONBIO toggles nonblocking mode on an admitted local FD.
            # No arbitrary ioctl or device access.
            rule('ioctl', condition=Comparison(1, 4, 0x5421, 0), required=True)
        rule('clone3', action=0x00050000 | errno.ENOSYS, required=True)
        check(lib.seccomp_load(ctx) == 0, 'NATIVE_BUILD_SECCOMP_LOAD')
    finally:
        lib.seccomp_release(ctx)


def attach():
    # Trusted pre-namespace wrapper, outside the workload's filesystem. The
    # guard stays outside the cgroup; all subsequent children inherit it.
    record = json.loads(sys.argv[2])
    group = os.path.join(record['parent'], record['name'])
    parent_st = os.stat(record['parent'], follow_symlinks=False)
    check(stat.S_ISDIR(parent_st.st_mode) and [parent_st.st_dev,parent_st.st_ino] == record['parent_identity'],
          'NATIVE_BUILD_CGROUP_PARENT_CHANGED')
    st = os.stat(group, follow_symlinks=False)
    check(stat.S_ISDIR(st.st_mode) and [st.st_dev,st.st_ino] == record['identity'],
          'NATIVE_BUILD_CGROUP_OWNERSHIP_CHANGED')
    for name, value in record['limits'].items():
        with open(os.path.join(group,name), encoding='ascii') as stream:
            check(stream.read().strip()==value, 'NATIVE_BUILD_CGROUP_LIMIT_CHANGED')
    with open(os.path.join(group,'cgroup.procs'),'w',encoding='ascii') as stream:
        stream.write(str(os.getpid())+'\n')
    with open(os.path.join(group,'cgroup.procs'),encoding='ascii') as stream:
        check(str(os.getpid()) in stream.read().split(), 'NATIVE_BUILD_CGROUP_ATTACH_FAILED')
    os.execv(sys.argv[3], sys.argv[3:])


def main():
    if sys.argv[1] == '--attach-cgroup':
        attach()
        return
    root, library, raw = sys.argv[1:]
    spec = json.loads(raw)
    check(sys.platform.startswith('linux') and os.uname().machine == 'x86_64', 'NATIVE_BUILD_PLATFORM')
    check(os.getpid() == 1 and os.getuid() == 0 and os.getgid() == 0, 'NATIVE_BUILD_NAMESPACE_INIT')
    check(all(os.readlink('/proc/self/ns/' + name) != spec['parent_namespaces'][name]
              for name in NAMESPACES), 'NATIVE_BUILD_NAMESPACE_UNCHANGED')
    with open('/proc/net/dev', encoding='ascii') as stream:
        check([line.split(':', 1)[0].strip() for line in stream.readlines()[2:]] == ['lo'],
              'NATIVE_BUILD_NETWORK_UNISOLATED')
    libc = c.CDLL(None, use_errno=True)
    libc.prctl.argtypes = [c.c_int, c.c_ulong, c.c_ulong, c.c_ulong, c.c_ulong]
    libc.prctl.restype = c.c_int
    seccomp = c.CDLL(library, use_errno=True)
    libc.mount.argtypes = [c.c_char_p, c.c_char_p, c.c_char_p, c.c_ulong, c.c_char_p]
    libc.mount.restype = c.c_int
    root = os.fsencode(root); scratch = root + b'/tmp'
    def mount(source, target, kind, flags, options=None):
        checked(libc.mount(source, target, kind, flags, options), 'NATIVE_BUILD_MOUNT')
    # The root is a private nonrecursive bind of exact staged files, never a
    # host-root bind. All mount propagation was made private by unshare.
    mount(root, root, None, 4096)
    scratch_flags = 2 | 4 | (0 if spec.get('scratch_executable') else 8)
    mount(b'tmpfs', scratch, b'tmpfs', scratch_flags, b'size=67108864,nr_inodes=4096,mode=0700')
    mount(None, root, None, 4096 | 32 | 1 | 2 | 4)
    checked(libc.sethostname(b'devtool-build', len(b'devtool-build')), 'NATIVE_BUILD_HOSTNAME')
    root_flags = os.ST_RDONLY | os.ST_NOSUID | os.ST_NODEV
    check(os.statvfs(root).f_flag & root_flags == root_flags and not os.statvfs(scratch).f_flag & os.ST_RDONLY and
          os.statvfs(scratch).f_flag & (os.ST_NOSUID | os.ST_NODEV | os.ST_NOEXEC) ==
          (os.ST_NOSUID | os.ST_NODEV | (0 if spec.get('scratch_executable') else os.ST_NOEXEC)), 'NATIVE_BUILD_MOUNT_FLAGS')
    for fd in range(3):
        check(stat.S_ISFIFO(os.fstat(fd).st_mode), 'NATIVE_BUILD_STDIO_PIPE_REQUIRED')
    # Close the inherited campaign lease and all bootstrap descriptors in the
    # workload. The outer guard and unshare parent retain the lease.
    for name in os.listdir('/proc/self/fd'):
        fd = int(name)
        if fd >= 3:
            try: os.close(fd)
            except OSError as exc:
                if exc.errno != errno.EBADF: raise
    # Verify no descriptor survived the close pass. The temporary directory
    # enumeration descriptor itself is closed when listdir returns.
    for name in os.listdir('/proc/self/fd'):
        if int(name) >= 3:
            try: os.fstat(int(name))
            except OSError as exc:
                if exc.errno == errno.EBADF: continue
                raise
            raise RuntimeError('NATIVE_BUILD_UNREVIEWED_DESCRIPTOR')
    os.chroot(root); os.chdir('/src' + ('/' + spec['cwd'] if spec.get('cwd') else ''))
    os.umask(0o077)
    for key, value in ((resource.RLIMIT_CORE, 0), (resource.RLIMIT_FSIZE, 64*1024**2),
                       (resource.RLIMIT_AS, 1024**3), (resource.RLIMIT_CPU, 60),
                       (resource.RLIMIT_NOFILE, 128), (resource.RLIMIT_NPROC, 64)):
        old = resource.getrlimit(key)[1]
        maximum = value if old == resource.RLIM_INFINITY else min(value, old)
        resource.setrlimit(key, (maximum, maximum))
    # Drop the bounding set before removing CAP_SETPCAP. Disable privilege
    # regain across exec, including setuid and file capability transitions.
    checked(libc.prctl(38, 1, 0, 0, 0), 'NATIVE_BUILD_NO_NEW_PRIVS')
    for capability in range(64):
        rc = libc.prctl(24, capability, 0, 0, 0)
        if rc and c.get_errno() != errno.EINVAL:
            checked(rc, 'NATIVE_BUILD_CAP_BOUNDING_SET')
    checked(libc.prctl(28, 0xF, 0, 0, 0), 'NATIVE_BUILD_SECUREBITS')
    header = (c.c_uint32 * 2)(0x20080522, 0)
    caps = (c.c_uint32 * 6)()
    checked(libc.capset(c.byref(header), c.byref(caps)), 'NATIVE_BUILD_CAPSET')
    checked(libc.capget(c.byref(header), c.byref(caps)), 'NATIVE_BUILD_CAPGET')
    check(not any(caps) and libc.prctl(39, 0, 0, 0, 0) == 1, 'NATIVE_BUILD_CAPABILITIES_REMAIN')
    check(spec.get('build_system') in (None, CMAKE_NINJA), 'NATIVE_BUILD_SYSTEM_UNREVIEWED')
    install(seccomp, threads=spec.get('threads', False), build_system=spec.get('build_system'))
    # prctl is no longer available; probe denied network access directly.
    check(libc.socket(2, 1, 0) == -1 and c.get_errno() == errno.EPERM, 'NATIVE_BUILD_SOCKET_NOT_DENIED')
    os.write(1, MARKER)
    os.execve(spec['argv'][0], spec['argv'], spec['environment'])


if __name__ == '__main__':
    main()
