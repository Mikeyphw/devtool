"""Read-only native milestone acceptance inventory, not qualification authority.

An enrolled repository carries this append-only ledger in its own Git tree.
The gate checks the proposed record against the actual preimage and source
bytes; it never edits a ledger, runs a claimed test, or grants CI acceptance.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat

from .native_source_identity import git_bytes

LEDGER = 'docs/DEVTOOL_MILESTONE_LEDGER.json'
IMPROVEMENTS = 'docs/DEVTOOL_IMPROVEMENTS.md'
SCHEMA = 'devtool.milestone-ledger.v1'
LIMIT = 4 * 1024 * 1024
ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,79}\Z')
SHA = re.compile(r'[0-9a-f]{64}\Z')
GIT = re.compile(r'[0-9a-f]{40}\Z')
STATES = {'OPEN', 'SOURCE_FIXED_PENDING_ACCEPTANCE', 'DEFERRED', 'OPERATOR_ERROR', 'NOT_REPRODUCED'}
ROADMAP = {'PLANNED', 'READY', 'IN_PROGRESS', 'PARTIAL', 'SOURCE_COMPLETE', 'REGRESSED', 'SUPERSEDED'}


class LedgerError(ValueError):
    pass


def need(value, reason):
    if not value:
        raise LedgerError(reason)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def decode(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            need(key not in result, 'duplicate ledger key')
            result[key] = value
        return result
    def bad(_):
        raise LedgerError('invalid numeric value')
    try:
        value = json.loads(raw, object_pairs_hook=pairs, parse_constant=bad)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise LedgerError('malformed ledger') from exc
    return value


def fields(value, names):
    need(isinstance(value, dict) and set(value) == set(names.split()), 'invalid ledger fields')


def text(value):
    return isinstance(value, str) and 1 <= len(value.strip()) <= 1000 and all(ord(c) >= 32 for c in value)


def identifier(value):
    return isinstance(value, str) and ID.fullmatch(value) is not None


def safe_path(value):
    return (isinstance(value, str) and 0 < len(value) <= 240 and not value.startswith('/')
            and '\\' not in value and all(ord(c) >= 32 for c in value)
            and PurePosixPath(value).as_posix() == value
            and not any(p.lower() in ('.', '..', '.git', '') for p in value.split('/')))


def read_file(root, name, *, optional=False):
    need(safe_path(name), 'unsafe ledger evidence path')
    path = root / name
    # Check every parent, and use a nonblocking no-follow leaf descriptor.
    for parent in path.parents:
        if parent == root:
            break
        need(not parent.is_symlink(), 'unsafe ledger parent')
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, 'O_NOFOLLOW', 0))
    except FileNotFoundError:
        if optional:
            return None
        raise LedgerError('required ledger file missing') from None
    with os.fdopen(fd, 'rb') as stream:
        first = os.fstat(stream.fileno())
        need(stat.S_ISREG(first.st_mode) and first.st_size <= LIMIT, 'unsafe or oversized ledger file')
        raw = stream.read(LIMIT + 1)
        last = os.fstat(stream.fileno())
        need(len(raw) == first.st_size and (first.st_size, first.st_mtime_ns, first.st_ctime_ns) ==
             (last.st_size, last.st_mtime_ns, last.st_ctime_ns), 'ledger file changed during read')
    return raw


def git_file(root, base, name):
    entry = git_bytes(root, 'ls-tree', '-z', base, '--', name)
    if not entry:
        return None
    need(entry.count(b'\0') == 1, 'ambiguous ledger Git path')
    meta, sep, path = entry.rstrip(b'\0').partition(b'\t')
    parts = meta.split()
    need(sep and path == name.encode() and len(parts) == 3 and parts[:2] == [b'100644', b'blob'],
         'unsafe ledger Git entry')
    blob = parts[2].decode('ascii')
    need(int(git_bytes(root, 'cat-file', '-s', blob)) <= LIMIT, 'oversized ledger Git blob')
    return git_bytes(root, 'cat-file', 'blob', blob)


def parse(raw):
    doc = decode(raw)
    fields(doc, 'schema records')
    need(doc['schema'] == SCHEMA and isinstance(doc['records'], list) and 0 < len(doc['records']) <= 2000,
         'invalid ledger schema or inventory')
    seen = set()
    for rec in doc['records']:
        fields(rec, 'milestone base scope issues no_new_defects regression roadmap next improvements')
        need(identifier(rec['milestone']) and rec['milestone'] not in seen, 'duplicate or invalid milestone')
        seen.add(rec['milestone'])
        need(isinstance(rec['base'], str) and GIT.fullmatch(rec['base']), 'invalid ledger base')
        need(text(rec['scope']) and type(rec['no_new_defects']) is bool, 'missing evidence scope or defect inventory decision')
        need(isinstance(rec['issues'], list), 'missing issue inventory')
        issues = set()
        for issue in rec['issues']:
            fields(issue, 'id state reason next')
            need(identifier(issue['id']) and issue['id'] not in issues and isinstance(issue['state'], str)
                 and issue['state'] in STATES and text(issue['reason']) and text(issue['next']), 'invalid issue disposition')
            issues.add(issue['id'])
        need(rec['issues'] or rec['no_new_defects'], 'unaccounted defects')
        need(isinstance(rec['regression'], list) and rec['regression'], 'missing regression evidence inventory')
        evidence = set()
        for row in rec['regression']:
            fields(row, 'path sha256 scope')
            need(safe_path(row['path']) and row['path'] not in evidence and row['path'] not in (LEDGER, IMPROVEMENTS)
                 and isinstance(row['sha256'], str) and SHA.fullmatch(row['sha256']) and text(row['scope']), 'invalid regression reference')
            evidence.add(row['path'])
        need(isinstance(rec['roadmap'], list) and rec['roadmap'], 'missing roadmap')
        ids = set()
        for row in rec['roadmap']:
            fields(row, 'id name implementation acceptance dependency')
            need(identifier(row['id']) and row['id'] not in ids and text(row['name']) and
                 isinstance(row['implementation'], str) and row['implementation'] in ROADMAP and
                 row['acceptance'] == 'PENDING' and text(row['dependency']), 'invalid roadmap or unsupported acceptance claim')
            ids.add(row['id'])
        need(rec['milestone'] in ids and (rec['next'] is None or (identifier(rec['next']) and rec['next'] in ids
             and rec['next'] != rec['milestone'])), 'invalid roadmap selection')
        update = rec['improvements']
        fields(update, 'state reason')
        need(update['state'] in ('UPDATED', 'DEFERRED') and text(update['reason']), 'missing improvements disposition')
    return doc


def check(root, *, base=None, commit_paths=None, committed=False, payload=None, deleted=()):
    root = Path(root).resolve(strict=True)
    head = git_bytes(root, 'rev-parse', '--verify', 'HEAD').decode().strip()
    base = head if base is None else base
    need(isinstance(base, str) and GIT.fullmatch(base), 'invalid reviewed base')
    need(not (committed and payload is not None), 'conflicting milestone observation modes')
    if committed:
        git_bytes(root, 'merge-base', '--is-ancestor', base, head)
    old_raw = git_file(root, base, LEDGER)
    def candidate(name, *, optional=False):
        if payload is not None:
            raw = None if name in deleted else payload[name] if name in payload else git_file(root, base, name)
            need(raw is not None or optional, 'required proposed ledger file missing')
            need(raw is None or isinstance(raw, bytes) and len(raw) <= LIMIT, 'unsafe proposed ledger bytes')
            return raw
        if committed:
            raw = git_file(root, head, name)
            need(raw is not None or optional, 'required committed ledger file missing')
            return raw
        return read_file(root, name, optional=optional)
    new_raw = candidate(LEDGER, optional=True)
    if old_raw is None and new_raw is None:
        return None
    need(new_raw is not None, 'enrolled milestone ledger removed')
    need(commit_paths is None or LEDGER in commit_paths, 'milestone ledger excluded from native commit paths')
    old = [] if old_raw is None else parse(old_raw)['records']
    records = parse(new_raw)['records']
    need(len(records) > len(old) and records[:len(old)] == old, 'milestone ledger must preserve history and append a record')
    # Every appended row binds the reviewed base, including cumulative batches.
    prior = old[-1] if old else None
    improvements_hash = None
    for rec in records[len(old):]:
        need(rec['base'] == base, 'milestone record base mismatch')
        if prior:
            previous = {row['id']:row for row in prior['roadmap']}
            current = {row['id']:row for row in rec['roadmap']}
            need(all(key in current and current[key]['name'] == row['name'] for key,row in previous.items()),
                 'roadmap history removed or renamed')
            unresolved = {row['id'] for row in prior['issues'] if row['state'] in ('OPEN','DEFERRED','SOURCE_FIXED_PENDING_ACCEPTANCE')}
            need(unresolved <= {row['id'] for row in rec['issues']}, 'unresolved issue dropped')
        for evidence in rec['regression']:
            need(digest(candidate(evidence['path'])) == evidence['sha256'], 'regression source digest mismatch')
            need(commit_paths is None or evidence['path'] in commit_paths or
                 git_file(root, base, evidence['path']) == candidate(evidence['path']), 'uncommitted regression source')
        if rec['improvements']['state'] == 'UPDATED':
            old_doc = git_file(root, base, IMPROVEMENTS) or b''
            new_doc = candidate(IMPROVEMENTS)
            need(new_doc.startswith(old_doc) and len(new_doc) > len(old_doc), 'improvements history not appended')
            improvements_hash = digest(new_doc)
            need(commit_paths is None or IMPROVEMENTS in commit_paths, 'improvements ledger excluded from native commit')
        prior = rec
    need(git_bytes(root, 'rev-parse', '--verify', 'HEAD').decode().strip() == head, 'source changed during ledger review')
    need(candidate(LEDGER) == new_raw, 'ledger changed during review')
    active = [row for row in records[-1]['roadmap'] if row['implementation'] != 'SUPERSEDED']
    return {'schema': 'devtool.milestone-ledger-observation.v1', 'base': base, 'head': head,
            'committed_inventory': committed, 'proposed_payload': payload is not None,
            'improvements_sha256': improvements_hash,
            'ledger_sha256': digest(new_raw), 'record_count': len(records),
            'new_milestones': [row['milestone'] for row in records[len(old):]], 'roadmap': records[-1]['roadmap'],
            'source_complete': sum(row['implementation'] == 'SOURCE_COMPLETE' for row in active),
            'total': len(active), 'acceptance_verified': False, 'next': records[-1]['next']}


def review_package(root, manifest, payload):
    """Review the exact package postimage before preparation or test execution."""
    from .launcher_validation_contract import deletion_paths
    from .launcher_v4_package import PackageError
    try:
        return check(root, base=manifest['source']['source_sha'], payload=payload,
                     deleted=deletion_paths(manifest))
    except (ValueError, RuntimeError, OSError) as exc:
        raise PackageError('Milestone ledger preflight refused', code='MILESTONE_LEDGER_PREFLIGHT_REFUSED') from exc


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--base', required=True, help='Reviewed preimage commit SHA')
    parser.add_argument('--working-tree', action='store_true', help='Review proposed uncommitted bytes, not committed inventory')
    args = parser.parse_args(argv)
    try:
        result = check(args.repo, base=args.base, committed=not args.working_tree)
        need(result is not None, 'repository not enrolled')
    except (ValueError, OSError, RuntimeError):
        print(json.dumps({'state':'REFUSED', 'acceptance_verified':False}))
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
