"""Shared bounded POSIX input ownership for native inline read-only views."""
from __future__ import annotations

import os
import select
import signal
import sys
import threading
import time
import re

_INPUT_OWNER = threading.Lock()


# A lone Escape needs a small ambiguity window. Once a control prefix has
# arrived, never reinterpret its tail as ordinary application shortcuts.
_ESCAPE_GRACE = .15
_MAX_SEQUENCE = 32
_MAX_READ = 256
_IGNORED = '\x00'


class KeyDecoder:
    """Bounded streaming decoder, owned by one terminal lease.

    Partial control sequences survive polling boundaries. Unknown/overlong
    controls are discarded through their terminator without storing their
    contents. Bracketed paste is ignored rather than executing pasted keys.
    An unbracketed paste is indistinguishable from intentional keystrokes.
    """
    def __init__(self):
        self.state = 'ground'
        self.sequence = bytearray()
        self.overflow = False
        self.paste_tail = b''
        self.string_escape = False

    def _reset(self, state='ground'):
        self.state = state
        self.sequence.clear()
        self.overflow = False
        self.string_escape = False

    def feed(self, byte: int) -> str | None:
        if self.state == 'paste':
            self.paste_tail = (self.paste_tail + bytes([byte]))[-6:]
            if self.paste_tail == b'\x1b[201~':
                self.paste_tail = b''
                self._reset()
                return _IGNORED
            return None
        if self.state == 'string':
            if byte in (7, 0x18, 0x1a) or (self.string_escape and byte == 92):
                self._reset()
                return _IGNORED
            self.string_escape = byte == 27
            return None
        if self.state == 'ground':
            if byte == 27:
                self._reset('escape')
                return None
            return chr(byte) if byte < 128 else _IGNORED
        if self.state == 'escape':
            if byte == 27:
                return None
            if byte in (91, 79):  # CSI / SS3
                self._reset('csi' if byte == 91 else 'ss3')
                return None
            if byte in (93, 80, 88, 94, 95):  # OSC/DCS/SOS/PM/APC
                self._reset('string')
                return None
            if 0x20 <= byte <= 0x2f:
                self._reset('escape-intermediate')
                return None
            self._reset()
            return _IGNORED  # Alt/unknown escape, not a bare Escape
        if byte == 27:
            self._reset('escape')  # explicit new escape resynchronizes
            return None
        if self.state == 'csi' and not self.sequence and byte == 91:
            # Linux-console F1–F5 use CSI [ A..E. Do not release the tail.
            self._reset('legacy-function')
            return None
        if self.state == 'legacy-function':
            self._reset()
            return _IGNORED
        if self.state == 'escape-intermediate':
            if 0x30 <= byte <= 0x7e or byte in (0x18, 0x1a):
                self._reset()
                return _IGNORED
            return None
        if byte in (0x18, 0x1a):  # explicit CAN / SUB cancels a control
            self._reset()
            return _IGNORED
        if byte < 0x20 or byte == 0x7f:
            # A malformed control may contain CR/LF or other command bytes.
            # Quarantine until the final byte, rather than leaking its tail.
            self.overflow = True
            return None
        if len(self.sequence) < _MAX_SEQUENCE:
            self.sequence.append(byte)
        else:
            self.overflow = True
        if not 0x40 <= byte <= 0x7e:
            return None
        seq = bytes(self.sequence)
        state, overflow = self.state, self.overflow
        self._reset()
        if overflow:
            return _IGNORED
        if state == 'csi' and seq == b'200~':
            self.state = 'paste'
            self.paste_tail = b''
            return None
        if state == 'csi' and seq == b'Z':
            return 'shift-tab'
        # Normal CSI/SS3 arrows and xterm's explicit modifier parameter.
        match = re.fullmatch(rb'(?:1;(?:[2-9]|1[0-6]))?([ABCD])', seq)
        if match:
            return {b'A':'up', b'B':'down', b'C':'right', b'D':'left'}[match[1]]
        return _IGNORED

    def read(self, fd: int, timeout: float = .15) -> str | None:
        deadline = time.monotonic() + max(0., timeout)
        for index in range(_MAX_READ):
            remaining = max(0., deadline - time.monotonic())
            if not select.select([fd], [], [], remaining)[0]:
                if self.state == 'escape':
                    self._reset()
                    return '\x1b'
                return None
            raw = os.read(fd, 1)
            if not raw:
                self._reset()
                return ''
            previous = self.state
            value = self.feed(raw[0])
            if value is not None:
                return value
            if previous == 'ground' and self.state == 'escape':
                deadline = time.monotonic() + _ESCAPE_GRACE
            if time.monotonic() >= deadline and self.state != 'escape':
                return None
        return None


