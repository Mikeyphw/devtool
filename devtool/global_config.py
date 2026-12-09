"""Shared lightweight user-global configuration boundary (also used by Launcher)."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import tomllib
from typing import Any, Mapping

GLOBAL_CONFIG_NAME = "config.toml"
GLOBAL_SAFE_TOP_LEVEL_SECTIONS = {
    "cli", "environment", "termux_chroot", "termux", "proot", "android", "gradle", "dotnet", "terminal",
    "bootstrap", "chroots", "features", "ui", "ssh", "privilege", "trust",
}
GLOBAL_REPO_SCOPED_SECTIONS = {
    "project", "workspace", "targets", "jobs", "tasks", "artifacts", "python", "node", "rust",
    "go", "maven", "cmake", "meson", "make", "test_profiles", "test_selection", "variants", "wrapper", "federation",
}

@dataclass(frozen=True, slots=True)
class LoadedConfigDocument:
    """Canonical parsed TOML boundary with source provenance.

    Domain-specific loaders may project tables out of ``data`` but must not
    reparse the source.  ``digest`` binds the projection to the exact document
    bytes that crossed the authority boundary.
    """

    scope: str
    source: Path
    data: dict[str, Any]
    digest: str


def _load_toml_document(path: Path, *, scope: str, required: bool = False) -> LoadedConfigDocument:
    if not path.is_file():
        if required:
            raise SystemExit(f"{scope.title()} config does not exist: {path}")
        return LoadedConfigDocument(scope=scope, source=path, data={}, digest=hashlib.sha256(b"").hexdigest())
    try:
        raw = path.read_bytes()
        parsed = tomllib.loads(raw.decode("utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise SystemExit(f"Invalid TOML in {scope} config {path}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise SystemExit(f"Invalid {scope} config {path}: expected a TOML document")
    return LoadedConfigDocument(scope=scope, source=path, data=dict(parsed), digest=hashlib.sha256(raw).hexdigest())


def _validate_global_top_level_namespaces(data: dict[str, Any], *, source: Path) -> None:
    # Known repository-scoped sections are deliberately accepted at the parse
    # boundary for backward compatibility, but downstream global-default
    # projection ignores them (and the config doctor reports them).  Unknown
    # namespaces still fail closed here so no subsystem can privately adopt one.
    known = GLOBAL_SAFE_TOP_LEVEL_SECTIONS | GLOBAL_REPO_SCOPED_SECTIONS
    unknown = sorted(
        str(key) for key in data
        if str(key) not in known and not str(key).startswith("x-")
    )
    if unknown:
        raise SystemExit(
            f"Invalid global config {source}: unknown top-level section(s): {', '.join(unknown)}. "
            "Third-party extensions must use an x-* namespace."
        )


def global_config_path(env: Mapping[str, str] | None = None) -> Path:
    environment = os.environ if env is None else env
    raw = environment.get("DEVTOOL_GLOBAL_CONFIG", "").strip()
    if raw:
        return Path(raw).expanduser()
    xdg = environment.get("XDG_CONFIG_HOME", "").strip()
    candidate = Path(xdg).expanduser() if xdg else None
    root = candidate.resolve(strict=False) if candidate is not None and candidate.is_absolute() else Path.home() / ".config"
    return root / "devtool" / GLOBAL_CONFIG_NAME


def load_global_config(path: str | Path | None = None) -> tuple[dict[str, Any], Path]:
    config_path = Path(path).expanduser() if path is not None else global_config_path()
    document = _load_toml_document(config_path, scope="global", required=False)
    _validate_global_top_level_namespaces(document.data, source=config_path)
    return dict(document.data), config_path
