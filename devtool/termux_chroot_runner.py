from __future__ import annotations

import contextlib
import datetime as dt
import errno
import io
import json
import os
import pty
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterable, Mapping

from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from .clipboard import copy_text
from .apply_notifications import ApplyNotification, post_apply_notification
from . import notification_broker as notification_broker
from .execution import build_chroot_exec_argv
from .execution_environments import (
    assert_chroot_path_safe,
    chroot_environment_assignments,
    default_termux_chroot_path_map,
    is_termux_host,
    translate_guest_path,
    translate_host_path,
)
from .models import CommandSpec
from .xdg import cache_dir, state_dir

_PATH_VALUE_FLAGS = {
    "-r", "--repo", "-c", "--config", "--solution", "--project",
    "--machine-file", "--android-sdk-root", "--java-home", "--gradle-command",
    "--gradle-user-home",
    "-o", "--output",
}

_FLAGS_WITH_VALUES = _PATH_VALUE_FLAGS | {
    "--target", "--hud-mode",
    "--theme", "--stdout-payload", "--copy-via", "--commit", "--watch-interval",
    "--matrix", "--matrix-mode", "--format", "--repo-name", "--runner", "--project-type",
    "--build-target", "--run-target", "--target-name", "--solution-target",
    "--delivery-mode", "--artifact-type", "--port", "--poll-interval",
    "--recent-events", "--from-ref", "--to-ref", "-m",
    "--toolchain-profile", "--group",
}

_APPLY_COMMANDS = {"apply-overlay", "ao", "apply-overlays", "aos", "apply-snapshot", "as"}
_BATCH_APPLY_PREFIXES = ("apply-overlay=", "ao=", "apply-overlays=", "aos=", "apply-snapshot=", "as=")
_PATH_SUFFIXES = (
    ".zip", ".tar", ".tar.gz", ".tgz", ".tar.xz", ".txz", ".tar.zst", ".tzst", ".tar.bz2", ".tbz2", ".sln", ".csproj", ".fsproj",
    ".vbproj", ".py", ".toml", ".json", ".md", ".txt", ".log",
)

DESKTOP_HUD_MODES = {"auto", "desktop", "desktop-window", "gtk4-window", "gnome", "gtk", "x11"}
ANDROID_GUI_ALIASES = {"android-gui", "android-overlay", "termux-gui", "termuxgui"}
ANDROID_BRIDGE_ALIASES = {"android-bridge", "termux-bridge", "android-chroot", "termux-chroot", "chroot-bridge", "android-notify", "notification"}
HOST_ONLY_COMMANDS = {
    "hud", "android-hud-bridge", "termux-hud-bridge", "logs", "completion",
    "ai-prompt", "ap", "bundle", "config", "init-config", "termux",
}
AUTO_CHROOT_COMMANDS = {
    "restore", "rs", "build", "b", "test", "t", "lint", "validate", "v", "wine-validate", "wv", "invoke",
    "run", "rn", "package", "pkg", "clean", "cl", "inspect", "info", "apply-overlay", "ao", "apply-overlays", "aos",
    "apply-snapshot", "as", "batch", "commit", "ci", "tag", "status", "st",
    "doctor", "dr", "rollback", "history", "targets", "tg", "detect", "handoff",
}
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
OSC_RE = re.compile(r"\x1b\][^\a]*(?:\a|\x1b\\)")
TEST_FAILED_RE = re.compile(r"tests?:\s*\d+\s+passed,\s*([1-9]\d*)\s+failed", re.I)
TOTALS_ERRORS_RE = re.compile(r"errors\s*=\s*([1-9]\d*)", re.I)


@dataclass(slots=True)
class RunnerConfig:
    chroot_name: str = "androidos"
    linux_user: str = ""
    linux_home: str = ""
    tool: str = "devtool"
    chrootctl: str = "chrootctl"
    # None means use the canonical ENV privilege broker. An explicit string
    # (including "") is retained only as a compatibility override.
    sudo: str | None = None
    translate_paths: bool = True
    host: bool = False
    print_command: bool = False
    cwd: str = ""
    copy_mode: str = ""
    copy_via: str = "auto"
    no_clipboard: bool = False
    path_map: list[tuple[str, str]] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class ChrootIdentity:
    user: str
    home: str
    shell: str


def _split_path_map(raw: str) -> list[tuple[str, str]]:
    from .execution_environments import _split_path_map as shared_split
    return [item.as_tuple() for item in shared_split(raw)]


def default_path_map(env: Mapping[str, str] | None = None) -> list[tuple[str, str]]:
    return [item.as_tuple() for item in default_termux_chroot_path_map(env)]


def _translate_path(value: str, mappings: Iterable[tuple[str, str]], *, cwd: str | None = None) -> str:
    return translate_host_path(value, mappings, cwd=cwd)


def _translate_chroot_path_to_host(value: str, mappings: Iterable[tuple[str, str]]) -> str | None:
    return translate_guest_path(value, mappings)

def _strip_flag_value(argv: list[str], flag: str) -> tuple[list[str], str]:
    stripped: list[str] = []
    last_value = ""
    index = 0
    while index < len(argv):
        token = argv[index]
        if token == flag:
            if index + 1 < len(argv):
                last_value = argv[index + 1]
                index += 2
            else:
                index += 1
            continue
        if token.startswith(flag + "="):
            last_value = token.split("=", 1)[1]
            index += 1
            continue
        stripped.append(token)
        index += 1
    return stripped, last_value


def _find_flag_value(argv: list[str], flags: set[str]) -> str:
    index = 0
    last_value = ""
    while index < len(argv):
        token = argv[index]
        matched = next((flag for flag in flags if token == flag or token.startswith(flag + "=")), "")
        if matched:
            if token == matched and index + 1 < len(argv):
                last_value = argv[index + 1]
                index += 2
                continue
            if token.startswith(matched + "="):
                last_value = token.split("=", 1)[1]
        index += 1
    return last_value


def _copy_label(copy_mode: str) -> str:
    if copy_mode == "json":
        return "JSON run summary"
    if copy_mode == "raw":
        return "Raw command output"
    return "Run summary"


def _clipboard_text_from_machine_payload(payload: dict, copy_mode: str) -> str:
    clipboard = payload.get("clipboard", {}) if isinstance(payload, dict) else {}
    if not isinstance(clipboard, dict):
        return ""
    if copy_mode == "json":
        value = clipboard.get("json")
        return json.dumps(value, indent=2, ensure_ascii=False) if value is not None else ""
    if copy_mode == "raw":
        # Retained only for tests/explicit internals; user-facing --copy uses
        # the concise summary for parity with native Devtool.
        return str(clipboard.get("raw", "") or clipboard.get("summary", "") or "")
    return str(clipboard.get("summary", "") or clipboard.get("raw", "") or "")


def _looks_like_path(value: str) -> bool:
    if not value or value == "-":
        return False
    if value.startswith(("/", "~/", "./", "../")):
        return True
    if any(value.endswith(suffix) for suffix in _PATH_SUFFIXES):
        return True
    return "/" in value


def _consume_value(argv: list[str], index: int) -> tuple[str, str | None, int]:
    token = argv[index]
    if "=" in token and token.startswith("--"):
        flag, value = token.split("=", 1)
        return flag, value, index
    if token in _FLAGS_WITH_VALUES and index + 1 < len(argv):
        return token, argv[index + 1], index + 1
    return token, None, index


def _parse_runner_args(argv: list[str], env: Mapping[str, str]) -> tuple[RunnerConfig, list[str]]:
    config = RunnerConfig(
        chroot_name=env.get("DEVTOOL_TERMUX_CHROOT", "androidos").strip() or "androidos",
        linux_user=env.get("DEVTOOL_TERMUX_CHROOT_USER", "").strip(),
        linux_home=env.get("DEVTOOL_TERMUX_CHROOT_HOME", "").strip(),
        tool=env.get("DEVTOOL_TERMUX_CHROOT_TOOL", "~/.local/bin/devtool").strip() or "~/.local/bin/devtool",
        chrootctl=env.get("DEVTOOL_CHROOTCTL", "chrootctl").strip() or "chrootctl",
        sudo=env.get("DEVTOOL_CHROOT_SUDO") if "DEVTOOL_CHROOT_SUDO" in env else None,
        path_map=default_path_map(env),
    )
    forwarded: list[str] = []
    index = 0
    while index < len(argv):
        token = argv[index]
        def _take_value(default: str = "") -> str:
            nonlocal index
            if "=" in token:
                return token.split("=", 1)[1]
            if index + 1 < len(argv):
                index += 1
                return argv[index]
            return default
        if token == "--runner-chroot" or token.startswith("--runner-chroot="):
            config.chroot_name = _take_value(config.chroot_name).strip() or config.chroot_name
        elif token == "--runner-tool" or token.startswith("--runner-tool="):
            config.tool = _take_value(config.tool).strip() or config.tool
        elif token == "--runner-chrootctl" or token.startswith("--runner-chrootctl="):
            config.chrootctl = _take_value(config.chrootctl).strip() or config.chrootctl
        elif token == "--runner-sudo" or token.startswith("--runner-sudo="):
            config.sudo = _take_value(config.sudo or "")
        elif token == "--runner-map" or token.startswith("--runner-map="):
            config.path_map = _split_path_map(_take_value("")) + config.path_map
        elif token == "--runner-no-path-translate":
            config.translate_paths = False
        elif token == "--runner-print-command":
            config.print_command = True
        elif token == "--host":
            config.host = True
            forwarded.append(token)
        elif token == "--chroot" or token.startswith("--chroot="):
            config.chroot_name = _take_value(config.chroot_name).strip() or config.chroot_name
        elif token in {"-p", "--copy"}:
            config.copy_mode = "summary"
        elif token == "--copy-via" or token.startswith("--copy-via="):
            value = _take_value(config.copy_via).strip() or config.copy_via
            config.copy_via = value
            forwarded.append(token if "=" in token else "--copy-via")
            if "=" not in token:
                forwarded.append(value)
        elif token == "--no-clipboard":
            config.no_clipboard = True
            forwarded.append(token)
        else:
            forwarded.append(token)
        index += 1
    if config.no_clipboard and config.copy_mode:
        raise ValueError("--no-clipboard cannot be combined with --copy.")
    if config.copy_mode:
        forwarded, _ = _strip_flag_value(forwarded, "--copy-via")
    return config, forwarded

