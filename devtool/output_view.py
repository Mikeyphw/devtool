"""Local output-view controls, never a stream, log-store or command owner."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Sequence

from .host_context import display_home


@dataclass
class OutputFilter:
    """Bounded literal search in the already-redacted local preview.

    Editing is available only under the existing read-only input lease. It
    never passes query bytes to a child, provider, journal, clipboard or shell.
    The active query is not part of native evidence.
    """
    query: str = ''
    draft: str | None = None
    max_chars: int = 128
    _cached_source: tuple[str, ...] = field(default=(), init=False, repr=False)
    _cached_query: str | None = field(default=None, init=False, repr=False)
    _cached_rows: tuple[str, ...] = field(default=(), init=False, repr=False)

    def reset(self) -> None:
        self.query = ''
        self.draft = None
        self._cached_source = self._cached_rows = ()
        self._cached_query = None

    def cancel(self) -> None:
        self.draft = None

    def handle(self, key: str) -> tuple[bool, bool]:
        """Return (consumed, committed filter changed)."""
        if self.draft is None:
            if key == '/':
                self.draft = self.query
                return True, False
            return False, False
        if key == '\x1b':
            self.cancel()
        elif key in ('enter', '\r', '\n'):
            previous = self.query
            self.query = self.draft
            self.cancel()
            return True, self.query != previous
        elif key in ('\x7f', '\b'):
            self.draft = self.draft[:-1]
        elif key == '\x15':  # Ctrl+U clears the editing buffer only.
            self.draft = ''
        elif len(key) == 1 and key.isascii() and key.isprintable() and len(self.draft) < self.max_chars:
            self.draft += key
        return True, False

    def matches(self, line: str) -> bool:
        return not self.query or display_home(self.query).casefold() in display_home(line).casefold()

    def project(self, lines: Sequence[str]) -> tuple[str, ...]:
        source = tuple(lines)
        if not self.query:
            self._cached_source = self._cached_rows = ()
            self._cached_query = None
            return source
        if self._cached_query != self.query or self._cached_source != source:
            self._cached_source = source
            self._cached_query = self.query
            needle = display_home(self.query).casefold()
            self._cached_rows = tuple(line for line in source if needle in display_home(line).casefold())
        return self._cached_rows

    def edit_footer(self, width: int) -> str:
        """Keep editing feedback visible even at the end of a long log."""
        if self.draft is None:
            return ''
        from .m6_live import safe
        text = safe(self.draft, limit=128)
        suffix = ' Enter/Esc'
        room = max(0, width - len(suffix) - 1)
        if room < 2:
            return '/ filter'[:width]
        if len(text) > room:
            text = '…' + text[-(room-1):]
        return '/' + text + suffix

    def summary(self, shown: int, total: int) -> str:
        from .m6_live import safe
        if self.draft is not None:
            return f'Filter /{safe(self.draft, limit=128)} · Enter apply · Esc cancel · Ctrl+U clear'
        if self.query:
            return f'{shown}/{total} retained · /{safe(self.query, limit=128)} · / edit'
        return f'{total} retained lines · / filter'
