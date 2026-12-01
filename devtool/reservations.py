from __future__ import annotations

import contextlib
from . import host_file_lock as fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import IO, Any, Iterable, Iterator

from .xdg import data_dir, state_dir


@dataclass(frozen=True, slots=True)
class Reservation:
    source: str
    reservation_id: str
    target: str
    paths: tuple[str, ...]
    paths_known: bool
    status: str = ""
    pid: int = 0
    run_id: str = ""
    transaction_id: str = ""
    metadata_path: str = ""


class ReservationConflict(RuntimeError):
    pass


def repo_key(repo_root: Path) -> str:
    resolved_path = repo_root.resolve()
    resolved = str(resolved_path)
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", resolved_path.name or "repo").strip(".-") or "repo"
    digest = hashlib.sha256(resolved.encode("utf-8", "surrogatepass")).hexdigest()[:16]
    return f"{slug}-{digest}"


def normalize_path(raw: str | Path) -> str:
    text = str(raw).replace("\\", "/").strip()
    while text.startswith("./"):
        text = text[2:]
    path = PurePosixPath(text)
    if not text or path.is_absolute() or ".." in path.parts:
        raise ReservationConflict(f"Unsafe reservation path: {raw}")
    if path.parts and path.parts[0] == ".git":
        raise ReservationConflict(f"Refusing to reserve Git metadata path: {raw}")
    return path.as_posix()


def normalize_paths(paths: Iterable[str | Path]) -> tuple[str, ...]:
    values: list[str] = []
    seen: set[str] = set()
    for raw in paths:
        value = normalize_path(raw)
        if value not in seen:
            seen.add(value)
            values.append(value)
    values.sort()
    return tuple(values)


def paths_overlap(left: str | Path, right: str | Path) -> bool:
    a = PurePosixPath(normalize_path(left)).parts
    b = PurePosixPath(normalize_path(right)).parts
    common = min(len(a), len(b))
    return a[:common] == b[:common]


def reservation_conflicting_paths(left: Iterable[str], right: Iterable[str]) -> tuple[str, str] | None:
    for a in left:
        for b in right:
            if paths_overlap(a, b):
                return a, b
    return None


def coordinator_path(repo_root: Path) -> Path:
    return state_dir() / "locks" / repo_key(repo_root) / "coordinator.lock"


def _worktree_lock_root(repo_root: Path) -> Path | None:
    """Use Git's worktree-specific administrative directory, not a binding's XDG root."""
    repo = repo_root.resolve()
    marker = repo / ".git"
    if not marker.exists() and not marker.is_symlink():
        return None  # Non-Git projects retain the existing lock namespace.
    # Existing generic-project integrations may use an empty .git sentinel.
    # A nonempty administrative directory/pointer must prove its Git identity.
    if marker.is_dir() and not marker.is_symlink() and not any(marker.iterdir()):
        return None
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    try:
        result = subprocess.run(["git", "-C", str(repo), "rev-parse", "--absolute-git-dir", "--show-toplevel"],
                                env=env, capture_output=True, text=True, timeout=10, check=True)
        admin, top = result.stdout.splitlines()
        gitdir = Path(admin).resolve(strict=True)
        if Path(top).resolve(strict=True) != repo or not gitdir.is_dir():
            raise ValueError("Git worktree identity mismatch")
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise ReservationConflict("Cannot establish Git worktree arbitration identity") from exc
    return gitdir / "devtool-reservations-v1"


def common_resource_paths(repo_root: Path, run_id: str) -> tuple[Path, ...]:
    """Stable common-Git leases for the private recovery-ref RUN namespace.

    Separate branches and detached worktrees remain independent; Git's own ref
    compare-and-swap is authoritative for publication.
    """
    if _worktree_lock_root(repo_root) is None:
        return ()
    env={k:v for k,v in os.environ.items() if not k.startswith('GIT_')}
    env['GIT_NO_REPLACE_OBJECTS']='1'
    try:
        root=Path(subprocess.check_output(['git','-C',str(repo_root),'rev-parse',
              '--path-format=absolute','--git-common-dir'],env=env,text=True,timeout=10).strip()).resolve(strict=True)
        identities=['run:'+run_id] if run_id else []
        directory=root/'devtool-reservations-v1'/'common'
        return tuple(directory/(hashlib.sha256(key.encode()).hexdigest()+'.lock') for key in sorted(identities))
    except (OSError,ValueError,subprocess.SubprocessError) as exc:
        raise ReservationConflict('Cannot establish shared Git resource identity') from exc


