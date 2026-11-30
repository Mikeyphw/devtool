"""Native process ownership evidence, including restricted Android procfs.

Absence of permission or an unavailable start token is not proof of death.
This module never reads /proc/stat and never signals a process beyond kill(0).
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

OwnerState = Literal["alive", "dead", "unknown"]


def process_start_token(pid: int) -> str:
    if pid <= 0:
        return ""
    try:
        text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        # The parenthesized comm field may contain spaces and parentheses.
        # The numeric fields following the final ')' start at field 3.
        _, separator, tail = text.rpartition(")")
        fields = tail.split()
        token = fields[19] if separator and len(fields) >= 20 else ""
        return token if token.isascii() and token.isdecimal() else ""
    except OSError:
        return ""


def boot_token() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return ""


def observe_process(pid: int, start_token: str = "", boot_id: str = "") -> OwnerState:
    if pid <= 0:
        return "unknown"
    current_boot = boot_token() if boot_id else ""
    if boot_id and current_boot and current_boot != boot_id:
        return "dead"
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return "dead"
    except OSError:
        return "unknown"
    current = process_start_token(pid)
    if not current or not start_token:
        return "unknown"
    if current != start_token:
        return "dead"
    return "alive"
