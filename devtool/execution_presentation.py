"""Interactive execution presentation controller for normal Devtool work.

PRES-R01 moves terminal ownership out of progress parsers.  Gradle/.NET/npm/
generic trackers publish semantic snapshots; this module decides how those
snapshots are presented.  Interactive TTY sessions prefer the shared native inline Rich frame.
Non-TTY, CI, verbose and machine-oriented sessions keep ordinary stream output.

The controller intentionally owns no execution truth.  Cancellation is injected
as a callback to the runner and all durable output remains owned by RUN/logging.
"""
from __future__ import annotations

from dataclasses import dataclass
from collections import deque
import importlib.util
import os
from queue import Empty, Full, Queue
import sys
import threading
import time
from typing import Any, Callable, Mapping

from rich.console import Console

from .job_ui import styled_job_line

from .textual_ux import TEXTUAL_SHARED_CSS, fit_middle, normalized_status, progress_counter, progress_percent, responsive_class_names, status_label


_TRUE = {"1", "true", "yes", "on"}

@dataclass(frozen=True, slots=True)
class ExecutionPresentationDecision:
    backend: str
    interactive: bool
    hides_raw_output: bool
    reason: str

    def as_dict(self) -> dict[str, object]:
        return {
            "backend": self.backend,
            "interactive": self.interactive,
            "hides_raw_output": self.hides_raw_output,
            "reason": self.reason,
        }


def _isatty(stream: object) -> bool:
    try:
        return bool(getattr(stream, "isatty")())
    except (AttributeError, OSError, ValueError, TypeError):
        return False


def textual_available() -> bool:
    """Probe Textual lazily so plain/machine paths never import it."""

    try:
        return importlib.util.find_spec("textual") is not None
    except (ImportError, AttributeError, ValueError):
        return False


def select_execution_presentation(
    console: Console,
    *,
    verbose: bool = False,
    external_surface: bool = False,
    env: Mapping[str, str] | None = None,
    stdin: object | None = None,
) -> ExecutionPresentationDecision:
    """Choose native Rich, explicit Textual, or plain streaming.

    ``DEVTOOL_EXECUTION_PRESENTATION`` may be ``auto`` (default), ``rich``, ``textual`` or ``plain``.  An explicit ``textual`` request still fails safe to plain when
    Textual or a real TTY is unavailable; execution must never fail because a
    presentation dependency is missing.
    """

    environment = env if env is not None else os.environ
    requested = str(environment.get("DEVTOOL_EXECUTION_PRESENTATION", "auto") or "auto").strip().lower()
    if requested not in {"auto", "rich", "textual", "plain"}:
        requested = "auto"
    if verbose:
        return ExecutionPresentationDecision("plain", False, False, "verbose output requested")
    if external_surface:
        return ExecutionPresentationDecision("plain", False, False, "external Tasker/HUD surface owns presentation")
    if requested == "plain" or str(environment.get("DEVTOOL_JOB_UI", "")).strip().lower() == "plain":
        return ExecutionPresentationDecision("plain", False, False, "plain execution presentation requested")
    if str(environment.get("CI", "")).strip().lower() in _TRUE:
        return ExecutionPresentationDecision("plain", False, False, "CI environment")
    input_stream = sys.stdin if stdin is None else stdin
    if not bool(console.is_terminal or console.is_interactive) or not _isatty(input_stream):
        return ExecutionPresentationDecision("plain", False, False, "non-interactive terminal")
    if requested == "textual":
        if not textual_available():
            return ExecutionPresentationDecision("plain", False, False, "Textual package unavailable")
        return ExecutionPresentationDecision("textual", True, True, "explicit Textual request")
    if "NO_COLOR" in environment or environment.get("CLICOLOR") == "0" or environment.get("TERM") == "dumb":
        return ExecutionPresentationDecision("plain", False, False, "terminal presentation disabled")
    return ExecutionPresentationDecision("rich", True, False, "native inline Rich; child input and output retained")


class _PlainExecutionPresenter:
    interactive = False
    hides_raw_output = False

    def start(self, snapshot: Mapping[str, Any] | None = None) -> None:
        return None

    def update(self, snapshot: Mapping[str, Any]) -> None:
        return None

    def output_line(self, line: str) -> None:
        return None

    def set_stop_callback(self, callback: Callable[[], None] | None) -> None:
        return None

    def stop(self) -> None:
        return None



