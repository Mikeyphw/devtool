"""Additive partitioned append format for the native milestone ledger.

The existing structured ledger is the immutable anchor. Separate records are
native append operations, not a second roadmap or qualification authority.
Migration, schema changes and shared improvements edits remain serial. A
partitioned record may change only its own source status and issue inventory.
"""
from __future__ import annotations

from copy import deepcopy
import stat

from . import milestone_ledger as ledger, milestone_roadmap as roadmap
from .native_source_identity import git_bytes

PREFIX = 'docs/qualification-ledger/'
MARKER = PREFIX + 'enrollment.json'
RECORDS = PREFIX + 'records/'
SCHEMA = 'devtool.milestone-ledger-partitions.v1'
RECORD = 'devtool.milestone-ledger-partition-record.v1'
MAX_RECORDS = 256

need = ledger.need


def record_path(mid):
    need(ledger.identifier(mid) and '..' not in mid and not mid.endswith('.'), 'Invalid partition milestone')
    return RECORDS + mid + '.json'


def _path(path):
    if path == MARKER:
        return
    need(path.startswith(RECORDS) and path.endswith('.json') and
         record_path(path[len(RECORDS):-5]) == path, 'Unexpected ledger partition path')


def _bounded(files):
    need(len(files) <= MAX_RECORDS + 1 and sum(len(raw) for raw in files.values()) <= ledger.LIMIT,
         'Partition inventory exceeds bounded retention')
    for path in files:
        _path(path)
    return files


def tree_files(root, commit):
    files = {}
    for entry in git_bytes(root, 'ls-tree', '-r', '-z', commit, '--', PREFIX.rstrip('/'), offline=True).split(b'\0'):
        if not entry:
            continue
        meta, _, path = entry.partition(b'\t')
        name = path.decode('utf-8', errors='strict')
        _path(name)
        need(meta.split()[:2] == [b'100644', b'blob'], 'Unsafe ledger partition Git mode')
        files[name] = ledger.git_file(root, commit, name)
        _bounded(files)
    return files


def working_files(root):
    folder = root / PREFIX.rstrip('/')
    need(not any(p.is_symlink() for p in (folder, folder.parent)), 'Unsafe ledger partition directory')
    if not folder.exists():
        return {}
    need(folder.is_dir(), 'Unsafe ledger partition directory')
    paths = []
    for child in folder.iterdir():
        if child.name == 'records':
            need(child.is_dir() and not child.is_symlink(), 'Unsafe ledger partition directory')
            paths.extend(child.iterdir())
        else:
            paths.append(child)
        need(len(paths) <= MAX_RECORDS + 1, 'Partition inventory exceeds bounded retention')
    files = {}
    for child in paths:
        name = child.relative_to(root).as_posix()
        _path(name)
        info = child.lstat()
        need(stat.S_ISREG(info.st_mode) and not info.st_mode & 0o111, 'Unsafe ledger partition file mode')
        files[name] = ledger.read_file(root, name)
        _bounded(files)
    return files


def proposed_files(root, base_files, *, head, committed, payload, deleted):
    if committed:
        return tree_files(root, head)
    if payload is None:
        return working_files(root)
    files = dict(base_files)
    for path in deleted:
        if path.startswith(PREFIX) or path == PREFIX.rstrip('/'):
            _path(path)
            files.pop(path, None)
    for path, raw in payload.items():
        if path.startswith(PREFIX) or path == PREFIX.rstrip('/'):
            _path(path)
            need(isinstance(raw, bytes), 'Invalid partition bytes')
            files[path] = raw
    return _bounded(files)


def enrollment(raw, anchor_raw, read):
    marker = ledger.decode(raw)
    ledger.fields(marker, 'schema anchor_sha256 source_base review')
    need(marker['schema'] == SCHEMA and marker['anchor_sha256'] == ledger.digest(anchor_raw) and
         isinstance(marker['source_base'], str) and ledger.GIT.fullmatch(marker['source_base']),
         'Partition enrollment does not bind exact anchor')
    roadmap.ref(marker['review'], '.json')
    roadmap._verify_review(marker['review'], {k: v for k, v in marker.items() if k != 'review'}, read)
    return marker


def pins(files):
    return {path: ledger.digest(raw) for path, raw in sorted(files.items()) if path != MARKER}


def _map(rows):
    return {row['id']: deepcopy(row) for row in rows}