def _root_inventory(repo_root: Path, stable: Path | None = None) -> set[tuple[Path, Path]]:
    roots = {(state_dir().resolve(), data_dir().resolve())}
    default = dict(os.environ)
    default.pop("DEVTOOL_XDG_DIR", None)
    roots.add((state_dir(default).resolve(), data_dir(default).resolve()))
    if stable is None:
        stable = _worktree_lock_root(repo_root)
    if stable is None:
        return roots
    index = stable / "roots.json"
    if stable.is_symlink() or index.is_symlink():
        raise ReservationConflict("Unsafe worktree reservation inventory")
    if not index.exists():
        return roots
    try:
        if index.stat().st_size > 1024 * 1024:
            raise ValueError("oversized root inventory")
        raw = json.loads(index.read_text(encoding="utf-8"))
        if raw.get("schema") != 1 or not isinstance(raw.get("roots"), list) or len(raw["roots"]) > 256:
            raise ValueError("unknown root inventory schema")
        for pair in raw["roots"]:
            if not isinstance(pair, list) or len(pair) != 2 or not all(isinstance(p, str) for p in pair):
                raise ValueError("invalid root pair")
            state, data = map(Path, pair)
            if not all(p.is_absolute() and p.resolve() == p for p in (state, data)):
                raise ValueError("noncanonical root")
            roots.add((state, data))
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        raise ReservationConflict("Cannot inspect worktree reservation inventory") from exc
    return roots


@contextmanager
def _coordinator_lock(path: Path) -> Iterator[IO[str]]:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.parent.is_symlink() or path.is_symlink():
        raise ReservationConflict("Unsafe coordinator path")
    fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "r+", encoding="utf-8") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ReservationConflict("Invalid coordinator lock")
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield handle
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextmanager
def reservation_coordinator(repo_root: Path) -> Iterator[IO[str]]:
    stable = _worktree_lock_root(repo_root)
    # Keep the original state-root lock for mixed-version coordination. The
    # stable worktree gate serializes all upgraded participants across bindings.
    with contextlib.ExitStack() as stack:
        if stable is not None:
            stack.enter_context(_coordinator_lock(stable / "coordinator.lock"))
            roots = _root_inventory(repo_root, stable)
            if len(roots) > 256:
                raise ReservationConflict("Worktree reservation root inventory exceeds bound")
            payload = {"schema": 1, "roots": sorted([str(a), str(b)] for a, b in roots)}
            index = stable / "roots.json"
            if not index.exists() or _read_json(index) != payload:
                fd, name = tempfile.mkstemp(prefix=".roots-", dir=stable)
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as out:
                        json.dump(payload, out, sort_keys=True)
                        out.flush()
                        os.fsync(out.fileno())
                    os.replace(name, index)
                    dirfd = os.open(stable, os.O_RDONLY)
                    try:
                        os.fsync(dirfd)
                    finally:
                        os.close(dirfd)
                finally:
                    Path(name).unlink(missing_ok=True)
        yield stack.enter_context(_coordinator_lock(coordinator_path(repo_root)))


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _lock_is_held(path: Path) -> bool | None:
    try:
        with path.open("r+", encoding="utf-8") as handle:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            finally:
                with contextlib.suppress(OSError):
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except FileNotFoundError:
        return False
    except OSError:
        return None
    return False


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _run_reservations(repo_root: Path, state_root: Path | None = None) -> list[Reservation]:
    root = (state_root or state_dir()) / "locks" / repo_key(repo_root) / "runs"
    reservations: list[Reservation] = []
    try:
        paths = sorted(root.glob("*.lock"))
    except OSError as exc:
        raise ReservationConflict("Cannot enumerate native RUN locks") from exc
    for path in paths:
        held = _lock_is_held(path)
        if held is False:
            continue
        data = _read_json(path)
        if not data or held is None:
            reservations.append(Reservation("run", path.stem, "", (), False, status="unknown", metadata_path=str(path)))
            continue
        try:
            pid = int(data.get("pid") or 0)
        except (TypeError, ValueError):
            pid = 0
        raw_paths = data.get("reserved_paths")
        paths_known = bool(data.get("paths_known")) and isinstance(raw_paths, list)
        try:
            reserved = normalize_paths(str(item) for item in raw_paths or []) if paths_known else ()
        except ReservationConflict:
            paths_known = False
            reserved = ()
        reservations.append(Reservation(
            source="run",
            reservation_id=str(data.get("run_id") or path.stem),
            target=str(data.get("target") or "").strip(),
            paths=reserved,
            paths_known=paths_known,
            status=str(data.get("status") or "running"),
            pid=pid,
            run_id=str(data.get("run_id") or ""),
            metadata_path=str(path),
        ))
    return reservations


