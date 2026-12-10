"""Opt-in source-only CI reuse with a reviewed, immutable execution capsule.

Never grants exact-commit, CI24, merge or release qualification. GitHub still
runs the required push job; its receipt distinguishes reused and executed work.
"""
from __future__ import annotations

import argparse
import hashlib
import io
from importlib.resources import files
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import tarfile
import tempfile
from urllib.parse import quote
from zipfile import ZipFile, BadZipFile

from .actions_artifacts import _digest, _download_blob, _metadata, check_zip
from .actions_dispatch import _durable_record
from .ci_tree_evidence import git, tree
from .delivery_postmerge_policy import _strict_workflow
from .delivery_session import DeliverySessionError
from .github_actions import GitHubActionsClient, GitHubActionsError
from .native_source_identity import git_bytes
from .native_runtime_preflight import NativePreflightError

POLICY = 'config/delivery-source-reuse.json'
SCHEMA = 'devtool.source-reuse-proof.v1'
SHA = re.compile(r'[0-9a-f]{40}\Z')
HEX = re.compile(r'[0-9a-f]{64}\Z')
SLUG = re.compile(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z')
BRANCH = re.compile(r'[A-Za-z0-9._/-]{1,200}\Z')
WORKFLOW = re.compile(r'\.github/workflows/[A-Za-z0-9_.-]+\.ya?ml\Z')
GATE = re.compile(r'[a-z][a-z0-9-]{0,63}\Z')
IMAGE = re.compile(r'[a-z0-9][a-z0-9./:_-]{0,254}@sha256:[0-9a-f]{64}\Z')
MAX_BYTES = 128 * 1024 * 1024
ERRORS = (GitHubActionsError, NativePreflightError, DeliverySessionError, OSError, ValueError, KeyError,
          TypeError, AttributeError, BadZipFile, subprocess.SubprocessError, tarfile.TarError)


def need(ok, reason):
    if not ok:
        raise GitHubActionsError(reason)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def producer_sha256():
    return digest(files("devtool").joinpath("source_reuse.py").read_bytes())


def match(regex, value):
    return isinstance(value, str) and regex.fullmatch(value) is not None


def positive(value):
    return type(value) is int and value > 0


def text(value):
    return isinstance(value, str) and 0 < len(value) <= 160 and value == value.strip() and all(ord(c) >= 32 for c in value)


def strict_json(raw):
    def pairs(values):
        row = {}
        for key, value in values:
            need(key not in row, 'Duplicate source reuse record key')
            row[key] = value
        return row
    return json.loads(raw, object_pairs_hook=pairs, parse_constant=lambda _: need(False, "Nonfinite source reuse JSON"))


def blob(root, commit, path, *, limit=65536):
    need(match(SHA, commit), 'Invalid source reuse commit')
    rows = git_bytes(root, 'ls-tree', '-z', commit, '--', path)
    if not rows:
        return None
    expected = rb'100644 blob ([0-9a-f]{40})\t' + re.escape(path.encode()) + rb'\x00'
    result = re.fullmatch(expected, rows)
    need(result is not None, 'Unsafe source reuse policy or workflow blob')
    identity = result[1].decode()
    need(int(git_bytes(root, 'cat-file', '-s', identity)) <= limit, 'Oversized source reuse blob')
    return git_bytes(root, 'cat-file', 'blob', identity)


def load_policy(root, base, head, repository, repository_id, branch):
    """Only prior-base review can admit an opt-in; a candidate cannot enroll itself."""
    old = blob(root, base, POLICY)
    current = blob(root, head, POLICY)
    if old is None and current is None:
        return None
    need(old is not None and current == old, 'Source reuse policy requires separate base review')
    row = strict_json(old)
    need(isinstance(row, dict) and set(row) == {'schema_version', 'repository', 'repository_id', 'base_branch', 'gates'}
         and type(row['schema_version']) is int and row['schema_version'] == 1
         and match(SLUG, repository) and row['repository'] == repository
         and positive(repository_id) and type(row['repository_id']) is int and row['repository_id'] == repository_id
         and match(BRANCH, branch) and '..' not in branch and row['base_branch'] == branch,
         'Unreviewed source reuse policy identity')
    gates = row['gates']
    need(isinstance(gates, list) and 1 <= len(gates) <= 25, 'Invalid source reuse gate inventory')
    seen = set(); workflows = set()
    for gate in gates:
        need(isinstance(gate, dict) and set(gate) == {'id', 'workflow_id', 'workflow_name', 'workflow_path', 'workflow_sha256', 'job', 'step', 'image', 'image_id', 'argv', 'scope', 'input_contract', 'producer_sha256'}
             and match(GATE, gate['id']) and positive(gate['workflow_id']) and text(gate['workflow_name'])
             and match(WORKFLOW, gate['workflow_path']) and match(HEX, gate['workflow_sha256'])
             and text(gate['job']) and text(gate['step']) and match(IMAGE, gate['image'])
             and isinstance(gate['image_id'], str) and re.fullmatch(r'sha256:[0-9a-f]{64}', gate['image_id'])
             and gate['producer_sha256'] == producer_sha256()
             and gate['scope'] == 'linux/amd64' and gate['input_contract'] == 'reviewed-tree-only-offline-no-clock-history-event-or-secrets-v1'
             and isinstance(gate['argv'], list) and 1 <= len(gate['argv']) <= 64
             and all(isinstance(a, str) and 0 < len(a) <= 1024 and '\x00' not in a for a in gate['argv']),
             'Unsupported source reuse gate or execution contract')
        need(gate['id'] not in seen and gate['workflow_id'] not in workflows, 'Duplicate source reuse gate or workflow')
        seen.add(gate['id']); workflows.add(gate['workflow_id'])
        for commit in (base, head):
            raw = blob(root, commit, gate['workflow_path'], limit=512 * 1024)
            need(raw is not None and digest(raw) == gate['workflow_sha256'], 'Reviewed source reuse workflow changed')
        validate_workflow(raw, gate, branch)
    return {'sha256': digest(old), 'repository': repository, 'repository_id': repository_id,
            'base_branch': branch, 'gates': gates}



def validate_workflow(raw, gate, branch):
    """A digest review is necessary; these additional restrictions are mandatory."""
    doc = _strict_workflow(raw)
    need(doc.get('name') == gate['workflow_name'] and not ('on' in doc and True in doc), 'Source reuse workflow name or trigger differs')
    triggers = doc.get('on', doc.get(True))
    need(triggers == {'push': {'branches': [branch]}, 'pull_request': {'branches': [branch]}}, 'Unreviewed source reuse trigger')
    need(doc.get('permissions') == {'contents': 'read', 'actions': 'read', 'pull-requests': 'read'}
         and not set(doc).intersection({'env', 'defaults'}), 'Source reuse workflow is not read only')
    jobs = doc.get('jobs')
    need(isinstance(jobs, dict) and len(jobs) == 1, 'Source reuse workflow must have one reviewed job')
    job = next(iter(jobs.values()))
    need(job.get('name') == gate['job'] and job.get('runs-on') == 'ubuntu-24.04'
         and not set(job).intersection({'uses', 'if', 'continue-on-error', 'strategy', 'container', 'services', 'environment', 'permissions', 'env', 'defaults'}), 'Unsupported source reuse job')
    steps = job.get('steps')
    need(isinstance(steps, list) and 1 <= len(steps) <= 30, 'Unreviewed source reuse workflow steps')
    selected = [step for step in steps if step.get('name') == gate['step']]
    command = f'python3 -I -B -m devtool.source_reuse --gate {gate["id"]} --proof "$RUNNER_TEMP/source-reuse.json"'
    need(len(selected) == 1 and selected[0].get('run', '').strip() == command
         and selected[0].get('env') == {'GH_TOKEN': '${{ github.token }}'}
         and not set(selected[0]).intersection({'if', 'working-directory'}), 'Source reuse capsule step is not mandatory or isolated')
    uploads = [step for step in steps if step.get('uses', '').startswith('actions/upload-artifact@')]
    expected_upload = {'name': f'devtool-source-reuse-{gate["id"]}-${{{{ github.run_id }}}}-${{{{ github.run_attempt }}}}',
                       'path': '${{ runner.temp }}/source-reuse.json', 'if-no-files-found': 'error'}
    need(len(uploads) == 1 and uploads[0].get('with') == expected_upload
         and 'if' not in uploads[0] and steps.index(uploads[0]) > steps.index(selected[0]),
         'Source reuse proof upload is not mandatory or bound to its run')
    for step in steps:
        need('continue-on-error' not in step and ('uses' not in step or re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_./-]+)?@[a-f0-9]{40}', step['uses'])), 'Unpinned or nonmandatory source reuse step')


def repository_matches(row, policy):
    return isinstance(row, dict) and row.get('full_name') == policy['repository'] and type(row.get('id')) is int and row['id'] == policy['repository_id']


def commit_identity(client, policy, commit):
    need(match(SHA, commit), 'Invalid hosted commit identity')
    row = client._get(f"/repos/{policy['repository']}/git/commits/{commit}")
    need(row.get('sha') == commit and match(SHA, (row.get('tree') or {}).get('sha')),
         'Hosted commit identity mismatch')
    parents = row.get('parents')
    need(isinstance(parents, list) and all(match(SHA, p.get('sha')) for p in parents), 'Missing hosted parent identity')
    return row['tree']['sha'], [p['sha'] for p in parents]


def artifact_name(gate, run, attempt):
    return f"devtool-source-reuse-{gate['id']}-{run}-{attempt}"


def proof_record(client, policy, gate, run):
    slug = policy['repository']; rid = run['id']; attempt = run['run_attempt']
    name = artifact_name(gate, rid, attempt)
    items = [a for a in client.run_artifacts(slug, rid) if a.get('name') == name]
    need(len(items) == 1 and positive(items[0].get('id')), 'Missing or ambiguous source reuse artifact')
    raw = client.get_artifact(slug, items[0]['id'])
    meta = _metadata(raw, slug, run, exact_id=items[0]['id'])
    need(raw.get('expired') is False and meta['name'] == name and 0 < meta['size_in_bytes'] <= 65536, 'Invalid source reuse artifact')
    expected = _digest(meta['digest'])
    with tempfile.TemporaryDirectory(prefix='devtool-source-proof-') as tmp:
        path = Path(tmp) / 'proof.zip'
        actual, size = _download_blob(client, client.artifact_download_location(slug, meta['id']), path)
        need(actual == expected and size == meta['size_in_bytes'], 'Source reuse artifact digest mismatch')
        with ZipFile(path) as archive:
            infos = archive.infolist()
            need(len(infos) == 1 and infos[0].filename == 'source-reuse.json' and 0 < infos[0].file_size <= 16384, 'Invalid source reuse artifact contents')
            check_zip(path)
            record = strict_json(archive.read(infos[0]))
    return record, {'artifact_id': meta['id'], 'artifact_sha256': expected}


def verify_run(client, policy, gate, rid, attempt, event, head, branch):
    need(positive(rid) and positive(attempt), 'Invalid source reuse run identity')
    slug = policy['repository']; run = client.get_run(slug, rid)
    def valid(row):
        return (row.get('id') == rid and row.get('run_attempt') == attempt
                and row.get('workflow_id') == gate['workflow_id'] and row.get('name') == gate['workflow_name']
                and row.get('path') == gate['workflow_path'] and row.get('event') == event
                and row.get('head_sha') == head and row.get('head_branch') == branch
                and row.get('status') == 'completed' and row.get('conclusion') == 'success'
                and repository_matches(row.get('repository'), policy) and repository_matches(row.get('head_repository'), policy))
    need(valid(run), 'Unqualified source reuse run')
    jobs = client.run_attempt_jobs(slug, rid, attempt)
    need(isinstance(jobs, list) and len(jobs) == 1, 'Unreviewed source reuse job inventory')
    job = jobs[0]
    need(positive(job.get('id')) and job.get('run_id') == rid and job.get('run_attempt') == attempt
         and job.get('name') == gate['job'] and job.get('status') == 'completed' and job.get('conclusion') == 'success', 'Unqualified source reuse job')
    steps = job.get('steps')
    need(isinstance(steps, list) and 0 < len(steps) <= 120, 'Unqualified source reuse step inventory')
    selected = [s for s in steps if s.get('name') == gate['step']]
    need(len(selected) == 1 and selected[0].get('status') == 'completed' and selected[0].get('conclusion') == 'success', 'Source reuse capsule step did not succeed')
    record, artifact = proof_record(client, policy, gate, run)
    final = client.get_run(slug, rid)
    need(valid(final) and final.get('pull_requests') == run.get('pull_requests'), 'Source reuse run changed during readback')
    need(client.run_attempt_jobs(slug, rid, attempt) == jobs, 'Source reuse job inventory changed during readback')
    inventory = client.exact_workflow_runs(slug, gate['workflow_id'], head, branch, event=event)
    need(len(inventory) == 1 and valid(inventory[0]), 'Ambiguous or changed source reuse run inventory')
    return run, record, {**artifact, 'run_id': rid, 'run_attempt': attempt, 'job_id': job['id']}


def record_binding(policy, gate, source, source_tree, image_id, run, attempt, event):
    return {'schema': SCHEMA, 'repository': policy['repository'], 'repository_id': policy['repository_id'],
            'policy_sha256': policy['sha256'], 'gate': gate['id'], 'workflow_id': gate['workflow_id'],
            'producer_sha256': gate['producer_sha256'],
            'workflow_sha256': gate['workflow_sha256'], 'source_sha': source, 'source_tree': source_tree,
            'image': gate['image'], 'image_id': image_id, 'scope': gate['scope'],
            'run_id': run, 'run_attempt': attempt, 'event': event}


def merge_binding(client, policy, pr_number, target):
    slug = policy['repository']
    need(positive(pr_number), 'Invalid source reuse PR identity')
    pr = client._get(f'/repos/{slug}/pulls/{pr_number}')
    head = pr.get('head') or {}; base = pr.get('base') or {}
    need(pr.get('number') == pr_number and pr.get('state') == 'closed' and pr.get('merged') is True
         and pr.get('merge_commit_sha') == target and base.get('ref') == policy['base_branch']
         and repository_matches(head.get('repo'), policy) and repository_matches(base.get('repo'), policy)
         and match(SHA, head.get('sha')) and match(BRANCH, head.get('ref')),
         'Unqualified source reuse merge')
    identity, parents = commit_identity(client, policy, target)
    need(client._get(f'/repos/{slug}/branches/{quote(policy["base_branch"], safe="")}')['commit']['sha'] == target, 'Source reuse target branch moved')
    # Merge-commit and synthetic-merge support only. Squash/rebase need fresh tests.
    need(len(parents) == 2 and parents[1] == head['sha'], 'Source reuse requires exact merge parents')
    return {'number': pr_number, 'base': parents[0], 'head': parents[1], 'head_branch': head['ref'], 'tree': identity, 'target': target}


def verify_original(client, policy, gate, merge, image_id):
    slug = policy['repository']; head = merge['head']; branch = merge['head_branch']
    rows = client.exact_workflow_runs(slug, gate['workflow_id'], head, branch, event='pull_request')
    need(len(rows) == 1 and rows[0].get('run_attempt') == 1, 'Original source reuse run missing, ambiguous or retried')
    run, row, evidence = verify_run(client, policy, gate, rows[0]['id'], 1, 'pull_request', head, branch)
    associations = run.get('pull_requests')
    need(isinstance(associations, list) and len(associations) == 1, 'Original source reuse PR association is ambiguous')
    assoc = associations[0]
    need(assoc.get('number') == merge['number'] and (assoc.get('head') or {}).get('sha') == head
         and (assoc.get('base') or {}).get('sha') == merge['base'] and (assoc.get('base') or {}).get('ref') == policy['base_branch'], 'Original source reuse PR association differs')
    tested = row.get('source_sha'); identity, parents = commit_identity(client, policy, tested)
    need(identity == merge['tree'] and parents == [merge['base'], head], 'Original tested checkout does not match merge tree and parents')
    expected = record_binding(policy, gate, tested, identity, image_id, run['id'], 1, 'pull_request')
    expected.update(mode='executed', pr_number=merge['number'], pr_base=merge['base'], pr_head=head)
    need(row == expected, 'Original source reuse proof differs from reviewed input binding')
    need(merge_binding(client, policy, merge['number'], merge['target']) == merge, 'Source reuse merge changed during readback')
    workflow_identity(client, policy, gate)
    return {**evidence, 'tested_source_sha': tested, 'source_tree': identity, 'pr_number': merge['number']}


def workflow_identity(client, policy, gate):
    row = client.workflow(policy['repository'], str(gate['workflow_id']))
    need(row.get('id') == gate['workflow_id'] and row.get('state') == 'active'
         and row.get('name') == gate['workflow_name'] and row.get('path') == gate['workflow_path'], 'Reviewed source reuse workflow is not active')


def observe(root, client, binding, merge_proof, push_policy, evidence):
    """Reauthenticate opt-in receipts; no policy changes the exact push roster."""
    try:
        policy = load_policy(root, binding['base_sha'], binding['head_sha'], binding['repository'], merge_proof['repository_id'], binding['base'])
        if policy is None:
            return None
        required = push_policy['required'] if push_policy else {}
        need(all(required.get(g['workflow_name']) == g['workflow_id'] for g in policy['gates']), 'Source reuse policy is outside exact push roster')
        source_entries(root, binding['head_sha'])
        rows = {row['workflow_id']: row for row in evidence['runs']}
        results = []
        for gate in policy['gates']:
            entry = {'gate': gate['id'], 'workflow_id': gate['workflow_id'], 'state': 'FRESH_VALIDATION_REQUIRED'}
            try:
                workflow_identity(client, policy, gate)
                live = rows.get(gate['workflow_id'])
                need(live is not None, 'Exact push evidence missing')
                target = merge_proof['merge_commit']
                merge = merge_binding(client, policy, binding['number'], target)
                need(merge['base'] == binding['base_sha'] and merge['head'] == binding['head_sha'] and merge['tree'] == binding['source_tree'], 'Native merge binding differs')
                run, row, artifact = verify_run(client, policy, gate, live['run_id'], live['attempt'], 'push', target, binding['base'])
                image_id = row.get('image_id')
                need(image_id == gate['image_id'], 'Resolved capsule image identity differs from review')
                expected = record_binding(policy, gate, target, merge['tree'], image_id, run['id'], run['run_attempt'], 'push')
                if row.get('mode') == 'executed':
                    need(row == {**expected, 'mode': 'executed'}, 'Fresh source proof differs')
                    entry.update(state='EXACT_COMMIT_QUALIFIED', **artifact)
                else:
                    original = verify_original(client, policy, gate, merge, image_id)
                    need(row == {**expected, 'mode': 'reused', 'original': original}, 'Reused source proof differs')
                    entry.update(state='TREE_EQUIVALENT_REUSED', original=original, **artifact)
                workflow_identity(client, policy, gate)
                need(merge_binding(client, policy, binding['number'], target) == merge, 'Native merge readback changed')
            except ERRORS:
                entry = {'gate': gate['id'], 'workflow_id': gate['workflow_id'], 'state': 'FRESH_VALIDATION_REQUIRED'}
            results.append(entry)
        return {'policy_sha256': policy['sha256'], 'source_sha': binding['head_sha'],
                'source_tree': binding['source_tree'], 'target_sha': merge_proof['merge_commit'], 'gates': results,
                'qualified': all(r['state'] != 'FRESH_VALIDATION_REQUIRED' for r in results)}
    except ERRORS:
        return {'policy_sha256': None, 'gates': [], 'qualified': False, 'reason': 'source-reuse-policy-not-reviewed'}


def source_entries(root, commit):
    """Bound regular-file tree inventory for a reviewed capsule."""
    raw = git_bytes(root, 'ls-tree', '-r', '-l', '-z', commit)
    entries = {}; total = 0
    for row in raw.split(b'\0'):
        if not row:
            continue
        info, filename = row.split(b'\t', 1); mode, kind, identity, size = info.decode().split()
        name = filename.decode('utf-8'); parts = PurePosixPath(name).parts
        need(mode in ('100644', '100755') and kind == 'blob' and match(SHA, identity)
             and parts and name == '/'.join(parts) and not name.startswith('/') and all(p not in ('..', '.', '.git') for p in parts)
             and not any(ord(c) < 32 for c in name) and '\\' not in name and name not in entries, 'Unsupported capsule source entry')
        size = int(size); total += size
        need(total <= MAX_BYTES and len(entries) < 8192, 'Capsule source exceeds inventory budget')
        entries[name] = (mode, identity, size)
    need(entries, 'Empty capsule source')
    return entries


def source_snapshot(root, commit, destination):
    """Export exactly the Git tree, rejecting gitlinks, symlinks and archive rewrites."""
    entries = source_entries(root, commit)
    archive_bytes = git_bytes(root, 'archive', '--format=tar', commit)
    need(len(archive_bytes) <= MAX_BYTES + 16 * 1024 * 1024, 'Oversized capsule source archive')
    seen = set()
    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode='r:') as archive:
        for item in archive:
            if item.isdir():
                continue
            name = item.name
            need(item.isfile() and name in entries and name not in seen, 'Unexpected capsule archive entry')
            mode, identity, size = entries[name]
            need(item.size == size, 'Capsule archive size changed')
            data = archive.extractfile(item).read(size + 1)
            need(hashlib.sha1(f'blob {size}\0'.encode() + data).hexdigest() == identity, 'Capsule archive content changed')
            path = destination / name; path.parent.mkdir(parents=True, exist_ok=True)
            with path.open('xb') as file:
                file.write(data)
            path.chmod(0o755 if mode == '100755' else 0o644); os.utime(path, (0, 0)); seen.add(name)
    need(seen == entries.keys(), 'Capsule archive omitted tracked source')
    for folder, _, _ in os.walk(destination, topdown=False):
        os.chmod(folder, 0o755); os.utime(folder, (0, 0))


