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
HISTORICAL_REGRESSION_PREFIX = 'docs/qualification-history/'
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
    entry = git_bytes(root, 'ls-tree', '-z', base, '--', name, offline=True)
    if not entry:
        return None
    need(entry.count(b'\0') == 1, 'ambiguous ledger Git path')
    meta, sep, path = entry.rstrip(b'\0').partition(b'\t')
    parts = meta.split()
    need(sep and path == name.encode() and len(parts) == 3 and parts[:2] == [b'100644', b'blob'],
         'unsafe ledger Git entry')
    blob = parts[2].decode('ascii')
    need(int(git_bytes(root, 'cat-file', '-s', blob, offline=True)) <= LIMIT, 'oversized ledger Git blob')
    return git_bytes(root, 'cat-file', 'blob', blob, offline=True)


def parse(raw):
    doc = decode(raw)
    from . import milestone_roadmap as structured
    if isinstance(doc, dict) and doc.get('schema') == structured.SCHEMA:
        fields(doc, 'schema records migration roadmap_events')
        need(len(raw) <= LIMIT, 'oversized structured ledger')
    else:
        fields(doc, 'schema records')
    need(doc['schema'] in (SCHEMA, structured.SCHEMA) and isinstance(doc['records'], list) and 0 < len(doc['records']) <= 2000,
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
    if doc['schema'] == structured.SCHEMA:
        structured.evaluate(doc)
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
    from . import milestone_partitions as partitions
    old_files = partitions.tree_files(root, base)
    new_files = partitions.proposed_files(root, old_files, head=head, committed=committed,
                                          payload=payload, deleted=deleted)
    if old_files:
        result = partitions.append_review(root, base=base, head=head, old_raw=old_raw, new_raw=new_raw,
            old_files=old_files, new_files=new_files, candidate=candidate, commit_paths=commit_paths,
            committed=committed, payload=payload)
        need(git_bytes(root, 'rev-parse', '--verify', 'HEAD').decode().strip() == head and
             candidate(LEDGER) == new_raw and partitions.proposed_files(root, old_files, head=head,
                 committed=committed, payload=payload, deleted=deleted) == new_files,
             'Source changed during partition review')
        return result
    if new_files:
        need(old_raw is not None and new_raw is not None and set(new_files) == {partitions.MARKER},
             'Partition migration must be separately reviewed before appending partition records')
        need(commit_paths is None or partitions.MARKER in commit_paths, 'Partition enrollment excluded from native commit')
    if old_raw is None and new_raw is None:
        return None
    need(new_raw is not None, 'enrolled milestone ledger removed')
    need(commit_paths is None or LEDGER in commit_paths, 'milestone ledger excluded from native commit paths')
    from . import milestone_roadmap as structured
    old_doc = None if old_raw is None else parse(old_raw)
    new_doc = parse(new_raw)
    old = [] if old_doc is None else old_doc['records']
    records = new_doc['records']
    need(len(records) > len(old) and records[:len(old)] == old, 'milestone ledger must preserve history and append a record')
    # All structured evidence uses the same exact candidate/commit view as
    # legacy regression evidence. Never accept a proof outside commit paths.
    def roadmap_file(path):
        raw = candidate(path)
        need(commit_paths is None or path in commit_paths or git_file(root, base, path) == raw,
             'uncommitted structured roadmap evidence')
        return raw
    if old_doc is not None:
        structured.verify(old_doc, lambda path: git_file(root, base, path))
    structured.check_transition(old_doc, new_doc, old_raw, roadmap_file)
    if new_files:
        need(new_doc['schema'] == structured.SCHEMA, 'Partition enrollment requires structured ledger')
        marker = partitions.enrollment(new_files[partitions.MARKER], new_raw, roadmap_file)
        need(marker['source_base'] == base, 'Partition enrollment preimage mismatch')
    # Every appended row binds the reviewed base, including cumulative batches.
    prior = old[-1] if old else None
    improvements_hash = None
    appended = records[len(old):]
    for index, rec in enumerate(appended):
        need(rec['base'] == base, 'milestone record base mismatch')
        if prior:
            previous = {row['id']:row for row in prior['roadmap']}
            current = {row['id']:row for row in rec['roadmap']}
            need(all(key in current and current[key]['name'] == row['name'] for key,row in previous.items()),
                 'roadmap history removed or renamed')
            unresolved = {row['id'] for row in prior['issues'] if row['state'] in ('OPEN','DEFERRED','SOURCE_FIXED_PENDING_ACCEPTANCE')}
            need(unresolved <= {row['id'] for row in rec['issues']}, 'unresolved issue dropped')
        for evidence in rec['regression']:
            path, pin = evidence['path'], evidence['sha256']
            current_bytes = candidate(path)
            current_pin = digest(current_bytes)
            if current_pin != pin:
                # Cumulative private histories may have evolved a regression
                # fixture before publication. Preserve the original record and
                # exact source bytes, and require explicit successor evidence
                # for the actual current file. Never accept a historical copy
                # as the latest test or recursively supersede archive bytes.
                need(not path.startswith(HISTORICAL_REGRESSION_PREFIX), 'historical regression source digest mismatch')
                archive = HISTORICAL_REGRESSION_PREFIX + pin + '.source.txt'
                successors = [item for later in appended[index+1:] for item in later['regression']]
                need(any(item['path'] == path and item['sha256'] == current_pin for item in successors)
                     and any(item['path'] == archive and item['sha256'] == pin for item in successors),
                     'regression source digest mismatch')
                need(digest(candidate(archive)) == pin, 'historical regression source digest mismatch')
                need(commit_paths is None or archive in commit_paths or
                     git_file(root, base, archive) == candidate(archive), 'uncommitted historical regression source')
            need(commit_paths is None or path in commit_paths or
                 git_file(root, base, path) == current_bytes, 'uncommitted regression source')
        if rec['improvements']['state'] == 'UPDATED':
            old_improvements = git_file(root, base, IMPROVEMENTS) or b''
            new_improvements = candidate(IMPROVEMENTS)
            need(new_improvements.startswith(old_improvements) and len(new_improvements) > len(old_improvements), 'improvements history not appended')
            improvements_hash = digest(new_improvements)
            need(commit_paths is None or IMPROVEMENTS in commit_paths, 'improvements ledger excluded from native commit')
        prior = rec
    need(git_bytes(root, 'rev-parse', '--verify', 'HEAD').decode().strip() == head, 'source changed during ledger review')
    need(candidate(LEDGER) == new_raw and partitions.proposed_files(root, old_files, head=head,
         committed=committed, payload=payload, deleted=deleted) == new_files, 'ledger changed during review')
    active = [row for row in records[-1]['roadmap'] if row['implementation'] != 'SUPERSEDED']
    result = {'schema': 'devtool.milestone-ledger-observation.v1', 'base': base, 'head': head,
            'committed_inventory': committed, 'proposed_payload': payload is not None,
            'improvements_sha256': improvements_hash,
            'ledger_sha256': digest(new_raw), 'record_count': len(records),
            'new_milestones': [row['milestone'] for row in records[len(old):]], 'roadmap': records[-1]['roadmap'],
            'source_complete': sum(row['implementation'] == 'SOURCE_COMPLETE' for row in active),
            'total': len(active), 'acceptance_verified': False, 'next': records[-1]['next']}
    if new_doc['schema'] == structured.SCHEMA:
        plan = structured.project(new_doc)
        if new_files:
            projection = partitions.view(root, new_raw, new_files, roadmap_file, ancestor=head if committed else base)
            plan['partitioned'] = True
            result.update(partitioned=True, ledger_sha256=projection['ledger_sha256'])
        result.update(roadmap_plan=plan, legacy_next=result['next'], next=plan['next'])
    return result


def review_package(root, manifest, payload):
    """Review the exact package postimage before preparation or test execution."""
    from .launcher_validation_contract import deletion_paths
    from .launcher_v4_package import PackageError
    try:
        return check(root, base=manifest['source']['source_sha'], payload=payload,
                     deleted=deletion_paths(manifest))
    except (ValueError, RuntimeError, OSError) as exc:
        raise PackageError('Milestone ledger preflight refused', code='MILESTONE_LEDGER_PREFLIGHT_REFUSED') from exc


def roadmap_plan(root, *, commit):
    """Read-only source-bound inspection, including unreviewed v1 projections."""
    from . import milestone_roadmap as structured
    root = Path(root).resolve(strict=True)
    need(isinstance(commit, str) and GIT.fullmatch(commit), 'invalid roadmap commit')
    actual = git_bytes(root, 'rev-parse', '--verify', commit + '^{commit}').decode().strip()
    need(actual == commit, 'roadmap commit identity mismatch')
    tree = git_bytes(root, 'rev-parse', '--verify', commit + '^{tree}').decode().strip()
    raw = git_file(root, commit, LEDGER)
    need(raw is not None, 'repository not enrolled')
    doc = parse(raw)
    structured.verify(doc, lambda path: git_file(root, commit, path))
    from . import milestone_partitions as partitions
    partition = partitions.view(root, raw, partitions.tree_files(root, commit),
                                lambda path: git_file(root, commit, path), ancestor=commit)
    result = structured.project(doc, effective=partition['effective'] if partition else None)
    result.update(commit=commit, tree=tree, ledger_sha256=partition['ledger_sha256'] if partition else digest(raw))
    if partition:
        result.update(partitioned=True, partition_records=partition['pins'])
    result['plan_sha256'] = structured.pin(result)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--base', required=True, help='Reviewed preimage commit SHA')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--working-tree', action='store_true', help='Review proposed uncommitted bytes, not committed inventory')
    mode.add_argument('--plan', action='store_true', help='Inspect structured roadmap at the exact --base commit; read-only')
    args = parser.parse_args(argv)
    try:
        result = roadmap_plan(args.repo, commit=args.base) if args.plan else check(
            args.repo, base=args.base, committed=not args.working_tree)
        need(result is not None, 'repository not enrolled')
    except (ValueError, OSError, RuntimeError):
        print(json.dumps({'state':'REFUSED', 'acceptance_verified':False}))
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())


