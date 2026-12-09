"""Native-owned alert dispatch and private, at-most-once event accounting.

An OS helper exit is only submission evidence, never device display proof.
A crash after the durable claim is ambiguous: do not replay the same alert.
The broker cannot authorize any operation, modify its exit, or replace HUD state.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
from typing import Callable, Mapping
import uuid

from . import notification_controls as controls
from .xdg import state_dir
from .global_config import global_config_path, load_global_config
from .notification_policy import normalize_notification_policy, _classification

SCHEMA = "devtool.notification-event.v1"
CHANNELS = ("notifications", "toasts")
_HEX = re.compile(r"[0-9a-f]{32}|[0-9a-f]{64}")
_LABEL = re.compile(r"[a-z][a-z0-9-]{0,95}")
_BACKENDS = frozenset({"termux-notification", "termux-toast", "android-bridge", "notify-send", "none"})
_STATES = frozenset({"submitted", "acknowledged", "unavailable", "failed", "unknown"})
_MAX_RECORD = 1024


@dataclass(frozen=True, slots=True)
class Outcome:
    state: str
    backend: str = "none"
    coordination: str = ""

    def __post_init__(self):
        if (self.state not in _STATES or self.backend not in _BACKENDS
                or self.coordination not in {"", "bound", "unverified"}):
            raise ValueError("invalid notification outcome")

    def as_dict(self):
        result = {"state": self.state, "backend": self.backend}
        if self.coordination:
            result["coordination"] = self.coordination
        return result


def identity(value: object = None) -> str:
    """Use only a caller-proven opaque identity, never an ambient RUN claim."""
    return value if isinstance(value, str) and _HEX.fullmatch(value) else uuid.uuid4().hex


def event_id(invocation: str, event: str) -> str:
    if not _HEX.fullmatch(invocation) or not _LABEL.fullmatch(event):
        raise ValueError("invalid alert identity")
    return hashlib.sha256(f"{SCHEMA}:{invocation}:{event}".encode()).hexdigest()


def user_event_policy(event: str, *, status: str = "", severity: str = "", requires_action: bool = False, env=None) -> tuple[str, bool, bool]:
    """Shared default/global semantic policy for non-project producers."""
    level, key = _classification(event, status, severity, requires_action)
    try:
        config, _ = load_global_config(global_config_path(env))
        ui = config.get("ui", {})
        if not isinstance(ui, dict) or not isinstance(ui.get("notifications", {}), dict):
            raise ValueError("invalid notification policy")
        policy = normalize_notification_policy(ui.get("notifications", {}))
    except (OSError, ValueError, SystemExit, TypeError):
        return level, False, False
    bell = bool(level == "critical" and policy["bell_on_failure"] or requires_action and policy["bell_on_requires_action"])
    return level, policy[key], bell


def run_helper(argv: list[str], *, backend: str, timeout: float = 3.0) -> Outcome:
    """Only direct argv; bounded transport, no shell, no captured secret output."""
    try:
        completed = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, check=False, timeout=timeout)
    except FileNotFoundError:
        return Outcome("unavailable", backend)
    except subprocess.TimeoutExpired:
        return Outcome("unknown", backend)
    except (OSError, subprocess.SubprocessError):
        return Outcome("failed", backend)
    return Outcome("submitted" if completed.returncode == 0 else "failed", backend)


def _private(st, *, directory=False):
    return (stat.S_ISDIR(st.st_mode) if directory else stat.S_ISREG(st.st_mode) and st.st_nlink == 1) and st.st_uid == os.geteuid() and not st.st_mode & 0o077


def _open_root(root: Path) -> int:
    if (not root.is_absolute() or ".." in root.parts or any(p.is_symlink() for p in (root, *root.parents))
            or str(root).startswith(("/sdcard/", "/storage/", "/mnt/media_rw/"))):
        raise OSError("unsafe notification state")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    parent = os.open(root.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    if not _private(os.fstat(fd), directory=True):
        os.close(fd)
        raise OSError("notification state not private")
    return fd


def _record(event: str, channel: str, outcome: Outcome) -> dict:
    return {"schema": SCHEMA, "event_id": event, "channel": channel, **outcome.as_dict()}


def _read_result(fd: int, event: str, channel: str) -> dict | None:
    try:
        member = os.open("result.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(member, "rb") as stream:
            st = os.fstat(stream.fileno())
            if not _private(st) or not 0 < st.st_size <= _MAX_RECORD:
                return None
            data = stream.read(_MAX_RECORD + 1)
        def unique(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError("duplicate record key")
                result[key] = value
            return result
        row = json.loads(data, object_pairs_hook=unique)
        outcome = Outcome(row["state"], row["backend"], row.get("coordination", ""))
        return outcome.as_dict() if row == _record(event, channel, outcome) else None
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return None


def _publish(fd: int, record: dict) -> None:
    # The exclusive claim owns this directory. Publish atomically, no hardlinks
    # (Android Python may not expose os.link). An incomplete claim is preserved.
    member = os.open("pending.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
    with os.fdopen(member, "wb") as stream:
        stream.write(json.dumps(record, sort_keys=True, separators=(",", ":")).encode() + b"\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.rename("pending.json", "result.json", src_dir_fd=fd, dst_dir_fd=fd)
    os.fsync(fd)


def _claim(root: Path, event: str, channel: str, send: Callable[[], Outcome]) -> dict:
    """Reserve a single channel atomically across processes, before any send."""
    try:
        directory = _open_root(root)
        try:
            name = event + "-" + channel
            try:
                os.mkdir(name, mode=0o700, dir_fd=directory)
                claimed = True
                os.fsync(directory)
            except FileExistsError:
                claimed = False
            fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            try:
                if not _private(os.fstat(fd), directory=True):
                    raise OSError("unsafe notification claim")
                if not claimed:
                    prior = _read_result(fd, event, channel)
                    return {"state": "duplicate" if prior is not None else "in-flight-or-unknown", "prior": prior}
                try:
                    outcome = send()
                    if not isinstance(outcome, Outcome):
                        outcome = Outcome("unknown")
                except Exception:
                    # The callback may already have submitted; never retry blindly.
                    outcome = Outcome("unknown")
                try:
                    _publish(fd, _record(event, channel, outcome))
                except (OSError, ValueError, TypeError):
                    return {**outcome.as_dict(), "recorded": False}
                return {**outcome.as_dict(), "recorded": True}
            finally:
                os.close(fd)
        finally:
            os.close(directory)
    except (OSError, ValueError, TypeError):
        # No untracked send when the durable claim cannot be established.
        return {"state": "state-unavailable"}


def notification_tag(invocation: str, event: str) -> str:
    """Termux:API uses its string --id as the Android notification tag.

    Keep the full event digest, not a truncated or integer/hashCode ID. The
    same semantic event intentionally reuses its tag; other events do not.
    """
    return "devtool-" + event_id(invocation, event)


def android_delivery(invocation: str, event: str, channel: str, native: Callable[[], Outcome], *,
                     mode: str, title: str = "", body: str = "", text: str = "") -> Outcome:
    from .android_live_hud import terminal_alert, terminal_ownership
    key = event_id(invocation, event)
    def companion_submit() -> Outcome:
        state = terminal_alert("submit", invocation, key, channel, title=title, body=body, text=text)
        return Outcome("unknown" if state == "claimed-unknown" else state, "android-bridge")

    tried_companion = False
    if mode == "auto":
        status = terminal_alert("status", invocation, key, channel)
        if status == "acknowledged":
            return Outcome("acknowledged", "android-bridge")
        if status == "claimed-unknown":
            return Outcome("unknown", "android-bridge")
        if status == "ready":
            tried_companion = True
            outcome = companion_submit()
            if outcome.state != "unavailable":
                return outcome
    # Only apply completion has a corresponding automatic companion HUD alert.
    # Reserve ownership before native submission, including explicit native-on.
    # Older/unpaired receivers cannot establish cross-app ownership; retain
    # fallback but report its weaker guarantee instead of suppressing blindly.
    if event == "apply-completion":
        reservation = uuid.uuid4().hex
        owner = terminal_ownership("reserve", invocation, key, channel, reservation)
        if owner == "acknowledged":
            return Outcome("acknowledged", "android-bridge", "bound")
        if owner not in {"native-owned", "unavailable"}:
            return Outcome("unknown", "android-bridge", "unverified")
        outcome = native()
        if owner == "native-owned":
            if outcome.state == "unavailable":
                # A definitely missing native backend may transfer its exact
                # reservation back to the companion; no release after ambiguity.
                state = terminal_ownership("return", invocation, key, channel, reservation,
                                           title=title, body=body, text=text)
                return Outcome("unknown" if state == "claimed-unknown" else state,
                               "android-bridge", "bound")
            return Outcome(outcome.state, outcome.backend, "bound")
        if outcome.state == "unavailable" and not tried_companion:
            outcome = companion_submit()
        return Outcome(outcome.state, outcome.backend, "unverified")
    outcome = native()
    # Failed or timed out sends are ambiguous. Only definite unavailability permits fallback.
    if outcome.state == "unavailable" and not tried_companion:
        return companion_submit()
    return outcome


def dispatch(invocation: str, event: str, *, android: bool,
             channels: Mapping[str, Callable[[], Outcome]], should_emit: bool = True,
             android_text: Mapping[str, str] | None = None, root: Path | None = None,
             env: Mapping[str, str] | None = None) -> dict:
    """Independent global controls; companion installation is not ownership.

    Android transport runs only after the exclusive durable channel claim.
    Legacy callers without Android content retain the direct callback route.
    """
    key = event_id(invocation, event)
    result = {"schema": SCHEMA, "event_id": key, "channels": {}}
    modes = {channel: controls.output_mode(channel, env=env) for channel in CHANNELS if channel in channels} if should_emit else {}
    for channel in CHANNELS:
        if channel not in channels:
            result["channels"][channel] = {"state": "not-requested"}
        elif not should_emit:
            result["channels"][channel] = {"state": "semantic-policy-off"}
        elif modes[channel] == "off":
            result["channels"][channel] = {"state": "global-policy-off"}
        else:
            try:
                target = root if root is not None else state_dir(env) / "notifications-v1"
                callback = channels[channel]
                if android and android_text is not None:
                    def send(callback=callback, channel=channel):
                        return android_delivery(invocation, event, channel, callback, mode=modes[channel], **android_text)
                else:
                    send = callback
                result["channels"][channel] = _claim(target, key, channel, send)
            except (OSError, ValueError, TypeError):
                result["channels"][channel] = {"state": "state-unavailable"}
    return result