def capsule_image(gate):
    subprocess.run(['docker', 'pull', '--platform', gate['scope'], gate['image']], check=True, timeout=600)
    data = json.loads(subprocess.check_output(['docker', 'image', 'inspect', gate['image']], timeout=30))
    need(isinstance(data, list) and len(data) == 1, 'Capsule image identity unavailable')
    row = data[0]; image_id = row.get('Id')
    need(gate['image'] in row.get('RepoDigests', []) and row.get('Os') == 'linux' and row.get('Architecture') == 'amd64'
         and image_id == gate['image_id'] and not (row.get('Config') or {}).get('Volumes'), 'Capsule image digest, platform or volume contract differs')
    return image_id


def execute_capsule(root, commit, gate, image_id):
    with tempfile.TemporaryDirectory(prefix='devtool-source-capsule-') as tmp:
        source = Path(tmp) / 'source'; source.mkdir()
        source_snapshot(root, commit, source)
        # The reviewed image must not rely on wall clock, kernel, host or other
        # ambient state. The policy cannot make an arbitrary test deterministic.
        cidfile = Path(tmp) / 'container-id'
        try:
            subprocess.run(['docker', 'run', '--rm', '--cidfile', str(cidfile), '--pull=never', '--platform', gate['scope'],
                        '--network', 'none', '--read-only', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
                        '--user', '65534:65534', '--tmpfs', '/tmp:rw,nosuid,nodev,mode=1777',
                        '--env', 'HOME=/tmp', '--env', 'TZ=UTC', '--env', 'LANG=C', '--env', 'SOURCE_DATE_EPOCH=0',
                        '--mount', f'type=bind,source={source},target=/src,readonly', '--workdir', '/src',
                            image_id, *gate['argv']], check=True, timeout=1800)
        except BaseException:
            if cidfile.is_file() and not cidfile.is_symlink():
                container = cidfile.read_text().strip()
                if match(HEX, container):
                    try:
                        subprocess.run(['docker', 'rm', '-f', container], check=False, timeout=30, capture_output=True)
                    except (OSError, subprocess.SubprocessError):
                        pass
            raise


