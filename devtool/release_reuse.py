"""QRE07: consume verified unsigned APKs in an independently reviewed signing lane.

No secret access, signing implementation, build engine, dispatch or publication.
A separate protected workflow signs freshly. Existing release qualification is
reused; this lane additionally proves exact release-input and APK continuity.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
from importlib.resources import files
import json
import os
import sys
from pathlib import Path
import re
import shutil
import stat
import tempfile
from urllib.parse import quote
from zipfile import ZipFile

from . import actions_release as release
from . import source_reuse as reuse
from .actions_artifacts import _digest, _metadata, verify_download
from .actions_android import _tool, _run
from .actions_android_contracts import check_native_library_pages
from .actions_dispatch import _durable_record
from .actions_unsigned import inspect_unsigned, _publish_exclusive
from .delivery_pr_merge import _postmerge, _reviewed_merge_policy
from .delivery_postmerge_policy import POLICY_PATH as PUSH_POLICY
from .ga00_environment import SIGNING_ENVIRONMENT, inspect_environment, verify_single_owner_approval
from .github_actions import GitHubActionsClient, resolve_token

POLICY = 'devtool.release-reuse-policy.v1'
INPUT = 'devtool.android-release-input.v1'
PREPARATION = 'devtool.release-preparation.v1'
FINAL = 'devtool.reused-release-verification.v1'
PREPARATION_FILE = 'release-preparation.json'
MAX_RECEIPT = 64 * 1024
MAX_APK_EXPANDED = 512 * 1024 * 1024
MAX_APK_MEMBERS = 65536
PACKAGE = re.compile(r'[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+\Z')
FIELDS = {'schema', 'repository', 'repository_id', 'base_branch', 'target_sha', 'pr_number',
          'gate_id', 'unsigned_member', 'metadata_path', 'packaging_inputs', 'application_id',
          'signer_sha256', 'owner_reviewer_id', 'workflow', 'workflow_id', 'workflow_sha256',
          'job', 'prepare_step', 'sign_step', 'attest_step', 'upload_step', 'artifact_name',
          'signed_member', 'native_release_sha256'}


def native_release_sha256():
    """Pin the new admission adapter and the existing qualification boundaries."""
    package = files('devtool')
    return reuse.graph_hash({name: reuse.digest(package.joinpath(name).read_bytes()) for name in (
        'release_reuse.py', 'actions_release.py', 'source_reuse.py', 'qualification_trust.py', 'qualification_registry.py', 'actions_unsigned.py',
        'actions_android.py', 'actions_android_contracts.py', 'delivery_pr_merge.py',
        'delivery_postmerge_policy.py', 'ga00_environment.py', 'delivery_ci_policy.py',
        'delivery_ci_evidence.py', 'native_ci_observation.py', 'native_source_identity.py',
        'actions_artifacts.py', 'actions_dispatch.py', 'actions_runs.py', 'artifact_registry.py',
        'github_actions.py', 'host_capabilities.py', 'qualification_reservations.py',
        'ci24_receipts.py', 'host_file_lock.py', 'xdg.py')})


def load_policy(root, filename):
    raw, digest = release.read_trust_policy(root, filename)
    row = reuse.strict_json(raw)
    reuse.need(isinstance(row, dict) and set(row) == FIELDS and row['schema'] == POLICY,
               'Invalid independent release-reuse trust policy')
    reuse.need(reuse.match(reuse.SLUG, row['repository']) and reuse.match(reuse.BRANCH, row['base_branch'])
               and '..' not in row['base_branch'] and reuse.match(reuse.SHA, row['target_sha'])
               and all(reuse.positive(row[k]) for k in ('repository_id', 'pr_number', 'owner_reviewer_id', 'workflow_id'))
               and reuse.match(reuse.GATE, row['gate_id']) and reuse.match(PACKAGE, row['application_id'])
               and reuse.match(reuse.HEX, row['signer_sha256']) and reuse.match(reuse.HEX, row['workflow_sha256'])
               and reuse.match(reuse.WORKFLOW, row['workflow'])
               and row['native_release_sha256'] == native_release_sha256(), 'Release-reuse trust identities differ')
    for key in ('unsigned_member', 'signed_member'):
        reuse.need(reuse.match(reuse.OUTPUT_NAME, row[key]) and row[key].endswith('.apk'), 'Expected one reviewed APK member')
    reuse.need(row['unsigned_member'] != row['signed_member'] and reuse.match(reuse.ARTIFACT_LABEL, row['artifact_name']),
               'Ambiguous signing output identity')
    names = [row[k] for k in ('prepare_step', 'sign_step', 'attest_step', 'upload_step')]
    reuse.need(reuse.text(row['job']) and all(reuse.text(n) for n in names) and len(set(names)) == 4,
               'Invalid reviewed signing step names')
    reuse.source_path(row['metadata_path'])
    inputs = row['packaging_inputs']
    reuse.need(isinstance(inputs, list) and 1 <= len(inputs) <= 64, 'Missing reviewed packaging inputs')
    for path in inputs:
        reuse.source_path(path)
    reuse.need(len(set(inputs)) == len(inputs) and row['metadata_path'] not in inputs,
               'Duplicate release input identity')
    return {**row, '_policy_sha256': digest}


def signing_workflow(root, policy, binding):
    """Only an independently pinned direct protected signing job is admitted."""
    raw = reuse.blob(root, binding['base_sha'], policy['workflow'], limit=512 * 1024)
    reuse.need(raw is not None and reuse.digest(raw) == policy['workflow_sha256']
               and reuse.blob(root, binding['head_sha'], policy['workflow'], limit=512 * 1024) == raw,
               'Signing workflow differs from prior-base independent review')
    doc = reuse.graph_document(raw)
    triggers = doc.get('on', doc.get(True))
    reuse.need(isinstance(triggers, dict) and set(triggers) == {'workflow_dispatch'},
               'Signing must use a separately dispatched workflow')
    jobs = doc.get('jobs')
    reuse.need(isinstance(jobs, dict) and len(jobs) == 1, 'Reviewed signing requires one direct protected job')
    job = next(iter(jobs.values()))
    reuse.need(isinstance(job, dict) and job.get('name') == policy['job']
               and job.get('environment') == SIGNING_ENVIRONMENT
               and not any(k in job for k in ('uses', 'strategy', 'if', 'continue-on-error', 'needs', 'container', 'services')),
               'Signing job must remain independently protected and unconditional')
    steps = job.get('steps')
    reuse.need(isinstance(steps, list) and 4 <= len(steps) <= 64 and all(isinstance(s, dict) for s in steps),
               'Invalid signing job steps')
    names = [s.get('name') for s in steps]
    required = [policy[k] for k in ('prepare_step', 'sign_step', 'attest_step', 'upload_step')]
    reuse.need(all(names.count(n) == 1 for n in required) and [names.index(n) for n in required] == sorted(names.index(n) for n in required),
               'Signing preparation/signing/attestation/upload order differs')
    for step in steps:
        reuse.need('continue-on-error' not in step and 'if' not in step, 'Conditional or failure-tolerant signing step refused')
        if 'uses' in step:
            reuse.need(reuse.match(reuse.PINNED_ACTION, step['uses']), 'Signing Actions must be pinned by full commit')
    prep, sign, attest, upload = (steps[names.index(n)] for n in required)
    reuse.need(isinstance(prep.get('run'), str) and 'devtool.release_reuse' in prep['run']
               and isinstance(sign.get('run'), str) and bool(sign['run'].strip())
               and isinstance(attest.get('uses'), str) and attest['uses'].startswith('actions/attest-build-provenance@')
               and isinstance(upload.get('uses'), str) and upload['uses'].startswith('actions/upload-artifact@')
               and isinstance(upload.get('with'), dict) and upload['with'].get('name') == policy['artifact_name']
               and upload['with'].get('if-no-files-found') == 'error', 'Required signing workflow stages differ')
    expected_paths = {f'${{{{ runner.temp }}}}/qre-release/{name}' for name in (policy['signed_member'], PREPARATION_FILE)}
    for step, key in ((attest, 'subject-path'), (upload, 'path')):
        fields = step.get('with')
        paths = fields.get(key) if isinstance(fields, dict) else None
        reuse.need(isinstance(paths, str) and len(paths.splitlines()) == 2
                   and set(paths.splitlines()) == expected_paths, 'Signing must attest and upload the exact APK and preparation receipt')
    # The workflow bytes are independently reviewed. The checks above enforce
    # a narrow structural profile, not semantic analysis of shell scripts.


def release_inputs(root, binding, policy, gate):
    contract = reuse.reviewed_build_inputs(gate)
    roles = contract['file_roles']
    meta_path = policy['metadata_path']
    reuse.need(roles.get(meta_path) == 'version-metadata' and all(roles.get(path) in
               ('build-config', 'patch', 'generated-source', 'dependency-lock', 'external-vendored', 'toolchain-lock')
               for path in policy['packaging_inputs']), 'Release metadata or packaging input is absent from reviewed build fingerprint')
    raw = reuse.blob(root, binding['head_sha'], meta_path)
    reuse.need(raw is not None, 'Missing committed release metadata')
    metadata = reuse.strict_json(raw)
    reuse.need(isinstance(metadata, dict) and set(metadata) == {'schema', 'application_id', 'version_code', 'version_name', 'variant'}
               and metadata['schema'] == INPUT and metadata['application_id'] == policy['application_id']
               and metadata['variant'] == 'release' and reuse.positive(metadata['version_code'])
               and reuse.text(metadata['version_name']), 'Invalid target release metadata')
    packaging = []
    for path in sorted(policy['packaging_inputs']):
        data = reuse.blob(root, binding['head_sha'], path, limit=512 * 1024)
        reuse.need(data is not None, 'Missing committed packaging input')
        packaging.append({'path': path, 'sha256': reuse.digest(data)})
    return {'metadata': metadata, 'metadata_sha256': reuse.digest(raw), 'packaging_inputs': packaging,
            'release_input_sha256': reuse.graph_hash({'metadata': reuse.digest(raw), 'packaging': packaging})}


def qualification_context(root, client, policy):
    root = root.resolve()
    identity = {'repository': policy['repository'], 'repository_id': policy['repository_id'], 'base_branch': policy['base_branch']}
    merge = reuse.merge_binding(client, identity, policy['pr_number'], policy['target_sha'])
    reuse.need(reuse.git_bytes(root, 'rev-parse', 'HEAD', offline=True).decode().strip() == merge['head']
               and reuse.git_bytes(root, 'rev-parse', 'HEAD^{tree}', offline=True).decode().strip() == merge['tree']
               and not reuse.git_bytes(root, 'status', '--porcelain', offline=True), 'Exact clean reviewed PR-head checkout required')
    binding = {'repository': policy['repository'], 'number': merge['number'], 'head_sha': merge['head'],
               'base_sha': merge['base'], 'source_tree': merge['tree'], 'head': merge['head_branch'], 'base': policy['base_branch']}
    proof = {'repository_id': policy['repository_id'], 'merge_commit': merge['target'], 'source_tree': merge['tree'],
             'head_sha': merge['head'], 'base_sha': merge['base'], 'pr_number': merge['number']}
    # Preserve existing required PR and exact push policy; candidate cannot
    # choose its own reduced release requirements.
    _reviewed_merge_policy(root, binding)
    push_policy = reuse.blob(root, merge['base'], PUSH_POLICY)
    reuse.need(push_policy is not None and reuse.blob(root, merge['head'], PUSH_POLICY) == push_policy,
               'Postmerge policy differs from prior-base review')
    reviewed = reuse.load_policy(root, merge['base'], merge['head'], policy['repository'], policy['repository_id'], policy['base_branch'])
    reuse.need(reviewed is not None, 'Missing reviewed native qualification policy')
    selected = [g for g in reviewed['gates'] if g['id'] == policy['gate_id']]
    reuse.need(len(selected) == 1 and reuse.artifact_gate(selected[0]) and reuse.fingerprint_gate(selected[0]),
               'Release gate is not a reviewed artifact-producing build')
    gate = selected[0]
    roster = reuse.reviewed_artifact_outputs(gate)
    reuse.need(any(x['name'] == policy['unsigned_member'] and x['kind'] == 'unsigned-apk' and not x['executable'] for x in roster),
               'No reviewed unsigned APK output')
    signing_workflow(root, policy, binding)
    reuse.need(all(g['workflow_id'] != policy['workflow_id'] for g in reviewed['gates']), 'Signing cannot be a reused qualification gate')
    inputs = release_inputs(root, binding, policy, gate)
    observation = _postmerge(client, binding, proof, root)
    reuse.need(observation.get('postmerge_policy_qualified') is True and observation.get('push_workflows_verified') is True
               and observation.get('postmerge_policy') is not None, 'Exact independent postmerge qualification required',
               invalidation='PREREQUISITE_FAILED')
    reuse.need(not observation['postmerge_policy']['excluded_pr_workflows'],
               'This signing profile requires all required PR workflows in the independent push roster')
    reuse.check_trust(reviewed, gate, policy, inputs, observation, proof)
    return binding, proof, reviewed, gate, inputs, observation


def signing_run(client, policy, run_id, attempt, *, complete):
    reuse.need(reuse.positive(run_id) and type(attempt) is int and attempt == 1,
               'Signing requires a distinct first attempt with unambiguous owner approval')
    slug = policy['repository']; row = client.get_run(slug, run_id)
    identity = {'repository': slug, 'repository_id': policy['repository_id']}
    reuse.need(reuse.repository_matches(client.repository(slug), identity)
               and client._get(f'/repos/{slug}/branches/{quote(policy["base_branch"], safe="")}').get('protected') is True,
               'Signing repository or protected branch identity differs')
    reuse.need(row.get('id') == run_id and row.get('run_attempt') == attempt
               and row.get('workflow_id') == policy['workflow_id'] and row.get('path') == policy['workflow']
               and row.get('event') == 'workflow_dispatch' and row.get('head_sha') == policy['target_sha']
               and row.get('head_branch') == policy['base_branch']
               and reuse.repository_matches(row.get('repository'), identity)
               and reuse.repository_matches(row.get('head_repository'), identity), 'Signing run identity differs')
    reuse.need((row.get('status'), row.get('conclusion')) == (('completed', 'success') if complete else ('in_progress', None)),
               'Signing run is not in the required execution state')
    workflow = client.workflow(slug, str(policy['workflow_id']))
    reuse.need(workflow.get('id') == policy['workflow_id'] and workflow.get('path') == policy['workflow']
               and workflow.get('state') == 'active', 'Reviewed signing workflow is not active')
    profile = inspect_environment(client, slug, approval_profile='single-owner', expected_owner_id=policy['owner_reviewer_id'])
    reuse.need(profile.get('verified') is True, 'Independent signing environment approval policy is unverified')
    approval = verify_single_owner_approval(client, slug, run_id=run_id, run_attempt=attempt,
                                          owner_id=policy['owner_reviewer_id'], environment_id=profile['environment_id'])
    jobs = client.run_attempt_jobs(slug, run_id, attempt)
    reuse.need(isinstance(jobs, list) and len(jobs) == 1, 'Ambiguous signing job inventory')
    job = jobs[0]
    reuse.need(reuse.positive(job.get('id')) and job.get('run_id') == run_id and job.get('run_attempt') == attempt
               and job.get('name') == policy['job'] and (job.get('status'), job.get('conclusion')) ==
               (('completed', 'success') if complete else ('in_progress', None)), 'Signing job identity or conclusion differs')
    steps = job.get('steps')
    reuse.need(isinstance(steps, list) and 1 <= len(steps) <= 120 and all(isinstance(s, dict) for s in steps), 'Invalid signing job step inventory')
    required = [policy[k] for k in ('prepare_step', 'sign_step', 'attest_step', 'upload_step')]
    positions = [i for i, step in enumerate(steps) if step.get('name') in required]
    if complete:
        reuse.need([steps[i]['name'] for i in positions] == required
                   and all((steps[i].get('status'), steps[i].get('conclusion')) == ('completed', 'success') for i in positions),
                   'Fresh signing, attestation or upload did not independently succeed')
    else:
        observed = [steps[i]['name'] for i in positions]
        reuse.need(positions and observed == [name for name in required if name in observed] and steps[positions[0]].get('name') == required[0]
                   and (steps[positions[0]].get('status'), steps[positions[0]].get('conclusion')) == ('in_progress', None)
                   and all(steps[i].get('status') in ('queued', None) and steps[i].get('conclusion') is None for i in positions[1:]),
                   'Preparation must occur before signing in the reviewed job')
    reuse.need(client.get_run(slug, run_id) == row and client.run_attempt_jobs(slug, run_id, attempt) == jobs,
               'Signing run or job changed during readback')
    return {'run_id': run_id, 'run_attempt': attempt, 'job_id': job['id'], 'workflow_id': policy['workflow_id'],
            'workflow_sha256': policy['workflow_sha256'], 'approval': approval}


def stage_candidate(root, client, policy, signing, workspace):
    binding, proof, reviewed, gate, inputs, observation = qualification_context(root, client, policy)
    materialized = reuse.materialize_verified_artifacts(root, client, binding, proof, observation['postmerge_policy'],
                        observation['exact_run_evidence'], gate['id'], workspace / 'verified')
    result = materialized['qualification']
    reuse.need(result == observation.get('source_reuse') and result.get('qualified') is True and result.get('policy_sha256') == reviewed['sha256']
               and result.get('target_sha') == policy['target_sha'], 'Complete native release prerequisite evidence required')
    candidate = workspace / 'verified' / policy['unsigned_member']
    return candidate, candidate_receipt(policy, signing, binding, reviewed, gate, inputs,
                                        observation, result, materialized['artifact_outputs']['files'], candidate)


def candidate_receipt(policy, signing, binding, reviewed, gate, inputs, observation, result, manifest, candidate):
    """The same byte and semantic checks for new and shared local preparation."""
    row = next(x for x in result['gates'] if x['gate'] == gate['id'])
    artifact = next(x for x in manifest if x['name'] == policy['unsigned_member'])
    reuse.need(row['run_id'] != signing['run_id'] and reuse.match(reuse.HEX, row.get('build_input_sha256')),
               'Signing must be independent of build qualification')
    unsigned = inspect_unsigned(candidate, expected_application=policy['application_id'])
    meta = inputs['metadata']
    reuse.need(unsigned['sha256'] == artifact['sha256'] and unsigned['size_bytes'] == artifact['size']
               and unsigned['package'] == meta['application_id'] and unsigned['version_code'] == meta['version_code']
               and unsigned['version_name'] == meta['version_name'] and unsigned['signing_state'] == 'unsigned'
               and unsigned['signature_verified'] is False and unsigned['debuggable'] is False,
               'Unsigned APK is incompatible with exact target release inputs; fresh build required',
               invalidation='RELEASE_INPUTS_CHANGED')
    # The semantic package version is checked independently of the input hash.
    # A changed version/packaging input invalidates the original fingerprint in
    # QRE02/QRE06 and causes fresh execution in the target producer.
    receipt = {'schema': PREPARATION, 'repository': policy['repository'], 'repository_id': policy['repository_id'],
               'target_sha': policy['target_sha'], 'source_tree': binding['source_tree'], 'pr_number': policy['pr_number'],
               'trust_policy_sha256': policy['_policy_sha256'], 'qualification_policy_sha256': reviewed['sha256'],
               'qualification_sha256': reuse.graph_hash(result), 'exact_push_sha256': reuse.graph_hash(observation['exact_run_evidence']),
               'gate': gate['id'], 'build_input_sha256': row['build_input_sha256'], 'build_evidence': row,
               'release_inputs': inputs, 'unsigned': {'name': policy['unsigned_member'], **unsigned}, 'signing': signing,
               'qualified_release': False, 'signing_required': True}
    reuse.check_trust(reviewed, gate, policy, receipt, reuse.graph_hash(receipt))
    return receipt


def _prepared_file(path, *, max_size):
    info = path.lstat()
    reuse.need(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
               and info.st_nlink == 1 and 0 < info.st_size <= max_size,
               'Unsafe shared release preparation file')
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _attach_preparation(root, client, policy_file, policy, signing, destination, run_id, attempt):
    """Observe a completed local preparation, not a new signing authorization.

    Native postmerge verification reauthenticates artifact bytes and all gates.
    The local receipt is only compared to independently reconstructed evidence.
    """
    info = destination.lstat()
    reuse.need(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077
               and {p.name for p in destination.iterdir()} == {policy['unsigned_member'], PREPARATION_FILE},
               'Incomplete or unsafe prior release preparation; inspect without replay')
    candidate = destination / policy['unsigned_member']; saved = destination / PREPARATION_FILE
    candidate_before = _prepared_file(candidate, max_size=MAX_APK_EXPANDED)
    saved_before = _prepared_file(saved, max_size=MAX_RECEIPT)
    binding, proof, reviewed, gate, inputs, observation = qualification_context(root, client, policy)
    result = observation.get('source_reuse') or {}
    reuse.need(result.get('qualified') is True and result.get('policy_sha256') == reviewed['sha256']
               and result.get('target_sha') == policy['target_sha'], 'Complete native release prerequisite evidence required')
    rows = [x for x in result['gates'] if x['gate'] == gate['id']]
    satisfaction = [x for x in result.get('partial_qualification', {}).get('gates', []) if x['gate'] == gate['id']]
    reuse.need(len(rows) == 1 and len(satisfaction) == 1 and satisfaction[0]['satisfied'] is True,
               'Shared release preparation gate is not satisfied')
    receipt = candidate_receipt(policy, signing, binding, reviewed, gate, inputs, observation, result,
                                rows[0]['artifact_outputs']['files'], candidate)
    reuse.need(reuse.strict_json(saved.read_bytes()) == receipt
               and _prepared_file(candidate, max_size=MAX_APK_EXPANDED) == candidate_before
               and _prepared_file(saved, max_size=MAX_RECEIPT) == saved_before,
               'Shared release preparation bytes or receipt differ')
    reuse.need(signing_run(client, policy, run_id, attempt, complete=False) == signing
               and load_policy(root, policy_file) == policy, 'Signing approval or trust policy changed during attachment')
    final = qualification_context(root, client, policy)[-1]
    reuse.need(reuse.graph_hash(final['exact_run_evidence']) == receipt['exact_push_sha256']
               and reuse.graph_hash(final['source_reuse']) == receipt['qualification_sha256']
               and _prepared_file(candidate, max_size=MAX_APK_EXPANDED) == candidate_before
               and _prepared_file(saved, max_size=MAX_RECEIPT) == saved_before,
               'Release qualification or preparation changed during attachment')
    from .qualification_trust import guard
    guard(policy['repository_id'], policy, receipt, reuse.graph_hash(receipt), reviewed.get('_trust_policy_sha256'), reviewed=reviewed.get('_trust_denials', ()))
    return receipt


def prepare(root, client, policy_file, run_id, attempt, destination, *, share_execution=False):
    from .qualification_reservations import output_lock
    with output_lock(destination):
        return _prepare(root, client, policy_file, run_id, attempt, destination, share_execution=share_execution)


def _prepare(root, client, policy_file, run_id, attempt, destination, *, share_execution):
    root = Path(root).resolve(); destination = Path(destination)
    policy = load_policy(root, policy_file)
    reuse.need(destination.is_absolute() and destination.parent.resolve() == destination.parent
               and destination.parent.is_dir() and not destination.is_symlink()
               and not destination.is_relative_to(root) and (share_execution or not destination.exists()),
               'Unsafe release preparation destination')
    signing = signing_run(client, policy, run_id, attempt, complete=False)
    if destination.exists():
        return _attach_preparation(root, client, policy_file, policy, signing, destination, run_id, attempt)
    with tempfile.TemporaryDirectory(prefix='devtool-release-prepare-') as temp:
        candidate, receipt = stage_candidate(root, client, policy, signing, Path(temp))
        reuse.need(signing_run(client, policy, run_id, attempt, complete=False) == signing
                   and load_policy(root, policy_file) == policy, 'Signing approval or trust policy changed during preparation')
        final = qualification_context(root, client, policy)[-1]
        reuse.need(reuse.graph_hash(final['exact_run_evidence']) == receipt['exact_push_sha256']
                   and reuse.graph_hash(final['source_reuse']) == receipt['qualification_sha256'], 'Release qualification changed during preparation')
        reuse.need(len((json.dumps(receipt, sort_keys=True, indent=2) + '\n').encode()) <= MAX_RECEIPT, 'Preparation receipt exceeds budget')
        from .qualification_trust import guard, reviewed_source
        # Rebind the independently reviewed trust policy immediately before publication.
        merge = reuse.merge_binding(client, policy, policy['pr_number'], policy['target_sha'])
        guard(policy['repository_id'], policy, receipt, reuse.graph_hash(receipt),
              reviewed=reviewed_source(root,merge['base'],merge['head'],policy['repository_id']))
        destination.mkdir(mode=0o700)
        try:
            target = destination / policy['unsigned_member']
            _publish_exclusive(candidate, target, receipt['unsigned']['sha256'])
            _durable_record(destination / PREPARATION_FILE, receipt)
            with target.open('rb') as stream:
                reuse.need(hashlib.file_digest(stream, 'sha256').hexdigest() == receipt['unsigned']['sha256'], 'Published unsigned APK changed')
            reuse.need(reuse.strict_json((destination / PREPARATION_FILE).read_bytes()) == receipt, 'Published preparation receipt changed')
            guard(policy['repository_id'], policy, receipt, reuse.graph_hash(receipt),
                  reviewed=reviewed_source(root,merge['base'],merge['head'],policy['repository_id']))
        except BaseException:
            shutil.rmtree(destination)
            raise
    return receipt


def apk_payload(path):
    """Content continuity across zipalign and v2/v3-only signing.

    Compare complete ZIP inventories including all original META-INF bytes;
    require v2/v3 signing (no v1-added files) for this deliberately narrow lane.
    No extracted entries are written to disk.
    """
    rows = {}; total = 0; paths = set()
    with ZipFile(path) as archive:
        infos = archive.infolist()
        reuse.need(1 <= len(infos) <= MAX_APK_MEMBERS, 'APK member inventory exceeds bounds')
        for info in infos:
            name = info.filename
            reuse.need(info.orig_filename == name and name.rstrip('/') not in paths and not name.startswith('/')
                       and '\\' not in name and ':' not in name and all(x not in ('', '.', '..') for x in name.rstrip('/').split('/'))
                       and all(ord(c) >= 32 for c in name) and stat.S_IFMT(info.external_attr >> 16) in
                       ((0, stat.S_IFDIR) if info.is_dir() else (0, stat.S_IFREG))
                       and not info.flag_bits & 1 and info.compress_type in (0, 8), 'Unsafe or ambiguous APK member')
            paths.add(name.rstrip('/'))
            total += info.file_size
            reuse.need(total <= MAX_APK_EXPANDED, 'APK expanded payload exceeds budget')
            h = hashlib.sha256(); count = 0
            with archive.open(info) as src:
                while chunk := src.read(65536):
                    count += len(chunk)
                    reuse.need(count <= info.file_size, 'APK member expanded beyond declared size')
                    h.update(chunk)
            reuse.need(count == info.file_size, 'APK payload truncated')
            rows[name] = {'size': count, 'sha256': h.hexdigest(), 'directory': info.is_dir()}
    reuse.need('AndroidManifest.xml' in rows and not rows['AndroidManifest.xml']['directory'], 'APK manifest missing')
    return rows


def final_archive(client, root, policy, signing, artifact_id, receipt, candidate, temp):
    slug = policy['repository']; run_id = signing['run_id']
    run = client.get_run(slug, run_id); raw = client.get_artifact(slug, artifact_id)
    meta = _metadata(raw, slug, run, exact_id=artifact_id)
    reuse.need(meta['name'] == policy['artifact_name'] and raw.get('expired') is False, 'Unexpected signed release artifact')
    expiry = meta['expires_at']
    if expiry is not None:
        when = datetime.fromisoformat(expiry.replace('Z', '+00:00'))
        reuse.need(when.tzinfo is not None and when > datetime.now(timezone.utc), 'Signed release artifact expired')
    matches = [a for a in client.run_artifacts(slug, run_id) if a.get('name') == policy['artifact_name']]
    reuse.need(len(matches) == 1 and matches[0].get('id') == artifact_id, 'Ambiguous signed release artifact inventory')
    core = {'schema': 2, 'repository': slug, 'workflow': policy['workflow'], 'ref': 'refs/heads/' + policy['base_branch'],
            'source_sha': policy['target_sha'], 'application_id': policy['application_id'], 'signer_sha256': policy['signer_sha256'],
            'format': 'apk', 'minimum_version_code': receipt['release_inputs']['metadata']['version_code'],
            'approval_profile': 'single-owner', 'owner_reviewer_id': policy['owner_reviewer_id'],
            '_policy_sha256': policy['_policy_sha256'], '_repository_id': policy['repository_id'],
            '_exact_signing_invocation': f'https://github.com/{slug}/actions/runs/{run_id}/attempts/{signing["run_attempt"]}'}
    qualified = release._verify_release(client, slug, root, run_id=run_id, artifact_id=artifact_id, policy=core, member=policy['signed_member'])
    pkg = qualified['release']; unsigned = receipt['unsigned']
    reuse.need(qualified.get('qualified_release') is True and qualified.get('deployment_approval') == signing['approval']
               and qualified['provenance'].get('signing_invocation') == core['_exact_signing_invocation']
               and pkg['package'] == unsigned['package'] and int(pkg['version_code']) == unsigned['version_code']
               and pkg['version_name'] == unsigned['version_name'] and pkg['signer_sha256'] == policy['signer_sha256'],
               'Independent signed release metadata differs')
    archive = verify_download(client, slug, run_id, artifact_id, root)
    reuse.need(archive['sha256'] == qualified['archive_sha256'] == _digest(meta['digest']), 'Signed archive readback digest differs')
    signed = temp / 'signed.apk'; prep = temp / PREPARATION_FILE
    with ZipFile(archive['file']) as z:
        infos = z.infolist()
        reuse.need(len(infos) == 2 and {i.filename for i in infos} == {policy['signed_member'], PREPARATION_FILE}
                   and all(i.orig_filename == i.filename and not i.is_dir() and stat.S_IFMT(i.external_attr >> 16) in (0, stat.S_IFREG)
                           and not i.flag_bits & 1 and i.compress_type in (0, 8) for i in infos), 'Unexpected signing archive member inventory')
        for name, dest, limit in ((policy['signed_member'], signed, 256 * 1024 * 1024), (PREPARATION_FILE, prep, MAX_RECEIPT)):
            info = z.getinfo(name); count = 0
            reuse.need(0 < info.file_size <= limit, 'Signed archive member exceeds bounds')
            with z.open(info) as src, dest.open('xb') as dst:
                while chunk := src.read(65536):
                    count += len(chunk); reuse.need(count <= info.file_size, 'Signed archive member expanded')
                    dst.write(chunk)
            reuse.need(count == info.file_size, 'Signed archive member truncated')
    reuse.need(reuse.strict_json(prep.read_bytes()) == receipt, 'Signing preparation receipt differs from independently reconstructed evidence')
    prep_attestation = release._attestation(prep, core)
    reuse.need(prep_attestation.get('signing_invocation') == core['_exact_signing_invocation'], 'Preparation receipt was not attested by exact signing invocation')
    with signed.open('rb') as stream:
        digest = hashlib.file_digest(stream, 'sha256').hexdigest()
    reuse.need(digest == pkg['sha256'] and signed.stat().st_size == pkg['size'] and digest != unsigned['sha256'], 'Signed bytes are not independently verified fresh output')
    schemes = _run([_tool('apksigner'), 'verify', '--verbose', str(signed)], purpose='Fresh APK signing scheme verification')
    reuse.need(re.search(r'^Verified using v[23] scheme .*: true\s*$', schemes, re.M) is not None
               and re.search(r'^Verified using v1 scheme .*: false\s*$', schemes, re.M) is not None,
               'Reviewed release reuse requires v2/v3-only APK signing')
    _run([_tool('zipalign'), '-c', '-P', '16', '4', str(signed)], purpose='Final APK alignment verification')
    pages = check_native_library_pages(signed)
    reuse.need(apk_payload(signed) == apk_payload(candidate), 'Signed APK payload differs from qualified unsigned candidate')
    reuse.need(client.get_artifact(slug, artifact_id) == raw and client.get_run(slug, run_id) == run
               and [a for a in client.run_artifacts(slug, run_id) if a.get('name') == policy['artifact_name']] == matches,
               'Signed release provider evidence changed')
    return {'schema': FINAL, 'preparation': receipt, 'signed_release': qualified,
            'preparation_attestation': prep_attestation, 'signed_sha256': digest, 'native_page_alignment': pages,
            'qualified_release': True, 'ci24_qualified': False, 'published': False,
            'scope': 'verified signed APK and release provenance; CI24, publishing, deployment and device acceptance remain separate'}


def verify(root, client, policy_file, run_id, attempt, artifact_id):
    root = Path(root).resolve(); policy = load_policy(root, policy_file)
    signing = signing_run(client, policy, run_id, attempt, complete=True)
    with tempfile.TemporaryDirectory(prefix='devtool-release-verify-') as temp:
        workspace = Path(temp)
        candidate, receipt = stage_candidate(root, client, policy, signing, workspace)
        result = final_archive(client, root, policy, signing, artifact_id, receipt, candidate, workspace)
        reuse.need(signing_run(client, policy, run_id, attempt, complete=True) == signing
                   and load_policy(root, policy_file) == policy, 'Final signing trust policy or run changed')
        # Recheck exact target and all required qualification after inspecting
        # signed bytes. No saved preparation receipt is accepted as authority.
        final = qualification_context(root, client, policy)[-1]
        reuse.need(reuse.graph_hash(final['exact_run_evidence']) == receipt['exact_push_sha256']
                   and reuse.graph_hash(final['source_reuse']) == receipt['qualification_sha256'], 'Final release qualification evidence changed')
        from .qualification_trust import guard, reviewed_source
        merge = reuse.merge_binding(client, policy, policy['pr_number'], policy['target_sha'])
        guard(policy['repository_id'], policy, result, reuse.graph_hash(result),
              reviewed=reviewed_source(root,merge['base'],merge['head'],policy['repository_id']))
        return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    for name in ('prepare', 'verify'):
        cmd = sub.add_parser(name)
        cmd.add_argument('--repo', required=True, type=Path, help='Exact clean reviewed PR-head checkout')
        cmd.add_argument('--policy', required=True)
        cmd.add_argument('--run-id', required=True, type=int)
        cmd.add_argument('--attempt', required=True, type=int)
        if name == 'prepare':
            cmd.add_argument('--output', required=True, type=Path)
            cmd.add_argument('--share-execution', action='store_true', help='Reverify an equivalent existing local preparation without restaging')
        else:
            cmd.add_argument('--artifact-id', required=True, type=int)
    args = parser.parse_args(argv)
    try:
        token, _ = resolve_token('auto')
        reuse.need(bool(token), 'Authenticated read-only GitHub access required')
        client = GitHubActionsClient(token)
        result = (prepare(args.repo, client, args.policy, args.run_id, args.attempt, args.output, share_execution=args.share_execution) if args.action == 'prepare'
                  else verify(args.repo, client, args.policy, args.run_id, args.attempt, args.artifact_id))
        print(json.dumps(result, sort_keys=True))
    except reuse.ERRORS as exc:
        # Provider and subprocess failures can contain credentials. Do not
        # expose raw errors in a protected signing workflow.
        print('RELEASE_REUSE_NOT_QUALIFIED', file=sys.stderr)
        print(json.dumps({'schema': reuse.INVALIDATION_SCHEMA, 'decision': 'REFUSED',
                          'reason': reuse.invalidation_reason(exc), 'dispatch_authorized': False}, sort_keys=True), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