def translate_devtool_args(argv: list[str], *, env: Mapping[str, str] | None = None, cwd: str | None = None) -> tuple[RunnerConfig, list[str]]:
    env = env or os.environ
    cwd = cwd or os.getcwd()
    config, forwarded = _parse_runner_args(list(argv), env)
    explicit_repo = _find_flag_value(forwarded, {"-r", "--repo"})
    # When the whole devtool process is delegated into the chroot, start from
    # the requested repository rather than from Termux's current directory.
    # The repository can exist only in the chroot namespace (for example
    # /home/<user>/Code/project), while the Termux host cwd cannot see it.
    start_directory = explicit_repo or cwd
    config.cwd = _translate_path(start_directory, config.path_map, cwd=cwd) if config.translate_paths else start_directory
    if not config.translate_paths:
        return config, forwarded
    translated: list[str] = []
    command = ""
    apply_artifact_seen = False
    index = 0
    while index < len(forwarded):
        token = forwarded[index]
        flag, value, value_index = _consume_value(forwarded, index)
        if value is not None and flag in _PATH_VALUE_FLAGS:
            translated_value = _translate_path(value, config.path_map, cwd=cwd)
            if "=" in token and token.startswith("--"):
                translated.append(f"{flag}={translated_value}")
            else:
                translated.append(token)
                translated.append(translated_value)
            index = value_index + 1
            continue
        if value is not None and value_index != index:
            translated.append(token)
            translated.append(value)
            index = value_index + 1
            continue
        if not command and not token.startswith("-"):
            command = token
            translated.append(token)
            index += 1
            continue
        if command in _APPLY_COMMANDS and not apply_artifact_seen and not token.startswith("-"):
            translated.append(_translate_path(token, config.path_map, cwd=cwd))
            apply_artifact_seen = True
        elif command == "batch" and any(token.startswith(prefix) for prefix in _BATCH_APPLY_PREFIXES):
            prefix, value = token.split("=", 1)
            translated.append(f"{prefix}={_translate_path(value, config.path_map, cwd=cwd)}")
        elif command == "init-config" and _looks_like_path(token):
            translated.append(_translate_path(token, config.path_map, cwd=cwd))
        elif _looks_like_path(token) and token.startswith(("/", "~/", "./", "../")):
            translated.append(_translate_path(token, config.path_map, cwd=cwd))
        else:
            translated.append(token)
        index += 1
    return config, translated


def _quote_shell_token(token: str) -> str:
    if token.startswith("~/") or token.startswith("$HOME/"):
        return token
    if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", token):
        return token
    return shlex.quote(token)


def _shell_join_tool_argv(argv: list[str]) -> str:
    return " ".join(_quote_shell_token(part) for part in argv)


def _chroot_user_switch_probe_timeout(env: Mapping[str, str] | None = None) -> int:
    env = env or os.environ
    raw = str(env.get("DEVTOOL_CHROOT_USER_SWITCH_TIMEOUT", "8") or "8").strip()
    try:
        value = int(raw)
    except ValueError:
        return 8
    return max(1, min(value, 300))


def _identity_switch_command(identity: ChrootIdentity, payload: str) -> str:
    user = identity.user.strip()
    home = identity.home.strip()
    shell_path = identity.shell.strip() or "/bin/sh"
    if not user or not home.startswith("/") or not shell_path.startswith("/"):
        raise ValueError("Chroot executor identity is incomplete")
    user_env = " ".join(
        shlex.quote(item)
        for item in (f"HOME={home}", f"USER={user}", f"LOGNAME={user}")
    )
    if user == "root":
        return "exec env " + user_env + " " + shlex.quote(shell_path) + " -lc " + shlex.quote(payload)

    timeout_seconds = _chroot_user_switch_probe_timeout()
    # Non-interactive user switching can hang in Android chroot environments
    # when PAM/login helpers wait for a password, TTY, or profile hook. Probe
    # candidates through coreutils timeout when available, with a shell-level
    # deadline fallback when timeout is not installed, so the host TUI never
    # looks frozen before the real command starts. The actual exec path remains
    # unwrapped so long builds are not killed by the probe timeout.
    timeout_function = (
        "devtool_user_switch_probe() { "
        "if command -v timeout >/dev/null 2>&1; then "
        "timeout -k 2s " + shlex.quote(str(timeout_seconds)) + "s \"$@\"; "
        "else "
        "\"$@\" & devtool_probe_pid=$!; "
        "devtool_probe_deadline=" + shlex.quote(str(timeout_seconds)) + "; "
        "while kill -0 \"$devtool_probe_pid\" >/dev/null 2>&1; do "
        "if [ \"$devtool_probe_deadline\" -le 0 ]; then "
        "kill \"$devtool_probe_pid\" >/dev/null 2>&1 || true; "
        "sleep 2; "
        "kill -9 \"$devtool_probe_pid\" >/dev/null 2>&1 || true; "
        "wait \"$devtool_probe_pid\" >/dev/null 2>&1 || true; "
        "return 124; "
        "fi; "
        "sleep 1; "
        "devtool_probe_deadline=$((devtool_probe_deadline - 1)); "
        "done; "
        "wait \"$devtool_probe_pid\"; "
        "fi; }; "
    )
    runuser_probe = (
        "command -v runuser >/dev/null 2>&1 && "
        "devtool_user_switch_probe runuser -u " + shlex.quote(user) + " -- "
        + shlex.quote(shell_path) + " -c ':' >/dev/null 2>&1"
    )
    # Keep su options before the user name.  util-linux su treats tokens after
    # USER as arguments for the target shell, so ``su mike -s /bin/zsh -c`` can
    # fail even though ``su -s /bin/zsh mike -c`` succeeds.  This showed up in
    # Android chroot host-UI validation as a false exit 69 user-switch failure.
    sudo_probe = (
        "command -v sudo >/dev/null 2>&1 && "
        "devtool_user_switch_probe sudo -H -u " + shlex.quote(user)
        + " env " + user_env + " " + shlex.quote(shell_path)
        + " -c ':' >/dev/null 2>&1"
    )
    su_plain_probe = (
        "command -v su >/dev/null 2>&1 && "
        "devtool_user_switch_probe su -s " + shlex.quote(shell_path)
        + " " + shlex.quote(user) + " -c ':' >/dev/null 2>&1"
    )
    su_login_probe = (
        "command -v su >/dev/null 2>&1 && "
        "devtool_user_switch_probe su -l -s " + shlex.quote(shell_path)
        + " " + shlex.quote(user) + " -c ':' >/dev/null 2>&1"
    )
    runuser_exec = (
        "exec runuser -u " + shlex.quote(user) + " -- env " + user_env + " "
        + shlex.quote(shell_path) + " -lc " + shlex.quote(payload)
    )
    sudo_exec = (
        "exec sudo -H -u " + shlex.quote(user) + " env " + user_env + " "
        + shlex.quote(shell_path) + " -lc " + shlex.quote(payload)
    )
    su_plain_exec = (
        "exec su -s " + shlex.quote(shell_path) + " " + shlex.quote(user)
        + " -c " + shlex.quote(payload)
    )
    su_login_exec = (
        "exec su -l -s " + shlex.quote(shell_path) + " " + shlex.quote(user)
        + " -c " + shlex.quote(payload)
    )
    failure = (
        "printf '%s\\n' "
        + shlex.quote(
            f"Unable to switch chroot execution to requested user {user}; "
            f"runuser/sudo/su probes failed or timed out after {timeout_seconds}s"
        )
        + " >&2; exit 69"
    )
    return (
        timeout_function
        + "if " + runuser_probe + "; then " + runuser_exec
        + "; elif " + sudo_probe + "; then " + sudo_exec
        + "; elif " + su_plain_probe + "; then " + su_plain_exec
        + "; elif " + su_login_probe + "; then " + su_login_exec
        + "; else " + failure + "; fi"
    )