def transaction_inventory(repo_root: Path, root: Path) -> tuple[list[tuple[Path, dict]], list[dict[str,str]]]:
    """Bounded read-only journal inventory; active markers are indexes, not authority.

    A valid markerless journal is recoverable. Unknown/incomplete evidence
    protects the repository, and no discovery path removes it.
    """
    rows={}; issues=[]; repo=str(repo_root.resolve()); marked=set()
    def issue(path,detail):
        issues.append({'kind':'unreadable_marker_or_journal','name':path.name,'detail':detail})
    def read(path):
        info=path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size>4*1024*1024:
            raise ValueError('not bounded regular JSON')
        data=json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(data,dict):raise ValueError('not JSON object')
        return data
    if not root.exists() and not root.is_symlink():return [],[]
    if root.is_symlink() or not root.is_dir() or root.resolve()!=root.absolute():
        issue(root,'unsafe transaction root');return [],issues
    try:
        children=sorted(root.iterdir())
        if len(children)>512:
            issue(root,'transaction inventory exceeds bound');return [],issues
        active=root/'active'; markers=[]
        legacy=root/'active.json'
        if legacy.exists() or legacy.is_symlink():markers.append(legacy)
        if active.is_symlink() or (active.exists() and not active.is_dir()):issue(active,'unsafe marker directory')
        elif active.is_dir():
            markers.extend(sorted(active.iterdir()))
        if len(markers)>256:
            issue(active,'marker inventory exceeds bound');return [],issues
        for marker in markers:
            match=re.fullmatch(r'\..+\.(\d+)\.[0-9a-f]{32}\.tmp',marker.name)
            if match and _pid_is_alive(int(match.group(1))):continue
            try:
                data=read(marker); path=Path(str(data.get('path') or ''))
                if path.name!='transaction.json' or not path.is_absolute() or path.parent.parent!=root or path.parent.is_symlink() or (marker.parent==active and marker.stem!=path.parent.name):
                    raise ValueError('journal pointer outside owned transaction or ID mismatch')
                marked.add(path)
                if not path.is_file():raise ValueError('journal missing')
            except (OSError,ValueError,TypeError):issue(marker,'unsafe or unreadable transaction marker')
        for child in children:
            if child.name in ('active','active.json'):continue
            if child.name=='history':
                if child.is_symlink() or not child.is_dir():issue(child,'unsafe history root')
                continue
            try:
                if child.is_symlink() or not child.is_dir():raise ValueError('unknown transaction inventory entry')
                path=child/'transaction.json'; data=read(path)
                if data.get('repo_root')!=repo or data.get('transaction_id')!=child.name or not isinstance(data.get('status'),str) or type(data.get('pid',0)) is not int or data.get('pid',0)<0 or type(data.get('schema_version',0)) is not int:
                    raise ValueError('journal identity mismatch')
                if data['status'] in ('completed','rolled-back','abandoned-kept-changes'):
                    # A crash after final journal write but before archiving must
                    # retain a blocking reservation, not authorize deletion.
                    history=root/'history'/f'{child.name}.json'
                    if history.parent.is_symlink():raise ValueError('unsafe history root')
                    summary=read(history)
                    if any(summary.get(k)!=data.get(k) for k in ('transaction_id','repo_root','status','rollback_receipt')):
                        raise ValueError('terminal archive identity mismatch')
                    if path in marked:raise ValueError('terminal journal retains active marker')
                    continue
                if len(rows)>=128:raise ValueError('active transaction count exceeds bound')
                rows[path]=data
            except (OSError,ValueError,TypeError):issue(child,'unsafe, incomplete or unresolved transaction journal')
    except (OSError,ValueError,TypeError):issue(root,'transaction inventory unreadable')
    return sorted(rows.items()),issues


def scoped_transaction_inventory(repo_root: Path, root: Path) -> tuple[list[tuple[Path,dict]],list[dict[str,str]]]:
    """Discover journals across known bindings; never recover via the wrong archive root."""
    from .transactions import _repo_key
    rows,issues=transaction_inventory(repo_root,root)
    try:
        others={data/'transactions'/key for _,data in _root_inventory(repo_root)
                for key in {repo_key(repo_root),_repo_key(repo_root)}}-{root}
    except ReservationConflict:
        return rows,issues+[{'kind':'unreadable_marker_or_journal','name':'root-inventory','detail':'known transaction bindings could not be audited'}]
    for other in sorted(others):
        foreign,problems=transaction_inventory(repo_root,other)
        if foreign or problems:
            issues.append({'kind':'unreadable_marker_or_journal','name':other.name,
                           'detail':'unresolved transaction in another registered state binding; recover using that exact DEVTOOL_XDG_DIR'})
    return rows,issues


