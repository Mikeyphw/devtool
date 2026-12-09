"""Shared semantic alert policy, independent of presentation packages."""
from __future__ import annotations
from typing import Any, Mapping

DEFAULT_NOTIFICATION_POLICY: dict[str, bool] = {
    "started": False,
    "phase_changes": False,
    "success": True,
    "warnings": True,
    "failures": True,
    "requires_action": True,
    "bell_on_failure": True,
    "bell_on_requires_action": False,
}

def normalize_notification_policy(value: Mapping[str, Any] | None) -> dict[str, bool]:
    result = dict(DEFAULT_NOTIFICATION_POLICY)
    for key, raw in (value or {}).items():
        name = str(key or "").strip().lower().replace("-", "_")
        if name not in DEFAULT_NOTIFICATION_POLICY:
            raise ValueError(f"Unknown notification policy: {key}")
        if isinstance(raw, bool):
            result[name] = raw
            continue
        text = str(raw or "").strip().lower()
        if text in {"1", "true", "yes", "on"}:
            result[name] = True
        elif text in {"0", "false", "no", "off"}:
            result[name] = False
        else:
            raise ValueError(f"Invalid notification boolean for {key}: {raw!r}")
    return result


def _classification(event: str, status: str, severity: str, requires_action: bool) -> tuple[str, str]:
    e = event.lower().replace("-", "_")
    s = status.lower().replace("-", "_")
    sev = severity.lower()
    if sev == "error" or s in {"failed", "cancelled", "interrupted", "rollback_failed"} or e in {"failed", "rollback_failed"}:
        return "critical", "failures"
    if requires_action:
        return "important", "requires_action"
    if sev == "warning" or s == "warning" or e in {"warning", "warnings"}:
        return "important", "warnings"
    if s in {"ok", "success", "succeeded", "complete", "completed"} or e in {"success", "completed", "finished"}:
        return "success", "success"
    if e in {"started", "operation_started"}:
        return "info", "started"
    if e in {"phase_changed", "phase_started", "progress"}:
        return "passive", "phase_changes"
    return "info", "started"
