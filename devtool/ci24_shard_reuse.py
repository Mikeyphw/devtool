"""Opt-in CI24 isolated shard producer and independent original evidence reader.

The existing reviewed provider remains authoritative for target job inventory,
aggregate, supplementary gates and remote campaign status. No historical
receipt is rewritten, and only original, fresh shard receipts are reusable.
"""
from __future__ import annotations

import argparse
from io import BytesIO
import json
import os
import shutil
import stat
from pathlib import Path
import tempfile
from zipfile import ZipFile

from . import ci24_receiver as r, ci24_profiles, source_reuse as s
from .github_actions import GitHubActionsError
from .native_ci_observation import assert_same_run, validate_jobs
from .native_runtime_preflight import NativePreflightError

POLICY = 'config/ci24-shard-reuse.json'
ALGORITHM = 'devtool.ci24-shard-input.v1'
SCHEMA = 'devtool.ci24-shard-proof.v1'
ROSTER_FILE = 'devtool-ci24-shard-input.json'


class CI24ShardInvalidation(GitHubActionsError):
    """An incomplete campaign, with independently observed shard failures.

    This is not a reusable receipt and is never an authority to dispatch.
    """
    def __init__(self, failed, preserved):
        self.plan = shard_invalidation_plan(failed, preserved)
        super().__init__('CI24 shard evidence refused; affected shards: ' + ', '.join(str(n) for n in self.plan['fresh_required']))


def shard_invalidation_plan(failed, preserved):
    r.require(isinstance(failed, dict) and failed and isinstance(preserved, list)
              and all(type(n) is int and 1 <= n <= 24 for n in [*failed, *preserved])
              and len(preserved) == len(set(preserved)) and not set(failed) & set(preserved)
              and set(failed) | set(preserved) == set(range(1, 25))
              and all(reason in s.INVALIDATION_REASONS for reason in failed.values()), 'invalid shard invalidation inventory')
    return {'schema': s.INVALIDATION_SCHEMA, 'fresh_required': sorted(failed),
            'failures': [{'shard': n, 'reason': failed[n]} for n in sorted(failed)],
            'independently_verified': sorted(preserved), 'aggregate_blocked': True,
            'qualified': False, 'dispatch_authorized': False,
            'next_action': 'RECONCILE_EXISTING_OR_APPROVED_FRESH_EXECUTION'}


def project_invalidation(value):
    """Safe public diagnostic projection of a retained failed observation."""
    if not isinstance(value, dict):
        return None
    try:
        rows = value['failures']
        r.require(isinstance(rows, list) and 1 <= len(rows) <= 24, 'invalid shard invalidation rows')
        failed = {row['shard']: row['reason'] for row in rows}
        r.require(len(failed) == len(rows), 'duplicate shard invalidation')
        plan = shard_invalidation_plan(failed, value['independently_verified'])
        return plan if plan == value else None
    except (GitHubActionsError, TypeError, ValueError, KeyError):
        return None


def producer_sha256():
    # Pin this producer and the actual reused QRE capsule/receiver machinery.
    root = Path(__file__).resolve().parent
    names = ('ci24_shard_reuse.py', 'ci24_receiver.py', 'ci24_profiles.py',
             'source_reuse.py', 'qualification_trust.py', 'qualification_registry.py', 'native_source_identity.py', 'qualification_workflows.py',
             'actions_artifacts.py', 'native_ci_observation.py', 'qualification_reservations.py',
             'ci24_receipts.py', 'actions_dispatch.py', 'actions_runs.py', 'host_file_lock.py', 'xdg.py')
    r.require(all((root/name).is_file() and not (root/name).is_symlink() for name in names), 'unsafe CI24 producer inventory')
    return r.digest(r.canonical({name: r.digest((root/name).read_bytes()) for name in names}))