def _delta(before, record):
    """Only the recorded milestone may change; no hidden shared schema edit."""
    roster = _map(before['roadmap']); current = _map(record['roadmap'])
    mid = record['milestone']
    need(set(roster) == set(current) and mid in roster, 'Partition changes roadmap roster')
    for key in roster:
        old, new = roster[key], current[key]
        need({k: v for k, v in old.items() if k != 'implementation'} ==
             {k: v for k, v in new.items() if k != 'implementation'}, 'Partition changes roadmap definition')
        if key != mid:
            need(old == new, 'Partition changes another milestone')
        else:
            need(old['implementation'] != 'SUPERSEDED' and new['implementation'] != 'SUPERSEDED',
                 'Partition changes supersession; serial review required')
    old_issues = _map(before['issues']); new_issues = _map(record['issues'])
    need(old_issues.keys() <= new_issues.keys(), 'Partition drops historical issue')
    need(record['improvements']['state'] == 'DEFERRED', 'Partition cannot update shared improvements')
    changes = [('roadmap', mid, roster[mid], current[mid])]
    changes.extend(('issues', key, old_issues.get(key), value) for key, value in new_issues.items()
                   if old_issues.get(key) != value)
    return changes


def _apply(initial, ordered, deltas):
    effective = {'roadmap': _map(initial['roadmap']), 'issues': _map(initial['issues'])}
    for path in ordered:
        for section, key, previous, value in deltas[path]:
            need(effective[section].get(key) == previous, 'Conflicting concurrent partition changes')
            effective[section][key] = deepcopy(value)
    return {k: list(v.values()) for k, v in effective.items()}


def view(root, anchor_raw, files, read, *, ancestor):
    """Reconstruct the native ledger view; historical raw records never change."""
    if not files:
        return None
    need(MARKER in files and anchor_raw is not None, 'Unenrolled ledger partitions')
    doc = ledger.parse(anchor_raw)
    need(doc['schema'] == roadmap.SCHEMA, 'Partition enrollment requires structured ledger')
    roadmap.verify(doc, read)
    marker = enrollment(files[MARKER], anchor_raw, read)
    git_bytes(root, 'merge-base', '--is-ancestor', marker['source_base'], ancestor, offline=True)
    all_pins = pins(files)
    parsed = {}
    ids = {row['milestone'].casefold() for row in doc['records']}
    for path, raw in files.items():
        if path == MARKER:
            continue
        entry = ledger.decode(raw)
        ledger.fields(entry, 'schema anchor_sha256 predecessors record')
        need(entry['schema'] == RECORD and entry['anchor_sha256'] == marker['anchor_sha256'],
             'Partition record anchor mismatch')
        # Apply the existing native record grammar without synthesizing history.
        record = ledger.parse(roadmap.canonical({'schema': ledger.SCHEMA, 'records': [entry['record']]}))['records'][0]
        mid = record['milestone']
        need(path == record_path(mid) and mid.casefold() not in ids, 'Duplicate or misnamed partition milestone')
        ids.add(mid.casefold())
        previous = entry['predecessors']
        need(isinstance(previous, dict) and len(previous) < MAX_RECORDS and
             path not in previous and all(all_pins.get(key) == pin for key, pin in previous.items()),
             'Missing or changed predecessor partition')
        need(all(isinstance(pin, str) and ledger.SHA.fullmatch(pin) for pin in previous.values()),
             'Invalid predecessor partition digest')
        # The actual record preimage is retained in Git. A self-declared list
        # cannot hide a previous record or adopt an unrelated branch history.
        base = record['base']
        git_bytes(root, 'merge-base', '--is-ancestor', base, ancestor, offline=True)
        base_files = tree_files(root, base)
        need(base_files.get(MARKER) == files[MARKER] and pins(base_files) == previous and
             ledger.git_file(root, base, ledger.LEDGER) == anchor_raw, 'Partition predecessor differs from actual Git base')
        parsed[path] = entry
    ordered = sorted(parsed, key=lambda path: (len(parsed[path]['predecessors']), path))
    deltas = {}
    initial = doc['records'][-1]
    for path in ordered:
        entry = parsed[path]
        prior = entry['predecessors']
        need(all(key in deltas and set(parsed[key]['predecessors']) <= set(prior) for key in prior),
             'Partition history is cyclic or not transitively closed')
        before = _apply(initial, [key for key in ordered if key in prior], deltas)
        deltas[path] = _delta(before, entry['record'])
        # Partition regression bytes remain exact until a separately reviewed
        # serial consolidation supports historical successor evidence.
        for item in entry['record']['regression']:
            actual = read(item['path'])
            need(actual is not None and ledger.digest(actual) == item['sha256'], 'Partition regression source drift')
    effective = _apply(initial, ordered, deltas)
    return {'anchor': doc, 'marker': marker, 'pins': all_pins, 'ordered': ordered,
            'records': [parsed[path]['record'] for path in ordered], 'effective': effective,
            'ledger_sha256': roadmap.pin({'anchor': ledger.digest(anchor_raw), 'files': {
                path: ledger.digest(raw) for path, raw in sorted(files.items())}})}