def build_inner_command(
    config: RunnerConfig,
    forwarded: list[str],
    *,
    identity: ChrootIdentity | None = None,
) -> str:
    from .federation_transport import require_federation_remote_attestation_environment
    require_federation_remote_attestation_environment()
    devtool_argv = [config.tool, *forwarded]
    env_prefix = [
        "env",
        "DEVTOOL_EXECUTION_CONTEXT=chroot",
        "DEVTOOL_INSIDE_TERMUX_CHROOT=1",
        f"DEVTOOL_CHROOT_CONTEXT={config.chroot_name}",
    ]
    run_id = os.environ.get("DEVTOOL_RUN_ID", "").strip()
    if run_id:
        env_prefix.append(f"DEVTOOL_RUN_ID={run_id}")
    # Whole-process federation delegation must carry the same lineage and
    # repository-attestation contract as command-mode delegation.  These keys
    # contain identifiers/digests only; secrets remain governed by the normal
    # environment boundary.
    for key, value in sorted(os.environ.items()):
        if key.startswith("DEVTOOL_FEDERATION_") and str(value).strip():
            env_prefix.append(f"{key}={value}")
    payload = "cd " + shlex.quote(config.cwd or "/") + " && exec " + _shell_join_tool_argv([*env_prefix, *devtool_argv])
    if identity is None:
        raise ValueError("Chroot executor identity must be resolved before full-process delegation")
    return _identity_switch_command(identity, payload)


def build_runner_command(config: RunnerConfig, forwarded: list[str]) -> list[str]:
    identity_env = dict(os.environ)
    identity_env["DEVTOOL_CHROOTCTL"] = config.chrootctl
    if config.sudo is None:
        identity_env.pop("DEVTOOL_CHROOT_SUDO", None)
    else:
        identity_env["DEVTOOL_CHROOT_SUDO"] = config.sudo
    if config.linux_user:
        identity_env["DEVTOOL_TERMUX_CHROOT_USER"] = config.linux_user
    if config.linux_home:
        identity_env["DEVTOOL_TERMUX_CHROOT_HOME"] = config.linux_home
    identity = resolve_chroot_identity(config.chroot_name, config.path_map, env=identity_env)
    return build_chroot_exec_argv(
        build_inner_command(config, forwarded, identity=identity),
        config.chroot_name,
        env=identity_env,
    )





def _is_termux_host_env(env: Mapping[str, str] | None = None) -> bool:
    return is_termux_host(env or os.environ)


def _truthy_env(name: str, default: str = "0", *, env: Mapping[str, str] | None = None) -> bool:
    env = env or os.environ
    return env.get(name, default).strip().lower() not in {"", "0", "false", "no", "off"}


def _falsey_env(name: str, default: str = "1", *, env: Mapping[str, str] | None = None) -> bool:
    env = env or os.environ
    return env.get(name, default).strip().lower() in {"", "0", "false", "no", "off"}


def chrootctl_available(env: Mapping[str, str] | None = None) -> bool:
    env = env or os.environ
    chrootctl = env.get("DEVTOOL_CHROOTCTL", "chrootctl").strip() or "chrootctl"
    if os.path.sep in chrootctl:
        return Path(chrootctl).exists()
    return shutil.which(chrootctl) is not None


def repo_path_from_argv(argv: list[str], *, cwd: str | None = None) -> str:
    """Return the repository path requested by the command, if any."""
    value = _find_flag_value(list(argv), {"-r", "--repo"}).strip()
    if not value:
        return ""
    expanded = os.path.expanduser(value)
    if not os.path.isabs(expanded):
        expanded = os.path.abspath(os.path.join(cwd or os.getcwd(), expanded))
    return expanded


def chroot_directory_exists(path: str, chroot_name: str, *, env: Mapping[str, str] | None = None) -> bool:
    """Check a directory in the chroot namespace without relying on host visibility."""
    if not path or not chroot_name.strip():
        return False
    env_map = dict(os.environ)
    if env is not None:
        env_map.update({str(k): str(v) for k, v in env.items()})
    try:
        command = "test -d " + shlex.quote(path)
        completed = subprocess.run(
            build_chroot_exec_argv(command, chroot_name, env=env_map),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=8,
            check=False,
            env=env_map,
        )
        return completed.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _mapped_chroot_home(
    mappings: Iterable[tuple[str, str]],
    *,
    env: Mapping[str, str],
) -> str:
    host_home = os.path.expanduser(str(env.get("HOME", "") or "")).rstrip("/")
    if not host_home:
        return ""
    for host, guest in mappings:
        if os.path.expanduser(str(host)).rstrip("/") == host_home:
            value = str(guest).rstrip("/") or "/"
            return value if value.startswith("/") else ""
    return ""


def resolve_chroot_identity(
    chroot_name: str,
    mappings: Iterable[tuple[str, str]],
    *,
    env: Mapping[str, str] | None = None,
) -> ChrootIdentity:
    """Prove the requested Linux user/home inside the selected chroot.

    A Termux username or a guessed ``/home/termux`` path is not a Linux chroot
    identity.  Resolve the user/home pair from explicit configuration or from
    the host-home mapping that was verified by ``repair_termux_home_mapping``,
    then confirm it against the guest's passwd database.  Failure is fatal so
    execution can never silently continue as root.
    """

    env = env or os.environ
    requested_user = str(env.get("DEVTOOL_TERMUX_CHROOT_USER", "") or "").strip()
    requested_home = str(env.get("DEVTOOL_TERMUX_CHROOT_HOME", "") or "").strip()
    if requested_home and not requested_home.startswith("/"):
        raise ValueError("DEVTOOL_TERMUX_CHROOT_HOME must be absolute")
    if not requested_home:
        requested_home = _mapped_chroot_home(mappings, env=env)
    if not requested_user and not requested_home:
        raise ValueError(
            "Chroot user/home identity is unknown; configure DEVTOOL_TERMUX_CHROOT_USER/HOME "
            "or use a repository path that Devtool can map and verify inside the chroot"
        )

    predicate = (
        "-v u=" + shlex.quote(requested_user) + " '$1==u {print $1 \"\\t\" $6 \"\\t\" $7; exit}'"
        if requested_user
        else "-v h=" + shlex.quote(requested_home) + " '$6==h {print $1 \"\\t\" $6 \"\\t\" $7; exit}'"
    )
    command = (
        "line=$(awk -F: " + predicate + " /etc/passwd 2>/dev/null); "
        "[ -n \"$line\" ] || { printf '%s\\n' 'requested chroot identity is absent from /etc/passwd' >&2; exit 69; }; "
        "printf '%s\\n' \"$line\""
    )
    env_map = dict(os.environ)
    env_map.update({str(k): str(v) for k, v in env.items()})
    try:
        completed = subprocess.run(
            build_chroot_exec_argv(command, chroot_name, env=env_map),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=8,
            check=False,
            env=env_map,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"Unable to query chroot user/home identity: {exc}") from exc
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip() or f"exit {completed.returncode}"
        raise ValueError(f"Unable to prove requested chroot identity: {detail}")
    fields = completed.stdout.strip().split("\t")
    if len(fields) != 3:
        raise ValueError("Unable to prove requested chroot identity: malformed passwd response")
    user, home, shell_path = (field.strip() for field in fields)
    if requested_user and user != requested_user:
        raise ValueError(f"Requested chroot user {requested_user!r} resolved as {user!r}")
    if requested_home and home != requested_home:
        raise ValueError(f"Requested chroot home {requested_home!r} belongs to {home!r}")
    if not user or not home.startswith("/"):
        raise ValueError("Unable to prove requested chroot identity: incomplete passwd entry")
    if not shell_path.startswith("/"):
        shell_path = "/bin/sh"
    return ChrootIdentity(user=user, home=home, shell=shell_path)