def config(root, source, profile):
    """Require an independently admitted producer pin, not just a declaration."""
    if type(profile) is not r.Profile or POLICY not in profile.review['producers']:
        return None
    raw = r._blob(root, source, POLICY)
    r.require(r.digest(raw) == profile.review['producers'][POLICY], 'shard reuse policy pin differs')
    row = r.obj(raw)
    r.require(isinstance(row, dict), 'invalid shard reuse policy')
    network = 'dependency_profile' in row
    r.keys(row, 'schema shared_paths image image_id argv environment toolchain_probes producer_sha256 producer_step upload_step' + (' dependency_profile file_roles' if network else ''))
    r.require(row['schema'] == 1 and type(row['schema']) is int and s.match(s.IMAGE, row['image']) and
              isinstance(row['image_id'], str) and row['image_id'].startswith('sha256:') and
              s.match(s.HEX, row['image_id'][7:]) and row['producer_sha256'] == producer_sha256(), 'invalid shard capsule image or producer pin')
    r.require(s.text(row['producer_step']) and s.text(row['upload_step']) and row['producer_step'] != row['upload_step'], 'invalid mandatory shard step identities')
    paths = row['shared_paths']
    r.require(isinstance(paths, list) and len(paths) <= 256 and all(r.path_ok(p) for p in paths)
              and paths == sorted(set(paths)), 'invalid shard shared inputs')
    argv = row['argv']
    r.require(isinstance(argv, list) and 0 < len(argv) <= 32 and all(isinstance(a, str) and 0 < len(a) <= 1024 and '\x00' not in a for a in argv), 'invalid shard command')
    # Reuse QRE02's strict environment/probe validation. The capsule never
    # sees a host checkout, Git metadata, credentials or an open build network.
    s.reviewed_build_inputs(build_gate(row))
    if network:
        r.require(all(any(p == x or p.startswith(x + '/') for x in paths) for p in row['file_roles']),
                  'dependency roles must be shared shard inputs')
    return row


def build_gate(row):
    build = {'source_paths': ['*'], 'file_roles': row.get('file_roles', {}),
             'environment': row['environment'], 'git_metadata': 'none', 'toolchain_probes': row['toolchain_probes']}
    gate = {'image': row['image'], 'image_id': row['image_id'], 'scope': 'linux/amd64',
            'input_contract': s.FINGERPRINT_CONTRACT, 'build_inputs': build,
            'artifact_outputs': [{'name': 'results.zip', 'kind': 'test-report', 'max_bytes': 32*1024*1024, 'executable': False}]}
    if 'dependency_profile' in row:
        build['dependency_profile'] = row['dependency_profile']
        gate['input_contract'] = s.NETWORK_CONTRACT
    return gate


def inputs(root, source, profile, shard):
    row = config(root, source, profile)
    r.require(row is not None and type(shard) is int and 1 <= shard <= 24, 'shard reuse not reviewed')
    group = r.partition(profile.roster)[shard - 1]
    tree, inventory = s.local_tree_inventory(root, source)
    r.require(tree == r._tree(root, source), 'shard source tree differs')
    entries = s.source_entries(root, source)
    r.require(entries == {p: (mode, blob, size) for p, (mode, kind, blob, size) in inventory.items() if kind != 'tree'}, 'shard source inventory differs')
    r.require(ROSTER_FILE not in entries and not any(p.startswith(ROSTER_FILE + '/') for p in entries), 'reserved shard roster path')
    paths = set(row['shared_paths']) | set(group)
    selected = {p: value for p, value in entries.items() if any(p == x or p.startswith(x + '/') for x in paths)}
    r.require(all(any(p == x or p.startswith(x + '/') for p in selected) for x in paths)
              and set(row.get('file_roles', {})) <= selected.keys(), 'missing reviewed shard input')
    manifest = {'algorithm': ALGORITHM, 'repository': profile.repository,
                'binding': profile.binding(), 'policy': row, 'group': group,
                'objects': {p: list(v) for p, v in selected.items()},
                'execution': {'platform': 'linux/amd64', 'network': 'none', 'source': 'readonly',
                              'git_metadata': 'none', 'environment': s.CAPSULE_ENV}}
    fingerprint = r.digest(r.canonical(manifest))
    from .qualification_trust import guard, reviewed_ci24
    guard(profile.policy['repository_id'], manifest, fingerprint, source, tree, reviewed=reviewed_ci24(root, source, profile))
    return fingerprint, group, selected, row


def _receipt(files, identity, group, shard, fingerprint, origin):
    units = sorted(group)
    members = {f'unit-{i+1}.xml': r.digest(files[f'unit-{i+1}.xml']) for i in range(len(units))}
    return {'schema': SCHEMA, 'identity': identity, 'label': f'shard-{shard}', 'status': 'PASS',
            'units': units, 'tests': sum(len(v) for v in group.values()), 'members': members,
            'fingerprint': fingerprint, 'origin': origin}


def verify_local(files, identity, group, shard, fingerprint):
    r.require(set(files) == {'receipt.json', *(f'unit-{i+1}.xml' for i in range(len(group)))}, 'unexpected shard proof inventory')
    row = r.obj(files['receipt.json'])
    r.require(isinstance(row, dict), 'invalid shard proof')
    origin = row.get('origin')
    s.need(r.canonical(row) == r.canonical(_receipt(files, identity, group, shard, fingerprint, origin)),
           'shard fingerprint or receipt mismatch', invalidation='EVIDENCE_CORRUPT')
    for i, unit in enumerate(sorted(group)):
        r._junit(files[f'unit-{i+1}.xml'], group[unit])
    if origin is not None:
        r.keys(origin, 'run_id run_attempt shard artifact_id sha256')
        r.require(all(r.positive(origin[k]) for k in ('run_id', 'run_attempt', 'shard', 'artifact_id'))
                  and origin['shard'] <= 24 and isinstance(origin['sha256'], str) and r.HEX.fullmatch(origin['sha256'])
                  and origin['run_id'] != identity['run_id'], 'invalid original shard locator')
    return row