def build_textual_execution_app(source: Any) -> Any:
    """Build the concrete normal-execution Textual app.

    The app is intentionally a projection over the queue-backed source.  The
    revamp keeps the long-running command, current stage, progress and raw output
    visible in one responsive workspace while leaving execution truth in RUN/EXO.
    """

    from textual.app import App, ComposeResult
    from textual.containers import Horizontal, Vertical
    from textual.message import Message
    from textual.widgets import Button, Footer, Header, ProgressBar, RichLog, Static

    class ExecutionUpdatesReady(Message):
        """Wake the main-thread consumer without moving payloads into Textual."""

    class ExecutionProgressApp(App):
        TITLE = "Devtool"
        SUB_TITLE = "Live execution"
        BINDINGS = [
            ("ctrl+c", "request_cancel", "Cancel"),
            ("l", "toggle_logs", "Logs"),
            ("q", "close_finished", "Close"),
            ("enter", "close_finished", "Close"),
        ]
        CSS = TEXTUAL_SHARED_CSS + """
        #execution-root { height: 1fr; min-height: 0; }
        #execution-context { height: auto; min-height: 3; }
        #execution-status { height: 1; text-style: bold; overflow-x: hidden; overflow-y: hidden; }
        #execution-meta { height: 1; color: $text-muted; overflow-x: hidden; overflow-y: hidden; }
        #execution-progress-row { height: 1; min-height: 1; padding: 0 1; }
        #execution-progress { width: 1fr; height: 1; margin-right: 1; }
        #execution-progress-meta { width: auto; min-width: 8; height: 1; content-align: right middle; color: $text-muted; }
        #execution-detail { height: auto; min-height: 1; max-height: 2; padding: 0 1; overflow-x: hidden; overflow-y: hidden; }
        #execution-log-toolbar { height: 3; min-height: 3; padding: 0 1; border-top: solid $panel; }
        #execution-log-title { width: 1fr; height: 1; content-align: left middle; text-style: bold; overflow-x: hidden; overflow-y: hidden; }
        #execution-log-toggle { width: auto; min-width: 10; }
        #execution-log { height: 1fr; min-height: 1; border-top: solid $surface-lighten-2; }
        #execution-cancel { height: auto; min-height: 0; max-height: 1; padding: 0 1; color: $warning; overflow-x: hidden; overflow-y: hidden; }
        .result-completed #execution-context { border-bottom: solid $success; }
        .result-completed #execution-status,
        .result-completed #execution-meta,
        .result-completed #execution-cancel { color: $success; }
        .result-failed #execution-context { border-bottom: solid $error; }
        .result-failed #execution-status,
        .result-failed #execution-meta,
        .result-failed #execution-cancel { color: $error; }
        .result-cancelled #execution-context { border-bottom: solid $warning; }
        .result-cancelled #execution-status,
        .result-cancelled #execution-meta,
        .result-cancelled #execution-cancel { color: $warning; }
        .compact #execution-progress-row,
        .compact #execution-detail,
        .compact #execution-log-toolbar,
        .compact #execution-cancel { padding-left: 0; padding-right: 0; }
        .compact #execution-progress-meta { min-width: 6; }
        .short #execution-context { min-height: 2; }
        .short #execution-detail { max-height: 1; }
        .short #execution-log-toolbar { height: 1; min-height: 1; }
        .short #execution-log-toggle { display: none; }
        .tiny #execution-meta { display: none; }
        """

        def __init__(self) -> None:
            super().__init__()
            self._cancel_armed_until = 0.0
            self._logs_visible = True
            self._last_snapshot: dict[str, Any] = {}
            self._finished = False

        def compose(self) -> ComposeResult:
            yield Header()
            with Vertical(id="execution-root"):
                with Vertical(id="execution-context", classes="ux-context"):
                    yield Static("DEVTOOL EXECUTION", classes="ux-kicker")
                    yield Static("Starting…", id="execution-status", classes="ux-title")
                    yield Static("Canonical RUN/EXO progress", id="execution-meta")
                with Horizontal(id="execution-progress-row"):
                    yield ProgressBar(total=100, show_eta=False, show_percentage=False, id="execution-progress")
                    yield Static("—", id="execution-progress-meta")
                yield Static("Preparing command", id="execution-detail")
                yield Static("", id="execution-cancel")
                with Horizontal(id="execution-log-toolbar"):
                    yield Static("Live output", id="execution-log-title")
                    yield Button("Hide logs", id="execution-log-toggle")
                yield RichLog(id="execution-log", wrap=True, highlight=False, markup=False, max_lines=source.max_log_lines)
            yield Footer()

        def _apply_responsive_geometry(self, width: int, height: int) -> None:
            desired = set(responsive_class_names(width, height))
            for name in ("compact", "ultra-compact", "short", "tiny"):
                if name in desired:
                    self.screen.add_class(name)
                else:
                    self.screen.remove_class(name)
            try:
                self.screen.refresh(layout=True)
            except Exception:
                pass

        def on_mount(self) -> None:
            self._apply_responsive_geometry(self.size.width, self.size.height)
            # Keep a bounded polling fallback, but do not rely on its first tick
            # for a queued update (timer ticks may be delayed on a busy host).
            self.set_interval(1 / 12, self._drain_updates)
            source._bind_wakeup(self._post_updates_ready)
            source._ready.set()

        def _post_updates_ready(self) -> bool:
            # Textual post_message is thread-safe; widget access stays in the
            # main-thread handler, not in the execution/reader worker.
            return self.post_message(ExecutionUpdatesReady())

        def on_execution_updates_ready(self, event: ExecutionUpdatesReady) -> None:
            try:
                self._drain_updates()
            finally:
                source._ack_wakeup(self._post_updates_ready)

        def on_unmount(self) -> None:
            source._unbind_wakeup(self._post_updates_ready)

        def on_resize(self, event: Any) -> None:
            self._apply_responsive_geometry(event.size.width, event.size.height)

        def _drain_updates(self) -> None:
            for _ in range(128):
                try:
                    kind, payload = source._queue.get_nowait()
                except Empty:
                    break
                if kind == "stop":
                    # Presenter completion must not dismiss the result workspace.
                    # The user closes it explicitly after inspecting the final state.
                    self._finished = True
                    continue
                if kind == "line":
                    if self._logs_visible:
                        self.query_one("#execution-log", RichLog).write(styled_job_line(payload))
                    continue
                if kind == "snapshot" and isinstance(payload, Mapping):
                    self._apply_snapshot(payload)

        def _apply_snapshot(self, snapshot: Mapping[str, Any]) -> None:
            self._last_snapshot = dict(snapshot)
            command = str(snapshot.get("command") or "Command")
            phase = str(snapshot.get("phase_name") or "")
            target = str(snapshot.get("target") or "")
            title = command if not phase or phase == command else f"{command} · {phase}"
            if target:
                title += f" · {target}"
            self.query_one("#execution-status", Static).update(styled_job_line(fit_middle(title, max(24, self.size.width - 2))))
            raw_completion = snapshot.get("completion_status") or "running"
            completion = status_label(raw_completion)
            meta = f"{completion} · canonical RUN/EXO projection"
            self.query_one("#execution-meta", Static).update(styled_job_line(meta))
            normalized = normalized_status(raw_completion)
            if normalized in {"completed", "failed", "cancelled"}:
                self._finished = True
                for result_class in ("result-completed", "result-failed", "result-cancelled"):
                    self.screen.remove_class(result_class)
                self.screen.add_class(f"result-{normalized}")
                symbol = "✓" if normalized == "completed" else ("✕" if normalized == "failed" else "■")
                self.query_one("#execution-cancel", Static).update(
                    f"{symbol} {completion} · press q or Enter to close"
                )
            detail = str(snapshot.get("detail") or snapshot.get("completion_status") or "Working…")
            self.query_one("#execution-detail", Static).update(styled_job_line(fit_middle(detail, max(24, self.size.width - 2))))
            percent = progress_percent(snapshot)
            counter = progress_counter(snapshot)
            progress = self.query_one("#execution-progress", ProgressBar)
            progress.display = percent is not None
            if percent is not None:
                progress.update(progress=percent)
            self.query_one("#execution-progress-meta", Static).update(styled_job_line(counter or "working"))

        def action_toggle_logs(self) -> None:
            log = self.query_one("#execution-log", RichLog)
            self._logs_visible = not self._logs_visible
            log.display = self._logs_visible
            self.query_one("#execution-log-toggle", Button).label = "Hide logs" if self._logs_visible else "Show logs"

        def action_close_finished(self) -> None:
            if not self._finished:
                self.notify("Command is still running · use Ctrl+C to cancel it.", severity="warning")
                return
            self.exit()

        def on_button_pressed(self, event: Button.Pressed) -> None:
            if (event.button.id or "") == "execution-log-toggle":
                self.action_toggle_logs()

        def action_request_cancel(self) -> None:
            now = time.monotonic()
            notice = self.query_one("#execution-cancel", Static)
            if now <= self._cancel_armed_until:
                self._cancel_armed_until = 0.0
                notice.update("Cancellation requested · waiting for canonical recovery/finalization")
                source._request_cancel()
                return
            self._cancel_armed_until = now + 3.0
            notice.update("Press Ctrl+C again within 3s to cancel the current command")

    return ExecutionProgressApp()

