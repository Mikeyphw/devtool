"""Invocation-scoped, read-only presentation of native overlay boundaries.

The decorated functions still own their exact operations and receipts. The
observer has no execution, persistence, recovery, or approval authority. It is
absent for machine/plain/redirected invocations and direct library calls.
"""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from functools import wraps
from typing import Any
import sys
import threading

_ACTIVE: ContextVar[Any] = ContextVar('devtool_overlay_observation', default=None)


def current_overlay():
    return _ACTIVE.get()


def _present(observer, method, *args, **kwargs):
    if observer is None:
        return None
    try:
        return getattr(observer, method)(*args, **kwargs)
    except Exception as exc:
        # Never replace the native result or retry native work due to a UI fault.
        try:
            if threading.current_thread() is threading.main_thread():
                observer._warn(exc)
        except Exception:
            pass
        return None


@contextmanager
def overlay_invocation(args, *, run_id: str, enabled: bool):
    if not enabled:
        yield
        return
    try:
        from .delivery_rich import terminal_rich_enabled
        eligible = terminal_rich_enabled()
    except Exception:
        eligible = False
    if not eligible:
        yield
        return
    from .m6_live import OverlayLiveProjection
    try:
        observer = OverlayLiveProjection(source={
            'repository': str(getattr(args, 'repo', '') or ''),
            'artifact': str(getattr(args, 'artifact', '') or ''),
            'run_id': run_id,
        }, enabled=True, auto_start=True)
    except Exception as exc:
        print('M6_PRESENTATION_WARNING '+type(exc).__name__+'; native execution/result unaffected', file=sys.stderr)
        yield
        return
    token = _ACTIVE.set(observer)
    try:
        yield
    except BaseException as exc:
        _present(observer, 'abort', exc)
        raise
    finally:
        try:
            _present(observer, 'close')
        finally:
            _ACTIVE.reset(token)


def overlay_status(message: str) -> bool:
    """Consume existing human status only while the overlay owns the display."""
    observer = current_overlay()
    if observer is None or not observer.live_active or observer._broken:
        return False
    _present(observer, 'notice', message)
    return observer.live_active and not observer._broken


def overlay_identity(**identity):
    _present(current_overlay(), 'identify', identity)


def overlay_hook(kind, phase, result):
    _present(current_overlay(), 'stage', kind, phase, result)


def overlay_tick(*, completed=None, total=None, unit_label="plan entries inspected"):
    _present(current_overlay(), 'tick', completed=completed, total=total, unit_label=unit_label)


def finish_overlay(results):
    observer = current_overlay()
    if observer is not None and observer._opened and not observer._finished:
        _present(observer, 'finish_results', results)
        _present(observer, 'close')


def finish_overlay_return(code: int):
    """An early CLI return is evidence only of its actual exit status."""
    observer = current_overlay()
    if observer is not None and observer._opened and not observer._finished:
        _present(observer, 'finish_return', code)
        _present(observer, 'close')


@contextmanager
def native_prompt_display():
    """Leave all input with the existing native prompt/terminal authority."""
    observer = current_overlay()
    with (observer.prompt_display() if observer is not None else nullcontext()):
        yield


def native_confirm(ask, prompt, **kwargs):
    """Observe the existing native confirmation without interpreting input.

    The native callable owns defaults, terminal input, exceptions and policy.
    Only its boolean decision is projected; never record typed input.
    """
    observer = current_overlay()
    token = _present(observer, 'begin', 'prompt', prompt)
    try:
        with native_prompt_display():
            answer = ask(prompt, **kwargs)
    except BaseException as exc:
        _present(observer, 'end', token, error=exc)
        raise
    _present(observer, 'prompt_result', token, answer)
    return answer


def overlay_recovery_result(payload, code):
    _present(current_overlay(),'recovery_result',payload,code)

def overlay_output(line: str) -> bool:
    """Read-only bounded preview; report only actual foreground consumption."""
    from .live_controller import captured_output_owner, worker_preview
    owner = captured_output_owner()
    observer = owner or current_overlay()
    _present(observer, 'output_line', worker_preview(line))
    return owner is not None and captured_output_owner() is owner


def overlay_output_activity():
    """Real pipe activity, not synthetic heartbeats."""
    from .live_controller import captured_output_owner
    _present(captured_output_owner() or current_overlay(), 'note_child_output')


def _operation_results(value):
    # Only documented native result shapes; no inference from an arbitrary int,
    # bool, dict or None. In particular, a returned transaction dict isn't CI.
    from .models import OperationResult
    if isinstance(value, OperationResult):
        return [value]
    if isinstance(value, tuple) and value:
        value = value[0]
        if isinstance(value, OperationResult):
            return [value]
    if isinstance(value, list) and all(isinstance(item, OperationResult) for item in value):
        return value
    return []


def overlay_boundary(kind: str, phase: str, *, optional: bool = False,
                     appended_results: bool = False, phase_argument: bool = False,
                     file_navigation: bool = False):
    """Observe entry/exit of an actual native function without changing calls.

    The local attempt token pairs entry and return; exact canonical node IDs
    are taken only from native OperationResults. An exception is observed and
    re-raised unchanged. Empty/None results are not fabricated as PASS.
    """
    def decorate(function):
        @wraps(function)
        def observed(*args, **kwargs):
            observer = current_overlay()
            if observer is None or observer._broken:
                return function(*args, **kwargs)
            label = str(kwargs.get('phase', phase)) if phase_argument else phase
            previous = len(args[2] if len(args)>2 else kwargs.get('results', ())) if appended_results else 0
            token = _present(observer, 'begin', kind, label)
            if token is None:
                return function(*args, **kwargs)
            try:
                with (observer.file_navigation() if file_navigation else nullcontext()):
                    value = function(*args, **kwargs)
            except BaseException as exc:
                _present(observer, 'end', token, error=exc)
                raise
            try:
                results = _operation_results(value)
                if appended_results:
                    results = results[previous:]
                _present(observer, 'end', token, results=results,
                         native_value=value, optional=optional)
            except Exception as exc:
                _present(observer, '_warn', exc)
            return value
        return observed
    return decorate