def verify_shard_job(job, row):
    """Provider evidence must show mandatory ordered producer and upload steps."""
    s.need(job.get('status') == 'completed' and job.get('conclusion') == 'success', 'original shard job failed', invalidation='EXECUTION_NOT_SUCCESSFUL')
    steps = job.get('steps')
    r.require(isinstance(steps, list) and 0 < len(steps) <= 100 and all(isinstance(x, dict) for x in steps), 'shard step inventory unavailable')
    matches = []
    for name in (row['producer_step'], row['upload_step']):
        found = [x for x in steps if x.get('name') == name]
        s.need(len(found) == 1 and found[0].get('status') == 'completed' and found[0].get('conclusion') == 'success'
                  and r.positive(found[0].get('number')), 'required shard producer or upload step did not succeed', invalidation='EXECUTION_NOT_SUCCESSFUL')
        matches.append(found[0]['number'])
    s.need(matches[0] < matches[1], 'shard proof upload did not follow producer', invalidation='EXECUTION_NOT_SUCCESSFUL')


def verify_campaign_jobs(root, source, profile, jobs, event):
    row = config(root, source, profile)
    if row is None:
        return
    prefix = profile.route(event)['prefix']
    by_name = {job.get('name'):job for job in jobs}
    for n in range(1,25):
        name = prefix + f'CI24 shard {n}/24'
        r.require(name in by_name, 'missing required shard job')
        verify_shard_job(by_name[name], row)


def original_jobs(profile, jobs, conclusion, shard=None):
    """Only missing independent siblings/aggregate are allowed on cancellation.

    The reviewed prerequisite roster must be complete, and every selected
    shard is still individually verified. This cannot qualify a campaign.
    """
    names = [j.get('name') for j in jobs]
    expected_names = profile.jobs('workflow_dispatch')
    shard_jobs = {f'CI24 shard {i}/24' for i in range(1,25)}
    prerequisites = expected_names - shard_jobs - {'CI24 aggregate'}
    actual_names = set(names)
    partial = conclusion in ('cancelled', 'timed_out')
    s.need(len(names) == len(actual_names) and (actual_names == expected_names or
           (partial and actual_names <= expected_names and prerequisites <= actual_names)),
           'original job roster differs', invalidation='ROSTER_CHANGED')
    for job in jobs:
        if job['name'] in shard_jobs | {'CI24 aggregate'}:
            continue
        expected = 'skipped' if job['name'] in profile.skipped_jobs('workflow_dispatch') else 'success'
        s.need(job.get('status') == 'completed' and job.get('conclusion') == expected,
               'original shard prerequisite failed', invalidation='PREREQUISITE_FAILED')
    by_name = {job['name']: job for job in jobs}
    if shard is not None:
        s.need(f'CI24 shard {shard}/24' in by_name, 'original shard job missing', invalidation='EVIDENCE_MISSING')
    return by_name


def _verified_shard_archive(root, client, profile, raw, shard):
    from .qualification_workflows import _RunScopedClient
    from .actions_artifacts import _metadata, download_artifact, verify_download
    from .actions_runs import _normalize_run
    repo, run_id, attempt = profile.repository, raw['id'], raw['run_attempt']
    scoped = _RunScopedClient(client, repo, run_id, raw)
    # Use the exact artifact only. Failed sibling jobs may have no artifact.
    name = profile.shard_name(shard, run_id, attempt)
    remote = _normalize_run(raw, repo, run_id)
    catalog = [a for a in scoped.run_artifacts(repo, run_id) if a.get('name') == name]
    s.need(len(catalog) == 1, 'original shard artifact absent or ambiguous',
           invalidation='EVIDENCE_MISSING' if not catalog else 'EVIDENCE_AMBIGUOUS')
    s.check_artifact_deadline(catalog[0])
    a = _metadata(catalog[0], repo, remote)
    r.require(r.positive(a['id']) and isinstance(a.get('digest'), str) and a['digest'].startswith('sha256:')
              and r.HEX.fullmatch(a['digest'][7:]), 'original shard digest unavailable')
    try:
        proof = verify_download(scoped, repo, run_id, a['id'], root)
    except GitHubActionsError as exc:
        if 'no registered download' not in str(exc).lower():
            raise
        download_artifact(scoped, repo, run_id, a['id'], root)
        proof = verify_download(scoped, repo, run_id, a['id'], root)
    s.need(proof.get('archive_verified') is True and proof.get('sha256') == a['digest'][7:], 'original shard archive digest differs', invalidation='EVIDENCE_CORRUPT')
    archive = Path(proof['file'])
    r.require(archive.is_file() and not archive.is_symlink() and archive.stat().st_size <= 32*1024*1024, 'unsafe original shard archive')
    data = archive.read_bytes()
    s.need(r.digest(data) == a['digest'][7:], 'original shard bytes changed', invalidation='EVIDENCE_CORRUPT')
    files = r._archive(BytesIO(data))
    return files, a, proof['sha256']