def append_review(root, *, base, head, old_raw, new_raw, old_files, new_files, candidate, commit_paths, committed, payload):
    need(old_raw is not None and new_raw == old_raw and MARKER in new_files and
         all(new_files.get(path) == raw for path, raw in old_files.items()), 'Partition anchor or history changed')
    need(candidate(ledger.IMPROVEMENTS, optional=True) == ledger.git_file(root, base, ledger.IMPROVEMENTS),
         'Partition changes shared improvements')
    added = sorted(set(new_files) - set(old_files))
    need(len(added) == 1 and added[0] != MARKER, 'Native partition append requires exactly one new record')
    need(commit_paths is None or added[0] in commit_paths, 'Partition record excluded from native commit')
    need(commit_paths is None or ledger.LEDGER not in commit_paths, 'Partition commit includes shared ledger write')
    def read(path):
        raw = candidate(path, optional=True)
        need(commit_paths is None or path in commit_paths or ledger.git_file(root, base, path) == raw,
             'Uncommitted partition evidence')
        return raw
    old = view(root, old_raw, old_files, lambda path: ledger.git_file(root, base, path), ancestor=base)
    new = view(root, new_raw, new_files, read, ancestor=head if committed else base)
    entry = ledger.decode(new_files[added[0]])
    need(entry['record']['base'] == base and entry['predecessors'] == old['pins'], 'Partition append does not bind complete current preimage')
    for row in new['anchor']['records']:
        for item in row['regression']:
            path = item['path']
            need(read(path) == ledger.git_file(root, base, path), 'Partition changes historical anchor regression source')
    plan = roadmap.project(new['anchor'], effective=new['effective'])
    plan['partitioned'] = True
    active = [row for row in new['effective']['roadmap'] if row['implementation'] != 'SUPERSEDED']
    return {'schema': 'devtool.milestone-ledger-observation.v1', 'base': base, 'head': head,
            'committed_inventory': committed, 'proposed_payload': payload is not None,
            'improvements_sha256': None, 'ledger_sha256': new['ledger_sha256'],
            'record_count': len(new['anchor']['records']) + len(new['records']),
            'new_milestones': [entry['record']['milestone']], 'roadmap': new['effective']['roadmap'],
            'source_complete': sum(row['implementation'] == 'SOURCE_COMPLETE' for row in active),
            'total': len(active), 'acceptance_verified': False, 'next': plan['next'],
            'legacy_next': entry['record']['next'], 'roadmap_plan': plan,
            'partitioned': True, 'partition_path': added[0]}


def merge_review(root, left, right, merged, *, require_new_record, publication_reviewed=False):
    """Exact union, plus one independently admitted public successor append."""
    a, b, c = (tree_files(root, commit) for commit in (left, right, merged))
    if not (a or b or c):
        return None
    need(not require_new_record or publication_reviewed, 'Partitioned reviewed publication requires separately admitted successor route')
    need(a and b and c and a.get(MARKER) == b.get(MARKER) == c.get(MARKER), 'Conflicting partition enrollments')
    combined = dict(a)
    for path, raw in b.items():
        need(path not in combined or combined[path] == raw, 'Conflicting immutable partition records')
        combined[path] = raw
    need(all(c.get(path) == raw for path, raw in combined.items()),
         'Integration must retain exact union of partition records')
    added = sorted(set(c) - set(combined))
    if require_new_record:
        need(len(added) == 1 and added[0] != MARKER,
             'Reviewed partition successor must append exactly one new record')
        entry = ledger.decode(c[added[0]])
        ledger.fields(entry, 'schema anchor_sha256 predecessors record')
        need(isinstance(entry['record'], dict) and entry['record'].get('base') == left and
             entry['predecessors'] == pins(a), 'Publication append must bind exact first parent')
    else:
        need(not added, 'Integration must retain exact union of partition records')
    anchors = [ledger.git_file(root, commit, ledger.LEDGER) for commit in (left, right, merged)]
    need(anchors[0] == anchors[1] == anchors[2], 'Partition integration changes historical anchor')
    improvements = [ledger.git_file(root, commit, ledger.IMPROVEMENTS) for commit in (left, right, merged)]
    need(improvements[0] == improvements[1] == improvements[2], 'Partition integration changes shared improvements')
    for commit, files in ((left, a), (right, b)):
        view(root, anchors[0], files, lambda path: ledger.git_file(root, commit, path), ancestor=commit)
    result = view(root, anchors[0], c, lambda path: ledger.git_file(root, merged, path), ancestor=merged)
    # Preserve historical anchor evidence exactly relative to both parents.
    for row in result['anchor']['records']:
        for item in row['regression']:
            path = item['path']
            raw = ledger.git_file(root, merged, path)
            need(raw == ledger.git_file(root, left, path) == ledger.git_file(root, right, path),
                 'Partition integration changes historical anchor regression source')
    return {'source_continuity': True, 'historical_predecessor_ledger': None,
            'record_count': len(result['anchor']['records']) + len(result['records']),
            'acceptance_verified': False, 'partitioned': True,
            'ledger_sha256': result['ledger_sha256'], 'publication_records': added}
