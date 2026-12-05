"""Bounded single-flight read transport for the existing foreground monitor.

No scheduling, polling, credentials, rendering or native mutation authority.
Cancellation revokes publication immediately and stops subsequent native reads;
a blocking socket may finish its current bounded I/O before the slot is free.
"""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
from queue import Empty, Queue
from threading import Event, Thread
from time import monotonic
from typing import Any, Callable


class DetailReadCancelled(RuntimeError):
    """A revoked or expired read may not start another provider request."""


@dataclass
class ReadBudget:
    deadline: float
    cancelled: Event = field(default_factory=Event)

    def remaining(self) -> float:
        left = self.deadline - monotonic()
        if self.cancelled.is_set() or left <= 0:
            raise DetailReadCancelled('Detail read cancelled or expired')
        return left


_budget: ContextVar[ReadBudget | None] = ContextVar('native_detail_read_budget', default=None)


def check_read_budget() -> None:
    budget = _budget.get()
    if budget is not None:
        budget.remaining()


def read_timeout(default: float) -> float:
    budget = _budget.get()
    return default if budget is None else min(default, budget.remaining())


def read_bounded_response(response: Any, limit: int) -> bytes:
    """Keep native response limits; check deadline between available chunks."""
    if _budget.get() is None:
        return response.read(limit)
    read = getattr(response, 'read1', None)
    if not callable(read):
        check_read_budget()
        data = response.read(limit)
        check_read_budget()
        return data
    data = bytearray()
    while len(data) < limit:
        check_read_budget()
        chunk = read(min(65536, limit-len(data)))
        if not chunk:
            break
        data.extend(chunk)
    check_read_budget()
    return bytes(data)


@dataclass
class DetailFlight:
    route: str
    request: tuple
    budget: ReadBudget
    results: Queue = field(default_factory=lambda: Queue(maxsize=1))
    reported_timeout: bool = False

    def start(self, read: Callable[[], Any]) -> None:
        def worker():
            token = _budget.set(self.budget)
            try:
                check_read_budget()
                result = read()
                check_read_budget()
                self.results.put_nowait((result, ''))
            except BaseException as exc:
                # Never expose a provider exception message or credentials.
                from .github_actions import GitHubActionsError
                from .github_app import GitHubAppError
                error = type(exc).__name__
                if ((isinstance(exc, GitHubActionsError) and str(exc) in (
                        'GitHub API rate limit exceeded', 'GitHub API HTTP 429')) or
                        (isinstance(exc, GitHubAppError) and str(exc) in (
                        'APP_PERMISSION_DENIED_OR_RATE_LIMIT', 'APP_HTTP_429'))):
                    error = 'Provider permission/rate limit'
                self.results.put_nowait((None, error))
            finally:
                _budget.reset(token)
        Thread(target=worker, name='devtool-detail-read', daemon=True).start()

    def cancel(self) -> None:
        self.budget.cancelled.set()

    def take(self):
        try:
            return self.results.get_nowait()
        except Empty:
            return None