def original(root, client, profile, identity, shard, fingerprint, run_id, original_shard=None):
    """Reobserve an authenticated original job and exact artifact, never trust a copied verdict."""
    from .qualification_workflows import _ci24_timestamp
    from .actions_artifacts import _metadata
    from .actions_runs import _normalize_run
    repo = profile.repository
    raw = client.get_run(repo, run_id)
    source = raw.get('head_sha'); attempt = raw.get('run_attempt')
    s.need(r.positive(run_id) and run_id != identity['run_id'] and r.positive(attempt)
              and isinstance(source, str) and r.GIT.fullmatch(source) and raw.get('event') == 'workflow_dispatch'
              and raw.get('status') == 'completed' and raw.get('conclusion') in ('success', 'failure', 'cancelled', 'timed_out')
              and s.recursive_git(root, 'merge-base', source, identity['commit']).decode().strip() == source, 'original shard source or run not eligible', invalidation='IDENTITY_CHANGED')
    target = client.get_run(repo, identity['run_id'])
    s.need(target.get('id') == identity['run_id'] and target.get('run_attempt') == identity['run_attempt']
              and target.get('head_sha') == identity['commit'] and target.get('event') == identity['event']
              and _ci24_timestamp(raw.get('updated_at')) <= _ci24_timestamp(target.get('created_at')),
              'original qualification was not completed before target campaign', invalidation='IDENTITY_CHANGED')
    old = ci24_profiles.select(root, source, repo)
    s.need(type(old) is r.Profile and old.binding() == profile.binding(), 'original reviewed policy differs', invalidation='POLICY_CHANGED')
    route = old.route('workflow_dispatch')
    record = {'repository': repo, 'source_sha': source, 'branch': raw.get('head_branch'),
              'event': 'workflow_dispatch', 'workflow': route['workflow'], 'workflow_id': route['workflow_id'],
              'run_id': run_id, 'run_attempt': attempt, **old.binding()}
    old_identity = r.remote_binding(client, old, root, record, raw)
    r.verify_identity(root, source, old, old_identity)
    group = r.partition(profile.roster)[shard-1]
    candidates = [i for i,g in enumerate(r.partition(old.roster),1) if g == group]
    s.need(len(candidates) == 1 and (original_shard is None or original_shard == candidates[0]), 'original test roster differs', invalidation='ROSTER_CHANGED')
    n = candidates[0]
    previous_fingerprint, _, _, original_config = inputs(root, source, old, n)
    s.need(previous_fingerprint == fingerprint, 'original shard build inputs differ', invalidation='INPUTS_CHANGED')
    jobs = validate_jobs(client.run_attempt_jobs(repo, run_id, attempt), run_id, attempt)
    job = original_jobs(old, jobs, raw['conclusion'], n)[f'CI24 shard {n}/24']
    verify_shard_job(job, original_config)
    files, a, archive_sha = _verified_shard_archive(root, client, old, raw, n)
    name = old.shard_name(n, run_id, attempt)
    old_row = verify_local(files, old_identity, group, n, fingerprint)
    s.need(old_row['origin'] is None, 'original shard must be freshly executed', invalidation='IDENTITY_CHANGED')
    final = client.get_run(repo, run_id)
    assert_same_run(raw, final)
    r.exact(r.remote_binding(client, old, root, record, final), old_identity, 'original run identity changed')
    r.exact(sorted(client.run_attempt_jobs(repo, run_id, attempt), key=lambda j:j['id']),
            sorted(jobs, key=lambda j:j['id']), 'original job observation changed')
    # Recheck the selected catalog row after all proof reads. Expiration or a
    # changed artifact digest cannot be hidden by a registered local copy.
    final_catalog = [entry for entry in client.run_artifacts(repo, run_id) if entry.get('name') == name]
    s.need(len(final_catalog) == 1, 'original artifact inventory changed', invalidation='EVIDENCE_CHANGED')
    s.check_artifact_deadline(final_catalog[0])
    s.need(_metadata(final_catalog[0], repo, _normalize_run(final,repo,run_id)) == a,
           'original artifact metadata changed', invalidation='EVIDENCE_CHANGED')
    provenance = {'run_id': run_id, 'run_attempt': attempt, 'shard': n, 'artifact_id': a['id'], 'sha256': archive_sha}
    from .qualification_trust import guard, reviewed_ci24
    guard(profile.policy['repository_id'], original_config, old_row, provenance, r.digest(files['receipt.json']),
          reviewed=reviewed_ci24(root, identity['commit'], profile))
    return provenance, {k:v for k,v in files.items() if k != 'receipt.json'}


