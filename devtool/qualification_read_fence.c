/* Reviewed Linux Node-API helper for the post-bootstrap read fence.
 * No guest code runs before admission. All threads receive a default-deny
 * filter; only already-open, reviewed descriptors can supply file bytes.
 * Build explicitly and review/pin the resulting binary (not a build proof).
 */
#define _GNU_SOURCE
#include <node_api.h>
#include <linux/audit.h>
#include <linux/filter.h>
#include <linux/seccomp.h>
#include <sys/prctl.h>
#include <sys/syscall.h>
#include <unistd.h>
#include <errno.h>
#include <fcntl.h>
#include <stddef.h>

#if defined(__x86_64__) && !defined(__ILP32__)
#define ARCH AUDIT_ARCH_X86_64
#elif defined(__aarch64__) && defined(__AARCH64EL__)
#define ARCH AUDIT_ARCH_AARCH64
#else
#error Unsupported read-fence architecture
#endif
#define ALLOW(n) BPF_JUMP(BPF_JMP|BPF_JEQ|BPF_K, __NR_##n, 0, 1), BPF_STMT(BPF_RET|BPF_K, SECCOMP_RET_ALLOW)
static napi_value install(napi_env env, napi_callback_info info) {
    (void)info;
    struct sock_filter rules[] = {
        BPF_STMT(BPF_LD|BPF_W|BPF_ABS, offsetof(struct seccomp_data, arch)),
        BPF_JUMP(BPF_JMP|BPF_JEQ|BPF_K, ARCH, 1, 0),
        BPF_STMT(BPF_RET|BPF_K, SECCOMP_RET_KILL_PROCESS),
        BPF_STMT(BPF_LD|BPF_W|BPF_ABS, offsetof(struct seccomp_data, nr)),
        ALLOW(read), ALLOW(write), ALLOW(readv), ALLOW(writev),
        ALLOW(pread64), ALLOW(lseek), ALLOW(close), ALLOW(fstat),
        BPF_JUMP(BPF_JMP|BPF_JEQ|BPF_K, __NR_fcntl, 0, 6),
        BPF_STMT(BPF_LD|BPF_W|BPF_ABS, offsetof(struct seccomp_data, args[1])),
        BPF_JUMP(BPF_JMP|BPF_JEQ|BPF_K, F_GETFL, 3, 0),
        BPF_JUMP(BPF_JMP|BPF_JEQ|BPF_K, F_SETFL, 2, 0),
        BPF_JUMP(BPF_JMP|BPF_JEQ|BPF_K, F_GETFD, 1, 0),
        BPF_STMT(BPF_RET|BPF_K, SECCOMP_RET_ERRNO | EPERM),
        BPF_STMT(BPF_RET|BPF_K, SECCOMP_RET_ALLOW),
        ALLOW(mmap), ALLOW(mprotect), ALLOW(munmap), ALLOW(mremap),
        ALLOW(brk), ALLOW(madvise), ALLOW(futex), ALLOW(sched_yield),
        ALLOW(clock_gettime), ALLOW(clock_nanosleep), ALLOW(nanosleep),
        ALLOW(getpid), ALLOW(gettid), ALLOW(getuid), ALLOW(geteuid),
        ALLOW(getgid), ALLOW(getegid), ALLOW(getrandom),
        ALLOW(rt_sigaction), ALLOW(rt_sigprocmask), ALLOW(rt_sigreturn),
        ALLOW(sigaltstack), ALLOW(exit), ALLOW(exit_group),
        ALLOW(epoll_ctl), ALLOW(epoll_pwait),
#ifdef __NR_epoll_wait
        ALLOW(epoll_wait),
#endif
#ifdef __NR_epoll_pwait2
        ALLOW(epoll_pwait2),
#endif
#ifdef __NR_restart_syscall
        ALLOW(restart_syscall),
#endif
        /* No path lookup, descriptor acquisition/transfer, process creation,
         * exec, namespace change, IPC, or new kernel async interface. */
        BPF_STMT(BPF_RET|BPF_K, SECCOMP_RET_ERRNO | EPERM),
    };
    struct sock_fprog program = { .len = sizeof(rules)/sizeof(rules[0]), .filter = rules };
    if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) ||
        syscall(SYS_seccomp, SECCOMP_SET_MODE_FILTER, SECCOMP_FILTER_FLAG_TSYNC, &program) != 0) {
        napi_throw_error(env, NULL, "READ_FENCE_KERNEL_ADMISSION_FAILED");
        return NULL;
    }
    napi_value result;
    napi_get_boolean(env, 1, &result);
    return result;
}
static napi_value init(napi_env env, napi_value exports) {
    napi_value fn;
    if (napi_create_function(env, "install", NAPI_AUTO_LENGTH, install, NULL, &fn) != napi_ok ||
        napi_set_named_property(env, exports, "install", fn) != napi_ok) return NULL;
    return exports;
}
NAPI_MODULE(NODE_GYP_MODULE_NAME, init)
