from __future__ import annotations

"""User-global controls for Devtool-generated OS notifications and toasts.

This does not disable the Android companion's own independently managed
progress notifications, nor event persistence or application HUD updates.
"""

import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Mapping

from .global_config import global_config_path, load_global_config

_TRUTHY = {"1", "true", "on", "yes", "enabled"}
_FALSEY = {"0", "false", "off", "no", "disabled"}
PACKAGE = "io.github.mikeceead.devtoolhud"
DEBUG_PACKAGE = f"{PACKAGE}.debug"


def _mode(value: object) -> str:
    if isinstance(value, bool):
        return "on" if value else "off"
    text = str(value or "auto").strip().lower()
    if text in _TRUTHY:
        return "on"
    if text in _FALSEY:
        return "off"
    return text if text in {"auto", "on", "off"} else "off"


def output_mode(kind: str, *, env: Mapping[str, str] | None = None) -> str:
    """Resolve off/on/auto; explicit env overrides user-global TOML."""
    if kind not in {"notifications", "toasts"}:
        raise ValueError(f"Unknown OS output kind: {kind}")
    environment = os.environ if env is None else env
    key = "DEVTOOL_NOTIFICATIONS" if kind == "notifications" else "DEVTOOL_TOASTS"
    explicit = str(environment.get(key, "")).strip()
    if explicit:
        return _mode(explicit)
    try:
        config, _ = load_global_config(global_config_path(environment))
        cli = config.get("cli", {})
        notifications = cli.get("notifications", {}) if isinstance(cli, dict) else {}
        value = notifications.get("native_" + kind, "auto") if isinstance(notifications, dict) else "auto"
        return _mode(value)
    except (OSError, ValueError, SystemExit):
        return "off"


def clean_package(value: str) -> str:
    clean = str(value or "").strip()
    return clean if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+", clean) else ""


def package_commands(package: str) -> list[list[str]]:
    """Read-only Android discovery, never invoking su."""
    commands = []
    pm = os.environ.get("DEVTOOL_ANDROID_PM", "").strip() or shutil.which("pm") or ("/system/bin/pm" if Path("/system/bin/pm").exists() else "")
    cmd = shutil.which("cmd") or ("/system/bin/cmd" if Path("/system/bin/cmd").exists() else "")
    if pm:
        commands.append([pm, "path", package])
    if cmd:
        commands.append([cmd, "package", "path", package])
    return commands


def companion_installed() -> bool:
    """Positive, privilege-passive package proof, NOT delivery/readiness proof."""
    configured = clean_package(os.environ.get("DEVTOOL_ANDROID_HUD_PACKAGE", ""))
    candidates = list(dict.fromkeys(filter(None, (configured, DEBUG_PACKAGE, PACKAGE))))
    for package in candidates:
        for command in package_commands(package):
            try:
                result = subprocess.run(command, capture_output=True, text=True, timeout=1.0, check=False)
            except (OSError, subprocess.SubprocessError):
                continue
            if result.returncode == 0 and any(line.startswith("package:") for line in (result.stdout or "").splitlines()):
                return True
    return False


def os_output_enabled(kind: str, *, android: bool, app_detected: bool | None = None) -> bool:
    mode = output_mode(kind)
    if mode == "off":
        return False
    if mode == "on":
        return True
    # Discovery alone cannot establish ownership; event-aware broker handles it.
    return True