def verify(root, source, profile, identity, shard, files, client):
    fingerprint, group, _, _ = inputs(root, source, profile, shard)
    row = verify_local(files, identity, group, shard, fingerprint)
    origin = row['origin']
    if origin is not None:
        r.require(client is not None, 'authenticated original evidence reader required')
        actual, payload = original(root, client, profile, identity, shard, fingerprint, origin['run_id'], origin['shard'])
        r.exact(actual, origin, 'original artifact locator differs')
        s.need(payload == {k:v for k,v in files.items() if k != 'receipt.json'}, 'reused shard payload differs', invalidation='EVIDENCE_CORRUPT')
    from .qualification_trust import guard, reviewed_ci24
    guard(profile.policy['repository_id'], row, r.digest(files['receipt.json']), reviewed=reviewed_ci24(root,source,profile))
    return row['tests'], r.digest(files['receipt.json']), {'fingerprint': fingerprint, 'origin': origin}


RECOVERY_SCHEMA = 'devtool.ci24-campaign-recovery.v1'
RECOVERABLE_CONCLUSIONS = ('failure', 'cancelled', 'timed_out')


def recover_campaign(root, client, profile, record, raw, identity):
    """Inspect a terminal incomplete isolated campaign through native proofs.

    A successful shard is still not a successful workflow. Downloads use the
    normal durable artifact registration; interruption of this observer does
    not repeat execution. The plan never dispatches or confers qualification.
    """
    from .actions_artifacts import _metadata
    from .actions_runs import _normalize_run
    repo, source, rid, attempt = profile.repository, identity['commit'], identity['run_id'], identity['run_attempt']
    if raw.get('event') != 'workflow_dispatch' or raw.get('conclusion') not in RECOVERABLE_CONCLUSIONS:
        return None
    policy = config(root, source, profile)
    if policy is None:
        return None
    r.require(raw.get('status') == 'completed', 'campaign recovery requires terminal native run')
    r.exact(r.remote_binding(client, profile, root, record, raw), identity, 'campaign recovery identity changed')
    r.verify_identity(root, source, profile, identity)
    jobs = validate_jobs(client.run_attempt_jobs(repo, rid, attempt), rid, attempt)
    # Refuse ambiguous or missing prerequisite evidence rather than counting
    # any sibling as qualified by a workflow's partial success.
    by_name = original_jobs(profile, jobs, raw['conclusion'])
    verified, failed, observed = [], [], {}
    for n in range(1, 25):
        try:
            job = by_name.get(f'CI24 shard {n}/24')
            s.need(job is not None, 'unregistered shard', invalidation='EVIDENCE_MISSING')
            verify_shard_job(job, policy)
            files, artifact, digest = _verified_shard_archive(root, client, profile, raw, n)
            _, proof, provenance = verify(root, source, profile, identity, n, files, client)
            from .qualification_trust import guard, reviewed_ci24
            guard(profile.policy['repository_id'], identity, digest, proof, provenance, reviewed=reviewed_ci24(root,source,profile))
            observed[n] = artifact
            verified.append({'shard': n, 'job_id': job['id'], 'artifact_id': artifact['id'],
                             'archive_sha256': digest, 'receipt_sha256': proof,
                             'fingerprint': provenance['fingerprint'], 'origin': provenance['origin']})
        except (GitHubActionsError, NativePreflightError, OSError, ValueError, RuntimeError) as exc:
            failed.append({'shard': n, 'reason': s.invalidation_reason(exc)})
    final = client.get_run(repo, rid)
    assert_same_run(raw, final)
    r.exact(r.remote_binding(client, profile, root, record, final), identity, 'campaign recovery run changed')
    r.exact(sorted(client.run_attempt_jobs(repo, rid, attempt), key=lambda j: j['id']),
            sorted(jobs, key=lambda j: j['id']), 'campaign recovery job inventory changed')
    remote = _normalize_run(final, repo, rid)
    catalog = client.run_artifacts(repo, rid)
    for n, artifact in observed.items():
        rows = [a for a in catalog if a.get('name') == profile.shard_name(n, rid, attempt)]
        s.need(len(rows) == 1, 'campaign recovery artifact inventory changed', invalidation='EVIDENCE_CHANGED')
        s.check_artifact_deadline(rows[0])
        s.need(_metadata(rows[0], repo, remote) == artifact, 'campaign recovery artifact changed', invalidation='EVIDENCE_CHANGED')
    from .qualification_trust import guard, reviewed_ci24
    # Recheck each recovered shard after the last provider read. A late denial
    # cannot leave an otherwise verified sibling falsely reusable.
    for row in tuple(verified):
        try:
            guard(profile.policy['repository_id'], identity, row, reviewed=reviewed_ci24(root,source,profile))
        except s.ReuseInvalidation as exc:
            verified.remove(row)
            failed.append({'shard':row['shard'], 'reason':s.invalidation_reason(exc)})
    failed.sort(key=lambda row: row['shard'])
    return {'schema': RECOVERY_SCHEMA, 'source_sha': source, 'source_tree': identity['tree'],
            'repository_id': identity['repository_id'], 'workflow_id': identity['workflow_id'],
            'run_id': rid, 'run_attempt': attempt, 'workflow_conclusion': raw['conclusion'],
            'verified_shards': verified, 'fresh_required': failed, 'aggregate_blocked': True,
            'qualification_conferred': False, 'dispatch_authorized': False,
            'next_action': 'REOBSERVE_OR_EXPLICIT_REVIEWED_RECOVERY'}