def discover_chroot_home_for_termux_path(
    host_path: str,
    chroot_name: str,
    *,
    env: Mapping[str, str] | None = None,
) -> str:
    """Find the chroot home containing the same path relative to Termux HOME."""
    env = env or os.environ
    termux_home = os.path.expanduser(str(env.get("HOME", "") or "")).rstrip("/")
    expanded = os.path.abspath(os.path.expanduser(host_path))
    if not termux_home or not (expanded == termux_home or expanded.startswith(termux_home + "/")):
        return ""
    suffix = expanded[len(termux_home):].lstrip("/")
    candidate_expr = '"$base"' if not suffix else '"$base"/' + shlex.quote(suffix)
    command = (
        'for base in /home/* /root; do '
        '[ -d "$base" ] || continue; '
        f'candidate={candidate_expr}; '
        '[ -d "$candidate" ] || continue; '
        "printf '%s\\n' \"$base\"; "
        'done'
    )
    try:
        completed = subprocess.run(
            build_chroot_exec_argv(command, chroot_name, env=dict(os.environ, **{str(k): str(v) for k, v in env.items()})),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=8,
            check=False,
            env=dict(os.environ, **{str(k): str(v) for k, v in env.items()}),
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if completed.returncode != 0:
        return ""
    candidates = [line.strip() for line in completed.stdout.splitlines() if line.strip()]
    # Multiple users containing the same Termux-relative checkout is ambiguous;
    # do not silently pick the first /home entry and run as the wrong user.
    return candidates[0] if len(candidates) == 1 else ""


def repair_termux_home_mapping(
    mappings: Iterable[tuple[str, str]],
    *,
    host_path: str,
    chroot_name: str,
    env: Mapping[str, str] | None = None,
) -> list[tuple[str, str]]:
    """Repair a guessed /home/termux mapping when the repo lives elsewhere."""
    env = env or os.environ
    current = list(mappings)
    translated = _translate_path(host_path, current, cwd=os.getcwd())
    if chroot_directory_exists(translated, chroot_name, env=env):
        return current
    discovered_home = discover_chroot_home_for_termux_path(host_path, chroot_name, env=env)
    termux_home = os.path.expanduser(str(env.get("HOME", "") or "")).rstrip("/")
    if not discovered_home or not termux_home:
        return current
    repaired = [(host, target) for host, target in current if host.rstrip("/") != termux_home]
    repaired.insert(0, (termux_home, discovered_home.rstrip("/")))
    return repaired


def should_delegate_full_for_chroot_only_repo(
    argv: list[str],
    *,
    chroot_name: str,
    env: Mapping[str, str] | None = None,
    cwd: str | None = None,
) -> bool:
    """Return True when the repo is invisible to Termux but exists in the chroot."""
    env = env or os.environ
    host_repo = repo_path_from_argv(argv, cwd=cwd)
    if not host_repo or Path(host_repo).is_dir():
        return False
    try:
        config, forwarded = translate_devtool_args(argv, env=env, cwd=cwd or os.getcwd())
    except ValueError:
        return False
    chroot_repo = _find_flag_value(forwarded, {"-r", "--repo"}).strip() or config.cwd
    return chroot_directory_exists(chroot_repo, chroot_name, env=env)


def should_auto_chroot(argv: list[str], *, command: str | None = None, env: Mapping[str, str] | None = None) -> bool:
    env = env or os.environ
    if _falsey_env("DEVTOOL_AUTO_CHROOT", "1", env=env):
        return False
    if env.get("DEVTOOL_AUTO_CHROOT_ACTIVE") == "1" or env.get("DEVTOOL_INSIDE_TERMUX_CHROOT") == "1":
        return False
    if not _is_termux_host_env(env):
        return False
    if "--no-auto-chroot" in argv or "--host" in argv:
        return False
    if "--chroot" in argv or any(token.startswith("--chroot=") for token in argv):
        return False
    cmd = (command or "").strip()
    if not cmd:
        for token in argv:
            if token == "--":
                break
            if token.startswith("--") and "=" in token:
                continue
            if token.startswith("-"):
                continue
            cmd = token
            break
    if cmd in HOST_ONLY_COMMANDS:
        return False
    if AUTO_CHROOT_COMMANDS and cmd and cmd not in AUTO_CHROOT_COMMANDS:
        return False
    return chrootctl_available(env)


def normalize_hud_mode_for_chroot(mode: str | None) -> str:
    if not mode:
        return "android-bridge"
    normalized = mode.strip().lower()
    if normalized in DESKTOP_HUD_MODES or normalized in ANDROID_GUI_ALIASES or normalized in ANDROID_BRIDGE_ALIASES:
        return "android-bridge"
    return mode


def normalize_hud_mode_for_termux_host(mode: str | None) -> str:
    """Map desktop/chroot HUD names to the Devtool Android app bridge."""
    if not mode:
        return "android-bridge"
    normalized = mode.strip().lower()
    if normalized in DESKTOP_HUD_MODES or normalized in ANDROID_GUI_ALIASES or normalized in ANDROID_BRIDGE_ALIASES:
        return "android-bridge"
    return mode


_CHROOT_PATH_LIST_ENV_KEYS = {
    "PATH",
    "LD_LIBRARY_PATH",
    "LIBRARY_PATH",
    "CPATH",
    "C_INCLUDE_PATH",
    "CPLUS_INCLUDE_PATH",
    "PKG_CONFIG_PATH",
    "PYTHONPATH",
    "CLASSPATH",
}
_CHROOT_DROP_TERMUX_PATH_KEYS = {
    "PREFIX",
    "JAVA_HOME",
    "ANDROID_HOME",
    "ANDROID_SDK_ROOT",
    "GRADLE_HOME",
    "VIRTUAL_ENV",
    "PYTHONHOME",
    "TMPDIR",
}
_TERMUX_PREFIX_BIN = "/data/data/com.termux/files/usr/bin/"


def _replace_mapped_path_substrings(text: str, mappings: Iterable[tuple[str, str]]) -> str:
    result = str(text)
    for host, guest in sorted(((str(h).rstrip("/"), str(g).rstrip("/") or "/") for h, g in mappings if str(h).strip()), key=lambda item: len(item[0]), reverse=True):
        start = 0
        pieces: list[str] = []
        while True:
            index = result.find(host, start)
            if index < 0:
                pieces.append(result[start:])
                break
            before = result[index - 1] if index > 0 else ""
            after_index = index + len(host)
            after = result[after_index] if after_index < len(result) else ""
            if (before and before not in {":", "=", " ", "'", '"', "("}) or (after and after not in {"/", ":", " ", "'", '"', ")", ""}):
                pieces.append(result[start:after_index])
                start = after_index
                continue
            pieces.append(result[start:index])
            pieces.append(guest)
            start = after_index
        result = "".join(pieces)
    return result


def _translate_env_value_for_chroot(
    key: str,
    value: str,
    *,
    mappings: Iterable[tuple[str, str]],
    cwd: str | None = None,
) -> str:
    """Translate host paths embedded in an environment value for chroot use.

    Build policies are resolved before the execution backend is selected. On a
    Termux host this means cache variables can initially contain
    ``/data/data/com.termux/...`` even though the command will run inside the
    chroot. Command argv paths were already translated; environment paths need
    the same treatment.
    """

    text = str(value)
    if not text:
        return text

    if key in _CHROOT_PATH_LIST_ENV_KEYS:
        parts: list[str] = []
        for part in text.split(os.pathsep):
            if part.startswith("/data/data/com.termux/files/usr"):
                # The chroot supplies its own toolchain PATH and libraries.
                continue
            if part.startswith(("/", "~/")):
                parts.append(_translate_path(part, mappings, cwd=cwd))
            else:
                parts.append(part)
        return os.pathsep.join(parts)

    if key in _CHROOT_DROP_TERMUX_PATH_KEYS and text.startswith("/data/data/com.termux/"):
        return ""

    translated = _replace_mapped_path_substrings(text, mappings)
    if translated.startswith(("/", "~/")):
        translated = _translate_path(translated, mappings, cwd=cwd)
    if key == "DEVTOOL_BUILD_CACHE_ROOT":
        translated = translated.replace(
            "/devtool/build/native-termux/",
            "/devtool/build/chroot/",
        )
    return translated


def translate_environment_for_chroot(
    values: Mapping[str, str],
    *,
    mappings: Iterable[tuple[str, str]],
    cwd: str | None = None,
) -> tuple[dict[str, str], tuple[str, ...]]:
    """Return chroot-safe environment values and names that changed."""

    translated: dict[str, str] = {}
    changed: list[str] = []
    for raw_key, raw_value in values.items():
        key = str(raw_key)
        value = str(raw_value)
        updated = _translate_env_value_for_chroot(
            key,
            value,
            mappings=mappings,
            cwd=cwd,
        )
        if key == "DEVTOOL_BUILD_ENVIRONMENT" and updated == "native-termux":
            updated = "chroot"
        translated[key] = updated
        if updated != value:
            changed.append(key)
    return translated, tuple(sorted(changed))


def _translate_token_for_chroot(
    token: str,
    *,
    mappings: Iterable[tuple[str, str]],
    cwd: str | None,
    executable: bool = False,
) -> str:
    text = str(token)
    if text.startswith(_TERMUX_PREFIX_BIN):
        # A Termux executable path cannot be mounted into the Ubuntu chroot.
        # Resolve tools from the guest PATH. Python is deliberately normalized
        # to python3 because the guest need not provide the host minor version.
        name = Path(text).name
        if re.fullmatch(r"python(?:3(?:\.\d+)?)?", name):
            return "python3"
        return name
    translated = _replace_mapped_path_substrings(text, mappings)
    if _looks_like_path(translated) and translated.startswith(("/", "~/")):
        translated = _translate_path(translated, mappings, cwd=cwd)
    return translated


def _chroot_provider_session(run_id: str, secret_guest_path: str) -> str:
    stem = Path(str(secret_guest_path or "chroot-secret")).name
    return f"termux-chroot:{run_id or 'run'}:{stem}"


def _register_chroot_secret_resource(
    repo_root: str | Path,
    *,
    chroot_name: str,
    secret_guest_path: str,
    run_id: str,
    session: str,
) -> str:
    from .cleanup_lifecycle import CleanupScope, GeneratedOutputDescriptor
    from .provider_resource_registry import register_provider_resources

    descriptor = GeneratedOutputDescriptor.create(
        Path(secret_guest_path),
        owner="DIST",
        provider="termux-host-chroot",
        category="provider-secret-staging",
        producer_id=run_id or session or "termux-host-chroot",
        lifecycle="transient",
        rebuild_cost="low",
        scope=CleanupScope.REMOTE,
        destination=f"termux-chroot:{chroot_name}",
        provenance={
            "run_id": run_id,
            "session": session,
            "chroot": chroot_name,
            "provider": "termux-host-chroot",
            "authority": "RUN/LIFE",
            "normal_ingress": "termux-host-chroot",
        },
        managed=True,
        published=False,
    )
    register_provider_resources(repo_root, (descriptor,))
    return descriptor.resource_id


def _release_chroot_secret_command(repo_root: str | Path, *, run_id: str, session: str) -> list[str]:
    code = (
        "from devtool.provider_resource_registry import release_provider_resources;"
        f"release_provider_resources({str(Path(repo_root).expanduser().resolve(strict=False))!r}, "
        f"run_id={str(run_id or '')!r}, session={str(session or '')!r}, "
        "reason='termux chroot sensitive env cleanup completed')"
    )
    return [sys.executable or "python3", "-c", code]


def translate_argv_paths_for_chroot(argv: list[str], *, mappings: Iterable[tuple[str, str]], cwd: str | None = None) -> list[str]:
    """Translate host paths and reject any native-Termux residue."""
    mapping_items = list(mappings)
    translated: list[str] = []
    index = 0
    while index < len(argv):
        token = argv[index]
        flag, value, value_index = _consume_value(argv, index)
        if value is not None and flag in _PATH_VALUE_FLAGS:
            translated_value = _translate_token_for_chroot(value, mappings=mapping_items, cwd=cwd)
            if "=" in token and token.startswith("--"):
                translated.append(f"{flag}={translated_value}")
            else:
                translated.append(token)
                translated.append(translated_value)
            index = value_index + 1
            continue
        if value is not None and value_index != index:
            translated.append(_translate_token_for_chroot(token, mappings=mapping_items, cwd=cwd, executable=(index == 0)))
            translated.append(_translate_token_for_chroot(value, mappings=mapping_items, cwd=cwd))
            index = value_index + 1
            continue
        translated.append(_translate_token_for_chroot(token, mappings=mapping_items, cwd=cwd, executable=(index == 0)))
        index += 1
    assert_chroot_path_safe(translated, context="chroot command")
    return translated


def wrap_specs_for_termux_host_chroot(
    specs: list[CommandSpec],
    chroot_name: str,
    *,
    repo_root: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    path_map: Iterable[tuple[str, str]] | None = None,
    dry_run: bool = False,
) -> list[CommandSpec]:
    """Wrap command phases for chroot while keeping devtool itself on Termux.

    This is the toolchain/backend mode: the outer devtool keeps Rich UI,
    native Android app HUD bridge, clipboard, artifact matching, and command summaries on the
    Android host.  Only each external command phase is run through:

        chrootctl exec -- zsh -lc 'cd <translated cwd> && <command>'

    It is intentionally separate from build_inner_command/run_auto_chroot,
    which still delegates the whole devtool process for fallback/legacy cases.
    """
    env = env or os.environ
    mappings = list(path_map or default_path_map(env))
    host_repo = Path(repo_root).expanduser() if repo_root is not None else None
    remote_repo_root = _translate_path(str(host_repo.resolve()), mappings, cwd=os.getcwd()) if host_repo is not None else ""
    identity = resolve_chroot_identity(chroot_name, mappings, env=env)
    wrapped: list[CommandSpec] = []
    for spec in specs:
        host_cwd = str(spec.cwd or host_repo or os.getcwd())
        chroot_cwd = _translate_path(host_cwd, mappings, cwd=os.getcwd())
        argv = translate_argv_paths_for_chroot(list(spec.argv), mappings=mappings, cwd=host_cwd)
        assignment_values = list(chroot_environment_assignments(chroot_name))
        translated_env, translated_env_keys = translate_environment_for_chroot(
            spec.env,
            mappings=mappings,
            cwd=host_cwd,
        )
        from .ssh_resilience import split_sensitive_env
        public_env, sensitive_env = split_sensitive_env(translated_env)
        translated_env = public_env
        # Structured Gradle events are authenticated to the active Devtool run.
        # sudo/chrootctl may sanitize the host environment, so carry the run ID
        # inside the explicit ``env`` assignment list instead of relying on
        # inheritance. Without this, the host tracker rejects every graph event
        # and falls back to an unknown ``N/?`` total.
        shared_run_id = str(env.get("DEVTOOL_RUN_ID", "") or "").strip()
        if shared_run_id:
            translated_env.setdefault("DEVTOOL_RUN_ID", shared_run_id)
            if "DEVTOOL_RUN_ID" not in translated_env_keys:
                translated_env_keys = (*translated_env_keys, "DEVTOOL_RUN_ID")
        assert_chroot_path_safe(
            [chroot_cwd, *argv, *translated_env.values()],
            context=f"{spec.name} chroot plan",
        )
        for key, value in sorted(translated_env.items()):
            if value == "" and key in _CHROOT_DROP_TERMUX_PATH_KEYS:
                continue
            if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", str(key)):
                assignment_values.append(f"{key}={value}")
        base_chroot_path = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
        chroot_path_prefix = str(
            env.get("DEVTOOL_CHROOT_PATH_PREFIX", "/home/linuxbrew/.linuxbrew/bin") or ""
        ).strip().strip(":")
        chroot_path = (
            f"{chroot_path_prefix}:{base_chroot_path}"
            if chroot_path_prefix
            else base_chroot_path
        )
        assignment_values.extend([
            f"HOME={identity.home}",
            f"USER={identity.user}",
            f"LOGNAME={identity.user}",
            f"PATH={chroot_path}",
        ])
        assignments = " ".join(shlex.quote(item) for item in assignment_values)
        metadata = dict(spec.metadata)
        from .federation_transport import attach_federation_transport_metadata, build_federation_attestation_shell
        federation_remote_root = remote_repo_root or chroot_cwd
        metadata = attach_federation_transport_metadata(
            metadata,
            local_root=str(host_repo.resolve()) if host_repo is not None else host_cwd,
            execution_environment="termux-host-chroot",
            remote_root=federation_remote_root,
            path_mapping="chroot-path-map",
        )
        attestation_probe = build_federation_attestation_shell(metadata, remote_root=federation_remote_root)
        secret_guest_path = ""
        chroot_provider_session = ""
        chroot_provider_resource_id = ""
        if sensitive_env:
            secret_guest_path = f"{identity.home.rstrip('/')}/.devtool-secret-{uuid.uuid4().hex[:12]}.sh"
            chroot_provider_session = _chroot_provider_session(shared_run_id or str(os.getpid()), secret_guest_path)
            secret_payload = "\n".join(
                f"export {key}={shlex.quote(str(value))}" for key, value in sorted(sensitive_env.items())
            ) + "\n"
            stage_payload = (
                "umask 077; cat > " + shlex.quote(secret_guest_path)
                + "; chmod 600 " + shlex.quote(secret_guest_path)
            )
            stage_command = _identity_switch_command(identity, stage_payload)
            if not dry_run:
                completed = subprocess.run(
                    build_chroot_exec_argv(stage_command, chroot_name, env=dict(env)),
                    input=secret_payload,
                    text=True,
                    capture_output=True,
                    check=False,
                    env=dict(env),
                )
                if completed.returncode != 0:
                    detail = (completed.stderr or completed.stdout or "").strip()
                    raise ValueError(
                        f"Chroot sensitive environment staging failed with exit {completed.returncode}: {detail or 'no diagnostic output'}"
                    )
                metadata["chroot_sensitive_env_keys"] = sorted(sensitive_env)
                metadata["chroot_sensitive_env_staged"] = True
                if host_repo is not None:
                    chroot_provider_resource_id = _register_chroot_secret_resource(
                        host_repo,
                        chroot_name=chroot_name,
                        secret_guest_path=secret_guest_path,
                        run_id=shared_run_id or str(os.getpid()),
                        session=chroot_provider_session,
                    )
                    metadata["chroot_provider_resource_registry"] = "LIFE"
                    metadata["chroot_provider_resource_id"] = chroot_provider_resource_id
                    metadata["chroot_provider_session"] = chroot_provider_session
            else:
                metadata["chroot_sensitive_env_keys"] = sorted(sensitive_env)
                metadata["chroot_sensitive_env_staged"] = False
                metadata["chroot_sensitive_env_dry_run"] = True
                metadata["chroot_provider_resource_registry"] = "dry-run"
                metadata["chroot_provider_session"] = chroot_provider_session

        secret_assignments = " ".join(
            f'{key}="${{{key}-}}"' for key in sorted(sensitive_env)
            if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", str(key))
        )
        payload = "cd " + shlex.quote(chroot_cwd or "/") + " && "
        if attestation_probe:
            payload += attestation_probe + " && "
        if secret_guest_path:
            payload += ". " + shlex.quote(secret_guest_path) + " && rm -f -- " + shlex.quote(secret_guest_path) + " && "
        payload += "exec env -i " + assignments
        if secret_assignments:
            payload += " " + secret_assignments
        payload += " " + shlex.join(argv)
        command = _identity_switch_command(identity, payload)
        metadata["execution_mode"] = "termux-host-chroot"
        metadata["chroot"] = chroot_name
        metadata["chroot_runner"] = "termux-host-toolchain"
        metadata["chroot_cwd"] = chroot_cwd
        metadata["chroot_linux_user"] = identity.user
        metadata["chroot_linux_home"] = identity.home
        if translated_env_keys:
            metadata["chroot_translated_env"] = list(translated_env_keys)
        if bool(metadata.get("android_signing_backend_secret_pending")):
            from .android.signing import SIGNING_ENV_KEYS
            signing_keys = sorted(key for key in sensitive_env if key in SIGNING_ENV_KEYS)
            if not dry_run and not signing_keys:
                raise ValueError(
                    "Android signing required protected chroot secret staging, but no signing secret reached the backend"
                )
            if not dry_run:
                metadata["android_signing_backend_secret_pending"] = False
                metadata["android_signing_backend_secret_staged"] = True
            metadata["android_signing_secret_transport_backend"] = "termux-host-chroot"
            metadata["android_signing_secret_keys"] = signing_keys
        # Execute the translated command in the chroot, but plan/render dotnet
        # progress from the original host-side command. This lets the parser
        # inspect the real solution/project path and estimate project totals.
        metadata.setdefault("progress_argv", list(spec.argv))
        metadata.setdefault("progress_cwd", host_cwd)
        exec_argv = build_chroot_exec_argv(command, chroot_name, env=dict(env))
        if secret_guest_path:
            cleanup_payload = _identity_switch_command(identity, "rm -f -- " + shlex.quote(secret_guest_path))
            cleanup_argv = build_chroot_exec_argv(cleanup_payload, chroot_name, env=dict(env))
            release_argv = (
                _release_chroot_secret_command(host_repo, run_id=shared_run_id or str(os.getpid()), session=chroot_provider_session)
                if host_repo is not None and chroot_provider_resource_id else []
            )
            release_script = ""
            if release_argv:
                release_script = (
                    "; rel_rc=0; " + shlex.join(release_argv) + " >/dev/null 2>&1 || rel_rc=$?; "
                    'if [ "$rc" -eq 0 ] && [ "$rel_rc" -ne 0 ]; then exit "$rel_rc"; fi'
                )
            local_script = (
                shlex.join(exec_argv) + '; rc=$?; '
                + shlex.join(cleanup_argv) + ' >/dev/null 2>&1 || true'
                + release_script
                + '; exit "$rc"'
            )
            exec_argv = ["sh", "-lc", local_script]
        wrapped.append(replace(spec, argv=exec_argv, cwd=None, env={}, metadata=metadata))
    return wrapped


def _strip_ansi(text: str) -> str:
    text = ANSI_RE.sub("", text)
    text = OSC_RE.sub("", text)
    return re.sub(r"\r$", "", text, flags=re.MULTILINE)


def _now() -> str:
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _stamp() -> str:
    return dt.datetime.now().strftime("%Y%m%d-%H%M%S")


def _append_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("ab") as handle:
        handle.write(data)
        handle.flush()


def _append_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", errors="replace") as handle:
        handle.write(text)
        handle.flush()


def _width(default: int = 78) -> int:
    try:
        return max(53, shutil.get_terminal_size((default, 24)).columns)
    except Exception:
        return default


def _rule(label: str = "", ch: str = "─") -> str:
    width = _width()
    if not label:
        return ch * width
    text = f" {label} "
    left = max(0, (width - len(text)) // 2)
    right = max(0, width - len(text) - left)
    return ch * left + text + ch * right


def _echo_log(path: Path, text: str = "") -> None:
    print(text, flush=True)
    _append_text(path, text + "\n")


def _render_to_log(renderable: Any) -> str:
    stream = io.StringIO()
    console = Console(file=stream, force_terminal=False, color_system=None, width=_width())
    console.print(renderable)
    return _strip_ansi(stream.getvalue()).rstrip()


def _print_rich(renderable: Any, raw_logfile: Path) -> None:
    Console().print(renderable)
    rendered = _render_to_log(renderable)
    if rendered:
        _append_text(raw_logfile, rendered + "\n")


def _compact_command(argv: list[str]) -> str:
    # Human-facing summary: avoid dumping the full nested shell unless the user asks.
    if not argv:
        return ""
    try:
        if "zsh" in argv and "-lc" in argv:
            idx = argv.index("-lc")
            return argv[idx + 1] if idx + 1 < len(argv) else shlex.join(argv)
    except Exception:
        pass
    return shlex.join(argv)


def _make_start_panel(config: RunnerConfig, meta: Mapping[str, str], raw_logfile: Path, plain_logfile: Path, cmd: list[str], *, env: Mapping[str, str]) -> Panel:
    mode = meta.get("hud_mode") or ("disabled" if meta.get("hud_requested") != "1" else "android-bridge")
    if meta.get("hud_requested") != "1":
        mode = "disabled"
    elif meta.get("hud_mode_adapted") == "1":
        mode = f"{mode} [dim](adapted from desktop)[/dim]"
    table = Table.grid(padding=(0, 2))
    table.add_column(style="bold cyan", no_wrap=True)
    table.add_column(style="white")
    table.add_row("Chroot", config.chroot_name)
    table.add_row("Repo", config.cwd or "/")
    table.add_row("Tool", config.tool)
    table.add_row("HUD", mode)
    table.add_row("Logs", f"{plain_logfile}")
    if _truthy_env("DEVTOOL_TERMUX_CHROOT_VERBOSE", "0", env=env) or config.print_command:
        table.add_row("Command", _compact_command(cmd))
    title = Text("Android chroot", style="bold green")
    subtitle = Text(f"started { _now() }", style="dim")
    return Panel(table, title=title, subtitle=subtitle, border_style="green")


def _make_end_panel(rc: int, analysis: Mapping[str, int | str], raw_logfile: Path, plain_logfile: Path, *, copied: bool | None = None) -> Panel:
    has_parsed_failure = bool(analysis.get("errors", 0) or analysis.get("failed_tests", 0))
    ok = rc == 0 and not has_parsed_failure
    status = "Complete" if ok else "Failed"
    style = "green" if ok else "red"
    table = Table.grid(padding=(0, 2))
    table.add_column(style="bold cyan", no_wrap=True)
    table.add_column(style="white")
    table.add_row("Status", f"[{style}]{status}[/{style}]")
    table.add_row("Exit code", str(rc))
    if analysis.get("reason"):
        table.add_row("Reason", str(analysis["reason"]))
    if copied is not None:
        table.add_row("Clipboard", "copied" if copied else "skipped")
    table.add_row("Log", str(plain_logfile))
    title = Text("Android chroot", style=f"bold {style}")
    subtitle = Text(f"ended { _now() }", style="dim")
    return Panel(table, title=title, subtitle=subtitle, border_style=style)


def _make_live_rule(raw_logfile: Path) -> None:
    rule_text = Text("live chroot output", style="bold cyan")
    _print_rich(rule_text, raw_logfile)


def _plain_log_path_for(raw_logfile: Path) -> Path:
    name = raw_logfile.name
    if name.endswith(".ansi.log"):
        return raw_logfile.with_name(name[:-len(".ansi.log")] + ".log")
    return raw_logfile.with_suffix(".log")


def _adapt_forwarded_for_chroot(forwarded: list[str]) -> tuple[list[str], dict[str, str]]:
    args = list(forwarded)
    out: list[str] = []
    meta = {"hud_requested": "0", "hud_disabled": "0", "hud_mode": "", "hud_mode_adapted": "0", "needs_android_bridge": "0"}
    has_copy_via = False
    has_no_clipboard = "--no-clipboard" in args
    has_auto_hud = False
    has_no_hud = False
    has_hud_mode = False
    i = 0
    while i < len(args):
        token = args[i]
        if token == "--auto-hud":
            has_auto_hud = True
            meta["hud_requested"] = "1"
            out.append(token)
        elif token == "--no-hud":
            has_no_hud = True
            meta["hud_disabled"] = "1"
            out.append(token)
        elif token == "--hud-mode":
            has_hud_mode = True
            meta["hud_requested"] = "1"
            out.append(token)
            i += 1
            original = args[i] if i < len(args) else ""
            adapted = normalize_hud_mode_for_chroot(original)
            meta["hud_mode"] = adapted
            if adapted == "android-bridge":
                meta["needs_android_bridge"] = "1"
            if adapted != original:
                meta["hud_mode_adapted"] = "1"
            out.append(adapted)
        elif token.startswith("--hud-mode="):
            has_hud_mode = True
            meta["hud_requested"] = "1"
            original = token.split("=", 1)[1]
            adapted = normalize_hud_mode_for_chroot(original)
            meta["hud_mode"] = adapted
            if adapted == "android-bridge":
                meta["needs_android_bridge"] = "1"
            if adapted != original:
                meta["hud_mode_adapted"] = "1"
            out.append(f"--hud-mode={adapted}")
        elif token == "--copy-via":
            has_copy_via = True
            out.append(token)
            i += 1
            if i < len(args):
                out.append(args[i])
        elif token.startswith("--copy-via="):
            has_copy_via = True
            out.append(token)
        else:
            out.append(token)
        i += 1
    if not has_copy_via:
        out = _insert_global_flags_before_command(out, ["--copy-via", "termux"])
    if not has_no_clipboard:
        out = _insert_global_flags_before_command(out, ["--no-clipboard"])
    if has_no_hud:
        meta["hud_requested"] = "0"
    elif meta["hud_requested"] == "1" or has_auto_hud:
        if not has_auto_hud:
            out = _insert_global_flags_before_command(out, ["--auto-hud"])
        if not has_hud_mode:
            out = _insert_global_flags_before_command(out, ["--hud-mode", "android-bridge"])
            meta["hud_mode"] = "android-bridge"
            meta["needs_android_bridge"] = "1"
    else:
        out = _insert_global_flags_before_command(out, ["--no-hud"])
    return out, meta


def _apply_command_from_argv(argv: list[str]) -> tuple[str, str]:
    index = 0
    while index < len(argv):
        token = argv[index]
        if token == "--":
            break
        if token.startswith("--") and "=" in token:
            index += 1
            continue
        if token in _FLAGS_WITH_VALUES:
            index += 2
            continue
        if token.startswith("-"):
            index += 1
            continue
        command = token
        if command == "apply" and index + 1 < len(argv):
            subcommand = argv[index + 1]
            mapped = {
                "overlay": "apply-overlay",
                "overlays": "apply-overlays",
                "snapshot": "apply-snapshot",
            }.get(subcommand, "")
            if mapped:
                artifact = argv[index + 2] if index + 2 < len(argv) else ""
                return mapped, artifact
        if command in _APPLY_COMMANDS:
            artifact = argv[index + 1] if index + 1 < len(argv) else ""
            return command, artifact
        return "", ""
    return "", ""


def _apply_notification_enabled_for_argv(argv: list[str], env: Mapping[str, str]) -> bool:
    if env.get("DEVTOOL_APPLY_NOTIFICATION", "1").strip().lower() in {"0", "false", "no", "off"}:
        return False
    return "--no-apply-notification" not in argv


def _post_chroot_apply_notification(argv: list[str], rc: int, plain: str, env: Mapping[str, str], *, invocation_id: str = "") -> dict | None:
    if not _apply_notification_enabled_for_argv(argv, env):
        return
    command, artifact = _apply_command_from_argv(argv)
    if not command:
        return
    label = "snapshot" if command in {"apply-snapshot", "as"} else ("overlay bundle" if command in {"apply-overlays", "aos"} else "overlay")
    artifact_name = Path(artifact).name if artifact else label
    lower = plain.lower()
    rolled_back = "rolled back" in lower or "rollback" in lower and rc != 0
    validation_paused = "validation paused" in lower or "validation session paused" in lower
    if rolled_back:
        title = f"Devtool {label} rolled back"
        status = "Rolled back"
    elif validation_paused:
        title = f"Devtool {label} validation paused"
        status = "Validation paused"
    elif rc == 0:
        title = f"Devtool {label} applied"
        status = "Applied"
    else:
        title = f"Devtool {label} failed"
        status = "Failed"
    body = f"{artifact_name} · exit {rc}"
    # Preserve the parent-owned notification route; the guest is muted once.
    event = "failed" if rc != 0 or rolled_back else "warning" if validation_paused else "success"
    level, enabled, bell = notification_broker.user_event_policy(event, status=event, env=env)
    try:
        return post_apply_notification(ApplyNotification(title=title, body=body, toast=f"{status}: {artifact_name}",
                                       level=level, should_emit=enabled, bell=bell, invocation_id=invocation_id), env=env, android=True)
    except (Exception, SystemExit):
        return {"schema": notification_broker.SCHEMA, "state": "notification-unavailable"}


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _start_android_hud_bridge(raw_logfile: Path, state_dir: Path) -> None:
    if _falsey_env("DEVTOOL_ANDROID_HUD_AUTOSTART", "1"):
        _echo_log(raw_logfile, "HUD bridge: autostart disabled")
        return
    state_dir.mkdir(parents=True, exist_ok=True)
    pidfile = state_dir / "devtool-android-hud-bridge.pid"
    logfile = state_dir / "devtool-android-hud-bridge.log"
    if pidfile.exists():
        try:
            pid = int(pidfile.read_text(encoding="utf-8", errors="replace").strip())
            if pid > 0 and _pid_alive(pid):
                _echo_log(raw_logfile, f"HUD bridge: already running (pid {pid})")
                _echo_log(raw_logfile, f"HUD bridge log: {logfile}")
                return
        except Exception:
            pass
    argv = [sys.executable, "-m", "devtool", "android-hud-bridge", "--state-dir", str(state_dir)]
    env = os.environ.copy()
    env["DEVTOOL_AUTO_CHROOT"] = "0"
    env["DEVTOOL_AUTO_CHROOT_ACTIVE"] = "0"
    try:
        handle = logfile.open("ab")
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=handle, stderr=subprocess.STDOUT, start_new_session=True, env=env)
        pidfile.write_text(str(proc.pid), encoding="utf-8")
        _echo_log(raw_logfile, f"HUD bridge: started Android app forwarder (pid {proc.pid})")
        _echo_log(raw_logfile, f"HUD bridge log: {logfile}")
    except Exception as exc:
        _echo_log(raw_logfile, f"HUD bridge: could not start ({exc})")


def _inactivity_hint_seconds(env: Mapping[str, str]) -> int:
    raw = str(env.get("DEVTOOL_TERMUX_CHROOT_STALL_HINT_SECONDS", "30") or "30").strip()
    try:
        value = int(raw)
    except ValueError:
        return 30
    return max(0, min(value, 3600))


def _emit_chroot_inactivity_hint(raw_logfile: Path, *, pid: int, idle_seconds: int) -> None:
    message = (
        f"\n[devtool] Chroot command is still running after {idle_seconds}s with no output "
        f"(pid {pid}). Log: {raw_logfile}. Use -v or DEVTOOL_TERMUX_CHROOT_VERBOSE=1 "
        "to print the planned executor command.\n"
    )
    data = message.encode("utf-8", errors="replace")
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()
    _append_bytes(raw_logfile, data)


def _run_live_pty(argv: list[str], raw_logfile: Path, env: dict[str, str]) -> int:
    master_fd = None
    slave_fd = None
    proc: subprocess.Popen[bytes] | None = None
    hint_after = _inactivity_hint_seconds(env)
    last_output = time.monotonic()
    last_hint = last_output
    try:
        master_fd, slave_fd = pty.openpty()
        proc = subprocess.Popen(argv, stdin=slave_fd, stdout=slave_fd, stderr=slave_fd, env=env, close_fds=True, start_new_session=True)
        os.close(slave_fd)
        slave_fd = None
        stdin_fd = sys.stdin.fileno() if hasattr(sys.stdin, "fileno") and sys.stdin.isatty() else None
        while True:
            if proc.poll() is not None:
                while True:
                    try:
                        ready, _, _ = select.select([master_fd], [], [], 0)
                        if not ready:
                            break
                        data = os.read(master_fd, 8192)
                        if not data:
                            break
                        sys.stdout.buffer.write(data)
                        sys.stdout.buffer.flush()
                        _append_bytes(raw_logfile, data)
                    except OSError as exc:
                        if exc.errno == errno.EIO:
                            break
                        raise
                return int(proc.returncode or 0)
            try:
                watched = [master_fd] + ([stdin_fd] if stdin_fd is not None else [])
                ready, _, _ = select.select(watched, [], [], 0.2)
                if master_fd in ready:
                    data = os.read(master_fd, 8192)
                    if data:
                        sys.stdout.buffer.write(data)
                        sys.stdout.buffer.flush()
                        _append_bytes(raw_logfile, data)
                        last_output = time.monotonic()
                if stdin_fd is not None and stdin_fd in ready:
                    data = os.read(stdin_fd, 8192)
                    if data:
                        os.write(master_fd, data)
                elif hint_after:
                    now = time.monotonic()
                    if now - last_output >= hint_after and now - last_hint >= hint_after:
                        _emit_chroot_inactivity_hint(raw_logfile, pid=proc.pid, idle_seconds=int(now - last_output))
                        last_hint = now
            except OSError as exc:
                if exc.errno == errno.EIO:
                    proc.wait(timeout=2)
                    return int(proc.returncode or 0)
                raise
    except KeyboardInterrupt:
        if proc and proc.poll() is None:
            with contextlib.suppress(Exception):
                os.killpg(proc.pid, signal.SIGINT)
            try:
                proc.wait(timeout=8)
                return 130
            except subprocess.TimeoutExpired:
                with contextlib.suppress(Exception):
                    os.killpg(proc.pid, signal.SIGKILL)
                return 130
        return 130
    finally:
        for fd in (slave_fd, master_fd):
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)


