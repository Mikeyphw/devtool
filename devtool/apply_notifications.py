from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from . import notification_broker as broker

from .models import OperationResult, ProjectConfig


@dataclass(slots=True)
class ApplyNotification:
    title: str
    body: str
    toast: str
    level: str = "success"
    should_emit: bool = True
    bell: bool = False
    invocation_id: str = ""
    event: str = "apply-completion"


def _falsey(value: str) -> bool:
    return value.strip().lower() in {"0", "false", "no", "off"}


def apply_notifications_enabled(args: Any) -> bool:
    if _falsey(os.environ.get("DEVTOOL_APPLY_NOTIFICATION", "1")):
        return False
    return not bool(getattr(args, "no_apply_notification", False))


def _command_label(command: str) -> str:
    if command in {"apply-snapshot", "as"}:
        return "snapshot"
    if command in {"apply-overlays", "aos"}:
        return "overlay bundle"
    return "overlay"


def _artifact_names(args: Any, results: list[OperationResult]) -> str:
    paths: list[str] = []
    for result in results:
        metadata = result.metadata or {}
        for key in ("artifact", "artifact_path", "overlay_artifact"):
            value = str(metadata.get(key) or "").strip()
            if value:
                paths.append(value)
    raw = getattr(args, "artifact", "")
    if isinstance(raw, (list, tuple)):
        paths.extend(str(item) for item in raw)
    elif raw:
        paths.append(str(raw))
    names = []
    for value in paths:
        name = Path(value).name or value
        if name and name not in names:
            names.append(name)
    if not names:
        return ""
    if len(names) == 1:
        return names[0]
    return f"{len(names)} artifacts"


def _commit_hash(results: list[OperationResult]) -> str:
    for result in reversed(results):
        if result.name not in {"git-commit", "commit"}:
            continue
        metadata = result.metadata or {}
        for key in ("commit", "commit_hash", "git_commit", "sha"):
            value = str(metadata.get(key) or "").strip()
            if 7 <= len(value) <= 40:
                return value[:12]
    return ""


def build_apply_notification(
    args: Any,
    config: ProjectConfig | None,
    results: list[OperationResult],
    totals: dict[str, int],
) -> ApplyNotification:
    command = str(getattr(args, "command", "") or "")
    label = _command_label(command)
    failed = max(int(totals.get("failed", 0) or 0), int(totals.get("errors", 0) or 0), sum(r.returncode != 0 for r in results))
    warnings = int(totals.get("warnings", 0) or 0)
    rolled_back = any(
        result.name == "apply-rollback"
        and result.returncode == 0
        and result.failure_kind != "stale_apply_rolled_back"
        for result in results
    )
    paused_result = next((
        result for result in reversed(results)
        if result.name == "validation-paused" or result.metadata.get("validation_complete") is False
    ), None)
    if rolled_back:
        title = f"Devtool {label} rolled back"
        status = "Rolled back"
    elif paused_result is not None:
        title = f"Devtool {label} validation paused"
        status = "Validation paused"
    elif failed:
        title = f"Devtool {label} failed"
        status = "Failed"
    else:
        title = f"Devtool {label} applied"
        status = "Applied"

    bits: list[str] = []
    repo = config.repo_root.name if config is not None else ""
    if repo:
        bits.append(repo)
    artifact = _artifact_names(args, results)
    if artifact:
        bits.append(artifact)
    commit = _commit_hash(results)
    if commit:
        bits.append(f"commit {commit}")
    if paused_result is not None and not rolled_back:
        metadata = paused_result.metadata or {}
        completed = int(metadata.get("completed_phases", 0) or 0)
        total = int(metadata.get("phase_total", 0) or 0)
        next_phase = str(metadata.get("next_phase") or "").strip()
        if total:
            bits.append(f"phase {completed}/{total}")
        if next_phase:
            bits.append(f"next {next_phase}")
    elif failed and not rolled_back:
        bits.append(f"{failed} failed step{'s' if failed != 1 else ''}")
    elif warnings:
        bits.append(f"{warnings} warning{'s' if warnings != 1 else ''}")
    seconds = sum(max(0.0, float(result.duration_seconds or 0.0)) for result in results)
    bits.append(f"{seconds:.1f}s")

    body = " · ".join(bits) if bits else status
    toast = f"{status}: {artifact or label}"
    level = "critical" if failed or rolled_back else "important" if warnings or paused_result is not None else "success"
    return ApplyNotification(title=title, body=body, toast=toast, level=level)


def notify_apply_finished(
    args: Any,
    config: ProjectConfig | None,
    results: list[OperationResult],
    totals: dict[str, int],
) -> dict | None:
    if not apply_notifications_enabled(args):
        return None
    try:
        return _notify_apply_finished(args, config, results, totals)
    except (Exception, SystemExit):
        # Notification preference/backend failure is never an apply failure.
        return {"schema": broker.SCHEMA, "state": "notification-unavailable"}