def project_recovery(value, record):
    """Bounded diagnostic projection; historical plan never grants reuse."""
    if not isinstance(value, dict):
        return None
    try:
        keys = {'schema', 'source_sha', 'source_tree', 'repository_id', 'workflow_id', 'run_id',
                'run_attempt', 'workflow_conclusion', 'verified_shards', 'fresh_required',
                'aggregate_blocked', 'qualification_conferred', 'dispatch_authorized', 'next_action'}
        r.require(set(value) == keys and value['schema'] == RECOVERY_SCHEMA
                  and value['workflow_conclusion'] in RECOVERABLE_CONCLUSIONS
                  and value['aggregate_blocked'] is True and value['qualification_conferred'] is False
                  and value['dispatch_authorized'] is False
                  and value['next_action'] == 'REOBSERVE_OR_EXPLICIT_REVIEWED_RECOVERY', 'invalid recovery plan')
        r.require(all(r.positive(value[k]) and value[k] == record.get(k)
                      for k in ('repository_id', 'workflow_id', 'run_id', 'run_attempt'))
                  and value['source_sha'] == record.get('source_sha')
                  and isinstance(value['source_tree'], str) and r.GIT.fullmatch(value['source_tree'])
                  and value['source_tree'] == record.get('source_tree'), 'recovery plan context differs')
        seen = set()
        for key in ('verified_shards', 'fresh_required'):
            rows = value[key]
            r.require(isinstance(rows, list) and len(rows) <= 24, 'invalid recovery roster')
            for row in rows:
                r.require(isinstance(row, dict) and r.positive(row.get('shard')) and row['shard'] <= 24
                          and row['shard'] not in seen, 'invalid recovery shard')
                seen.add(row['shard'])
                if key == 'fresh_required':
                    r.require(set(row) == {'shard', 'reason'} and row['reason'] in s.INVALIDATION_REASONS, 'invalid recovery reason')
                else:
                    r.require(set(row) == {'shard', 'job_id', 'artifact_id', 'archive_sha256', 'receipt_sha256', 'fingerprint', 'origin'}
                              and all(r.positive(row[k]) for k in ('job_id', 'artifact_id'))
                              and all(isinstance(row[k], str) and r.HEX.fullmatch(row[k]) for k in ('archive_sha256', 'receipt_sha256', 'fingerprint')), 'invalid recovered shard evidence')
                    origin = row['origin']
                    if origin is not None:
                        r.require(isinstance(origin, dict) and set(origin) == {'run_id', 'run_attempt', 'shard', 'artifact_id', 'sha256'}
                                  and all(r.positive(origin[k]) for k in ('run_id', 'run_attempt', 'shard', 'artifact_id'))
                                  and origin['shard'] <= 24 and origin['run_id'] != value['run_id']
                                  and isinstance(origin['sha256'], str) and r.HEX.fullmatch(origin['sha256']), 'invalid recovered original locator')
        r.require(seen == set(range(1,25)), 'incomplete recovery roster')
        return value
    except (GitHubActionsError, TypeError, ValueError, KeyError):
        return None


