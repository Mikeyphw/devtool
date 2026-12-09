"""UX-RICH01: fail-closed, versioned *runtime* compatibility only.

Immutable package target HEAD/tree/blobs and payload are never relaxed.
Runtime Git origin, current HEAD/tree, committed module/schema blobs, current
worktree bytes and launcher ABI are re-attested.  Exact build-time runtime
pins remain recorded for provenance, not silently replaced.
"""
from __future__ import annotations

from .native_refusal import ClassifiedRefusal

import ast
from pathlib import Path
import re
from typing import Any, Mapping

SEMVER = re.compile(r'(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\Z')


class IncompatibleLauncherRuntime(ClassifiedRefusal, ValueError):
    pass


def parse_version(raw: Any) -> tuple[int, int, int]:
    if not isinstance(raw, str) or len(raw) > 32:
        raise IncompatibleLauncherRuntime('Launcher version must be an explicit three-component version', code='RUNTIME_LAUNCHER_VERSION_MUST_BE_AN_EXPLICIT_THREE_COMPONENT_VERSION')
    match = SEMVER.fullmatch(raw)
    if match is None:
        raise IncompatibleLauncherRuntime('Launcher version is missing or malformed', code='RUNTIME_LAUNCHER_VERSION_IS_MISSING_OR_MALFORMED')
    return tuple(int(x) for x in match.groups())


def version_compatible(actual: Any, minimum: Any, major: Any) -> bool:
    """Allow >= minimum within one *exact* major; never accept major+1."""
    a, m = parse_version(actual), parse_version(minimum)
    if type(major) is not int or major < 1 or major != m[0]:
        raise IncompatibleLauncherRuntime('Invalid immutable major-version compatibility bound', code='RUNTIME_INVALID_IMMUTABLE_MAJOR_VERSION_COMPATIBILITY_BOUND')
    return a[0] == major and a >= m


def require_version(actual: Any, requirement: Mapping[str, Any]) -> tuple[int,int,int]:
    if not isinstance(requirement, Mapping) or set(requirement) != {'minimum', 'major'}:
        raise IncompatibleLauncherRuntime('Missing or unknown immutable launcher compatibility contract', code='RUNTIME_MISSING_OR_UNKNOWN_IMMUTABLE_LAUNCHER_COMPATIBILITY_CONTRACT')
    if not version_compatible(actual, requirement['minimum'], requirement['major']):
        raise IncompatibleLauncherRuntime(
            'DEVTOOL_LAUNCHER_INCOMPATIBLE expected >= '+str(requirement['minimum'])+
            ' within major '+str(requirement['major'])+'.x, actual='+str(actual)+
            '; no module imported or native operation attempted', code='RUNTIME_DEVTOOL_LAUNCHER_INCOMPATIBLE_EXPECTED_WITHIN_MAJOR_X_ACTUAL_NO_MODULE_I')
    return parse_version(actual)


def declared_version(module_path: Path) -> str:
    """Read a literal VERSION marker; do not execute unverified source code."""
    path = Path(module_path)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 256 * 1024:
        raise IncompatibleLauncherRuntime('Unsafe launcher module version source', code='RUNTIME_UNSAFE_LAUNCHER_MODULE_VERSION_SOURCE')
    try:
        tree = ast.parse(path.read_text(encoding='utf-8'),filename=str(path))
    except (UnicodeError, OSError, SyntaxError) as exc:
        raise IncompatibleLauncherRuntime('Cannot parse committed launcher module version', code='RUNTIME_CANNOT_PARSE_COMMITTED_LAUNCHER_MODULE_VERSION') from exc
    markers = [node.value for node in tree.body
               if isinstance(node, ast.Assign) and
               any(isinstance(x,ast.Name) and x.id == 'LAUNCHER_CONTRACT_VERSION'
                   for x in node.targets)]
    if len(markers) != 1:
        raise IncompatibleLauncherRuntime('Exactly one literal launcher version marker required', code='RUNTIME_EXACTLY_ONE_LITERAL_LAUNCHER_VERSION_MARKER_REQUIRED')
    try:
        value = ast.literal_eval(markers[0])
    except (ValueError, TypeError, RecursionError, SyntaxError) as exc:
        raise IncompatibleLauncherRuntime('Dynamic/nonliteral launcher version marker refused', code='RUNTIME_DYNAMIC_NONLITERAL_LAUNCHER_VERSION_MARKER_REFUSED') from exc
    parse_version(value)
    return value


def declared_major(module_path: Path) -> int:
    return parse_version(declared_version(module_path))[0]


__all__ = ['parse_version','version_compatible','require_version',
           'declared_version','declared_major','IncompatibleLauncherRuntime']