def read_key(fd: int, timeout: float = .15) -> str | None:
    """Read one key; persistent consumers use the lease-owned decoder."""
    return KeyDecoder().read(fd, timeout)


class PosixInput:
    """Exclusive cbreak lease with prior signal/termios restoration."""
    def __init__(self, fd: int):
        self.fd = fd
        self.saved = None
        self.handlers = {}
        self.owned = False
        self.decoder = KeyDecoder()

    def start(self):
        if self.owned:
            return self
        if os.name != 'posix' or threading.current_thread() is not threading.main_thread():
            raise RuntimeError('POSIX input requires foreground main thread')
        if not _INPUT_OWNER.acquire(blocking=False):
            raise RuntimeError('Another POSIX input owner is active')
        self.owned = True
        self.decoder = KeyDecoder()
        try:
            import termios, tty
            self.saved = termios.tcgetattr(self.fd)
            def terminate(signum, frame):
                raise SystemExit(128 + signum)
            self.handlers[signal.SIGINT] = signal.signal(signal.SIGINT, signal.default_int_handler)
            for signum in (signal.SIGTERM, signal.SIGHUP):
                self.handlers[signum] = signal.signal(signum, terminate)
            tty.setcbreak(self.fd)
            # Preserve interrupt semantics even if a parent PTY relay left ISIG
            # disabled. Restore the original mode exactly on lease release.
            mode = termios.tcgetattr(self.fd)
            mode[3] |= termios.ISIG
            mode[6][termios.VINTR] = b"\x03"
            termios.tcsetattr(self.fd, termios.TCSANOW, mode)
        except BaseException:
            self.close()
            raise
        return self

    def close(self):
        if not self.owned:
            return
        try:
            if self.saved is not None:
                import termios
                termios.tcsetattr(self.fd, termios.TCSADRAIN, self.saved)
        finally:
            self.saved = None
            try:
                for signum, previous in self.handlers.items():
                    signal.signal(signum, previous)
            finally:
                self.handlers.clear()
                self.owned = False
                _INPUT_OWNER.release()

    def read(self, timeout: float = .15):
        if not self.owned:
            raise RuntimeError('Input lease not active')
        return self.decoder.read(self.fd, timeout)

    def __enter__(self):
        return self.start()

    def __exit__(self, exc_type, exc, tb):
        try:
            self.close()
        except Exception:
            if exc is None:
                raise
        return False


class KeyboardWorker:
    """Optional key reader; callback owns state only, never terminal rendering."""
    def __init__(self, monitor):
        self.monitor = monitor
        self.stop_requested = False
        self.thread = None
        self.lease = None
        self.fd = None
        self.decoder = KeyDecoder()
        self._read_lock = threading.Lock()

    def start(self):
        if os.name != 'posix' or (self.thread is not None and self.thread.is_alive()):
            return
        self.stop_requested = False
        try:
            if not sys.stdin.isatty():
                return
            self.fd = sys.stdin.fileno()
            self.lease = PosixInput(self.fd).start()
            self.thread = threading.Thread(target=self._run, daemon=True, name='devtool-rich-monitor-keys')
            self.thread.start()
        except (OSError, ValueError, AttributeError, RuntimeError):
            self.stop()

    def _run(self):
        while not self.stop_requested:
            try:
                with self._read_lock:
                    if self.stop_requested:
                        return
                    value = (self.lease.read() if self.lease is not None
                             else self.decoder.read(self.fd))
                if self.stop_requested or value == '':
                    return
                if value is None or value == _IGNORED:
                    continue
                try:
                    self.monitor.key(value)
                except Exception as exc:
                    print('M6_KEYBOARD_CALLBACK_WARNING '+type(exc).__name__+'; keyboard remains active', file=sys.stderr, flush=True)
            except (OSError, ValueError):
                return

    def stop(self):
        self.stop_requested = True
        try:
            if self.thread is not None and self.thread.is_alive():
                self.thread.join(timeout=.5)
        finally:
            # A callback may outlive the bounded join, but it must never
            # consume another byte after the terminal lease is released.
            with self._read_lock:
                if self.lease is not None:
                    lease, self.lease = self.lease, None
                    lease.close()
