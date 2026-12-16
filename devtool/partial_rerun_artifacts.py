"""QRE19: reviewed, exact-run acquisition, not a qualification verdict.

An inherited producer is located by authenticated attempt inventories, a
reviewed attempt-specific upload contract, and the immutable embedded receipt.
No existing exact-attempt qualification guard is changed.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import zipfile

from . import source_reuse as s
from .actions_artifacts import _digest, _metadata, check_zip, recover_archive, recovery_archive_path, RecoveryArchiveCorrupt
from .actions_artifact_provenance import verify_github_zip
from .github_actions import GitHubActionsClient, resolve_token, resolve_repository
from .native_source_identity import git_bytes
from .qualification_reservations import output_lock
from .qualification_trust import guard, reviewed_source
from .host_capabilities import _rename_noreplace
from .artifact_registry import load_registry, register_paths

POLICY = 'config/partial-rerun-artifacts.json'
SCHEMA = 'devtool.partial-rerun-artifacts.v1'
RESULT = 'devtool.partial-rerun-acquisition.v1'
MAX_ATTEMPTS = 12
MAX_BYTES = 256 * 1024 * 1024
NAME = re.compile(r'[A-Za-z0-9_.-]{1,200}\Z')
SEGMENT = re.compile(r'[A-Za-z0-9_-]{1,80}\Z')


class Refusal(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def require(condition, code='POLICY_UNVERIFIED'):
    if not condition:
        raise Refusal(code)


def path_ok(path):
    return (isinstance(path, str) and 0 < len(path) <= 240 and
            all(NAME.fullmatch(p) and p not in ('.', '..', '.git')
                for p in path.split('/')))


def keys(row, fields):
    return isinstance(row, dict) and set(row) == set(fields.split())


def selector(value):
    return isinstance(value, list) and 0 < len(value) <= 8 and all(
        isinstance(x, str) and SEGMENT.fullmatch(x) for x in value)


def lookup(row, path):
    for key in path:
        require(isinstance(row, dict) and key in row, 'RECEIPT_MISMATCH')
        row = row[key]
    return row


def reviewed_policy(raw, slug, rid):
    require(isinstance(raw, bytes) and 0 < len(raw) <= 65536)
    policy = s.strict_json(raw)
    require(keys(policy, 'schema repository repository_id base_branch workflow_id workflow_path inputs jobs transfers')
            and policy['schema'] == SCHEMA and policy['repository'] == slug
            and s.positive(rid) and type(policy['repository_id']) is int and policy['repository_id'] == rid
            and s.match(s.BRANCH, policy['base_branch']) and '..' not in policy['base_branch']
            and s.positive(policy['workflow_id']) and s.match(s.WORKFLOW, policy['workflow_path']))
    pins = policy['inputs']
    require(isinstance(pins, dict) and 0 < len(pins) <= 128 and policy['workflow_path'] in pins and
            all(path_ok(k) and s.match(s.HEX, v) for k, v in pins.items()))
    jobs = policy['jobs']
    require(isinstance(jobs, dict) and 1 < len(jobs) <= 200 and all(
        s.text(k) and isinstance(v, list) and len(v) == len(set(v)) and all(isinstance(x, str) and x in jobs for x in v)
        for k, v in jobs.items()))
    closure = {}
    while len(closure) < len(jobs):
        ready = sorted(k for k, v in jobs.items() if k not in closure and set(v) <= closure.keys())
        require(ready)
        for k in ready:
            closure[k] = set(jobs[k]).union(*(closure[x] for x in jobs[k]))
    transfers = policy['transfers']
    require(isinstance(transfers, dict) and 0 < len(transfers) <= 64)
    for gate, row in transfers.items():
        require(s.match(s.GATE, gate) and keys(row, 'producer consumers producer_source upload_step upload_number name receipt members'))
        producer = row['producer']; consumers = row['consumers']
        require(isinstance(producer, str) and producer in jobs and isinstance(consumers, list) and consumers and
                len(consumers) == len(set(consumers)) and all(isinstance(c, str) and c in jobs and producer in closure[c] for c in consumers)
                and s.text(row['upload_step']) and s.positive(row['upload_number']) and row['upload_number'] <= 200)
        source = row['producer_source']
        require(keys(source, 'workflow job upload_uses') and source['workflow'] in pins and s.match(s.WORKFLOW, source['workflow']) and s.match(s.JOB_KEY, source['job']) and isinstance(source['upload_uses'], str) and re.fullmatch(r'actions/upload-artifact@[A-Za-z0-9_.-]{1,80}', source['upload_uses']))
        name = row['name']
        require(isinstance(name, str) and name.count('{run}') == name.count('{attempt}') == 1 and
                NAME.fullmatch(name.replace('{run}', '1').replace('{attempt}', '1')))
        receipt = row['receipt']
        require(keys(receipt, 'path schema fields') and path_ok(receipt['path']) and s.text(receipt['schema']) and
                keys(receipt['fields'], 'repository source_sha source_tree run_id run_attempt') and
                all(selector(p) for p in receipt['fields'].values()))
        members = row['members']
        require(isinstance(members, dict) and 0 < len(members) <= 128 and all(path_ok(k) for k in members) and
                len({k.casefold() for k in [*members, receipt['path']]}) == len(members)+1)
        total = 0
        for m in members.values():
            require(keys(m, 'sha256 size max_bytes') and selector(m['sha256']) and selector(m['size']) and
                    s.positive(m['max_bytes']) and m['max_bytes'] <= MAX_BYTES)
            total += m['max_bytes']
        require(total <= 512 * 1024 * 1024)
        # No file can also be the parent of another file.
        roster = [*members, receipt['path']]
        require(not any(a != b and b.casefold().startswith(a.casefold()+'/') for a in roster for b in roster))
    return policy, closure


def verify_reviewed_workflows(root, base, policy):
    """Review binds the resolved provider DAG, including matrix/reusable labels.

    Verify all local calls are pinned and the declared producer actually owns
    the attempt-specific upload. No execution or YAML evaluation occurs here.
    """
    documents = {}; pending = [policy['workflow_path']]
    while pending:
        path = pending.pop()
        if path in documents:
            continue
        require(path in policy['inputs'] and len(documents) < 64, 'INPUTS_CHANGED')
        doc = s.graph_document(s.blob(root, base, path, limit=4*1024*1024))
        documents[path] = doc
        jobs = doc.get('jobs')
        require(isinstance(jobs, dict) and jobs, 'WORKFLOW_CHANGED')
        for job in jobs.values():
            require(isinstance(job, dict), 'WORKFLOW_CHANGED')
            uses = job.get('uses')
            if uses is not None:
                require(isinstance(uses, str), 'WORKFLOW_CHANGED')
                if uses.startswith('./'):
                    require(s.match(s.WORKFLOW, uses[2:]) and uses[2:] in policy['inputs'], 'INPUTS_CHANGED')
                    pending.append(uses[2:])
            for step in job.get('steps', []):
                require(isinstance(step, dict), 'WORKFLOW_CHANGED')
                action = step.get('uses', '')
                if isinstance(action, str) and action.startswith('./'):
                    require(any(action[2:]+'/'+n in policy['inputs'] for n in ('action.yml','action.yaml')), 'INPUTS_CHANGED')
    for transfer in policy['transfers'].values():
        source = transfer['producer_source']; document = documents.get(source['workflow'], {})
        job = document.get('jobs', {}).get(source['job'])
        require(isinstance(job, dict), 'WORKFLOW_CHANGED')
        matches = []
        for step in job.get('steps', []):
            if step.get('uses') != source['upload_uses']:
                continue
            name = step.get('with', {}).get('name')
            if isinstance(name, str):
                name = re.sub(r'\$\{\{\s*github\.run_id\s*\}\}', '{run}', name)
                name = re.sub(r'\$\{\{\s*github\.run_attempt\s*\}\}', '{attempt}', name)
                if name == transfer['name'] and step.get('name', 'Run '+source['upload_uses']) == transfer['upload_step']:
                    matches.append(step)
        require(len(matches) == 1 and not matches[0].get('continue-on-error', False), 'WORKFLOW_CHANGED')


def commit_tree(root, commit):
    require(s.match(s.SHA, commit), 'SOURCE_MISMATCH')
    result = git_bytes(root, 'rev-parse', '--verify', commit+'^{tree}', offline=True).decode().strip()
    require(s.match(s.SHA, result), 'SOURCE_MISMATCH')
    return result


def admission(root, client, slug, base, head, policy_sha256):
    require(bool(client._token), 'AUTH_REQUIRED')
    require(s.match(s.SHA, base) and s.match(s.SHA, head) and s.match(s.HEX, policy_sha256), 'SOURCE_MISMATCH')
    require(resolve_repository('', root).casefold() == slug.casefold(), 'SOURCE_MISMATCH')
    remote = client.repository(slug)
    require(remote['full_name'] == slug and s.positive(remote['id']), 'SOURCE_MISMATCH')
    raw = s.blob(root, base, POLICY)
    require(raw is not None and s.digest(raw) == policy_sha256 and s.blob(root, head, POLICY) == raw)
    policy, closure = reviewed_policy(raw, slug, remote['id'])
    # Independent currently published base enrollment; candidate cannot enroll itself.
    from urllib.parse import quote
    ref = client._get(f'/repos/{slug}/git/ref/heads/{quote(policy["base_branch"], safe="/")}')
    require(ref.get('ref') == 'refs/heads/'+policy['base_branch'] and ref.get('object', {}).get('sha') == base)
    require(git_bytes(root, 'merge-base', base, head, offline=True).decode().strip() == base, 'SOURCE_MISMATCH')
    source_tree = commit_tree(root, head)
    for commit in {base, head}:
        observed, parents = s.commit_identity(client, policy, commit)
        require(observed == commit_tree(root, commit) and
                parents == git_bytes(root, 'show', '-s', '--format=%P', commit, offline=True).decode().split(), 'SOURCE_MISMATCH')
    for path, digest in policy['inputs'].items():
        for commit in {base, head}:
            data = s.blob(root, commit, path, limit=4*1024*1024)
            require(data is not None and s.digest(data) == digest, 'INPUTS_CHANGED')
    verify_reviewed_workflows(root, base, policy)
    workflow = client.workflow(slug, str(policy['workflow_id']))
    require(workflow.get('id') == policy['workflow_id'] and workflow.get('path') == policy['workflow_path'] and
            workflow.get('state') == 'active', 'WORKFLOW_CHANGED')
    trust = reviewed_source(root, base, head, remote['id'])
    guard(remote['id'], base, head, source_tree, policy_sha256, policy, reviewed=trust)
    return policy, closure, source_tree, trust


def when(value):
    require(isinstance(value, str) and len(value) <= 40, 'PROVIDER_IDENTITY_MISMATCH')
    try:
        result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        raise Refusal('PROVIDER_IDENTITY_MISMATCH') from None
    require(result.tzinfo is not None, 'PROVIDER_IDENTITY_MISMATCH')
    return result


def run_binding(run, policy, head, rid, attempt):
    require(isinstance(run, dict) and type(run.get('id')) is int and run.get('id') == rid and
            type(run.get('run_attempt')) is int and run.get('run_attempt') == attempt and type(run.get('workflow_id')) is int and
            run.get('workflow_id') == policy['workflow_id'] and run.get('head_sha') == head and
            isinstance(run.get('path'), str) and run['path'].split('@', 1)[0] == policy['workflow_path'] and
            run.get('event') in ('push', 'pull_request', 'workflow_dispatch') and
            s.repository_matches(run.get('repository'), policy) and s.repository_matches(run.get('head_repository'), policy),
            'PROVIDER_IDENTITY_MISMATCH')
    return {k: run.get(k) for k in ('id','run_attempt','workflow_id','head_sha','head_branch','path','event','created_at','run_started_at')}


def job_rows(client, policy, head, rid, attempt):
    rows = client.run_attempt_jobs(policy['repository'], rid, attempt)
    require(isinstance(rows, list) and 0 < len(rows) <= 200, 'PROVIDER_INVENTORY_CHANGED')
    index = {}; ids = set()
    for row in rows:
        name = row.get('name'); jid = row.get('id')
        require(isinstance(name, str) and name in policy['jobs'] and name not in index and s.positive(jid) and jid not in ids and
                row.get('head_sha') == head and type(row.get('run_id')) is int and row.get('run_id') == rid and
                type(row.get('run_attempt')) is int and row.get('run_attempt') == attempt,
                'PROVIDER_IDENTITY_MISMATCH')
        ids.add(jid); index[name] = row
    return index


def execution(row, transfer):
    require(row is not None and row.get('status') == 'completed' and row.get('conclusion') == 'success', 'PRODUCER_NOT_SUCCESSFUL')
    start = when(row.get('started_at')); end = when(row.get('completed_at'))
    require(start <= end, 'PROVIDER_IDENTITY_MISMATCH')
    steps = row.get('steps')
    require(isinstance(steps, list) and 0 < len(steps) <= 200 and all(isinstance(x, dict) for x in steps), 'PRODUCER_NOT_SUCCESSFUL')
    numbers = [step.get('number') for step in steps]
    require(all(s.positive(n) for n in numbers) and len(set(numbers)) == len(numbers), 'PROVIDER_IDENTITY_MISMATCH')
    matches = [x for x in steps if x.get('number') == transfer['upload_number'] and x.get('name') == transfer['upload_step']]
    require(len(matches) == 1 and matches[0].get('status') == 'completed' and matches[0].get('conclusion') == 'success', 'PRODUCER_NOT_SUCCESSFUL')
    # Preserve actual successful step roster in addition to intervals. A
    # provider-copy of a job ID or timestamp alone is never artifact provenance.
    projection = [{k: x.get(k) for k in ('name','number','status','conclusion','started_at','completed_at')} for x in steps]
    return (row['started_at'], row['completed_at'], projection)


def observe(client, policy, transfer, head, rid, attempt, consumer):
    require(s.positive(rid) and s.positive(attempt) and attempt <= MAX_ATTEMPTS, 'ATTEMPT_HISTORY_UNAVAILABLE')
    slug = policy['repository']; current = client.get_run(slug, rid)
    binding = run_binding(current, policy, head, rid, attempt)
    jobs = {}; runs = {}
    for n in range(1, attempt+1):
        run = client.get_run_attempt(slug, rid, n)
        r = run_binding(run, policy, head, rid, n)
        require(all(r[k] == binding[k] for k in ('id','workflow_id','head_sha','head_branch','path','event','created_at')) and
                (n == attempt or run.get('status') == 'completed'), 'PROVIDER_IDENTITY_MISMATCH')
        if n == attempt:
            require(r == binding, 'PROVIDER_INVENTORY_CHANGED')
        runs[n] = r
        jobs[n] = job_rows(client, policy, head, rid, n)
    require(consumer in jobs[attempt], 'CONSUMER_NOT_OBSERVED')
    # A previous execution is inherited only across a contiguous matching
    # successful execution lineage; choose the latest genuinely executed job.
    producer = transfer['producer']; latest = jobs[attempt].get(producer)
    sig = execution(latest, transfer); origin = attempt
    for n in range(attempt-1, 0, -1):
        old = jobs[n].get(producer)
        if old is None or old.get('started_at') != sig[0] or old.get('completed_at') != sig[1]:
            break
        require(execution(old, transfer) == sig, 'PRODUCER_LINEAGE_AMBIGUOUS')
        origin = n
    for n in range(1, origin):
        old = jobs[n].get(producer)
        if old and old.get('started_at') == sig[0] and old.get('completed_at') == sig[1]:
            raise Refusal('PRODUCER_LINEAGE_AMBIGUOUS')
    # The original execution must have occurred in its own run attempt.
    require(when(runs[origin]['run_started_at']) <= when(sig[0]), 'PRODUCER_LINEAGE_AMBIGUOUS')
    for n in range(origin+1, attempt+1):
        require(when(sig[1]) <= when(runs[n]['run_started_at']), 'PRODUCER_LINEAGE_AMBIGUOUS')
    name = transfer['name'].replace('{run}', str(rid)).replace('{attempt}', str(origin))
    inventory = client.run_artifacts(slug, rid)
    require(isinstance(inventory, list) and len(inventory) <= 1000 and all(isinstance(a, dict) and s.positive(a.get('id')) for a in inventory) and
            len({a['id'] for a in inventory}) == len(inventory), 'PROVIDER_INVENTORY_CHANGED')
    matches = [a for a in inventory if a.get('name') == name]
    require(len(matches) == 1, 'ARTIFACT_MISSING' if not matches else 'ARTIFACT_AMBIGUOUS')
    row = matches[0]; raw = client.get_artifact(slug, row['id'])
    # Compare the complete stable metadata, not signed URLs or transport fields.
    fields = ('id','name','size_in_bytes','digest','expired','created_at','expires_at','updated_at')
    def artifact_projection(a):
        return {**{k: a.get(k) for k in fields}, 'workflow_run': {k:(a.get('workflow_run') or {}).get(k) for k in ('id','repository_id','head_repository_id','head_sha','head_branch')}}
    require(artifact_projection(row) == artifact_projection(raw), 'PROVIDER_INVENTORY_CHANGED')
    parent = raw.get('workflow_run') or {}
    require(parent.get('repository_id') == policy['repository_id'] and parent.get('head_repository_id') == policy['repository_id'] and
            parent.get('head_sha') == head and parent.get('head_branch') == binding['head_branch'], 'PROVIDER_IDENTITY_MISMATCH')
    require(raw.get('expired') is False and when(raw.get('expires_at')) > datetime.now(timezone.utc), 'ARTIFACT_EXPIRED')
    require(when(sig[0]) <= when(raw.get('created_at')) <= when(sig[1]), 'PRODUCER_LINEAGE_AMBIGUOUS')
    meta = _metadata(raw, slug, {**binding, 'run_attempt': origin}, exact_id=row['id'])
    require(0 < meta['size_in_bytes'] <= MAX_BYTES, 'ARTIFACT_CORRUPT')
    expected = _digest(meta['digest'])
    # Active unrelated jobs may progress; compare complete identity rosters and
    # the selected producer's exact execution, not mutable unrelated statuses.
    rosters = {str(n): sorted((j['name'], j['id']) for j in rows.values()) for n, rows in jobs.items()}
    return {'run': binding, 'attempts': [runs[n] for n in range(1, attempt+1)], 'jobs': rosters,
            'consumer_job_id': jobs[attempt][consumer]['id'], 'producer_execution': sig,
            'producer_job_id': jobs[origin][producer]['id'], 'observed_producer_job_id': latest['id'],
            'acquisition_attempt': origin, 'artifact': artifact_projection(raw), 'sha256': expected,
            'artifact_inventory': sorted((artifact_projection(a) for a in inventory), key=lambda a:a['id'])}


def archive_receipt(path, transfer, identity, expected):
    check_zip(path)
    proof = verify_github_zip(path, expected)
    receipt = transfer['receipt']; contract = transfer['members']
    members = {m['path']: m for m in proof['members']}
    require(set(members) == set(contract) | {receipt['path']}, 'RECEIPT_MISMATCH')
    with zipfile.ZipFile(path) as archive:
        info = archive.getinfo(receipt['path'])
        directories = {str(p)+'/' for m in members for p in Path(m).parents if str(p) != '.'}
        require(all(not x.is_dir() or x.filename in directories for x in archive.infolist()), 'RECEIPT_MISMATCH')
        require(0 < info.file_size <= 65536, 'RECEIPT_MISMATCH')
        raw = archive.read(info); record = s.strict_json(raw)
    require(isinstance(record, dict) and record.get('schema') == receipt['schema'], 'RECEIPT_MISMATCH')
    for k, selector_path in receipt['fields'].items():
        value = lookup(record, selector_path); expected_value = identity[k]
        if k in ('run_id','run_attempt'):
            require((type(value) is int and value == expected_value) or (isinstance(value, str) and value == str(expected_value)), 'RECEIPT_MISMATCH')
        else:
            require(value == expected_value, 'RECEIPT_MISMATCH')
    for member, rule in contract.items():
        row = members[member]
        require(0 < row['size'] <= rule['max_bytes'] and type(lookup(record, rule['size'])) is int and
                lookup(record, rule['size']) == row['size'] and lookup(record, rule['sha256']) == row['sha256'], 'RECEIPT_MISMATCH')
    return {'receipt_sha256': s.digest(raw), 'members': sorted(proof['members'], key=lambda x:x['path'])}


def output_members(archive, folder, members, *, existing):
    """Exact verified roster; preserve receipt bytes and never honor ZIP modes."""
    import hashlib
    if not existing:
        folder.mkdir(mode=0o700)
    expected = {m['path'] for m in members}
    expected_dirs = {str(p) for m in expected for p in Path(m).parents if str(p) != '.'}
    if existing:
        require(folder.is_dir() and not folder.is_symlink(), 'DESTINATION_CONFLICT')
        paths = list(folder.rglob('*'))
        require({p.relative_to(folder).as_posix() for p in paths if p.is_file()} == expected and
                {p.relative_to(folder).as_posix() for p in paths if p.is_dir()} == expected_dirs and
                len(paths) == len(expected)+len(expected_dirs), 'DESTINATION_CONFLICT')
        for p in [folder, *paths]:
            st = p.lstat()
            require(not p.is_symlink() and st.st_uid == os.geteuid() and not st.st_mode & 0o077 and
                    (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode) and st.st_nlink == 1), 'DESTINATION_UNSAFE')
    with zipfile.ZipFile(archive) as z:
        for row in members:
            path = folder / row['path']
            if not existing:
                path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            digest = hashlib.sha256(); length = 0
            with (path.open('rb') if existing else z.open(row['path'])) as src:
                dst = None if existing else path.open('xb')
                try:
                    if dst is not None:
                        os.chmod(path, 0o600)
                    while chunk := src.read(1024*1024):
                        length += len(chunk)
                        require(length <= row['size'], 'ARTIFACT_CORRUPT')
                        digest.update(chunk)
                        if dst is not None:
                            dst.write(chunk)
                    require(length == row['size'] and digest.hexdigest() == row['sha256'], 'ARTIFACT_CORRUPT')
                    if dst is not None:
                        dst.flush(); os.fsync(dst.fileno())
                finally:
                    if dst is not None: dst.close()
    if not existing:
        for path in [folder, *(folder / d for d in sorted(expected_dirs))]:
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try: os.fsync(fd)
            finally: os.close(fd)


def register(root, destination, result):
    """Recover post-publication/pre-registry interruption without duplicate events."""
    path = destination/'original.zip'
    proof = s.graph_hash(result)
    rows = [r for r in load_registry(root).get('items', []) if r.get('path') == str(path)]
    require(len(rows) <= 1 and all(r.get('metadata', {}).get('partial_rerun_proof_sha256') == proof for r in rows), 'DESTINATION_CONFLICT')
    if not rows:
        meta = {'producer':'github-actions-partial-rerun', 'state':'downloaded-unqualified',
                'partial_rerun_proof_sha256':proof, 'remote_repository':result['source']['repository'],
                'remote_run_id':result['source']['run_id'], 'remote_run_attempt':result['acquisition_attempt'],
                'observation_attempt':result['observed_attempt'],'remote_artifact_id':result['artifact_id'],
                'remote_workflow_id':result['workflow_id'],'remote_head_sha':result['source']['source_sha'],
                'remote_digest':'sha256:'+result['archive_sha256'],'qualified_release':False,
                'verification_status':'partial-rerun-transfer-only'}
        rows = register_paths(root,[path],metadata=meta)
    require(len(rows) == 1 and rows[0]['sha256'] == result['archive_sha256'] and
            rows[0]['size'] == result['archive_size'], 'DESTINATION_CONFLICT')
    return rows[0]['id']


def acquire(root, client, *, slug, base, head, policy_sha256, gate, rid, attempt, consumer, destination):
    policy, closure, source_tree, trust = admission(root, client, slug, base, head, policy_sha256)
    require(isinstance(gate, str) and gate in policy['transfers'], 'POLICY_UNVERIFIED')
    transfer = policy['transfers'][gate]
    require(consumer in transfer['consumers'], 'CONSUMER_NOT_REVIEWED')
    destination = Path(destination)
    require(destination.is_absolute() and '..' not in destination.parts and destination.parent.resolve(strict=True) == destination.parent and
            destination.parent.is_dir() and not destination.is_relative_to(root.resolve()) and not destination.is_symlink(), 'DESTINATION_UNSAFE')
    parent = destination.parent.stat()
    require(parent.st_uid == os.geteuid() and not parent.st_mode & 0o077, 'DESTINATION_UNSAFE')
    with output_lock(destination):
        initial = observe(client, policy, transfer, head, rid, attempt, consumer)
        origin = initial['acquisition_attempt']; raw = initial['artifact']; expected = initial['sha256']
        identity = {'repository': slug, 'source_sha': head, 'source_tree': source_tree, 'run_id': rid, 'run_attempt': origin}
        guard(policy['repository_id'], policy_sha256, policy, identity, initial, {'run_id':rid,'run_attempt':attempt}, reviewed=trust)
        transfer_path = recovery_archive_path(destination.parent, {
            **identity, 'destination': str(destination), 'artifact_id': raw['id'],
            'size': raw['size_in_bytes'], 'policy': policy_sha256, 'gate': gate,
            'consumer': consumer, 'observed_attempt': attempt}, expected)
        with tempfile.TemporaryDirectory(prefix='.qre19-', dir=destination.parent) as stage_name:
            stage = Path(stage_name); archive = stage / 'original.zip'
            existing = destination.exists()
            if existing:
                require(destination.is_dir() and not destination.is_symlink() and set(x.name for x in destination.iterdir()) == {'original.zip','provenance.json','provider-observation.json','members'}, 'DESTINATION_CONFLICT')
                for p in (destination, destination/'original.zip', destination/'provenance.json', destination/'provider-observation.json'):
                    st = p.lstat()
                    require(not p.is_symlink() and st.st_uid == os.geteuid() and not st.st_mode & 0o077 and
                            (stat.S_ISDIR(st.st_mode) if p == destination else stat.S_ISREG(st.st_mode) and st.st_nlink == 1), 'DESTINATION_UNSAFE')
                require((destination/'original.zip').stat().st_size == raw['size_in_bytes'], 'DESTINATION_CONFLICT')
                archive = destination/'original.zip'
            else:
                try:
                    recover_archive(client, slug, raw['id'], transfer_path, expected, raw['size_in_bytes'])
                except RecoveryArchiveCorrupt as exc:
                    raise Refusal('ARTIFACT_CORRUPT') from exc
                # Keep the verified transfer until the complete destination is published.
                with archive.open('xb') as out, transfer_path.open('rb') as source:
                    os.chmod(archive, 0o600)
                    shutil.copyfileobj(source, out, 1024 * 1024)
                    out.flush(); os.fsync(out.fileno())
            verified = archive_receipt(archive, transfer, identity, expected)
            result = {'schema': RESULT, 'state':'ARCHIVE_VERIFIED_UNQUALIFIED', 'repository_id':policy['repository_id'],
                      'policy_sha256':policy_sha256,'reviewed_base':base, 'source':identity,
                      'workflow_id':policy['workflow_id'],'workflow_path':policy['workflow_path'],'inputs':policy['inputs'],
                      'gate':gate,'consumer':consumer,'consumer_job_id':initial['consumer_job_id'],
                      'observed_attempt':attempt,'acquisition_attempt':origin,'producer':transfer['producer'],
                      'producer_job_id':initial['producer_job_id'],'observed_producer_job_id':initial['observed_producer_job_id'],
                      'artifact_id':raw['id'],'artifact_name':raw['name'],'archive_sha256':expected,
                      'archive_size':raw['size_in_bytes'],'receipt_sha256':verified['receipt_sha256'],'members':verified['members'],
                      'provider_observation_sha256':s.graph_hash(initial), 'artifact_created_at':raw['created_at'],
                      'artifact_expires_at':raw['expires_at'], 'producer_interval':list(initial['producer_execution'][:2]),
                      'qualification_conferred':False,'dispatch_authorized':False,'device_qualified':False,'release_qualified':False}
            result['dependency_closure'] = sorted(closure[consumer])
            # Materialize only the reviewed flat/nested output roster and original receipt.
            output_members(archive, destination/'members' if existing else stage/'members', verified['members'], existing=existing)
            current_policy, _, current_tree, current_trust = admission(root, client, slug, base, head, policy_sha256)
            require(current_policy == policy and current_tree == source_tree and current_trust == trust, 'POLICY_CHANGED')
            require(observe(client, policy, transfer, head, rid, attempt, consumer) == initial, 'PROVIDER_INVENTORY_CHANGED')
            guard(policy['repository_id'], result, initial, {'run_id':rid,'run_attempt':attempt}, reviewed=trust)
            if existing:
                p = destination/'provenance.json'; observation = destination/'provider-observation.json'
                require(p.stat().st_size <= 256*1024 and observation.stat().st_size <= 4*1024*1024, 'DESTINATION_CONFLICT')
                saved = s.strict_json(p.read_bytes()); saved_observation = s.strict_json(observation.read_bytes())
                require(saved.get('provider_observation_sha256') == s.graph_hash(saved_observation), 'DESTINATION_CONFLICT')
                require({k:v for k,v in saved.items() if k != 'provider_observation_sha256'} == {k:v for k,v in result.items() if k != 'provider_observation_sha256'}, 'DESTINATION_CONFLICT')
                transfer_path.unlink(missing_ok=True)
                return {**saved, 'current_observation_sha256':result['provider_observation_sha256'], 'registry_id':register(root, destination, saved), 'resumed':True}
            # Publish an entire nonempty directory, not a partial archive or
            # unbound receipt. Same native output lock serializes retries.
            for name, record, limit in [('provenance.json', result, 256*1024), ('provider-observation.json', initial, 4*1024*1024)]:
                p = stage/name; data = json.dumps(record, sort_keys=True, indent=2).encode()+b'\n'
                require(len(data) <= limit, 'PROVIDER_INVENTORY_CHANGED')
                with p.open('xb') as out:
                    os.chmod(p,0o600); out.write(data); out.flush(); os.fsync(out.fileno())
            fd = os.open(stage, os.O_RDONLY)
            try: os.fsync(fd)
            finally: os.close(fd)
            require(not destination.exists() and not destination.is_symlink(), 'DESTINATION_CONFLICT')
            fd = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                _rename_noreplace(fd, stage.name, destination.name)
                os.fsync(fd)
            finally: os.close(fd)
            transfer_path.unlink(missing_ok=True)
            return {**result, 'registry_id':register(root, destination, result), 'resumed':False}


def plan_fresh(root, client, *, slug, base, head, policy_sha256, gate, rid, attempt, consumer, full=False):
    """A read-only fresh-execution decision; the provider reruns dependents."""
    policy, closure, source_tree, trust = admission(root, client, slug, base, head, policy_sha256)
    require(gate in policy['transfers'], 'POLICY_UNVERIFIED')
    transfer = policy['transfers'][gate]; producer = transfer['producer']
    require(consumer in transfer['consumers'], 'CONSUMER_NOT_REVIEWED')
    require(s.positive(rid) and s.positive(attempt) and attempt <= MAX_ATTEMPTS, 'ATTEMPT_HISTORY_UNAVAILABLE')
    run = client.get_run(slug, rid); binding = run_binding(run, policy, head, rid, attempt)
    exact = client.get_run_attempt(slug, rid, attempt)
    require(run_binding(exact, policy, head, rid, attempt) == binding and
            run.get('status') == exact.get('status') == 'completed', 'FRESH_EXECUTION_NOT_READY')
    jobs = job_rows(client, policy, head, rid, attempt)
    # A producer job rerun is narrower than a failed-jobs or full run rerun.
    # Missing/failed prerequisite executions need fresh prerequisite work as well.
    def descendants(name):
        return {name, *(job for job in closure if name in closure[job])}
    required = descendants(producer)
    required.update(name for name in closure[producer] if name not in jobs or jobs[name].get('conclusion') != 'success')
    choices = []
    for name in {producer, *closure[producer]}:
        affected = descendants(name); row = jobs.get(name)
        if (row is not None and row.get('status') == 'completed' and required <= affected and affected <= jobs.keys() and
                all(prereq in jobs and jobs[prereq].get('status') == 'completed' and jobs[prereq].get('conclusion') == 'success' for prereq in closure[name])):
            choices.append((len(affected), name, affected))
    narrowed = bool(choices)
    require(not full if narrowed else full, 'FRESH_EXECUTION_SCOPE_REVIEW_REQUIRED')
    method = 'rerun-job' if narrowed else 'rerun'
    if narrowed:
        _, selected, affected = min(choices, key=lambda x: (x[0],x[1])); row = jobs[selected]
    else:
        affected = set(policy['jobs']); selected = None; row = None
    result = {'schema':'devtool.partial-rerun-fresh-plan.v1','repository':slug,'repository_id':policy['repository_id'],
              'source_sha':head,'source_tree':source_tree,'reviewed_base':base,'policy_sha256':policy_sha256,
              'workflow_id':policy['workflow_id'],'run_id':rid,'run_attempt':attempt,'producer':producer,'gate':gate,
              'consumer':consumer,'method':method,'job_id':row['id'] if narrowed else None,'rerun_root':selected,
              'affected_jobs':sorted(affected),'job_inventory':sorted([j['name'],j['id']] for j in jobs.values()),
              'dispatch_authorized':False,'qualification_conferred':False}
    guard(policy['repository_id'], policy, result, reviewed=trust)
    return result


def execute_fresh(root, client, *, expected_plan_sha256, approve_remote, **options):
    require(approve_remote is True and s.match(s.HEX, expected_plan_sha256), 'REMOTE_APPROVAL_REQUIRED')
    plan = plan_fresh(root, client, **options)
    require(s.graph_hash(plan) == expected_plan_sha256, 'FRESH_EXECUTION_PLAN_CHANGED')
    require(plan_fresh(root, client, **options) == plan, 'FRESH_EXECUTION_PLAN_CHANGED')
    from .actions_runs import control_run
    # Only the existing native control journal records and performs the POST.
    return {'schema':'devtool.partial-rerun-fresh-result.v1', 'plan_sha256':expected_plan_sha256,
            'control':control_run(client, plan['repository'], plan['run_id'], plan['method'], reviewed_plan=plan, revalidate=lambda: plan_fresh(root, client, **options)),
            'qualification_conferred':False, 'execution_complete':False}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--reviewed-base', required=True)
    parser.add_argument('--source', required=True)
    parser.add_argument('--policy-sha256', required=True)
    parser.add_argument('--gate', required=True)
    parser.add_argument('--run', type=int, required=True)
    parser.add_argument('--attempt', type=int, required=True)
    parser.add_argument('--consumer', required=True)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--mode', choices=('acquire','fresh-plan','fresh-execute'), default='acquire')
    parser.add_argument('--full-rerun', action='store_true')
    parser.add_argument('--reviewed-plan-sha256')
    parser.add_argument('--approve-remote', action='store_true')
    args = parser.parse_args(argv)
    try:
        root = args.repo.resolve(strict=True); slug = resolve_repository('',root)
        options = dict(slug=slug, base=args.reviewed_base, head=args.source,
                       policy_sha256=args.policy_sha256, gate=args.gate, rid=args.run, attempt=args.attempt, consumer=args.consumer)
        if args.mode == 'acquire':
            require(args.output is not None and not args.approve_remote and not args.full_rerun and args.reviewed_plan_sha256 is None, 'POLICY_UNVERIFIED')
            token, _ = resolve_token(repository=slug, capability='repository_read')
            result = acquire(root, GitHubActionsClient(token), destination=args.output.absolute(), **options)
        elif args.mode == 'fresh-plan':
            require(args.output is None and not args.approve_remote and args.reviewed_plan_sha256 is None, 'POLICY_UNVERIFIED')
            token, _ = resolve_token(repository=slug, capability='repository_read')
            plan = plan_fresh(root, GitHubActionsClient(token), full=args.full_rerun, **options)
            result = {'plan':plan,'plan_sha256':s.graph_hash(plan)}
        else:
            require(args.output is None and args.approve_remote and s.match(s.HEX,args.reviewed_plan_sha256), 'REMOTE_APPROVAL_REQUIRED')
            token, _ = resolve_token(repository=slug, capability='actions_control')
            result = execute_fresh(root, GitHubActionsClient(token), full=args.full_rerun,
                                   expected_plan_sha256=args.reviewed_plan_sha256, approve_remote=True, **options)
        print(json.dumps(result, sort_keys=True)); return 0
    except Refusal as exc:
        code = exc.code
    except s.ReuseInvalidation as exc:
        code = s.invalidation_reason(exc)
    except s.ERRORS + (RuntimeError, OverflowError, RecursionError):
        code = 'EVIDENCE_UNVERIFIABLE'
    # Only fixed codes; never echo provider URLs, exceptions or credentials.
    print(json.dumps({'schema':RESULT,'state':'REFUSED','code':code,'stage':'artifact-acquisition',
                      'retryability':'after-reviewed-remediation','remediation':'Reconcile reviewed producer evidence or request fresh producer and dependent execution through an approved native route.',
                      'qualification_conferred':False,'dispatch_authorized':False},sort_keys=True))
    return 2


if __name__ == '__main__':
    raise SystemExit(main())