class _TextualExecutionPresenter:
    """Queue-backed source for the normal-execution Textual application.

    Textual's Linux terminal driver installs process signal handlers and therefore
    must run on the main interpreter thread.  PRES-H01 deliberately forbids this
    synchronous presenter from spawning ``App.run()`` in a helper thread.  The
    concrete app remains available to ``App.run_test`` and to the forthcoming
    main-thread execution host; until that host owns the terminal event loop, the
    controller falls back to plain streaming rather than risking a terminal-driver
    traceback or terminal corruption.
    """

    interactive = True
    hides_raw_output = True
    terminal_host_ready = False

    def __init__(self, *, max_log_lines: int = 400) -> None:
        self.max_log_lines = max(50, int(max_log_lines))
        self._queue: Queue[tuple[str, object]] = Queue(maxsize=max(256, self.max_log_lines * 2))
        self._ready = threading.Event()
        self._stop_callback: Callable[[], None] | None = None
        self._lock = threading.RLock()
        self._wake_callback: Callable[[], bool] | None = None
        self._wake_pending = False

    def _notify_locked(self) -> None:
        """Coalesce queued events to one outstanding, nonblocking UI wakeup.

        The lock serializes producers, binding, and consumer acknowledgement.
        A refused or closed UI message never consumes the queue or blocks the
        canonical process; the existing timer remains an independent fallback.
        """
        if self._wake_callback is None or self._wake_pending or self._queue.empty():
            return
        self._wake_pending = True
        try:
            if not self._wake_callback():
                self._wake_pending = False
        except Exception:
            self._wake_pending = False

    def _bind_wakeup(self, callback: Callable[[], bool]) -> None:
        with self._lock:
            if self._wake_callback is not None and self._wake_callback != callback:
                raise RuntimeError("execution presentation already has a wakeup owner")
            self._wake_callback = callback
            self._notify_locked()

    def _ack_wakeup(self, callback: Callable[[], bool]) -> None:
        with self._lock:
            if self._wake_callback != callback:
                return
            self._wake_pending = False
            # A bounded drain can leave items queued, including updates added
            # concurrently during the handler. Re-arm without losing the wake.
            self._notify_locked()

    def _unbind_wakeup(self, callback: Callable[[], bool]) -> None:
        with self._lock:
            if self._wake_callback == callback:
                self._wake_callback = None
                self._wake_pending = False
                self._ready.clear()

    def _offer(self, kind: str, payload: object) -> None:
        with self._lock:
            try:
                self._queue.put_nowait((kind, payload))
            except Full:
                # Preserve bounded, nonblocking presentation backpressure. No
                # canonical execution or durable log data is discarded here.
                try:
                    self._queue.get_nowait()
                except Empty:
                    pass
                self._queue.put_nowait((kind, payload))
            self._notify_locked()

    def start(self, snapshot: Mapping[str, Any] | None = None) -> None:
        if snapshot:
            self._offer("snapshot", dict(snapshot))
        raise RuntimeError(
            "Textual terminal execution requires the main-thread presentation host; "
            "background App.run() is intentionally disabled"
        )

    def update(self, snapshot: Mapping[str, Any]) -> None:
        self._offer("snapshot", dict(snapshot))

    def output_line(self, line: str) -> None:
        clean = str(line or "").rstrip("\r\n")
        if clean:
            self._offer("line", clean)

    def set_stop_callback(self, callback: Callable[[], None] | None) -> None:
        with self._lock:
            self._stop_callback = callback

    def _request_cancel(self) -> None:
        with self._lock:
            callback = self._stop_callback
        if callback is not None:
            callback()

    def stop(self) -> None:
        return None