def _analyze_plain_log(text: str) -> dict[str, int | str]:
    errors = 0
    failed_tests = 0
    reason = ""
    for match in TOTALS_ERRORS_RE.finditer(text):
        value = int(match.group(1))
        errors = max(errors, value)
    for match in TEST_FAILED_RE.finditer(text):
        value = int(match.group(1))
        failed_tests = max(failed_tests, value)
    if errors:
        reason = f"parsed errors={errors}"
    if failed_tests:
        reason = (reason + "; " if reason else "") + f"parsed failed tests={failed_tests}"
    return {"errors": errors, "failed_tests": failed_tests, "reason": reason}


def run_auto_chroot(argv: list[str], *, env: Mapping[str, str] | None = None, cwd: str | None = None) -> int:
    env = dict(env or os.environ)
    cwd = cwd or os.getcwd()
    if not _is_termux_host_env(env):
        print("devtool android chroot: chroot delegation is allowed only from native Termux", file=sys.stderr)
        return 2
    try:
        config, forwarded = translate_devtool_args(argv, env=env, cwd=cwd)
    except ValueError as exc:
        print(f"devtool android chroot: {exc}", file=sys.stderr)
        return 2
    adapted_forwarded, meta = _adapt_forwarded_for_chroot(forwarded)
    forwarded, machine_path, cleanup_machine_path = prepare_host_clipboard_run(config, adapted_forwarded)
    cmd = build_runner_command(config, forwarded)

    log_root = Path(env.get("DEVTOOL_TERMUX_CHROOT_LOG_DIR", str(cache_dir() / "termux-chroot-runner"))).expanduser()
    log_root.mkdir(parents=True, exist_ok=True)
    invocation_id = uuid.uuid4().hex
    raw_logfile = log_root / f"devtool-chroot-{_stamp()}-{invocation_id[:12]}.ansi.log"
    plain_logfile = _plain_log_path_for(raw_logfile)

    _print_rich(_make_start_panel(config, meta, raw_logfile, plain_logfile, cmd, env=env), raw_logfile)

    child_env = env.copy()
    child_env["PYTHONUNBUFFERED"] = "1"
    child_env["PYTHONIOENCODING"] = "utf-8"
    child_env["DEVTOOL_AUTO_CHROOT_ACTIVE"] = "1"
    child_env["DEVTOOL_AUTO_CHROOT"] = "0"
    child_env["DEVTOOL_CHROOT_CONTEXT"] = config.chroot_name
    if _apply_command_from_argv(forwarded)[0] and _apply_notification_enabled_for_argv(forwarded, env):
        child_env["DEVTOOL_APPLY_NOTIFICATION"] = "0"
    if meta.get("needs_android_bridge") == "1" and meta.get("hud_disabled") != "1":
        bridge_dir = child_env.get("DEVTOOL_HUD_BRIDGE_DIR", "").strip()
        if not bridge_dir:
            identity = resolve_chroot_identity(config.chroot_name, config.path_map, env=child_env)
            bridge_dir = str(Path(identity.home) / ".local" / "state" / "devtool-android-hud")
        child_env["DEVTOOL_HUD_BRIDGE_DIR"] = bridge_dir
        child_env.setdefault("DEVTOOL_HUD_SINGLETON", "kill")
        host_bridge_dir = Path(env.get("DEVTOOL_ANDROID_HUD_STATE_DIR", str(state_dir().parent / "devtool-android-hud"))).expanduser()
        _start_android_hud_bridge(raw_logfile, host_bridge_dir)

    _make_live_rule(raw_logfile)
    rc = _run_live_pty(cmd, raw_logfile, child_env)
    try:
        plain = _strip_ansi(raw_logfile.read_text(encoding="utf-8", errors="replace"))
        plain_logfile.write_text(plain, encoding="utf-8")
    except Exception:
        plain = ""
    analysis = _analyze_plain_log(plain)
    if rc == 0 and _truthy_env("DEVTOOL_FAIL_ON_PARSED_ERRORS", "1") and (analysis.get("errors", 0) or analysis.get("failed_tests", 0)):
        rc = 1
    notification_result = _post_chroot_apply_notification(forwarded, rc, plain, env, invocation_id=invocation_id)
    if notification_result is not None:
        try:
            with plain_logfile.open("a", encoding="utf-8") as stream:
                stream.write("\nDevtool notification: " + json.dumps(notification_result, sort_keys=True) + "\n")
        except OSError:
            pass
    copied: bool | None = None
    if config.copy_mode:
        # Failed runs often do not produce the machine summary. Avoid noisy JSON
        # tracebacks; the failure reason and logs are already shown below.
        copied = copy_from_machine_file(machine_path, config.copy_mode, config.copy_via, quiet_missing=(rc != 0))
    _print_rich(_make_end_panel(rc, analysis, raw_logfile, plain_logfile, copied=copied), raw_logfile)
    if cleanup_machine_path and machine_path is not None:
        with contextlib.suppress(OSError):
            machine_path.unlink()
    return int(rc)

