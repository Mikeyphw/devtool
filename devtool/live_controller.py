"""One foreground native Live lifecycle, with explicit terminal handoff.

Presentation adapters supply renderables and optional read-only keyboard state.
Only the foreground thread touches Rich or termios. Native callbacks on other
threads may publish snapshots, never draw or acquire terminal ownership.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import re
from functools import wraps
import sys
import signal
import threading
import time
from typing import Any, Callable

from rich.console import Console

from .inline_live import InlineLive
from .posix_input import KeyboardWorker


class ForegroundLiveController:
    _active: ForegroundLiveController | None = None

    def __init__(self, console: Console):
        self.console = console
        self._live: InlineLive | None = None
        self._keyboard: KeyboardWorker | None = None
        self._render_frame: Callable[[], Any] | None = None
        self._key_owner: Any = None
        self._last_draw = 0.0
        self._owner: int | None = None
        self._signals: dict[int, Any] = {}

    @property
    def live_active(self) -> bool:
        return self._live is not None and self._owner is not None

    @staticmethod
    def foreground() -> bool:
        return threading.current_thread() is threading.main_thread()

    def start_live(self, render: Callable[[], Any], *, key_owner: Any = None) -> None:
        if not self.foreground():
            raise RuntimeError('Native Live requires foreground main thread')
        if self.live_active:
            return
        if ForegroundLiveController._active is not None:
            raise RuntimeError('Another native Live controller owns the terminal')
        self._render_frame, self._key_owner = render, key_owner
        self._owner = threading.get_ident()
        try:
            # Bind the live owner and measure the terminal before the first
            # projection, so adapters select bounded live pages immediately.
            self._live = InlineLive(None, console=self.console)
            self._live.resize()
            self._live.frame = render()
            self._live.start()
            ForegroundLiveController._active = self
            if key_owner is not None:
                self._keyboard = KeyboardWorker(key_owner)
                self._keyboard.start()
            else:
                def terminate(signum, frame):
                    raise SystemExit(128 + signum)
                for signum in (signal.SIGTERM, signal.SIGHUP):
                    if signal.getsignal(signum) == signal.SIG_DFL:
                        self._signals[signum] = signal.signal(signum, terminate)
            self._last_draw = time.monotonic()
        except BaseException:
            try:
                self.close_live()
            except Exception:
                pass
            raise

    def refresh_live(self, render: Callable[[], Any] | None = None, *,
                     force: bool = True, fd: int | None = None) -> None:
        if not self.foreground() or self._live is None:
            return
        now = time.monotonic()
        if not force and now - self._last_draw < .12:
            return
        callback = render or self._render_frame
        if callback is None:
            return
        self._live.resize(fd)
        self._live.update(callback(), refresh=True)
        self._last_draw = now

    def close_live(self) -> None:
        if self._live is None and self._keyboard is None and not self._signals:
            return
        if not self.foreground():
            raise RuntimeError('Native Live release requires foreground main thread')
        keyboard, self._keyboard = self._keyboard, None
        live, self._live = self._live, None
        try:
            if keyboard is not None:
                keyboard.stop()
        finally:
            try:
                if live is not None:
                    live.stop()
            finally:
                try:
                    for signum, previous in self._signals.items():
                        signal.signal(signum, previous)
                finally:
                    self._signals.clear()
                self._owner = None
                if ForegroundLiveController._active is self:
                    ForegroundLiveController._active = None

    @contextmanager
    def suspended(self):
        """Release both leases before an explicitly handed-off native child.

        No reacquisition after interruption/failure. The original error wins
        over cleanup/presentation errors; a failed redraw is only a warning.
        """
        if not self.live_active or not self.foreground():
            yield
            return
        render, keys = self._render_frame, self._key_owner
        try:
            self.close_live()
        except Exception as exc:
            print('M6_PRESENTATION_WARNING ' + type(exc).__name__ +
                  '; native execution/result unaffected', file=sys.stderr, flush=True)
        yield
        if render is not None:
            try:
                self.start_live(render, key_owner=keys)
            except Exception as exc:
                print('M6_PRESENTATION_WARNING ' + type(exc).__name__ +
                      '; native execution/result unaffected', file=sys.stderr, flush=True)


def native_child_handoff(function):
    """A nested managed child may use its own presentation, never two owners."""
    @wraps(function)
    def run(*args, **kwargs):
        owner = ForegroundLiveController._active
        if owner is None or not owner.foreground():
            return function(*args, **kwargs)
        with owner.suspended():
            return function(*args, **kwargs)
    return run


_WORKER_OUTPUT: ContextVar[Any] = ContextVar("native_captured_worker", default=None)
_OUTPUT_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-_])")


@contextmanager
def captured_worker(owner):
    """Bind one scheduler worker to its explicit parent, not its tty lease."""
    from .logstore import StreamingLogRedactor
    token = _WORKER_OUTPUT.set((owner, StreamingLogRedactor()) if owner is not None else None)
    try:
        yield
    finally:
        _WORKER_OUTPUT.reset(token)


def worker_preview(line: str) -> str:
    binding = _WORKER_OUTPUT.get()
    if binding is None:
        return line
    return binding[1].redact(_OUTPUT_ANSI.sub("", str(line)))


def captured_output_owner():
    """Only an admitted passive native frame can accept captured child lines."""
    owner = ForegroundLiveController._active
    binding = _WORKER_OUTPUT.get()
    if (owner is not None and (owner.foreground() or (binding is not None and binding[0] is owner)) and owner.live_active
            and owner._keyboard is None
            and getattr(owner, 'accepts_captured_output', False)
            and not getattr(owner, '_broken', False)
            and not getattr(owner, '_prompt_depth', 0)
            and not getattr(owner, '_handoff_depth', 0)):
        return owner
    return None


def captured_child_handoff(function):
    """Keep a passive parent for a pipe-captured command, not a tty consumer.

    Native children with real terminal ownership and read-only keyboard owners
    still use the existing exclusive handoff. Explicit plain/JSON/Textual and
    noninteractive policy are not silently converted to Rich.
    """
    handoff = native_child_handoff(function)

    @wraps(function)
    def run(*args, **kwargs):
        env = kwargs.get('env') or {}
        requested = str(kwargs.get('presentation_mode') or env.get('DEVTOOL_EXECUTION_PRESENTATION', 'auto')).lower()
        plain = (requested in ('plain', 'textual', 'json')
                 or str(env.get('DEVTOOL_JOB_UI', '')).lower() == 'plain'
                 or str(env.get('CI', '')).lower() in ('1', 'true', 'yes', 'on')
                 or 'NO_COLOR' in env or env.get('CLICOLOR') == '0' or env.get('TERM') == 'dumb')
        if not plain and captured_output_owner() is not None:
            return function(*args, **kwargs)
        return handoff(*args, **kwargs)
    return run


def refresh_captured_output():
    owner = captured_output_owner()
    if owner is not None and owner.foreground():
        owner._refresh(force=False)