def create_textual_execution_source(*, max_log_lines: int = 400) -> Any:
    """Return the queue-backed source used by the main-thread execution host.

    The source owns presentation queues only. Canonical execution remains in the
    managed child process and Tasker/RUN stores.
    """

    return _TextualExecutionPresenter(max_log_lines=max_log_lines)


class _RichExecutionPresenter:
    """Passive child presentation: stdin belongs to the native child.

    Snapshot producers only copy bounded view data. The main runner pumps the
    shared frame, including during silent intervals. Raw output stays visible
    for prompts and diagnostics, and the runner owns exit/cancellation.
    """
    interactive = True
    hides_raw_output = False

    def __init__(self, console: Console) -> None:
        from .live_controller import ForegroundLiveController
        self.host = ForegroundLiveController(console)
        self._lock = threading.RLock()
        self._snapshot: dict[str, Any] = {}
        self._lines: deque[str] = deque(maxlen=400)
        self._context: dict[str, Any] = {}
        self._snapshot_provider: Callable[[], Mapping[str, Any]] | None = None
        self._last_output_at: float | None = None
        self._latest_output: str | None = None
        self._output_observed = False
        self._observed_exit: int | None = None
        from .logstore import StreamingLogRedactor
        self._preview_redactor = StreamingLogRedactor()
        self._stream_redactor = StreamingLogRedactor()
        self._pending_output: list[str] = []
        self._pending_size = 0
        self._last_output_draw = 0.0
        self._started_at = time.monotonic()

    def bind_context(self, context: Mapping[str, Any], provider=None) -> None:
        from .m6_live import safe
        with self._lock:
            self._context = {k: safe(v, limit=240) if isinstance(v, str) else v
                             for k, v in context.items() if v is not None}
            self._snapshot_provider = provider

    def observe_return(self, code: int) -> None:
        with self._lock:
            self._observed_exit = code

    def _render(self):
        from .m6_live import BoundedLiveFrame, build_live_view
        with self._lock:
            value = {**self._context, **self._snapshot}
            lines = tuple(self._lines)
            last_output_at = self._last_output_at
            code = self._observed_exit if self._observed_exit is not None else value.get("returncode")
            provider = self._snapshot_provider
        if provider is not None:
            try:
                value.update(provider())
            except Exception:
                # Missing observation is not a native failure or success.
                value['observation_unavailable'] = True
        state = "running" if code is None else "command-returned" if code == 0 else "failed"
        stage = {"name": value.get("phase_name") or value.get("command") or "Command",
                 "status": state, "completed": value.get("completed"), "total": value.get("total"),
                 "unit_label": value.get("unit_label"), "percent": value.get("percent"),
                 "command_summary": True}
        now = time.monotonic()
        view = {**value, "returncode": code, "completion_status": state,
                "stages": [stage, *value.get("child_stages", [])],
                "elapsed": f"{int(max(0, now - self._started_at))}s",
                "last_output_age": None if last_output_at is None else f"{int(max(0, now-last_output_at))}s ago"}
        console = self.host.console
        return BoundedLiveFrame(build_live_view("execution", view, width=console.width,
                                               height=console.height, log_lines=lines))

    def start(self, snapshot=None) -> None:
        if not self.host.foreground() or not _isatty(self.host.console.file) or not _isatty(sys.stdin):
            raise RuntimeError("Native Rich requires a real foreground terminal")
        self._started_at = time.monotonic()
        self.update(snapshot or {})
        self.host.start_live(self._render)

    def update(self, snapshot: Mapping[str, Any]) -> None:
        from .execution_telemetry import tracker_projection
        with self._lock:
            self._snapshot = tracker_projection(snapshot, output_detail=self._latest_output,
                                                output_observed=self._output_observed)

    def output_line(self, line: str) -> None:
        from .m6_live import safe
        with self._lock:
            redacted = self._preview_redactor.redact(line)
            self._output_observed = True
            self._latest_output = safe(redacted, limit=240) if redacted.strip() else None
            if self._latest_output:
                self._lines.append(self._latest_output)

    def note_child_output(self) -> None:
        with self._lock:
            self._last_output_at = time.monotonic()

    def stream_line(self, line: str) -> bool:
        if not self.host.live_active or not self.host.foreground():
            return False
        # Rich prints above the same frame; never install a global stream
        # redirect or capture stdin from a potentially interactive child.
        from .m6_live import safe
        redacted = self._stream_redactor.redact(line)
        for part in redacted.splitlines(keepends=True):
            body = part.rstrip("\r\n")
            rendered = safe(body, limit=16384) + ("\n" if part.endswith("\n") else "")
            self._pending_output.append(rendered)
            self._pending_size += len(rendered)
        # Bound the pending stream without discarding legitimate native output.
        # Prompt lines are flushed at the existing foreground runner cadence.
        self._flush_stream(force=self._pending_size >= 32768)
        return True

    def _flush_stream(self, *, force: bool = False) -> None:
        if not self._pending_output or not self.host.foreground():
            return
        now = time.monotonic()
        if not force and now - self._last_output_draw < .12:
            return
        from rich.text import Text
        self.host.console.print(Text("".join(self._pending_output)), end="", soft_wrap=True)
        self._pending_output.clear()
        self._pending_size = 0
        self._last_output_draw = now

    def refresh(self, *, force: bool = False) -> None:
        self.host.refresh_live(force=force)
        self._flush_stream(force=force)

    def set_stop_callback(self, callback) -> None:
        # Passive UI has no keyboard lease; existing native SIGINT handling
        # and explicit Tasker stop authority remain unchanged.
        return None

    def stop(self) -> None:
        try:
            self.refresh(force=True)
        finally:
            self.host.close_live()


