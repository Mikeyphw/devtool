"""ACTIONS-04: bounded, source-bound artifact acquisition and local verification.

A GitHub Actions ZIP is an unqualified external archive, not release evidence.
Download does not unpack or execute content. Preserve remote run/commit provenance.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
from http.client import IncompleteRead
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import zipfile
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request

from .actions_runs import _normalize_run
from .artifact_registry import load_registry, register_paths
from .github_actions import GitHubActionsClient, GitHubActionsError, _slug
from .storage_layout import (StorageLayoutError, artifact_registry_file, ensure_private_storage_dir,
                             legacy_family_dirs, storage_writer_guard_for_path,
                             _read_marker)

_MAX_ARCHIVE = 256 * 1024 * 1024
_MAX_TOTAL_UNCOMPRESSED = 512 * 1024 * 1024
_MAX_ENTRIES = 4096
_SHA = re.compile(r"sha256:([0-9a-fA-F]{64})\Z")


def _artifact_id(value: Any) -> int:
    if isinstance(value, bool) or not str(value or "").isdecimal() or int(value) <= 0:
        raise GitHubActionsError("Artifact ID must be a positive integer")
    return int(value)


def _digest(value: Any) -> str:
    match = _SHA.fullmatch(str(value or ""))
    if not match:
        raise GitHubActionsError("Artifact has no valid GitHub sha256 digest; refusing unverified download")
    return match.group(1).lower()


def _metadata(raw: Any, slug: str, remote_run: dict[str, Any], *, exact_id: int | None = None) -> dict[str, Any]:
    if not isinstance(raw, dict) or type(raw.get("id")) is not int or raw["id"] <= 0:
        raise GitHubActionsError("GitHub returned an invalid artifact identity")
    if exact_id is not None and raw["id"] != exact_id:
        raise GitHubActionsError("Artifact identity mismatch")
    parent = raw.get("workflow_run")
    if not isinstance(parent, dict) or parent.get("id") != remote_run["id"]:
        raise GitHubActionsError("Artifact is not bound to the selected workflow run")
    sha = parent.get("head_sha")
    if not isinstance(sha, str) or not re.fullmatch("[a-fA-F0-9]{40}", sha):
        raise GitHubActionsError("Artifact lacks a valid workflow source commit")
    if sha.lower() != str(remote_run.get("head_sha") or "").lower():
        raise GitHubActionsError("Artifact commit does not match the selected workflow run")
    if raw.get("expired") is True:
        raise GitHubActionsError("GitHub artifact has expired")
    size = raw.get("size_in_bytes")
    if type(size) is not int or size < 0 or size > _MAX_ARCHIVE:
        raise GitHubActionsError("Artifact advertised size exceeds 256 MiB limit or is invalid")
    name = raw.get("name")
    if not isinstance(name, str) or not name or len(name) > 256:
        raise GitHubActionsError("GitHub artifact name is invalid")
    # GitHub's artifact payload often omits workflow_run.run_attempt, so only
    # compare the attempt when the API actually provided one. Never invent it.
    parent_attempt = parent.get("run_attempt")
    if parent_attempt is not None and parent_attempt != remote_run.get("run_attempt"):
        raise GitHubActionsError("Artifact workflow attempt does not match selected run")
    return {"id": raw["id"], "name": name, "repository": slug,
            "run_id": remote_run["id"], "run_attempt": remote_run.get("run_attempt"),
            "head_sha": sha.lower(), "size_in_bytes": size,
            "digest": raw.get("digest"), "expired": False,
            "created_at": raw.get("created_at"), "expires_at": raw.get("expires_at")}


def artifact_list(client: GitHubActionsClient, slug: str, run_id: int) -> dict[str, Any]:
    slug = _slug(slug)
    remote = _normalize_run(client.get_run(slug, run_id), slug, run_id)
    rows = [_metadata(r, slug, remote) for r in client.run_artifacts(slug, run_id)]
    return {"phase": "ACTIONS-04", "repository": slug, "remote_run": remote,
            "artifacts": rows, "qualified_release": False}


def _signed_host(url: str) -> bool:
    p = urlsplit(url)
    hostname = (p.hostname or "").lower()
    return (p.scheme == "https" and p.port in (None, 443) and not p.username
            and not p.password and not p.fragment and hostname in (
                "objects.githubusercontent.com", "results.actions.githubusercontent.com")
            or p.scheme == "https" and p.port in (None, 443) and not p.username
            and not p.password and not p.fragment and (
                hostname.endswith(".actions.githubusercontent.com")
                or hostname.endswith(".blob.core.windows.net")))


def check_zip(path: Path) -> dict[str, int]:
    """Inspect names, types and bounded expanded content without extracting."""
    try:
        with zipfile.ZipFile(path) as archive:
            infos = archive.infolist()
            if len(infos) > _MAX_ENTRIES or not infos:
                raise GitHubActionsError("Artifact ZIP has zero or too many members")
            expanded = 0
            names: set[str] = set()
            for info in infos:
                filename = info.filename
                parts = PurePosixPath(filename).parts
                if (not filename or filename.startswith(("/", "\\")) or "\\" in filename
                    or any(p in ("..", ".") for p in parts)
                    or any(ord(c) < 32 for c in filename)
                    or (parts and re.match(r"[a-zA-Z]:", parts[0]))):
                    raise GitHubActionsError("Artifact ZIP contains unsafe paths")
                # Reject distinct ZIP spellings of the same normalized path.
                # PurePosixPath silently folds ./ and duplicate separators.
                if ("//" in filename or any(part in ("", ".") for part in filename.rstrip("/").split("/"))):
                    raise GitHubActionsError("Artifact ZIP contains noncanonical member paths")
                key = filename.rstrip("/").casefold()
                if not key or key in names:
                    raise GitHubActionsError("Artifact ZIP contains duplicate or unsafe member names")
                names.add(key)
                mode = (info.external_attr >> 16) & 0xffff
                kind = stat.S_IFMT(mode)
                if kind not in (0, stat.S_IFDIR, stat.S_IFREG):
                    raise GitHubActionsError("Artifact ZIP contains a symbolic link or special file")
                if info.flag_bits & 1:
                    raise GitHubActionsError("Encrypted artifact ZIP members are unsupported")
                expanded += info.file_size
                if expanded > _MAX_TOTAL_UNCOMPRESSED:
                    raise GitHubActionsError("Artifact ZIP expands beyond 512 MiB limit")
                if info.file_size > 1000 * max(info.compress_size, 1) and info.file_size > 1024 * 1024:
                    raise GitHubActionsError("Artifact ZIP contains excessive compression")
                # CRC check also catches corrupted payloads; no destination extraction.
                with archive.open(info) as stream:
                    while stream.read(1024 * 1024):
                        pass
            return {"members": len(infos), "uncompressed_bytes": expanded}
    except (zipfile.BadZipFile, OSError, EOFError, ValueError) as exc:
        raise GitHubActionsError("Downloaded artifact is not a valid safe ZIP archive") from None


def verify_embedded_debug_receipt(archive: Path, *, slug: str, remote: dict[str, Any]) -> dict[str, Any]:
    """Check a Wave C APK+receipt ZIP against independently queried GitHub run identity.

    Unlike a ZIP hash, this checks the embedded APK and its producer *claims*.
    It does not independently verify Android signing, trust the package name,
    prove provenance of the GitHub runner, or qualify a release/device build.
    Diagnostic ZIPs without build-evidence.json remain archive-only.
    """
    with zipfile.ZipFile(archive) as z:
        names = z.namelist()
        if 'build-evidence.json' not in names:
            return {'receipt_status': 'absent', 'receipt_integrity_verified': False}
        if len(names) != 2:
            raise GitHubActionsError('Build receipt archive must contain exactly an APK and build-evidence.json')
        try:
            entry = z.getinfo('build-evidence.json')
            if not 0 < entry.file_size <= 32768:
                raise ValueError('receipt size')
            receipt = json.loads(z.read(entry))
        except (KeyError, ValueError, UnicodeError, TypeError):
            raise GitHubActionsError('Invalid embedded Android build receipt') from None
        if not isinstance(receipt, dict) or receipt.get('schema_version') != 2:
            raise GitHubActionsError('Unsupported embedded Android build receipt schema')
        member = receipt.get('artifact_member')
        if (not isinstance(member, str) or not re.fullmatch(r'[A-Za-z0-9._-]+\.apk', member)
                or set(names) != {member, 'build-evidence.json'}):
            raise GitHubActionsError('Embedded build receipt does not identify exactly one APK')
        apk = z.getinfo(member)
        if apk.file_size <= 0 or apk.file_size > 150*1024*1024:
            raise GitHubActionsError('Embedded APK exceeds bounded size')
        sha = str(remote.get('head_sha') or '').lower()
        rid = remote.get('id');attempt = remote.get('run_attempt')
        if (receipt.get('repository', '').lower() != slug.lower()
                or receipt.get('source_sha') != sha
                or type(rid) is not int or type(attempt) is not int
                or receipt.get('github_run_id') != rid
                or receipt.get('github_run_attempt') != attempt
                or receipt.get('workflow_run_url') != f'https://github.com/{slug}/actions/runs/{rid}'):
            raise GitHubActionsError('Embedded build receipt does not match the selected GitHub run')
        for name in ('run_id', 'run_attempt'):
            if name in receipt and receipt[name] != (rid if name == 'run_id' else attempt):
                raise GitHubActionsError('Embedded build receipt has conflicting run identity')
        if (receipt.get('format') != 'apk' or receipt.get('variant') != 'debug'
                or receipt.get('apk_size_bytes') != apk.file_size
                or receipt.get('apk_signature_verified') is not True
                or receipt.get('apk_manifest_verified') is not True
                or receipt.get('unit_tests_and_lint_passed') is not True
                or receipt.get('device_qualified') is not False
                or receipt.get('qualified_release', receipt.get('release_qualified')) is not False
                or not re.fullmatch('[a-f0-9]{64}', str(receipt.get('signing_certificate_sha256', '')).lower())):
            raise GitHubActionsError('Embedded build verification claims are incomplete or unsafe')
        h = hashlib.sha256()
        with z.open(apk) as stream:
            for chunk in iter(lambda: stream.read(1024*1024), b''):
                h.update(chunk)
        if h.hexdigest() != receipt.get('apk_sha256'):
            raise GitHubActionsError('Embedded APK bytes do not match build receipt sha256')
        return {'receipt_status': 'integrity-verified', 'receipt_integrity_verified': True,
                'apk_member': member, 'apk_sha256': h.hexdigest(),
                'apk_size_bytes': apk.file_size, 'package_claimed': receipt.get('package'),
                'apk_signature_independently_verified': False,
                'device_qualified': False, 'qualified_release': False}


def _storage(repo_root: Path, *, create: bool = True) -> Path:
    """Use the same native authority as the registry, including legacy cutover."""
    folder = artifact_registry_file(repo_root).parent / "github-downloads"
    if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
        raise GitHubActionsError("Artifact destination contains a symlink or non-directory")
    if create:
        ensure_private_storage_dir(folder.parent)
        folder.mkdir(mode=0o700, exist_ok=True)
        # Existing legacy directories may be 0755; native file publication
        # still requires mode 0600 and exclusive identity. XDG is strictly private.
        ensure_private_storage_dir(folder)
    return folder


def registered_download_path(repo_root: Path, value: str) -> Path:
    """Resolve only canonical downloads; a verified migration may remap legacy records.

    Migration preserves both the old bytes and immutable registry records. Read
    their canonical copy without rewriting those historical path identities.
    This helper does not create directories, locks or registry records.
    """
    if not isinstance(value, str) or not value or '..' in Path(value).parts:
        raise GitHubActionsError("Artifact evidence path escapes canonical download storage")
    root = repo_root.resolve()
    path = root / value
    folder = _storage(root, create=False)
    if path.parent != folder:
        old = legacy_family_dirs(root, "artifact-registry")[0] / "github-downloads"
        marker = _read_marker(root, "artifact-registry")
        if (path.parent != old or marker is None or
                marker.get("source") != str(old.parent) or
                marker.get("destination") != str(folder.parent)):
            raise GitHubActionsError("Artifact evidence path escapes canonical download storage")
        path = folder / path.name
    if path.is_symlink() or path.resolve().parent != folder.resolve():
        raise GitHubActionsError("Artifact evidence path escapes canonical download storage")
    return path


def _download_blob(client: GitHubActionsClient, signed: str, output: Path) -> tuple[str, int]:
    if not _signed_host(signed):
        raise GitHubActionsError("Untrusted GitHub artifact download redirect; no token forwarded")
    req = Request(signed, headers={"User-Agent": "devtool-actions-artifacts/1"}, method="GET")
    digest = hashlib.sha256()
    size = 0
    try:
        with client._opener.open(req, timeout=client.timeout) as response:
            if int(response.status) != 200:
                raise GitHubActionsError("GitHub artifact download did not return HTTP 200")
            with output.open("wb") as stream:
                os.chmod(output, 0o600)
                while True:
                    data = response.read(1024 * 1024)
                    if not data:
                        break
                    size += len(data)
                    if size > _MAX_ARCHIVE:
                        raise GitHubActionsError("Downloaded artifact exceeded 256 MiB limit")
                    stream.write(data)
                    digest.update(data)
                stream.flush(); os.fsync(stream.fileno())
    except HTTPError as exc:
        raise GitHubActionsError(f"GitHub artifact archive HTTP {exc.code}") from None
    except (OSError, URLError, TimeoutError):
        raise GitHubActionsError("GitHub artifact archive download failed") from None
    return digest.hexdigest(), size


class RecoveryArchiveCorrupt(GitHubActionsError):
    """A completed transfer did not match the authenticated archive identity."""


def recovery_archive_path(directory: Path, identity: dict[str, Any], expected: str) -> Path:
    """An unqualified, private transfer locator, never a qualification receipt."""
    key = hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return directory / f".download-{key}-{expected}.part"


def recover_archive(client: GitHubActionsClient, slug: str, artifact_id: int,
                    output: Path, expected: str, expected_size: int) -> dict[str, int]:
    """Resume a digest-bound transfer under the caller's existing output lock.

    A fresh provider redirect is obtained on every incomplete invocation. Range
    is optional; a full response restarts the transfer. Only a complete SHA-256
    match can leave this private staging path. A killed process leaves no PASS.
    """
    if (not re.fullmatch(r"[a-f0-9]{64}", expected) or type(expected_size) is not int
            or not 0 < expected_size <= _MAX_ARCHIVE):
        raise GitHubActionsError("Invalid recovery archive identity")
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | os.O_NONBLOCK
    try:
        fd = os.open(output, flags, 0o600)
    except OSError as exc:
        raise GitHubActionsError("Unsafe recovery archive path") from exc
    discard = False
    downloaded = 0
    try:
        with os.fdopen(fd, "r+b", buffering=0) as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_uid != os.geteuid() or info.st_mode & 0o077):
                raise GitHubActionsError("Unsafe recovery archive identity")
            initial = info.st_size
            if initial > expected_size:
                discard = True
                raise RecoveryArchiveCorrupt("GitHub artifact sha256 mismatch; discarded archive")
            for retry in range(2):
                offset = stream.seek(0, os.SEEK_END)
                retained = offset
                digest = hashlib.sha256()
                stream.seek(0)
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(block)
                if offset == expected_size and digest.hexdigest() == expected:
                    os.fsync(stream.fileno())
                    return {"downloaded_bytes": downloaded, "reused_bytes": offset,
                            "archive_bytes": expected_size}
                if offset == expected_size:
                    stream.seek(0); stream.truncate(0)
                    offset = retained = 0; digest = hashlib.sha256()
                signed = client.artifact_download_location(slug, artifact_id)
                if not _signed_host(signed):
                    raise GitHubActionsError("Untrusted GitHub artifact download redirect; no token forwarded")
                headers = {"User-Agent": "devtool-actions-artifacts/1", "Accept-Encoding": "identity"}
                if offset:
                    headers["Range"] = f"bytes={offset}-"
                req = Request(signed, headers=headers, method="GET")
                try:
                    with client._opener.open(req, timeout=client.timeout) as response:
                        status = int(response.status)
                        response_headers = getattr(response, "headers", {})
                        if response_headers.get("Content-Encoding", "identity").lower() != "identity":
                            raise GitHubActionsError("Unexpected artifact content encoding")
                        if status == 206 and offset:
                            if response_headers.get("Content-Range") != f"bytes {offset}-{expected_size - 1}/{expected_size}":
                                raise GitHubActionsError("Invalid artifact resume Content-Range")
                        elif status == 200:
                            stream.seek(0); stream.truncate(0)
                            offset = retained = 0; digest = hashlib.sha256()
                        else:
                            raise GitHubActionsError("Unexpected artifact resume HTTP status")
                        declared = response_headers.get("Content-Length")
                        if declared is not None and str(declared) != str(expected_size - offset):
                            raise RecoveryArchiveCorrupt("Artifact response length conflicts with provider size")
                        stream.seek(offset)
                        def write(block):
                            nonlocal offset, downloaded, discard
                            if offset + len(block) > expected_size:
                                discard = True
                                raise RecoveryArchiveCorrupt("GitHub artifact sha256 mismatch; discarded archive")
                            # FileIO is unbuffered: completed writes survive process death.
                            view = memoryview(block)
                            while view:
                                written = stream.write(view)
                                if not written:
                                    raise OSError("short artifact staging write")
                                view = view[written:]
                            digest.update(block); offset += len(block); downloaded += len(block)
                        try:
                            for block in iter(lambda: response.read(1024 * 1024), b""):
                                write(block)
                        except IncompleteRead as exc:
                            write(exc.partial)
                            raise GitHubActionsError("Artifact transfer interrupted; staged bytes retained") from None
                        if offset != expected_size:
                            if declared is not None or status == 206:
                                raise GitHubActionsError("Artifact transfer interrupted; staged bytes retained")
                            discard = True
                            raise RecoveryArchiveCorrupt("GitHub artifact sha256 mismatch; discarded archive")
                        if digest.hexdigest() == expected:
                            return {"downloaded_bytes": downloaded, "reused_bytes": retained,
                                    "archive_bytes": expected_size}
                        if retained and retry == 0:
                            # A stale/corrupted prefix cannot poison future retries.
                            stream.seek(0); stream.truncate(0)
                            continue
                        discard = True
                        raise RecoveryArchiveCorrupt("GitHub artifact sha256 mismatch; discarded archive")
                except HTTPError as exc:
                    raise GitHubActionsError(f"GitHub artifact archive HTTP {exc.code}") from None
                except (OSError, URLError, TimeoutError):
                    raise GitHubActionsError("Artifact transfer interrupted; staged bytes retained") from None
                finally:
                    os.fsync(stream.fileno())
            raise GitHubActionsError("Artifact recovery exhausted")
    finally:
        if discard:
            # Only remove the private staging inode inspected above, never a
            # published archive or a competing path.
            current = output.lstat()
            if (current.st_dev, current.st_ino) == (info.st_dev, info.st_ino):
                output.unlink()


@contextmanager
def recovered_proof_archive(client, slug, meta, expected):
    """Keep interrupted proof bytes, not a second permanent evidence archive.

    Callers independently authenticate provider metadata and verify proof contents.
    The private stage is scoped to that metadata and serialized across processes.
    A complete stage is consumed once and removed even if proof validation fails.
    """
    from .xdg import state_dir
    from .qualification_reservations import output_lock
    folder = state_dir() / "proof-transfers-v1"
    try:
        ensure_private_storage_dir(folder)
    except StorageLayoutError as exc:
        raise GitHubActionsError("Unsafe proof transfer directory") from exc
    if folder.stat().st_uid != os.geteuid():
        raise GitHubActionsError("Unsafe proof transfer directory")
    path = recovery_archive_path(folder, meta, expected)
    with output_lock(path):
        recover_archive(client, slug, meta["id"], path, expected, meta["size_in_bytes"])
        original = path.lstat()
        try:
            yield path
        finally:
            current = path.lstat()
            if (current.st_dev, current.st_ino) != (original.st_dev, original.st_ino):
                raise GitHubActionsError("Proof staging identity changed; preserving unexpected file")
            path.unlink()


def _publish_verified_archive_no_clobber(source: Path, target: Path, expected: str) -> None:
    """Portable no-clobber verified publication (works without os.link).

    O_CREAT|O_EXCL reserves the final path, never replaces someone else's file.
    The content was verified as an authenticated ZIP in the private temporary
    path before this call; it is checked AGAIN while copying and before registry
    insertion. If killed during the copy, a partial file may remain, which the
    existing-archive SHA-256 recovery gate MUST refuse (not adopt or overwrite).
    """
    from .host_capabilities import publish_exclusive, PublicationError
    try:
        publish_exclusive(source, target, expected, preserve_failed=True, sync_directory=False)
    except FileExistsError:
        raise GitHubActionsError("Artifact already downloaded; use actions verify instead of overwriting") from None
    except PublicationError as exc:
        raise GitHubActionsError("Published archive integrity or exclusive identity verification failed") from exc
    except OSError as exc:
        raise GitHubActionsError("Cannot reserve verified artifact path without overwriting") from exc


def _adopt_existing_verified_archive(repo_root: Path, path: Path, *, slug: str,
                                     identity: int, artifact_id: int, remote: dict[str, Any],
                                     artifact: dict[str, Any], expected: str) -> dict[str, Any]:
    """Adopt an interrupted post-download/pre-registry artifact, never overwrite.

    The remote run/attempt/artifact and archive digest were already independently
    queried; a previously registered artifact is *not* re-registered.
    """
    if path.is_symlink() or not path.is_file():
        raise GitHubActionsError("Existing artifact is not a regular safe file")
    original_stat = path.stat(follow_symlinks=False)
    if (original_stat.st_nlink != 1 or
        (os.name == "posix" and stat.S_IMODE(original_stat.st_mode) & 0o077)):
        raise GitHubActionsError("Existing artifact permissions or link identity are unsafe")
    if path.parent != _storage(repo_root):
        raise GitHubActionsError("Existing artifact outside canonical download directory")
    records = load_registry(repo_root).get("items", [])
    for row in records:
        meta = row.get("metadata") if isinstance(row, dict) else None
        if (isinstance(meta, dict) and
            str(meta.get("remote_repository") or "").lower() == slug.lower() and
            meta.get("remote_run_id") == identity and
            meta.get("remote_artifact_id") == artifact_id):
            raise GitHubActionsError("Artifact already downloaded; use actions verify instead of overwriting")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    if digest.hexdigest() != expected:
        raise GitHubActionsError("Existing archive SHA256 conflicts with authenticated GitHub digest; preserved")
    zip_check = check_zip(path)
    embedded = verify_embedded_debug_receipt(path, slug=slug, remote=remote)
    meta = {"producer": "github-actions", "state": "downloaded-unqualified",
            "remote_repository": slug, "remote_run_id": identity,
            "remote_run_attempt": remote.get("run_attempt"),
            "remote_workflow_id": remote.get("workflow_id"),
            "remote_head_sha": remote.get("head_sha"),
            "remote_artifact_id": artifact_id,
            "remote_digest": f"sha256:{expected}", "archive_digest_verified": True,
            "archive_members": zip_check["members"], "qualified_release": False,
            "embedded_build_receipt": embedded,
            "signing_verified": False, "extracted": False, "verification_status": "archive-sha256-only"}
    registered = register_paths(repo_root, [path], metadata=meta)
    if len(registered) != 1 or registered[0]["sha256"] != expected:
        raise GitHubActionsError("Existing archive could not be registered with exact SHA256")
    # Preserve auditability of a post-register disk race: native verify must
    # still independently re-query GitHub and validate immutable contents.
    return {"phase": "ACTIONS-04", "repository": slug, "run_id": identity,
            "artifact": artifact, "file": str(path), "sha256": expected,
            "bytes": path.stat().st_size, "zip_validation": zip_check,
            "embedded_build_receipt": embedded,
            "registry_id": registered[0]["id"], "download_verified": True,
            "adopted_existing": True, "extracted": False, "qualified_release": False}


def download_artifact(client: GitHubActionsClient, slug: str, identity: int, artifact_id: int,
                      repo_root: Path) -> dict[str, Any]:
    slug = _slug(slug)
    identity = int(identity)
    artifact_id = _artifact_id(artifact_id)
    remote = _normalize_run(client.get_run(slug, identity), slug, identity)
    artifact = _metadata(client.get_artifact(slug, artifact_id), slug, remote, exact_id=artifact_id)
    expected = _digest(artifact["digest"])
    with storage_writer_guard_for_path(artifact_registry_file(repo_root).parent):
        folder = _storage(repo_root)
        target = folder / f"github-{slug.replace('/', '_')}-run{identity}-artifact{artifact_id}-{expected[:16]}.zip"
        from .qualification_reservations import output_lock
        with output_lock(target):
            return _download_locked(client, slug, identity, artifact_id, repo_root, remote, artifact, expected, target)


def _download_locked(client, slug, identity, artifact_id, repo_root, remote, artifact, expected, target):
    folder = target.parent
    if target.is_symlink():
        raise GitHubActionsError("Existing artifact path is a symlink")
    if target.exists():
        return _adopt_existing_verified_archive(repo_root, target, slug=slug,
            identity=identity, artifact_id=artifact_id, remote=remote,
            artifact=artifact, expected=expected)
    tmp = recovery_archive_path(folder, artifact, expected)
    transfer = recover_archive(client, slug, artifact_id, tmp, expected, artifact["size_in_bytes"])
    zip_check = check_zip(tmp)
    embedded = verify_embedded_debug_receipt(tmp, slug=slug, remote=remote)
    from .host_capabilities import publish_atomic_noreplace
    publish_atomic_noreplace(tmp, target)
    size = transfer["archive_bytes"]
    meta = {"producer": "github-actions", "state": "downloaded-unqualified",
            "remote_repository": slug, "remote_run_id": identity,
            "remote_run_attempt": remote.get("run_attempt"),
            "remote_workflow_id": remote.get("workflow_id"),
            "remote_head_sha": remote.get("head_sha"),
            "remote_artifact_id": artifact_id,
            "remote_digest": f"sha256:{expected}", "archive_digest_verified": True,
            "archive_members": zip_check["members"], "qualified_release": False,
            "embedded_build_receipt": embedded,
            "signing_verified": False, "extracted": False, "verification_status": "archive-sha256-only"}
    records = register_paths(repo_root, [target], metadata=meta)
    if len(records) != 1 or records[0]["sha256"] != expected:
        raise GitHubActionsError("Archive saved but canonical artifact registry did not accept exact SHA256")
    return {"phase": "ACTIONS-04", "repository": slug, "run_id": identity,
            "artifact": artifact, "file": str(target), "sha256": expected,
            "bytes": size, "transfer": transfer, "zip_validation": zip_check, "embedded_build_receipt": embedded,
            "registry_id": records[0]["id"], "download_verified": True,
            "extracted": False, "qualified_release": False}


def verify_download(client: GitHubActionsClient, slug: str, identity: int, artifact_id: int,
                    repo_root: Path) -> dict[str, Any]:
    slug = _slug(slug)
    artifact_id = _artifact_id(artifact_id)
    remote = _normalize_run(client.get_run(slug, identity), slug, identity)
    artifact = _metadata(client.get_artifact(slug, artifact_id), slug, remote, exact_id=artifact_id)
    expected = _digest(artifact["digest"])
    with storage_writer_guard_for_path(artifact_registry_file(repo_root).parent):
        data = load_registry(repo_root)
        records = [r for r in data.get("items",[]) if isinstance(r,dict) and
                   isinstance(r.get("metadata"),dict) and
                   r["metadata"].get("remote_repository", "").lower() == slug.lower() and
                   r["metadata"].get("remote_run_id") == identity and
                   r["metadata"].get("remote_artifact_id") == artifact_id]
        if not records:
            raise GitHubActionsError("No registered download for this GitHub artifact")
        record = records[0]
        path = registered_download_path(repo_root, record.get("path", ""))
        if not path.is_file():
            raise GitHubActionsError("Registered artifact file is missing or outside download storage")
        h = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda:stream.read(1024 * 1024),b""): h.update(block)
        if h.hexdigest() != expected or record.get("sha256") != expected:
            raise GitHubActionsError("Registered artifact archive integrity check failed")
        zip_check = check_zip(path)
        embedded = verify_embedded_debug_receipt(path, slug=slug, remote=remote)
        recorded = record["metadata"].get("embedded_build_receipt")
        if recorded is not None and recorded.get("receipt_status") != embedded["receipt_status"]:
            raise GitHubActionsError("Registered embedded receipt evidence differs from current archive")
        if record["metadata"].get("remote_head_sha") != remote.get("head_sha"):
            raise GitHubActionsError("Registered artifact remote source commit changed")
        if record["metadata"].get("remote_run_attempt") != remote.get("run_attempt"):
            raise GitHubActionsError("Registered artifact belongs to a different workflow attempt")
        return {"phase":"ACTIONS-04", "repository":slug,"run_id":identity,
                "artifact_id":artifact_id,"sha256":expected,"file":str(path),
                "zip_validation":zip_check,"embedded_build_receipt":embedded,
                "archive_verified":True,"qualified_release":False}