def _notify_apply_finished(args, config, results, totals) -> dict:
    notification = build_apply_notification(args, config, results, totals)
    from .ui_core.notifications import notification_for_event
    from .ui_core.preferences import resolve_ui_preferences, resolve_user_ui_preferences
    preferences = resolve_ui_preferences(config.ui_config, surface="android" if _prefer_android_side() else "desktop") if config is not None else resolve_user_ui_preferences(surface="android" if _prefer_android_side() else "desktop")
    event = "failed" if notification.level == "critical" else "warning" if notification.level == "important" else "success"
    semantic = notification_for_event(
        event,
        status="failed" if event == "failed" else "warning" if event == "warning" else "ok",
        severity="error" if event == "failed" else "warning" if event == "warning" else "",
        title=notification.title,
        body=notification.body,
        requires_action=bool(event == "failed" and any(result.name == "validation-paused" for result in results)),
        policy=preferences.notification_policy,
        actions=("logs.open", "operation.retry") if event == "failed" else ("logs.open",),
        notification_id=f"apply:{_artifact_names(args, results) or _command_label(str(getattr(args, 'command', '') or ''))}",
    )
    notification.level = semantic.level
    notification.should_emit = semantic.should_emit
    notification.bell = semantic.bell
    # The native CLI owns a registered RUN and optionally a verified parent
    # correlation. Never use an ambient DEVTOOL_RUN_ID as durable identity.
    invocation = getattr(args, "_devtool_run_id", None)
    notification.invocation_id = broker.identity(invocation)
    return post_apply_notification(notification)


def _bell(notification: ApplyNotification) -> None:
    if notification.bell and sys.stderr.isatty():
        try:
            sys.stderr.write("\a")
            sys.stderr.flush()
        except OSError:
            pass


def _outcome(value, backend: str) -> broker.Outcome:
    if isinstance(value, broker.Outcome):
        return value
    # Compatibility with existing callers/mocks of the older bool helpers.
    return broker.Outcome("submitted" if value is True else "failed", backend)


def post_apply_notification(notification: ApplyNotification, *, env: Mapping[str, str] | None = None, android: bool | None = None) -> dict:
    notification.invocation_id = broker.identity(notification.invocation_id)
    android = _prefer_android_side() if android is None else android

    def notify():
        _bell(notification)
        if android:
            return _outcome(_post_termux_notification(notification), "termux-notification")
        return _outcome(_post_desktop(notification), "notify-send")

    channels = {"notifications": notify}
    if android:
        channels["toasts"] = lambda: _outcome(_post_termux_toast(notification.toast), "termux-toast")
    return broker.dispatch(notification.invocation_id, notification.event, android=android,
                           channels=channels, should_emit=notification.should_emit,
                           android_text={"title": notification.title, "body": notification.body, "text": notification.toast}, env=env)


def _prefer_android_side() -> bool:
    prefix = os.environ.get("PREFIX", "")
    if os.environ.get("TERMUX_VERSION") or "/com.termux/" in prefix or prefix.startswith("/data/data/com.termux/"):
        return True
    if os.environ.get("ANDROID_ROOT") and os.environ.get("ANDROID_DATA"):
        return True
    if os.environ.get("DEVTOOL_AUTO_CHROOT_ACTIVE") or os.environ.get("DEVTOOL_INSIDE_TERMUX_CHROOT"):
        return True
    if os.environ.get("DEVTOOL_HUD_BRIDGE_DIR"):
        return True
    termux_home = os.environ.get("DEVTOOL_TERMUX_HOME", "").strip()
    return bool(termux_home and Path(termux_home).expanduser().exists())


def _post_desktop(notification: ApplyNotification) -> broker.Outcome:
    return broker.run_helper([
        "notify-send",
        "--app-name=devtool",
        f"--urgency={'critical' if notification.level == 'critical' else 'normal'}",
        "--expire-time=5000",
        "--hint=string:x-canonical-private-synchronous:devtool-apply",
        "--", notification.title, notification.body,
    ], backend="notify-send")


def _post_termux_notification(notification: ApplyNotification) -> broker.Outcome:
    if shutil.which("termux-notification") is None:
        return broker.Outcome("unavailable", "termux-notification")
    return broker.run_helper([
        "termux-notification", "--id", broker.notification_tag(notification.invocation_id, notification.event),
        "--title", notification.title, "--content", notification.body,
    ], backend="termux-notification")


def _post_termux_toast(text: str) -> broker.Outcome:
    if shutil.which("termux-toast") is None:
        return broker.Outcome("unavailable", "termux-toast")
    return broker.run_helper(["termux-toast", "-s", text], backend="termux-toast")