class ExecutionPresentationController:
    """Own the selected normal-execution presentation backend."""

    def __init__(
        self,
        console: Console,
        *,
        verbose: bool = False,
        external_surface: bool = False,
        env: Mapping[str, str] | None = None,
        stdin: object | None = None,
        presenter_factory: Callable[[ExecutionPresentationDecision], object] | None = None,
    ) -> None:
        self.decision = select_execution_presentation(
            console,
            verbose=verbose,
            external_surface=external_surface,
            env=env,
            stdin=stdin,
        )
        if presenter_factory is not None:
            self._presenter = presenter_factory(self.decision)
        elif self.decision.backend == "textual":
            self._presenter = _TextualExecutionPresenter()
        elif self.decision.backend == "rich":
            self._presenter = _RichExecutionPresenter(console)
        else:
            self._presenter = _PlainExecutionPresenter()
        self._started = False

    @property
    def interactive(self) -> bool:
        return bool(self.decision.interactive and getattr(self._presenter, "interactive", False))

    @property
    def hides_raw_output(self) -> bool:
        return bool(self.interactive and self.decision.hides_raw_output and getattr(self._presenter, "hides_raw_output", False))

    def start(self, snapshot: Mapping[str, Any] | None = None) -> None:
        if self._started:
            if snapshot:
                self.update(snapshot)
            return
        if not bool(getattr(self._presenter, "terminal_host_ready", True)):
            self._presenter = _PlainExecutionPresenter()
            self.decision = ExecutionPresentationDecision(
                "plain",
                False,
                False,
                "Textual terminal driver requires the main-thread presentation host; fell back to plain",
            )
        try:
            self._presenter.start(snapshot)
            self._started = True
        except Exception:
            self._fallback("presenter startup failed or not foreground; fell back to plain")
            self._presenter.start(snapshot)
            self._started = True

    def _fallback(self, reason: str) -> None:
        try:
            self._presenter.stop()
        except Exception:
            pass
        self._presenter = _PlainExecutionPresenter()
        self.decision = ExecutionPresentationDecision("plain", False, False, reason)

    def bind_context(self, context: Mapping[str, Any], provider=None) -> None:
        callback = getattr(self._presenter, 'bind_context', None)
        if callback is not None:
            try:
                callback(context, provider)
            except Exception:
                pass

    def observe_return(self, code: int) -> None:
        callback = getattr(self._presenter, 'observe_return', None)
        if callback is not None:
            try:
                callback(code)
            except Exception:
                pass

    def note_child_output(self) -> None:
        callback = getattr(self._presenter, 'note_child_output', None)
        if callback is not None:
            try:
                callback()
            except Exception:
                pass

    def refresh(self) -> None:
        callback = getattr(self._presenter, "refresh", None)
        if callback is not None:
            try:
                callback()
            except Exception:
                self._fallback("native Rich refresh failed; fell back to plain")

    def stream_line(self, line: str) -> bool:
        callback = getattr(self._presenter, "stream_line", None)
        if callback is not None:
            try:
                return bool(callback(line))
            except Exception:
                self._fallback("native Rich stream failed; fell back to plain")
        return False

    def update(self, snapshot: Mapping[str, Any]) -> None:
        try:
            self._presenter.update(snapshot)
        except Exception:
            pass

    def output_line(self, line: str) -> None:
        try:
            self._presenter.output_line(line)
        except Exception:
            pass

    def set_stop_callback(self, callback: Callable[[], None] | None) -> None:
        try:
            self._presenter.set_stop_callback(callback)
        except Exception:
            pass

    def stop(self) -> None:
        if not self._started:
            return
        try:
            self._presenter.stop()
        except Exception:
            self._fallback("presenter cleanup failed; native result retained")
        finally:
            self._started = False

    def __enter__(self) -> "ExecutionPresentationController":
        self.start()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.stop()