def fresh(root, source, fingerprint, group, selected, row):
    """Run exactly the reviewed shard projection in the existing isolated capsule."""
    gate = build_gate(row)
    environment = s.build_environment(gate, source, r._tree(root, source))
    with tempfile.TemporaryDirectory(prefix='devtool-ci24-') as tmp:
        folder = Path(tmp); snapshot = folder/'source'; snapshot.mkdir()
        for name, (mode, blob, size) in selected.items():
            target = snapshot/name; target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(s.checked_blob(root, blob, size)); target.chmod(0o755 if mode == '100755' else 0o644); os.utime(target, (0,0))
        roster = snapshot/ROSTER_FILE
        roster.write_bytes(r.canonical({'fingerprint': fingerprint, 'tests': group})); roster.chmod(0o644); os.utime(roster, (0,0))
        for path, _, _ in os.walk(snapshot, topdown=False):
            os.chmod(path, 0o755); os.utime(path, (0,0))
        image = s.capsule_image(gate)
        for i, probe in enumerate(row['toolchain_probes']):
            data = s.run_capsule(snapshot, folder/f'probe-{i}', gate, image, probe['argv'], environment, capture=True, timeout=120)
            r.require(r.digest(data) == probe['stdout_sha256'], 'shard toolchain probe differs')
        options = {}
        if s.network_gate(gate):
            dependencies = folder/'dependencies'
            s.stage_dependencies(gate, dependencies)
            options['dependencies'] = dependencies
        raw = s.run_capsule(snapshot, folder/'container-id', gate, image, row['argv'], environment, artifact_capture=True, **options)
        # The reviewed command returns a bounded ZIP of only JUnit files.
        files = r._archive(BytesIO(raw))
        r.require(set(files) == {f'unit-{i+1}.xml' for i in range(len(group))}, 'unexpected fresh shard output')
        for i, unit in enumerate(sorted(group)):
            r._junit(files[f'unit-{i+1}.xml'], group[unit])
        return files


def produce(root, client, profile, identity, shard, output, candidates=()):
    source = identity['commit']
    r.verify_remote_source(client, profile.repository, profile.policy['repository_id'], source, identity['tree'])
    fingerprint, group, selected, row = inputs(root, source, profile, shard)
    r.verify_identity(root, source, profile, identity)
    r.require(not output.exists() and not output.is_symlink() and output.parent.is_dir() and output.parent.resolve() == output.parent
              and not output.is_relative_to(root.resolve()), 'unsafe shard output destination')
    r.require(len(candidates) <= 24 and len(set(candidates)) == len(candidates) and all(r.positive(x) for x in candidates), 'invalid shard candidate roster')
    origin = None; rejected = []; invalidated = []
    for run_id in candidates:
        try:
            origin, payload = original(root, client, profile, identity, shard, fingerprint, run_id)
            break
        except (GitHubActionsError, NativePreflightError, OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
            rejected.append(run_id)
            invalidated.append({'run_id': run_id, 'reason': s.invalidation_reason(exc)})
            continue
    if origin is None:
        from .qualification_trust import guard, reviewed_ci24
        guard(profile.policy['repository_id'], row, selected, fingerprint, identity, reviewed=reviewed_ci24(root,source,profile))
        payload = fresh(root, source, fingerprint, group, selected, row)
    receipt = _receipt(payload, identity, group, shard, fingerprint, origin)
    payload['receipt.json'] = r.canonical(receipt)
    verify_local(payload, identity, group, shard, fingerprint)
    from .qualification_trust import guard, reviewed_ci24
    guard(profile.policy['repository_id'], receipt, r.digest(payload['receipt.json']), reviewed=reviewed_ci24(root,source,profile))
    r.require(inputs(root, source, ci24_profiles.select(root, source, profile.repository), shard)[0] == fingerprint, 'shard input changed during qualification')
    r.verify_remote_source(client, profile.repository, profile.policy['repository_id'], source, identity['tree'])
    r.require(not output.exists() and not output.is_symlink() and output.parent.is_dir() and output.parent.resolve() == output.parent
              and not output.is_relative_to(root.resolve()), 'unsafe shard output destination')
    # Exclusive reservation, payload readback and proof-last publication.
    # An interrupted directory has no complete proof; it is never overwritten.
    output.mkdir(mode=0o700)
    try:
        for name, value in payload.items():
            if name == 'receipt.json':
                continue
            with (output/name).open('xb') as stream:
                stream.write(value); stream.flush(); os.fsync(stream.fileno())
        for name, value in payload.items():
            if name == 'receipt.json':
                continue
            fd = os.open(output/name, os.O_RDONLY | os.O_NONBLOCK | getattr(os, 'O_NOFOLLOW', 0))
            with os.fdopen(fd, 'rb') as stream:
                info = os.fstat(stream.fileno())
                r.require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size == len(value)
                          and stream.read(len(value)+1) == value, 'shard publication readback differs')
        r.require({p.name for p in output.iterdir()} == set(payload)-{'receipt.json'}, 'shard publication inventory differs')
        # This is a private new directory, with no prior receipt to replace.
        from .actions_dispatch import _durable_record
        _durable_record(output/'receipt.json', receipt)
        r.exact(r.obj((output/'receipt.json').read_bytes()), receipt, 'published shard proof differs')
        guard(profile.policy['repository_id'], row, receipt, r.digest(payload['receipt.json']), reviewed=reviewed_ci24(root,source,profile))
    except BaseException:
        shutil.rmtree(output)
        raise
    return {'decision': 'REUSED_VERIFIED' if origin else 'FRESH_QUALIFIED', 'receipt': receipt,
            'rejected_candidate_runs': rejected,
            'invalidation': {'schema': s.INVALIDATION_SCHEMA, 'shard': shard,
                             'candidates': invalidated, 'dispatch_authorized': False,
                             'decision': 'REUSED_VERIFIED' if origin else 'FRESH_QUALIFIED',
                             'reason': None if origin else 'NO_ELIGIBLE_ORIGINAL'}}