def _insert_global_flags_before_command(argv: list[str], flags: list[str]) -> list[str]:
    """Insert devtool global flags before the subcommand.

    argparse only accepts --machine-file / --no-clipboard before commands like
    apply-overlay, so host-copy runner flags must not be appended at the end.
    """
    index = 0
    while index < len(argv):
        token = argv[index]
        if token == "--":
            break
        if token.startswith("--") and "=" in token:
            index += 1
            continue
        if token in _FLAGS_WITH_VALUES:
            index += 2
            continue
        if token.startswith("-"):
            index += 1
            continue
        break
    return [*argv[:index], *flags, *argv[index:]]

def prepare_host_clipboard_run(config: RunnerConfig, forwarded: list[str]) -> tuple[list[str], Path | None, bool]:
    """Augment forwarded args so host runner can copy after chroot execution.

    The chrooted devtool writes its machine envelope to a host-readable file.
    The Termux-side runner reads that file and performs the clipboard write on
    the host, which avoids relying on clipboard binaries/sockets inside chroot.
    """
    if not config.copy_mode:
        return forwarded, None, False

    machine_path = _find_flag_value(forwarded, {"--machine-file"})
    cleanup = False
    host_machine_path: Path | None = None
    chroot_machine_path = ""
    if machine_path:
        chroot_machine_path = machine_path
        translated_back = _translate_chroot_path_to_host(machine_path, config.path_map) if config.translate_paths else machine_path
        host_machine_path = Path(translated_back).expanduser() if translated_back else None
    else:
        host_root = Path(os.environ.get("DEVTOOL_TERMUX_CHROOT_RUNNER_STATE", str(cache_dir() / "termux-chroot-runner"))).expanduser()
        host_root.mkdir(parents=True, exist_ok=True)
        handle = tempfile.NamedTemporaryFile(prefix="machine-", suffix=".json", dir=host_root, delete=False)
        handle.close()
        host_machine_path = Path(handle.name)
        chroot_machine_path = _translate_path(str(host_machine_path), config.path_map, cwd=os.getcwd()) if config.translate_paths else str(host_machine_path)
        cleanup = True
        forwarded = _insert_global_flags_before_command(forwarded, ["--machine-file", chroot_machine_path])

    if "--no-clipboard" not in forwarded:
        forwarded = _insert_global_flags_before_command(forwarded, ["--no-clipboard"])
    return forwarded, host_machine_path, cleanup