def _transaction_reservations(repo_root: Path, data_root: Path | None = None) -> list[Reservation]:
    from .transactions import _repo_key
    root=(data_root or data_dir())/'transactions'/_repo_key(repo_root)
    rows,issues=transaction_inventory(repo_root,root)
    alternate=root.parent/repo_key(repo_root)
    if alternate!=root:
        extra,problems=transaction_inventory(repo_root,alternate)
        rows.extend(extra);issues.extend(problems)
    reservations=[Reservation('transaction',x['name'],'',(),False,status='unknown',metadata_path=str(root/x['name'])) for x in issues]
    for tx_path,data in rows:
        txid=str(data['transaction_id']); identity=txid
        raw_paths = data.get("reserved_paths")
        if not isinstance(raw_paths, list) and isinstance(data.get("affected_paths"), list):
            raw_paths = [
                str(item.get("path") or "")
                for item in data.get("affected_paths") or []
                if isinstance(item, dict) and str(item.get("path") or "")
            ]
        # Transactions created before scoped reservations are deliberately
        # treated as unknown so a new Devtool cannot race an older rollback.
        paths_known = (data.get("status") != "initializing" and
                       int(data.get("schema_version") or 0) >= 3 and isinstance(raw_paths, list))
        try:
            reserved = normalize_paths(str(item) for item in raw_paths or []) if paths_known else ()
        except ReservationConflict:
            paths_known = False
            reserved = ()
        reservations.append(Reservation(
            source="transaction",
            reservation_id=identity,
            target=str(data.get("target") or "").strip(),
            paths=reserved,
            paths_known=paths_known,
            status=str(data.get("status") or "active"),
            pid=int(data.get("pid") or 0),
            run_id=str(data.get("run_id") or ""),
            transaction_id=txid,
            metadata_path=str(tx_path),
        ))
    return reservations


def active_reservations(repo_root: Path) -> list[Reservation]:
    if _worktree_lock_root(repo_root) is None:
        return [*_run_reservations(repo_root), *_transaction_reservations(repo_root)]
    roots = _root_inventory(repo_root)
    result: list[Reservation] = []
    for state in sorted({a for a, _ in roots}):
        # Legacy exclusive locks in discovered roots block all newer participants.
        legacy = state / "locks" / repo_key(repo_root) / "run.lock"
        try:
            with legacy.open("r+", encoding="utf-8") as handle:
                fcntl.flock(handle.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except FileNotFoundError:
            pass
        except OSError:
            result.append(Reservation("run", "legacy-exclusive", "", (), False,
                                      status="locked-or-unknown", metadata_path=str(legacy)))
        result.extend(_run_reservations(repo_root, state))
    for data in sorted({b for _, b in roots}):
        result.extend(_transaction_reservations(repo_root, data))
    return result


def reservations_compatible(
    *,
    target: str,
    paths: Iterable[str],
    paths_known: bool,
    other: Reservation,
) -> bool:
    target = str(target or "").strip()
    if not target or not other.target or target == other.target:
        return False
    if not paths_known or not other.paths_known:
        return False
    current_paths = normalize_paths(paths)
    return reservation_conflicting_paths(current_paths, other.paths) is None


def _conflict_message(target: str, paths: tuple[str, ...], other: Reservation, *, paths_known: bool = True) -> str:
    collision = reservation_conflicting_paths(paths, other.paths) if paths and other.paths else None
    detail = ""
    if collision:
        detail = f"\nPath conflict: {collision[0]} <-> {collision[1]}"
    elif not target or not other.target:
        detail = "\nTarget identity is unknown; exclusive repository access is required."
    elif target == other.target:
        detail = f"\nBoth operations target {target!r}; same-target operations are serialized."
    elif not paths_known:
        detail = "\nThe current operation has an unknown write set; exclusive repository access is required."
    elif not other.paths_known:
        detail = "\nThe other operation has an unknown write set; exclusive repository access is required."
    return (
        "Another devtool operation conflicts with this repository reservation; another run is already active.\n"
        f"Current target: {target or '<unknown>'}\n"
        f"Blocking {other.source}: {other.reservation_id}\n"
        f"Blocking target: {other.target or '<unknown>'}\n"
        f"Blocking state: {other.status or '-'}"
        f"{detail}"
    )


def assert_reservation_available(
    repo_root: Path,
    *,
    target: str,
    paths: Iterable[str],
    paths_known: bool,
    exclude_run_id: str = "",
    exclude_transaction_id: str = "",
) -> None:
    current_paths = normalize_paths(paths) if paths_known else ()
    for other in active_reservations(repo_root):
        if exclude_run_id and other.run_id == exclude_run_id:
            continue
        if exclude_transaction_id and other.transaction_id == exclude_transaction_id:
            continue
        if reservations_compatible(
            target=target,
            paths=current_paths,
            paths_known=paths_known,
            other=other,
        ):
            continue
        raise ReservationConflict(_conflict_message(str(target or "").strip(), current_paths, other, paths_known=paths_known))