def reviewed_successor_continuity(root, binding):
    """Both Git parents remain authoritative historical evidence.

    The ordinary overlay ledger gate is unchanged. A reviewed two-parent merge
    may add the other parent's records before the predecessor's rows, but may
    not drop or silently rewrite those rows. An additive rebase must carry the
    exact historical predecessor ledger blob in its content-addressed archive.
    This observes source continuity only, not behavioral qualification.
    """
    from .launcher_v4_package import MERGE_SUCCESSOR_SCHEMA, merge_binding
    m = merge_binding(binding)
    need(m['schema'] == MERGE_SUCCESSOR_SCHEMA, 'explicit reviewed successor ledger required')
    from .partition_publication import reviewed_merge
    admitted = reviewed_merge(root, m)
    if admitted is not None:
        return admitted
    return _two_parent_continuity(root, m, require_new_record=True)


def integration_continuity(root, *, left, right, merged):
    """Source-only continuity for a private campaign merge, not PR admission.

    The exact two-parent Git object is required. Unlike an admitted PR
    successor, a private composition may preserve both complete histories
    without adding another delivery record. No acceptance is inferred.
    """
    need(all(isinstance(x, str) and GIT.fullmatch(x) for x in (left, right, merged))
         and len({left, right, merged}) == 3, 'invalid campaign merge identity')
    need(git_bytes(root, 'rev-list', '--parents', '-n', '1', merged).decode().strip()
         == f'{merged} {left} {right}', 'campaign merge parents differ')
    return _two_parent_continuity(root, {'base_commit': left, 'upstream_commit': right,
                                        'merge_commit': merged}, require_new_record=False)