def hosted(root, gate_id, output, env, client):
    need(not Path(__file__).resolve().is_relative_to(root.resolve()), 'Source reuse producer must be installed outside candidate checkout')
    slug = env['GITHUB_REPOSITORY']; rid = int(env['GITHUB_REPOSITORY_ID']); source = env['GITHUB_SHA']
    need(match(SLUG, slug) and positive(rid) and match(SHA, source) and git(root, 'rev-parse', 'HEAD') == source, 'Hosted source checkout differs')
    event = env['GITHUB_EVENT_NAME']; run = int(env['GITHUB_RUN_ID']); attempt = int(env['GITHUB_RUN_ATTEMPT'])
    need(positive(run) and positive(attempt) and event in ('pull_request', 'push'), 'Unsupported source reuse event')
    need(env.get('RUNNER_OS') == 'Linux' and env.get('RUNNER_ARCH') == 'X64', 'Unsupported source reuse runner')
    event_path = Path(env['GITHUB_EVENT_PATH'])
    need(event_path.is_file() and event_path.stat().st_size <= 2 * 1024 * 1024, 'Invalid hosted event payload')
    payload = strict_json(event_path.read_bytes())
    need(output.name == 'source-reuse.json' and output.parent.is_dir() and not output.parent.is_symlink() and not output.exists() and not output.is_symlink(), 'Unsafe source reuse proof destination')
    original = None; pr_fields = {}; merge = None
    identity = tree(root, source)
    if event == 'pull_request':
        pr = payload['pull_request']; branch = pr['base']['ref']; base = pr['base']['sha']; head = pr['head']['sha']
        pr_fields = {'pr_number': payload['number'], 'pr_base': base, 'pr_head': head}
        need(positive(pr_fields['pr_number']) and git(root, 'show', '-s', '--format=%P', source).split() == [base, head], 'PR tested checkout is not the exact synthetic merge')
    else:
        branch = env['GITHUB_REF'].removeprefix('refs/heads/'); parents = git(root, 'show', '-s', '--format=%P', source).split()
        need(env['GITHUB_REF'] == 'refs/heads/' + branch and parents, 'Unsupported push source')
        base = parents[0]
    policy = load_policy(root, base, source, slug, rid, branch)
    need(policy is not None, 'Source reuse gate has no reviewed policy')
    gate = next((g for g in policy['gates'] if g['id'] == gate_id), None)
    need(gate is not None and env.get('GITHUB_WORKFLOW_REF', '').split('@')[0] == slug + '/' + gate['workflow_path'], 'Unreviewed hosted source reuse workflow')
    need(repository_matches(client._get('/repos/' + slug), policy), 'Hosted repository identity differs')
    workflow_identity(client, policy, gate)
    if event == 'pull_request':
        need(repository_matches(pr['head']['repo'], policy) and repository_matches(pr['base']['repo'], policy), 'Foreign PR cannot produce source reuse evidence')
    source_entries(root, source)
    image_id = capsule_image(gate)
    if event == 'push' and len(parents) == 2 and attempt == 1:
        try:
            # Provider association, not a guessed PR number. Only one exact merged PR.
            candidates = client.commit_pull_requests(slug, source)
            need(isinstance(candidates, list) and len(candidates) == 1, 'Missing or ambiguous merge association')
            merge = merge_binding(client, policy, candidates[0]['number'], source)
            need(merge['base'] == base and merge['head'] == parents[1] and merge['tree'] == identity, 'Hosted merge checkout differs')
            need(client._get(f'/repos/{slug}/branches/{quote(branch, safe="")}')['commit']['sha'] == source, 'Hosted target branch moved')
            original = verify_original(client, policy, gate, merge, image_id)
            need(client._get(f'/repos/{slug}/branches/{quote(branch, safe="")}')['commit']['sha'] == source, 'Hosted target branch moved during proof')
        except ERRORS:
            original = None
    if original is None:
        execute_capsule(root, source, gate, image_id)
    workflow_identity(client, policy, gate)
    need(git(root, 'rev-parse', 'HEAD') == source and tree(root, source) == identity, 'Hosted checkout moved during gate')
    row = record_binding(policy, gate, source, identity, image_id, run, attempt, event)
    row.update(mode='executed' if original is None else 'reused', **pr_fields)
    if original is not None:
        row['original'] = original
    need(not output.exists() and not output.is_symlink(), 'Source reuse proof already exists')
    _durable_record(output, row)
    return row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--gate', required=True)
    parser.add_argument('--proof', required=True, type=Path)
    args = parser.parse_args()
    try:
        row = hosted(Path.cwd(), args.gate, args.proof, os.environ, GitHubActionsClient(os.environ['GH_TOKEN']))
    except ERRORS:
        print('SOURCE_REUSE_GATE_NOT_QUALIFIED')
        return 1
    print('TREE_EQUIVALENT_REUSED' if row['mode'] == 'reused' else 'EXACT_COMMIT_SOURCE_EXECUTED')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