def main(argv=None):
    from .qualification_workflows import _client, _identity, _ci24_pr_binding, _ci24_pr_run
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--run-id', type=int, required=True)
    parser.add_argument('--shard', type=int, required=True)
    parser.add_argument('--candidate-run', type=int, action='append', default=[])
    parser.add_argument('--candidate-runs', help='Comma-separated positive run IDs, passed as data')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    if args.candidate_runs is not None:
        import re
        if args.candidate_run or len(args.candidate_runs) > 480 or (args.candidate_runs and not re.fullmatch(r'[1-9][0-9]{0,18}(?:,[1-9][0-9]{0,18}){0,23}', args.candidate_runs)):
            parser.error('invalid candidate run roster')
        args.candidate_run = [int(n) for n in args.candidate_runs.split(',')] if args.candidate_runs else []
    root = args.repo.resolve()
    try:
        r.require(not Path(__file__).resolve().is_relative_to(root), 'CI24 producer must be installed outside candidate checkout')
        r.require(os.getenv('RUNNER_OS') == 'Linux' and os.getenv('RUNNER_ARCH') == 'X64', 'unsupported CI24 runner')
        source, branch = _identity(root)
        client, repo = _client(root)
        profile = ci24_profiles.select(root, source, repo)
        raw = client.get_run(repo, args.run_id)
        event = raw.get('event')
        r.require(event in ('workflow_dispatch', 'pull_request') and raw.get('status') == 'in_progress', 'producer requires exact active reviewed run')
        route = profile.route(event)
        record = {'repository': repo, 'source_sha': source, 'branch': branch, 'event': event,
                  'workflow': route['workflow'], 'workflow_id': route['workflow_id'], 'provider': profile.id, 'run_id': args.run_id, **profile.binding()}
        if event == 'pull_request':
            prs = raw.get('pull_requests')
            r.require(isinstance(prs, list) and len(prs) == 1 and r.positive(prs[0].get('number')), 'ambiguous PR run')
            record['pr_number'] = prs[0]['number']
            pr = _ci24_pr_binding(client, repo, record['pr_number'], source, branch)
            _ci24_pr_run(client, raw, record, pr)
        identity = r.remote_binding(client, profile, root, record, raw)
        r.require(os.getenv('GITHUB_REPOSITORY', '').casefold() == repo.casefold()
                  and os.getenv('GITHUB_REPOSITORY_ID') == str(identity['repository_id'])
                  and os.getenv('GITHUB_EVENT_NAME') == event
                  and os.getenv('GITHUB_WORKFLOW_REF', '').split('@')[0].casefold() == (repo + '/' + identity['workflow_path']).casefold(),
                  'hosted repository or workflow context differs')
        if event == 'workflow_dispatch':
            r.require(os.getenv('GITHUB_SHA') == source, 'hosted source environment differs')
        r.require(str(args.run_id) == os.getenv('GITHUB_RUN_ID') and str(identity['run_attempt']) == os.getenv('GITHUB_RUN_ATTEMPT'), 'hosted run environment differs')
        output = produce(root, client, profile, identity, args.shard, args.output.absolute(), args.candidate_run)
        print(json.dumps(output, sort_keys=True)); return 0
    except (GitHubActionsError, NativePreflightError, OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
        print(json.dumps({'schema': s.INVALIDATION_SCHEMA, 'decision': 'REFUSED',
                          'reason': s.invalidation_reason(exc), 'dispatch_authorized': False}, sort_keys=True),
              file=__import__('sys').stderr); return 2


if __name__ == '__main__':
    raise SystemExit(main())
