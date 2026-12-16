"""QRE18: reviewed retention of exact native qualification artifact archives.

Availability is independent of historical verdicts and current qualification.
This route cannot dispatch, publish releases, or replace a native verifier.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import sqlite3
import stat
import sys
import tempfile

from . import qualification_registry as registry
from . import qualification_trust as trust
from . import source_reuse as s
from . import actions_artifacts as artifacts
from .github_actions import GitHubActionsError, GitHubResourceUnavailable
from .host_capabilities import publish_atomic_noreplace
from .launcher_v4_package import pinned_read
from .qualification_reservations import output_lock

PLAN = 'devtool.qualification-retention-plan.v1'
RESULT = 'devtool.qualification-retention-observation.v1'
PLAN_FILENAME = re.compile(r'plan-([0-9a-f]{64})\.json\Z')
MAX_PLANS = 1024


def private_directory(path):
    path = Path(path)
    registry.need(path.is_absolute() and path.resolve(strict=True) == path,
                  'Retention directory must be canonical')
    registry._private(path, directory=True)
    registry.need(not any(part.name == '.git' or (part / '.git').exists() or
                          ((part / 'HEAD').is_file() and (part / 'objects').is_dir() and (part / 'refs').is_dir())
                          for part in (path, *path.parents)), 'Retention storage must be outside Git repositories')
    return path


def checked_file(path, expected, *, archive=False, read_only=False):
    registry._private(path)
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, 'rb') as stream:
        before = os.fstat(stream.fileno())
        registry.need(stat.S_ISREG(before.st_mode) and before.st_uid == os.geteuid()
                      and before.st_nlink == 1 and not before.st_mode & 0o077
                      and (not read_only or not before.st_mode & 0o222)
                      and 0 < before.st_size <= (artifacts._MAX_ARCHIVE if archive else registry.MAX_BYTES),
                      'Unsafe retained bytes')
        actual = hashlib.file_digest(stream, 'sha256').hexdigest()
        registry.need(actual == expected, 'Retained bytes digest differs')
        if archive:
            artifacts.check_zip(path)
        after = os.fstat(stream.fileno())
        current = path.lstat()
        def identity(info):
            return (info.st_dev, info.st_ino, info.st_size, info.st_mode, info.st_nlink,
                    info.st_mtime_ns, info.st_ctime_ns)
        registry.need(identity(before) == identity(after) == identity(current),
                      'Retained bytes changed while verifying')
    return before.st_size


def exists(path):
    return path.exists() or path.is_symlink()


def cleanup_staged(path, original):
    """Remove only the exact private inode created by this invocation."""
    try:
        current = path.lstat()
    except FileNotFoundError:
        return
    registry.need(stat.S_ISREG(current.st_mode) and current.st_nlink == 1 and
                  (current.st_dev, current.st_ino) == (original.st_dev, original.st_ino),
                  'Staging identity changed; preserve unexpected file')
    path.unlink()


def artifact_scope(row, artifact):
    """Project only explicit native gate, CI24 and release identities."""
    scopes = set()
    aid, sha = artifact['artifact_id'], artifact['archive_sha256']
    def walk(value, gate=None):
        if isinstance(value, dict):
            gate = value.get('gate', gate)
            if value.get('artifact_id') == aid and sha in (
                    value.get('artifact_sha256'), value.get('archive_sha256'), value.get('sha256')):
                kind = 'BUILD_OUTPUT' if value.get('artifact_outputs') else 'QUALIFICATION_PROOF'
                scopes.add((kind, gate if s.match(s.GATE, gate) else None))
            archives = value.get('artifact_archive_sha256')
            if isinstance(archives, dict) and archives.get(artifact['artifact_name']) == sha:
                scopes.add(('CI24_PROOF', None))
            for child in value.values():
                walk(child, gate)
        elif isinstance(value, list):
            for child in value:
                walk(child, gate)
    native = row['native_receipt']
    walk(native)
    if row['kind'] == 'release' and row['selector'].get('artifact_id') == aid and native['signed_release']['archive_sha256'] == sha:
        scopes.add(('SIGNED_RELEASE', None))
    return [{'kind': kind, 'gate': gate} for kind, gate in sorted(scopes or {('NATIVE_ARTIFACT', None)}, key=lambda item: (item[0], item[1] or ''))]


class Store:
    def __init__(self, directory, evidence):
        self.directory = private_directory(directory)
        self.evidence = evidence
        registry.need(self.directory != evidence.directory and
                      not self.directory.is_relative_to(evidence.directory) and
                      not evidence.directory.is_relative_to(self.directory),
                      'Archive and evidence stores must be separate')

    def binding(self, plan):
        registry.need(isinstance(plan, dict) and set(plan) == {
            'schema', 'repository_id', 'observation_id', 'artifact_ids', 'retain_until',
            'pending_release_sha256', 'archive_directory'} and plan['schema'] == PLAN,
            'Invalid reviewed retention plan')
        rid = registry.checked_id(plan['repository_id'])
        oid = registry.identity(plan['observation_id'], s.HEX)
        registry.need(plan['archive_directory'] == str(self.directory), 'Archive directory differs from reviewed plan')
        registry.timestamp(plan['retain_until'])
        hold = plan['pending_release_sha256']
        registry.need(hold is None or s.match(s.HEX, hold), 'Invalid pending release identity')
        ids = plan['artifact_ids']
        registry.need(isinstance(ids, list) and 0 < len(ids) <= 512 and all(s.positive(a) for a in ids)
                      and ids == sorted(set(ids)), 'Artifact selection must be exact and canonical')
        matches = self.evidence.search(rid, {'observation_id': oid})['records']
        registry.need(len(matches) == 1, 'Native observation not available')
        record = matches[0]
        row = record['observation']
        selected = {}
        for artifact in row['artifact_observations']:
            aid = registry.checked_id(artifact['artifact_id'])
            registry.need(aid not in selected, 'Ambiguous original archive identity')
            registry.identity(artifact['archive_sha256'], s.HEX)
            registry.checked_id(artifact['run_id']); registry.checked_id(artifact['run_attempt'])
            registry.identity(artifact['source_sha'], s.SHA)
            registry.need(artifact['availability'] == 'OBSERVED_AVAILABLE' and isinstance(artifact['artifact_name'], str))
            if artifact['expires_at'] is not None:
                registry.timestamp(artifact['expires_at'])
            selected[aid] = artifact
        registry.need(set(ids) <= selected.keys(), 'Artifact is outside native observation')
        return record, [selected[aid] for aid in ids]

    def plan_path(self, plan):
        return self.directory / ('plan-' + registry.digest(registry.canonical(plan)) + '.json')

    def entry_path(self, plan, artifact):
        return self.directory / (self.plan_path(plan).stem + '-' + str(artifact['artifact_id']) + '.json')

    def blob_path(self, artifact):
        return self.directory / (artifact['archive_sha256'] + '.zip')

    def _write(self, path, value):
        raw = registry.canonical(value); expected = registry.digest(raw)
        with output_lock(path):
            if exists(path):
                checked_file(path, expected, read_only=True)
                return False
            with tempfile.NamedTemporaryFile(dir=self.directory, prefix='.retention-', delete=False) as stream:
                scratch = Path(stream.name)
                original = os.fstat(stream.fileno())
                try:
                    stream.write(raw); stream.flush(); os.fsync(stream.fileno())
                    os.fchmod(stream.fileno(), 0o400)
                    publish_atomic_noreplace(scratch, path)
                    checked_file(path, expected, read_only=True)
                finally:
                    cleanup_staged(scratch, original)
        return True

    def retain(self, plan):
        record, selected = self.binding(plan)
        registry.need(record['status'] != 'REVOKED', 'Revoked evidence cannot be retained as usable')
        registry.need(plan['pending_release_sha256'] is not None or
                      registry.timestamp(plan['retain_until']) > datetime.now(timezone.utc), 'Retention request already ended')
        self._write(self.plan_path(plan), plan)
        return self.status(plan, None)

    def _require_plan(self, plan):
        checked_file(self.plan_path(plan), registry.digest(registry.canonical(plan)), read_only=True)
        return self.binding(plan)

    def _entry(self, plan, record, artifact):
        return {'schema': RESULT, 'plan_sha256': registry.digest(registry.canonical(plan)),
                'observation_id': record['id'], 'repository_id': plan['repository_id'],
                'native_receipt_sha256': record['observation']['native_receipt_sha256'],
                'artifact': artifact, 'qualification_conferred': False}

    def _archived(self, plan, record, artifact):
        path = self.entry_path(plan, artifact)
        if not exists(path):
            return 'UNARCHIVED'
        try:
            checked_file(path, registry.digest(registry.canonical(self._entry(plan, record, artifact))), read_only=True)
            checked_file(self.blob_path(artifact), artifact['archive_sha256'], archive=True, read_only=True)
        except (OSError, ValueError, GitHubActionsError):
            return 'ARCHIVE_UNVERIFIABLE'
        return 'VERIFIED_ARCHIVE'

    def _trust(self, record, artifact):
        registry.need(record['status'] != 'REVOKED', 'Native observation revoked')
        row = record['observation']
        trust.guard(row['repository_id'], record['id'], row, artifact)

    def archive(self, plan, client, artifact_ids=None):
        record, selected = self._require_plan(plan)
        if artifact_ids is not None:
            registry.need(isinstance(artifact_ids, list) and artifact_ids and
                          len(artifact_ids) == len(set(artifact_ids)) and
                          all(s.positive(aid) for aid in artifact_ids) and
                          set(artifact_ids) <= {a['artifact_id'] for a in selected},
                          'Archive subset outside reviewed selection')
            selected = [a for a in selected if a['artifact_id'] in artifact_ids]
        row = record['observation']
        registry.need(plan['pending_release_sha256'] is not None or
                      registry.timestamp(plan['retain_until']) > datetime.now(timezone.utc), 'Retention request already ended')
        for artifact in selected:
            self._trust(record, artifact)
            aid = artifact['artifact_id']; path = self.blob_path(artifact)
            with output_lock(path):
                # Already published receipt+blob is idempotent even after expiry;
                # never silently adopt an unrelated file as a native observation.
                status = self._archived(plan, record, artifact)
                if status == 'VERIFIED_ARCHIVE':
                    continue
                registry.need(status == 'UNARCHIVED', 'Corrupt prior archive; preserve it')
                before, state = provider_observation(client, row, artifact)
                registry.need(state == 'AVAILABLE', 'Original provider archive is not available')
                if exists(path):
                    checked_file(path, artifact['archive_sha256'], archive=True, read_only=True)
                    registry.need(path.stat().st_size == before['size_in_bytes'], 'Retained archive size differs')
                else:
                    expected = artifact['archive_sha256']
                    scratch = artifacts.recovery_archive_path(self.directory, before, expected)
                    # Recover a completed read-only stage if the controller died
                    # between chmod and no-replace publication. Never chmod or
                    # open an unexpected read-only partial as writable.
                    readonly_stage = exists(scratch) and not scratch.lstat().st_mode & 0o222
                    if not readonly_stage:
                        try:
                            artifacts.recover_archive(client, row['repository'], aid, scratch,
                                                      expected, before['size_in_bytes'])
                        except artifacts.RecoveryArchiveCorrupt as exc:
                            raise registry.RegistryError('Downloaded archive differs') from exc
                    original = scratch.lstat()
                    try:
                        size = checked_file(scratch, expected, archive=True, read_only=readonly_stage)
                        registry.need(size == before['size_in_bytes'], 'Downloaded archive differs')
                        after, state = provider_observation(client, row, artifact)
                        registry.need(state == 'AVAILABLE' and before == after, 'Provider changed during retention')
                        latest, _ = self._require_plan(plan)
                        self._trust(latest, artifact)
                        scratch.chmod(0o400)
                        publish_atomic_noreplace(scratch, path)
                        checked_file(path, expected, archive=True, read_only=True)
                    finally:
                        cleanup_staged(scratch, original)
                after, state = provider_observation(client, row, artifact)
                registry.need(state == 'AVAILABLE' and before == after, 'Provider changed before recording retention')
                latest, _ = self._require_plan(plan)
                self._trust(latest, artifact)
                self._write(self.entry_path(plan, artifact), self._entry(plan, latest, artifact))
        return self.status(plan, client)

    def recover(self, plan, aid, destination):
        record, selected = self._require_plan(plan)
        artifact = next((a for a in selected if a['artifact_id'] == aid), None)
        registry.need(artifact is not None, 'Archive outside reviewed retention selection')
        self._trust(record, artifact)
        registry.need(self._archived(plan, record, artifact) == 'VERIFIED_ARCHIVE', 'No verified archival copy')
        destination = Path(destination)
        private_directory(destination.parent)
        registry.need(not destination.is_relative_to(self.directory) and
                      not destination.is_relative_to(self.evidence.directory), 'Recovery destination overlaps immutable storage')
        with output_lock(destination):
            registry.need(not exists(destination), 'Recovery destination already exists')
            fd, name = tempfile.mkstemp(dir=destination.parent, prefix='.retention-')
            original = os.fstat(fd); os.close(fd); scratch = Path(name)
            try:
                with self.blob_path(artifact).open('rb') as source, scratch.open('wb') as target:
                    shutil.copyfileobj(source, target, length=1024 * 1024)
                    target.flush(); os.fsync(target.fileno())
                checked_file(scratch, artifact['archive_sha256'], archive=True)
                latest, _ = self._require_plan(plan)
                self._trust(latest, artifact)
                publish_atomic_noreplace(scratch, destination)
                checked_file(destination, artifact['archive_sha256'], archive=True)
            finally:
                cleanup_staged(scratch, original)
        return {'schema': RESULT, 'state': 'ARCHIVE_BYTES_RECOVERED', 'artifact': artifact,
                'destination': str(destination), 'observation_id': record['id'],
                'qualification_conferred': False, 'release_authorized': False}

    def protecting_plans(self, selected):
        """All active references to these bytes, including distinct observations.

        No pruning is implemented: incomplete or corrupt plan inventory refuses
        the report rather than treating missing evidence as deletion authority.
        """
        protected = {a['archive_sha256']: [] for a in selected}
        plans = []
        for path in self.directory.iterdir():
            match = PLAN_FILENAME.fullmatch(path.name)
            if match:
                plans.append((path, match.group(1)))
                registry.need(len(plans) <= MAX_PLANS, 'Retention plan inventory exceeds bounds')
        now = datetime.now(timezone.utc)
        for path, digest in sorted(plans):
            checked_file(path, digest, read_only=True)
            raw = pinned_read(path, digest, limit=65536)
            plan = s.strict_json(raw)
            registry.need(registry.canonical(plan) == raw, 'Noncanonical retained plan')
            _, artifacts = self.binding(plan)
            if plan['pending_release_sha256'] is not None or registry.timestamp(plan['retain_until']) > now:
                for sha in {a['archive_sha256'] for a in artifacts} & protected.keys():
                    protected[sha].append({'plan_sha256': digest, 'pending_release_sha256': plan['pending_release_sha256'],
                                           'retain_until': plan['retain_until']})
        return protected

    def status(self, plan, client):
        record, selected = self._require_plan(plan)
        row = record['observation']; result = []
        holds = self.protecting_plans(selected)
        for artifact in selected:
            scope = artifact_scope(row, artifact)
            archived = self._archived(plan, record, artifact)
            deadline = artifact['expires_at']
            available = 'EXPIRED' if deadline and registry.timestamp(deadline) <= datetime.now(timezone.utc) else 'UNKNOWN'
            if client is not None:
                try:
                    _, available = provider_observation(client, row, artifact)
                except GitHubResourceUnavailable:
                    if available != 'EXPIRED':
                        available = 'UNAVAILABLE_OR_INACCESSIBLE'
                except (GitHubActionsError, OSError):
                    if available != 'EXPIRED':
                        available = 'UNKNOWN'
                except (ValueError, KeyError, TypeError):
                    available = 'IDENTITY_UNVERIFIABLE'
            try:
                self._trust(record, artifact)
            except (ValueError, RuntimeError):
                action = 'TRUST_REVIEW_REQUIRED'
            else:
                if available == 'IDENTITY_UNVERIFIABLE' or archived == 'ARCHIVE_UNVERIFIABLE':
                    action = 'INTEGRITY_REVIEW_REQUIRED'
                elif archived == 'VERIFIED_ARCHIVE':
                    action = 'RECOVER_ARCHIVED_BYTES'
                elif available == 'AVAILABLE':
                    action = 'ARCHIVE_AVAILABLE_BYTES'
                elif available in ('EXPIRED', 'MISSING_FROM_CATALOG'):
                    kinds = {item['kind'] for item in scope}
                    action = ('REGENERATE_AFFECTED_ARTIFACT' if kinds & {'BUILD_OUTPUT', 'SIGNED_RELEASE'} else
                              'REVERIFY_AFFECTED_PROOF' if kinds <= {'QUALIFICATION_PROOF', 'CI24_PROOF'} else
                              'REVIEW_AFFECTED_ARTIFACT')
                else:
                    action = 'REOBSERVE_AFFECTED_ARTIFACT'
            result.append({**artifact, 'provider_availability': available,
                           'archive_availability': archived, 'required_action': action, 'affected_scope': scope,
                           'protecting_plans': holds[artifact['archive_sha256']]})
        return {'schema': RESULT, 'observation_id': record['id'], 'historical_native_decision': row['native_decision'],
                'native_receipt_sha256': row['native_receipt_sha256'], 'registry_status': record['status'],
                'retention_protected': all(holds[a['archive_sha256']] for a in selected),
                'plan_retention_active': plan['pending_release_sha256'] is not None or
                registry.timestamp(plan['retain_until']) > datetime.now(timezone.utc),
                'pending_release_sha256': plan['pending_release_sha256'], 'artifacts': result,
                'qualification_conferred': False, 'dispatch_authorized': False, 'release_authorized': False}


def provider_observation(client, row, artifact):
    slug = row['repository']; aid = artifact['artifact_id']; run_id = artifact['run_id']
    remote = client.repository(slug)
    registry.need(type(remote.get('id')) is int and remote['id'] == row['repository_id'] and
                  str(remote.get('full_name', '')).casefold() == slug.casefold(), 'Repository identity differs')
    raw = client.get_artifact(slug, aid)
    registry.need(raw.get('expired') is True or raw.get('expired') is False, 'Unknown provider expiry')
    run = client.get_run(slug, run_id)
    registry.need(run.get('id') == run_id and run.get('run_attempt') == artifact['run_attempt'], 'Run identity differs')
    # Inspect exact identity even if expired; do not admit the expired artifact.
    try:
        meta = s._metadata({**raw, 'expired': False}, slug, run, exact_id=aid)
        digest = s._digest(meta['digest'])
    except GitHubActionsError as exc:
        raise registry.RegistryError('Provider archive identity is unverifiable') from exc
    registry.need(meta['head_sha'] == artifact['source_sha'] and meta['name'] == artifact['artifact_name'] and
                  digest == artifact['archive_sha256'], 'Original archive identity differs')
    items = [a for a in client.run_artifacts(slug, run_id) if a.get('id') == aid or a.get('name') == meta['name']]
    if items:
        registry.need(len(items) == 1 and items[0]['id'] == aid and items[0]['name'] == meta['name'], 'Archive catalog identity differs')
    original = artifact['expires_at']
    deadline = meta.get('expires_at')
    expired = raw['expired'] or any(value is not None and registry.timestamp(value) <= datetime.now(timezone.utc)
                                    for value in (original, deadline))
    return meta, 'EXPIRED' if expired else ('AVAILABLE' if items else 'MISSING_FROM_CATALOG')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--registry', type=Path, required=True)
    parser.add_argument('--store', type=Path, required=True)
    parser.add_argument('--plan', type=Path, required=True)
    parser.add_argument('--plan-sha256', required=True)
    sub = parser.add_subparsers(dest='action', required=True)
    sub.add_parser('retain')
    archive = sub.add_parser('archive'); archive.add_argument('--artifact-id', type=int, action='append')
    status = sub.add_parser('status'); status.add_argument('--live', action='store_true')
    recover = sub.add_parser('recover'); recover.add_argument('--artifact-id', type=int, required=True)
    recover.add_argument('--destination', type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        plan = s.strict_json(pinned_read(args.plan, args.plan_sha256, limit=65536))
        store = Store(args.store, registry.Registry(args.registry))
        if args.action == 'retain':
            value = store.retain(plan)
        elif args.action == 'recover':
            value = store.recover(plan, args.artifact_id, args.destination)
        elif args.action == 'archive' or args.live:
            from .delivery_pr_merge import _client
            client = _client('auto')
            value = store.archive(plan, client, args.artifact_id) if args.action == 'archive' else store.status(plan, client)
        else:
            value = store.status(plan, None)
        print(json.dumps(value, sort_keys=True)); return 0
    except s.ERRORS + (sqlite3.Error, RuntimeError, OverflowError, TypeError):
        print('QUALIFICATION_RETENTION_REFUSED', file=sys.stderr); return 2


if __name__ == '__main__':
    raise SystemExit(main())