def _two_parent_continuity(root, m, *, require_new_record):
    from . import milestone_partitions as partitions
    partition = partitions.merge_review(root, m['base_commit'], m['upstream_commit'], m['merge_commit'],
                                        require_new_record=require_new_record)
    if partition is not None:
        return partition
    base_raw = git_file(root, m['base_commit'], LEDGER)
    old_raw = git_file(root, m['upstream_commit'], LEDGER)
    new_raw = git_file(root, m['merge_commit'], LEDGER)
    if base_raw is None and old_raw is None and new_raw is None:
        return None
    need(new_raw is not None, 'enrolled reviewed successor ledger removed')
    from . import milestone_roadmap as structured
    base_doc = parse(base_raw) if base_raw else None
    old_doc = parse(old_raw) if old_raw else None
    new_doc = parse(new_raw)
    base = base_doc['records'] if base_doc else []
    old = old_doc['records'] if old_doc else []
    new = new_doc['records']
    for parent, parent_doc in (('base_commit', base_doc), ('upstream_commit', old_doc)):
        if parent_doc is not None:
            structured.verify(parent_doc, lambda path: git_file(root, m[parent], path))
    structured.check_merge(base_doc, old_doc, new_doc, lambda path: git_file(root, m['merge_commit'], path))
    need(new[:len(base)] == base, 'reviewed successor changed base ledger history')
    by_id = {row['milestone']: row for row in new}
    indexes = {row['milestone']: i for i, row in enumerate(new)}
    need(all(row['milestone'] in by_id for row in old), 'reviewed successor dropped predecessor ledger record')
    positions = [indexes[row['milestone']] for row in old]
    need(positions == sorted(positions), 'reviewed successor reordered predecessor ledger records')
    changed = [row for row in old if row != by_id[row['milestone']]]
    archive = None
    if changed:
        archive = HISTORICAL_REGRESSION_PREFIX+'ledgers/'+digest(old_raw)+'.json'
        need(git_file(root, m['merge_commit'], archive) == old_raw,
             'reviewed successor lacks exact historical predecessor ledger')
        for row in changed:
            current = by_id[row['milestone']]
            need(all(current[k] == row[k] for k in row if k not in ('base','issues','roadmap'))
                 and current['base'] in (row['base'], m['base_commit']),
                 'reviewed successor changed immutable predecessor record')
            for name, key in (('issues','id'),('roadmap','id')):
                original = {item[key]:item for item in row[name]}
                revised = {item[key]:item for item in current[name]}
                need(all(revised.get(k) == item for k,item in original.items()),
                     'reviewed successor changed historical issue or roadmap record')
    previous_ids = {row['milestone'] for row in base+old}
    if require_new_record:
        need(any(row['milestone'] not in previous_ids for row in new), 'reviewed successor must append new ledger evidence')
    else:
        # Source-only integration preserves the unresolved obligations and
        # positive source status of both parents; never let the last parallel
        # record silently erase another lane's progress.
        current = {row['id']: row for row in new[-1]['roadmap']}
        current_issues = {row['id'] for row in new[-1]['issues']}
        parent_status = {}
        for history in (base, old):
            for row in history[-1]['roadmap'] if history else ():
                parent_status.setdefault(row['id'], set()).add(row['implementation'])
        for key, row in current.items():
            if row['implementation'] in ('SOURCE_COMPLETE', 'SUPERSEDED'):
                need(row['implementation'] in parent_status.get(key, set()),
                     'campaign integration invents completed or superseded source status')
        for history in (base, old):
            if not history:
                continue
            for row in history[-1]['roadmap']:
                actual = current.get(row['id'])
                need(actual is not None and actual['name'] == row['name'],
                     'campaign integration drops or renames roadmap obligation')
                if row['implementation'] in ('SOURCE_COMPLETE', 'SUPERSEDED'):
                    need(actual['implementation'] == row['implementation'],
                         'campaign integration loses completed or superseded source status')
                elif row['implementation'] == 'PARTIAL':
                    need(actual['implementation'] in ('PARTIAL', 'SOURCE_COMPLETE'),
                         'campaign integration loses partial source status')
            need(all(row['id'] in current_issues for row in history[-1]['issues']
                     if row['state'] in ('OPEN', 'DEFERRED', 'SOURCE_FIXED_PENDING_ACCEPTANCE')),
                 'campaign integration drops unresolved issue')
    # Enforce exact evidence in the candidate or the same explicit historical
    # source + later successor pairing used by the ordinary ledger validator.
    base_ids = {x['milestone'] for x in base}
    for index, row in enumerate(new):
        from_base = row['milestone'] in base_ids
        if from_base and require_new_record:
            continue
        for evidence in row['regression']:
            path, pin = evidence['path'], evidence['sha256']
            raw = git_file(root,m['merge_commit'],path)
            if from_base and raw == git_file(root, m['base_commit'], path):
                continue
            need(raw is not None,'reviewed successor regression source absent')
            current_pin = digest(raw)
            if current_pin != pin:
                historical = HISTORICAL_REGRESSION_PREFIX+pin+'.source.txt'
                following = [item for later in new[index+1:] for item in later['regression']]
                need(not path.startswith(HISTORICAL_REGRESSION_PREFIX)
                     and any(item['path']==path and item['sha256']==current_pin for item in following)
                     and any(item['path']==historical and item['sha256']==pin for item in following)
                     and digest(git_file(root,m['merge_commit'],historical) or b'')==pin,
                     'reviewed successor regression source digest mismatch')
    for parent in ('base_commit','upstream_commit'):
        raw=git_file(root,m[parent],IMPROVEMENTS)
        if raw is not None:
            result=git_file(root,m['merge_commit'],IMPROVEMENTS)
            need(result is not None, 'reviewed successor improvements history removed')
            if not result.startswith(raw):
                archived = HISTORICAL_REGRESSION_PREFIX+'ledgers/'+digest(raw)+'.md'
                need(git_file(root,m['merge_commit'],archived)==raw,
                     'reviewed successor lacks exact historical improvements')
                lines = iter(result.splitlines(keepends=True))
                need(all(any(line == old_line for line in lines) for old_line in raw.splitlines(keepends=True)),
                     'reviewed successor improvements history changed')
    return {'source_continuity':True,'historical_predecessor_ledger':archive,
            'record_count':len(new),'acceptance_verified':False}
