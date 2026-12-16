"""Private local-worker lifetime guard (Linux agent, trusted worker code).

The controller owns the only write end of a pipe. EOF means the controller
exited, even after SIGKILL. The guard holds the campaign lease until the worker
process tree has been stopped; it never signals a recovered numeric PID.
Linux subreaper adoption covers ordinary setsid/double-fork descendants.
This is a trusted-worker lifetime mechanism, not a hostile-code sandbox.
"""
import ctypes
import os
import select
import signal
import subprocess
import sys
import time


def _subreaper():
    # Set this before spawning any worker. Reparenting then happens in the
    # kernel even when a descendant changes session or double-forks.
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
        raise OSError(ctypes.get_errno(), 'worker subreaper unavailable')
    children = f'/proc/self/task/{os.getpid()}/children'
    try:
        with open(children, encoding='ascii') as stream:
            stream.read()
    except FileNotFoundError:
        # CONFIG_CHECKPOINT_RESTORE is optional; use PPid from procfs instead.
        with open('/proc/self/stat', encoding='ascii') as stream:
            if int(stream.read().split(' (', 1)[0]) != os.getpid():
                raise RuntimeError('worker procfs identity unavailable')
        children = None
    return children


def _children(children):
    if children is not None:
        with open(children, encoding='ascii') as stream:
            return [int(pid) for pid in stream.read().split()]
    pids = []
    for name in os.listdir('/proc'):
        if not name.isdecimal():
            continue
        try:
            with open(f'/proc/{name}/stat', encoding='ascii', errors='replace') as stream:
                fields = stream.read().rpartition(')')[2].split()
            if int(fields[1]) == os.getpid():
                pids.append(int(name))
        except (OSError, ValueError, IndexError):
            continue
    return pids


def _drain_descendants(children):
    # Only signal actual, unreaped children of this single-threaded guard.
    # waitid(WNOWAIT) verifies the relation without allowing PID recycling.
    # Repeat after every adoption; /proc's children list is not an atomic
    # snapshot and may omit exiting children. ECHILD is the completion proof.
    while True:
        try:
            status = os.waitid(os.P_ALL, 0, os.WEXITED | os.WNOHANG | os.WNOWAIT)
        except ChildProcessError:
            return
        if status is not None:
            os.waitpid(status.si_pid, 0)
            continue
        for pid in _children(children):
            try:
                status = os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            except ChildProcessError:
                continue
            if status is None:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        time.sleep(.01)


def main():
    args = sys.argv[1:]
    linger = 0
    if args and args[0].startswith('--linger-seconds='):
        linger = float(args.pop(0).split('=', 1)[1])
        if not 0 < linger <= 120:
            return 2
    lease, parent, executable, *argv = args
    deadline = time.monotonic() + linger
    lease, parent = int(lease), int(parent)
    # Do not launch at all if the controller disappeared during startup.
    if select.select([parent], [], [], 0)[0]:
        return 130
    children = _subreaper()
    stopped = False

    def stop(*_):
        nonlocal stopped
        stopped = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    child = subprocess.Popen(argv, executable=executable or None,
                             start_new_session=True, pass_fds=(lease,))
    try:
        parent_gone = False
        while not stopped:
            if not parent_gone:
                parent_gone = bool(select.select([parent], [], [], .05)[0])
            else:
                time.sleep(.05)
            if parent_gone and (not linger or time.monotonic() >= deadline):
                break
            # Observe without reaping the group leader; its PID cannot be
            # reused before group cleanup in the finally block.
            status = os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            if status is not None:
                return status.si_status if status.si_code == os.CLD_EXITED else 128 + status.si_status
        return 130
    finally:
        # Do this even on ordinary exit: tests may leave descendants behind.
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        child.wait()
        _drain_descendants(children)


if __name__ == '__main__':
    raise SystemExit(main())