def copy_from_machine_file(path: Path | None, copy_mode: str, copy_via: str = "auto", *, quiet_missing: bool = False) -> bool:
    if path is None:
        if not quiet_missing:
            print("Clipboard: skipped because the machine summary path is not host-readable.", file=sys.stderr)
        return False
    try:
        raw = path.read_text(encoding="utf-8")
        if not raw.strip():
            raise ValueError("machine summary was empty")
        payload = json.loads(raw)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        if not quiet_missing:
            print(f"Clipboard: skipped because devtool did not write a readable machine summary ({exc}).", file=sys.stderr)
        return False
    text = _clipboard_text_from_machine_payload(payload, copy_mode)
    result = copy_text(text) if copy_via == "auto" else copy_text(text, preferred=copy_via)
    label = _copy_label(copy_mode)
    if result.success:
        print(f"{label} copied to clipboard via {result.backend}.")
        return True
    print(result.reason or "Clipboard copy failed.", file=sys.stderr)
    return False


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        config, forwarded = translate_devtool_args(argv)
    except ValueError as exc:
        print(f"devtool-termux-chroot: {exc}", file=sys.stderr)
        return 2
    if config.host:
        cmd = [config.tool, *forwarded]
        if config.print_command:
            print(shlex.join(cmd))
            return 0
        return subprocess.run(cmd).returncode

    machine_path: Path | None = None
    cleanup_machine_path = False
    forwarded, machine_path, cleanup_machine_path = prepare_host_clipboard_run(config, forwarded)
    cmd = build_runner_command(config, forwarded)
    if config.print_command:
        print(shlex.join(cmd))
        return 0
    try:
        completed = subprocess.run(cmd)
        if config.copy_mode:
            copy_from_machine_file(machine_path, config.copy_mode, config.copy_via)
        return completed.returncode
    finally:
        if cleanup_machine_path and machine_path is not None:
            try:
                machine_path.unlink()
            except OSError:
                pass

if __name__ == "__main__":
    raise SystemExit(main())
