"""Source-bound CI24 / native G3R dogfood workflows (QW01).

Each operation is a declared Devtool wrapper workflow and delegates to the
existing ACTIONS-02/03/04 client and G3R v3 producer/independent verifier.
No alternate scheduler, run guessing, release promotion, or background job.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import uuid
from time import monotonic, sleep, time
from typing import Any, Iterator
from zipfile import ZipFile, BadZipFile

from .actions_dispatch import _durable_record, dispatch_workflow, GitHubDispatchPreflightError
from .actions_pipeline import _source, _git
from .actions_runs import _normalize_run
from . import ci_tree_evidence as tree_evidence
from . import ci24_profiles as ci24_profiles
from . import ci24_receipts as receipts
from . import ci24_receiver as receiver
from . import ci24_presentation as presentation
from .actions_artifacts import artifact_list, download_artifact, verify_download
from .g3r_evidence_gate import evaluate as verify_native
from .final_seal import final_seal_report, FINAL_SEAL_SCHEMA_VERSION
from .g3r_evidence_generate import generate as generate_native
from .github_actions import GitHubActionsClient, GitHubActionsError, GitHubGatewayReadUnavailable, GitHubResourceUnavailable, resolve_repository, resolve_token
from .remed_r04b_fixed_point import G3R_REAL_SUBSTRATE_CARRY

WORKFLOW = ci24_profiles.DEVTOOL.workflow  # historical Devtool compatibility alias
G3R_REMOTE_WORKFLOW = 'devtool-g3r-current-evidence.yml'
G3R_REMOTE_JOB = 'android-g1-hosted'
G3R_REMOTE_ARTIFACT = 'g3r-android-g1-hosted'
EXPECTED_JOB = re.compile(r'^Python 3\.13 / shard ([1-9]|1[0-9]|2[0-4])/24$')
SHA = re.compile(r'^[a-f0-9]{40}$')
EXPECTED_ARTIFACTS = {f'devtool-full-shard-{n}' for n in range(1, 25)} | {'devtool-full-pytest-summary'}
# The canonical FS03 contract is kept intact: missing, duplicate, or failed checks
# block even when a test fixture or future report mistakenly claims status=pass.
FS03_REQUIRED_CHECKS = frozenset({
    'config.canonical', 'config.parse', 'workspace.targets',
    'targets.final-seal-overlays', 'coverage.final-remediation',
    'compatibility.registry', 'schemas.versioned', 'docs.required',
    'examples.canonical', 'tests.roadmap-contracts', 'completion.synchronized',
    'validation.final-seal-profile', 'android.operations-roadmap',
    'artifacts.archive-formats', 'repository.backup-hygiene',
    'release.discoverability',
})


def _root() -> Path:
    # The entrypoint is imported from the selected repository, not a second installation.
    return Path(__file__).resolve().parents[1]


def _state_dirs(root: Path) -> tuple[Path, ...]:
    """Canonical first; retain legacy CI24/G3R receipts without moving them.

    A matching receipt in both locations is ambiguous, not a new dispatch
    opportunity. Invalid relative XDG paths never become cwd-relative state.
    """
    from .xdg import state_roots
    suffix = hashlib.sha256(str(root.resolve()).encode()).hexdigest()[:20]
    return tuple(base / 'qualification-workflows' / suffix for base in state_roots())


def _state_dir(root: Path) -> Path:
    return _state_dirs(root)[0]


def _legacy_state_path(root: Path, sha: str, kind: str) -> Path:
    if not SHA.fullmatch(sha) or kind not in ('ci24', 'g3r', 'g3r-remote'):
        raise GitHubActionsError('Invalid qualification record identity')
    candidates = [parent / f'{sha}-{kind}.json' for parent in _state_dirs(root)]
    existing = [path for path in candidates if path.exists() or path.is_symlink()]
    if len(existing) > 1:
        raise GitHubActionsError('Conflicting canonical and legacy qualification receipts; no new dispatch')
    if existing:
        receipt = existing[0]
        if (receipt.is_symlink() or receipt.parent.is_symlink()
            or not receipt.is_file() or (os.name == 'posix'
                                    and receipt.parent.stat().st_mode & 0o077)):
            raise GitHubActionsError('Unsafe existing qualification receipt; no new dispatch')
        return receipt
    return candidates[0]


def _ci24_store(root, head, branch, slug):
    return receipts.Store(root, head, branch, slug, tree_evidence.tree(root, head))


def _ci24_lookup(root, head, *, slug=None, branch=None, **selectors):
    """Read-only selection; missing origin is not an alternate write authority."""
    if slug is None:
        slug = resolve_repository('', root)
    if branch is None:
        current, branch = _identity(root)
        if current != head:
            raise GitHubActionsError('CI24 source drift during receipt lookup')
    return _ci24_store(root, head, branch, slug).select(**selectors)


def _state_path(root: Path, sha: str, kind: str) -> Path:
    # Preserve the historical diagnostic path when there is no versioned row.
    if kind == 'ci24':
        try:
            slug = resolve_repository('', root)
        except GitHubActionsError:
            slug = None
        if slug is not None:
            selected = _ci24_lookup(root, sha, slug=slug)
            if selected is not None:
                return selected.path
    return _legacy_state_path(root, sha, kind)


def _load(root: Path, head: str, kind: str) -> dict[str, Any]:
    if kind == 'ci24':
        try:
            slug = resolve_repository('', root)
        except GitHubActionsError:
            slug = None
        if slug is not None:
            selected = _ci24_lookup(root, head, slug=slug)
            if selected is not None:
                return selected.row
    path = _legacy_state_path(root, head, kind)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 65536:
        raise GitHubActionsError(f'No saved {kind} receipt for current source')
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        raise GitHubActionsError('Invalid qualification receipt') from None
    if (not isinstance(data, dict) or data.get('schema') != 1
        or data.get('source_sha') != head or data.get('repo_root') != str(root.resolve())
        or data.get('kind') != kind):
        raise GitHubActionsError('Qualification receipt source/identity mismatch')
    return data


def _save(root: Path, sha: str, kind: str, data: dict[str, Any], *, store=None, previous=None):
    if store is not None:
        return store.save(data, previous)
    _durable_record(_legacy_state_path(root, sha, kind), data)


@contextmanager
def _lock(root: Path, head: str, kind: str) -> Iterator[None]:
    parents = _state_dirs(root)
    parent = parents[0]
    if parent.is_symlink():
        raise GitHubActionsError('Qualification state root is a symlink')
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == 'posix' and parent.stat().st_mode & 0o077:
        raise GitHubActionsError('Qualification state directory is not private')
    # Do not claim a new exclusive operation when an older runtime's lock
    # still exists under the pre-unification state root.
    for old in parents[1:]:
        previous = old/f'{head}-{kind}.lock'
        if previous.exists() or previous.is_symlink():
            raise GitHubActionsError('Legacy qualification operation active or interrupted; inspect before resume')
    lock = parent/f'{head}-{kind}.lock'
    try:
        lock.mkdir(mode=0o700)
    except FileExistsError:
        raise GitHubActionsError('Qualification operation already active or interrupted; inspect its receipt/lock') from None
    try:
        yield
    finally:
        lock.rmdir()


def _identity(root: Path) -> tuple[str, str]:
    head = _source(root)  # Fails closed on an uncommitted source change.
    branch = _git(root, 'symbolic-ref', '--quiet', '--short', 'HEAD')
    if not branch or not re.fullmatch(r'[A-Za-z0-9._/-]{1,128}', branch) or '..' in branch:
        raise GitHubActionsError('Qualification requires a named Git branch (no detached HEAD)')
    return head, branch


def _client(root: Path) -> tuple[GitHubActionsClient, str]:
    token, _ = resolve_token()
    slug = resolve_repository('', root)
    return GitHubActionsClient(token), slug


def ci24_start(root: Path, *, client: GitHubActionsClient | None = None,
               slug: str | None = None, candidate_runs=(), share_execution=False) -> dict[str, Any]:
    head, branch = _identity(root)
    if client is None or slug is None:
        client, slug = _client(root)
    from . import qualification_reservations as reservations
    store = _ci24_store(root, head, branch, slug)
    with store.locked(wait=reservations.WAIT_SECONDS if share_execution else 0):
        if _identity(root) != (head, branch):
            raise GitHubActionsError('CI24 source changed while waiting for execution ownership')
        # Check historical reservation integrity before selecting any provider.
        store.entries()
        provider = ci24_profiles.select(root, head, slug)
        workflow = provider.workflow_for('workflow_dispatch')
        from .ci24_shard_reuse import config as shard_config
        reuse_config = shard_config(root, head, provider)
        if (len(candidate_runs) > 24 or len(set(candidate_runs)) != len(candidate_runs)
                or not all(receipts.positive(n) for n in candidate_runs)):
            raise GitHubActionsError('Invalid CI24 candidate run roster')
        if candidate_runs and reuse_config is None:
            raise GitHubActionsError('CI24 shard reuse not reviewed for this provider')
        dispatch_inputs = {'devtool_candidate_runs': ','.join(map(str, candidate_runs))} if candidate_runs else {}
        selected = store.select(event='workflow_dispatch', workflow=workflow)
        previous_failures: list[dict[str, str]] = []
        existing_execution = False
        if selected is not None:
            previous = selected.row
            existing_execution = (previous.get('state') != 'PREFLIGHT_REJECTED'
                                  or previous.get('request_id') is not None
                                  or previous.get('run_id') is not None)
            if existing_execution and not share_execution:
                raise GitHubActionsError('Existing CI24 dispatch receipt for this source; resume or inspect it, NEVER dispatch twice')
            if not existing_execution:
                previous_failures = list(previous.get('preflight_failures') or [])
                previous_failures.append({'reason': str(previous.get('preflight_error') or ''),
                                          'source_sha': head})
        # The new PR lane must be adopted even while its registration is pending.
        # Historical source and explicit main qualification retain manual dispatch.
        if branch != 'main' and provider.pr_workflow:
            raise GitHubActionsError('CI24 reusable PR source; use ci24-track --pr-number, no manual dispatch')
        workflow_path = root / '.github/workflows' / workflow
        if branch != 'main' and workflow_path.is_file():
            from .host_capabilities import canonical_host_path
            if workflow_path.is_symlink() or canonical_host_path(workflow_path).resolve() != canonical_host_path(workflow_path):
                raise GitHubActionsError('Unsafe CI24 workflow source')
            text = workflow_path.read_text(encoding='utf-8')
            if re.search(r'^  pull_request:', text, re.MULTILINE):
                raise GitHubActionsError('CI24 automatic PR source; use ci24-track --pr-number, no manual dispatch')
        ci24_profiles.bind(root,head,provider)
        # Read-only GitHub and workflow validation first: errors here cannot
        # have dispatched anything. Avoid poisoning a source with a fake receipt.
        plan = dispatch_workflow(client, slug, workflow, branch, dispatch_inputs, execute=False,
                                 expected_source_sha=head)
        if (plan.get('pre_dispatch_sha') != head
            or plan.get('workflow_path') != f'.github/workflows/{workflow}'
            or type(plan.get('workflow_id')) is not int):
            raise GitHubActionsError('CI24 read-only preflight identity mismatch; no dispatch attempted')
        if selected is not None:
            old_ids = receipts.binding(selected.row)
            if (old_ids['workflow_id'] != plan['workflow_id'] or
                    (old_ids['repository_id'] is not None and plan.get('repository_id') != old_ids['repository_id'])):
                raise GitHubActionsError('CI24 dispatch reservation identity changed; no new dispatch')
        if receiver.is_protocol(provider) and plan.get('repository_id') is not None and plan['repository_id'] != provider.binding().get('repository_id'):
            raise GitHubActionsError('CI24 dispatch repository identity differs from reviewed provider')
        reservation = reservations.manual_identity(store, provider, plan, dispatch_inputs)
        if existing_execution:
            def verify_run(raw):
                if receiver.is_protocol(provider):
                    receiver.remote_binding(client, provider, root, selected.row, raw)
            selected, _ = _recover_ci24_dispatch(root, store, selected, client, slug)
            attached = reservations.attach_manual(selected, reservation, client, slug, verify_run=verify_run)
            if _identity(root) != (head, branch):
                raise GitHubActionsError('CI24 source drift during shared attachment')
            # A locator is not a newly verified observation, even if the
            # historical row previously held PASS. Native resume is mandatory.
            return {**_public_ci(selected.row), 'ci_verified': False, 'tree_verified': False,
                    'qualification_complete': False, 'state': 'SHARED_RUN_ATTACHED' if attached['run_id'] else 'SHARED_EXECUTION_PENDING',
                    'next_action': 'ci24-resume; native verification required', 'shared_execution': attached}
        # Only main may reuse independently verified prior tree evidence. PR
        # heads always retain the exact-commit CI24 acceptance contract.
        if branch == 'main' and provider.id == ci24_profiles.DEVTOOL.id:
            reused = _ci24_try_tree_reuse(root, client, slug, head, branch, plan['workflow_id'], store=store, previous=selected)
            if reused is not None:
                return reused
            if _identity(root) != (head, branch):
                raise GitHubActionsError('CI tree source changed before fresh dispatch')

        if client.exact_workflow_runs(slug,plan['workflow_id'],head,branch):
            raise GitHubActionsError('Existing exact-source CI24 run without a correlated native receipt; inspect, never redispatch')
        record = {'schema': 1, 'kind': 'ci24', 'repo_root': str(root.resolve()),
                  'source_sha': head, 'branch': branch, 'repository': slug,
                  'workflow': workflow, 'provider':provider.id, 'workflow_id': plan['workflow_id'],
                  'state': 'DISPATCH_OUTCOME_UNKNOWN', 'preflight_failures': previous_failures,
                  'event': 'workflow_dispatch', **({'repository_id': plan['repository_id']} if plan.get('repository_id') is not None else {}),
                  'qualified_release': False, 'run_id': None, 'request_id': None}
        if receiver.is_protocol(provider):
            record.update(provider.binding())
            receiver.remote_binding(client,provider,root,record)
        if candidate_runs:
            record['candidate_runs'] = list(candidate_runs)
        if reservation is not None:
            record['execution_reservation'] = reservation
            # Persist the exact ACTIONS-02 identity *before* entering the POST
            # path. A process death after journal publication cannot orphan it.
            record['reserved_request_id'] = record['request_id'] = uuid.uuid4().hex
        selected = _save(root, head, 'ci24', record, store=store, previous=selected)  # Durable before the POST path.
        try:
            request = ({'reserved_request_id': record['reserved_request_id'],
                        'expected_dispatch_identity': {k: plan[k] for k in ('repository_id', 'workflow_id', 'workflow_path')}}
                       if 'reserved_request_id' in record else {})
            result = dispatch_workflow(client, slug, workflow, branch, dispatch_inputs, execute=True,
                                       expected_source_sha=head, **request)
            if request and result.get('request_id') != record['reserved_request_id']:
                raise GitHubActionsError('Dispatch result differs from reserved request; cannot correlate')
            if result.get('pre_dispatch_sha') != head:
                raise GitHubActionsError('Dispatch result differs from expected source; cannot correlate')
            if (result.get('workflow_path') != f'.github/workflows/{workflow}'
                or result.get('workflow_id') != plan['workflow_id']
                or result.get('repository_id') != plan.get('repository_id')):
                raise GitHubActionsError('Dispatch result workflow identity mismatch')
            record.update(request_id=result.get('request_id'),
                          run_id=result.get('run_id'), run_correlated=bool(result.get('run_id')),
                          state='DISPATCHED_UNOBSERVED')
        except GitHubDispatchPreflightError as exc:
            # Only this typed error guarantees that no POST took place.
            record.update(state='PREFLIGHT_REJECTED', preflight_error=str(exc))
            if 'reserved_request_id' in record:
                record['rejected_request_id'] = record.pop('reserved_request_id')
                record['request_id'] = None
            _save(root, head, 'ci24', record, store=store, previous=selected)
            raise GitHubActionsError('CI24 pre-dispatch source drift; no POST attempted: ' + str(exc)) from None
        except Exception as exc:
            record['state'] = 'DISPATCH_OUTCOME_UNKNOWN'
            _save(root, head, 'ci24', record, store=store, previous=selected)
            raise GitHubActionsError('CI24 dispatch unresolved; DO NOT RETRY: ' + str(exc)) from None
        _save(root, head, 'ci24', record, store=store, previous=selected)
        return _public_ci(record)


def _ci24_object(value):
    return value if isinstance(value, dict) else {}


def _ci24_pr_identity(pr, slug, number, head, branch):
    h, b = _ci24_object(pr.get('head')), _ci24_object(pr.get('base'))
    hr, br = _ci24_object(h.get('repo')), _ci24_object(b.get('repo'))
    return (type(pr.get('number')) is int and pr['number'] == number
            and str(hr.get('full_name', '')).casefold() == slug.casefold()
            and str(br.get('full_name', '')).casefold() == slug.casefold()
            and h.get('sha') == head and h.get('ref') == branch and b.get('ref') == 'main')


def _ci24_timestamp(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z', value):
        raise GitHubActionsError('CI24 historical PR timestamp missing or malformed')
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError as exc:
        raise GitHubActionsError('CI24 historical PR timestamp missing or malformed') from exc


def _ci24_pr_binding(client, slug, number, head, branch):
    """Read-only PR identity for automatic adoption or historical observation."""
    if type(number) is not int or number <= 0:
        raise GitHubActionsError('CI24 PR identity must be a positive integer')
    pr = client._get(f'/repos/{slug}/pulls/{number}')
    if not isinstance(pr, dict):
        raise GitHubActionsError('CI24 PR identity unavailable')
    if not _ci24_pr_identity(pr, slug, number, head, branch):
        raise GitHubActionsError('CI24 PR source/repository/base identity mismatch')
    if pr.get('state') == 'open' and pr.get('merged') is not True:
        return pr
    if (pr.get('state') != 'closed' or pr.get('merged') is not True
            or not isinstance(pr.get('merge_commit_sha'), str)
            or not SHA.fullmatch(pr['merge_commit_sha'])
            or not SHA.fullmatch(str(_ci24_object(pr.get('base')).get('sha', '')))
            or type(pr.get('id')) is not int or pr['id'] <= 0):
        raise GitHubActionsError('CI24 PR source is neither open nor verified merged')
    if _ci24_timestamp(pr.get('created_at')) > _ci24_timestamp(pr.get('merged_at')):
        raise GitHubActionsError('CI24 historical PR chronology mismatch')
    return pr


def _ci24_pr_run(client, raw, record, pr):
    """Empty embedded associations require independent historical proof."""
    prs = raw.get('pull_requests')
    if (type(raw.get('run_attempt')) is not int or (raw['run_attempt'] <= 0 if record.get('provider')==receiver.PROVIDER else raw['run_attempt'] != 1)
            or raw.get('event') != 'pull_request' or raw.get('head_sha') != record['source_sha']
            or raw.get('head_branch') != record['branch']
            or raw.get('workflow_id') != record['workflow_id']
            or raw.get('path') != f".github/workflows/{record['workflow']}"
            or str(_ci24_object(raw.get('repository')).get('full_name', '')).casefold() != record['repository'].casefold()
            or not isinstance(prs, list) or len(prs) > 1):
        raise GitHubActionsError('CI24 PR run provenance mismatch')
    merged = pr.get('state') == 'closed' and pr.get('merged') is True
    if merged:
        # Require run creation before merge and exact repository identity.
        h, b = _ci24_object(pr.get('head')), _ci24_object(pr.get('base'))
        hr, br = _ci24_object(h.get('repo')), _ci24_object(b.get('repo'))
        repo_id = hr.get('id')
        remote, head_remote = _ci24_object(raw.get('repository')), _ci24_object(raw.get('head_repository'))
        if (type(repo_id) is not int or repo_id <= 0
                or any(type(value) is not int or value != repo_id for value in
                       (br.get('id'), remote.get('id'), head_remote.get('id')))
                or str(head_remote.get('full_name', '')).casefold() != record['repository'].casefold()
                or not (_ci24_timestamp(pr.get('created_at')) <= _ci24_timestamp(raw.get('created_at'))
                        <= _ci24_timestamp(pr.get('merged_at')))):
            raise GitHubActionsError('CI24 historical PR run provenance mismatch')
    proof = {'pr_number': record['pr_number'], 'source_sha': record['source_sha'],
             'branch': record['branch'], 'state': pr['state'], 'method': 'embedded-pr'}
    if record.get('repository_id') is not None:
        repo_id=record['repository_id']
        if (type(repo_id) is not int or any(_ci24_object(_ci24_object(pr.get(side)).get('repo')).get('id')!=repo_id for side in ('head','base'))
                or type(pr.get('id')) is not int or not SHA.fullmatch(str(_ci24_object(pr.get('base')).get('sha','')))):
            raise GitHubActionsError('CI24 numeric PR binding mismatch')
        proof.update(pr_id=pr['id'],repository_id=repo_id,base_sha=pr['base']['sha'],run_attempt=raw['run_attempt'])
    if merged:
        proof.update(pr_id=pr['id'], repository_id=repo_id, merge_commit_sha=pr['merge_commit_sha'],
                     base_sha=_ci24_object(pr.get('base')).get('sha'), merged_at=pr['merged_at'],
                     pr_created_at=pr['created_at'], run_created_at=raw['created_at'])
    if prs:
        embedded = _ci24_object(prs[0])
        if (type(embedded.get('number')) is not int or embedded['number'] != record['pr_number']
                or _ci24_object(embedded.get('head')).get('sha') != record['source_sha']
                or _ci24_object(embedded.get('head')).get('ref') != record['branch']
                or _ci24_object(embedded.get('base')).get('ref') != 'main'
                or ('id' in embedded and 'id' in pr and embedded['id'] != pr['id'])):
            raise GitHubActionsError('CI24 PR run provenance mismatch')
        return proof
    # Never repair contradictory nonempty lists or relax open-PR adoption.
    if not merged:
        raise GitHubActionsError('CI24 PR run provenance mismatch')
    associated = client.commit_pull_requests(record['repository'], record['source_sha'])
    if (not isinstance(associated, list) or len(associated) != 1
            or not isinstance(associated[0], dict)):
        raise GitHubActionsError('CI24 historical commit PR association not unique')
    match = associated[0]
    if (not _ci24_pr_identity(match, record['repository'], record['pr_number'],
                              record['source_sha'], record['branch'])
            or match.get('id') != pr['id'] or match.get('state') != 'closed'
            or match.get('merge_commit_sha') != pr['merge_commit_sha']
            or match.get('merged_at') != pr['merged_at']
            or match.get('created_at') != pr['created_at']
            or _ci24_object(match.get('base')).get('sha') != _ci24_object(pr.get('base')).get('sha')
            or any(_ci24_object(_ci24_object(match.get(side)).get('repo')).get('id') != repo_id
                   for side in ('head', 'base'))):
        raise GitHubActionsError('CI24 historical commit PR association mismatch')
    proof['method'] = 'unique-merged-commit-association'
    return proof


def _required_ci_handoff(root: Path, session_id: str, slug: str, head: str,
                         branch: str, pr_number: int, workflow_id: int) -> dict | None:
    """Derive a locator from native, committed-policy-bound evidence only.

    This does not qualify CI24, authorize a dispatch, or accept an arbitrary
    caller-supplied run ID. A workflow outside required CI keeps its existing
    discovery route. Contradictory evidence for a required workflow refuses.
    """
    from .native_interfaces import bound_session
    from .delivery_ci_policy import load_policy, assert_observation

    if not isinstance(session_id, str) or not re.fullmatch(r'[0-9a-f]{32}', session_id):
        raise GitHubActionsError('CI24 required-CI handoff session identity invalid')
    session = bound_session(root, session_id)
    pr = session.get('pr') or {}
    if (session.get('id') != session_id or session.get('source_binding') != 'matching'
            or session.get('repository', '').casefold() != slug.casefold()
            or session.get('head_sha') != head or session.get('head') != branch
            or session.get('base') != 'main'
            or session.get('base_repository', '').casefold() != slug.casefold()
            or session.get('head_repository', '').casefold() != slug.casefold()
            or type(pr.get('number')) is not int or pr.get('number') != pr_number
            or pr.get('head_sha') != head):
        raise GitHubActionsError('CI24 required-CI handoff session mismatch')
    policy = load_policy(root, expected_repository=slug, expected_base=session['base'])
    names = [name for name, wid in policy.workflow_ids.items() if wid == workflow_id]
    if not names:
        return None
    ci = session.get('ci')
    if (not isinstance(ci, dict) or ci.get('state') != 'REQUIRED_CHECKS_PASSED'
            or ci.get('checks_qualified') is not True or ci.get('source_sha') != head):
        raise GitHubActionsError('CI24 required-CI handoff lacks current verified observation')
    assert_observation(ci, policy)
    exact = ci['exact_run_evidence']['runs']
    runs = ci['runs']
    if (not isinstance(exact, list) or not isinstance(runs, list)
            or len(exact) != len(policy.names) or len(runs) != len(policy.names)):
        raise GitHubActionsError('CI24 required-CI handoff ambiguous run evidence')
    selected = [r for r in exact if isinstance(r, dict) and r.get('workflow_id') == workflow_id]
    listed = [r for r in runs if isinstance(r, dict) and r.get('workflow_id') == workflow_id]
    if len(selected) != 1 or len(listed) != 1:
        raise GitHubActionsError('CI24 required-CI handoff ambiguous workflow evidence')
    row, run = selected[0], listed[0]
    if (row.get('name') != names[0] or run.get('name') != names[0]
            or row.get('source_sha') != head or run.get('head_sha') != head
            or row.get('event') != 'pull_request' or run.get('event') != 'pull_request'
            or row.get('release_qualified') is not False
            or any(type(row.get(k)) is not int or row[k] <= 0 for k in ('run_id', 'attempt'))
            or type(run.get('id')) is not int or type(run.get('attempt')) is not int
            or row['run_id'] != run['id'] or row['attempt'] != run['attempt']):
        raise GitHubActionsError('CI24 required-CI handoff run/attempt/source mismatch')
    return {'session_id': session_id, 'policy_sha256': policy.sha256,
            'repository': slug, 'source_sha': head, 'branch': branch,
            'pr_number': pr_number, 'workflow_id': workflow_id,
            'run_id': row['run_id'], 'run_attempt': row['attempt']}


def _check_required_ci_handoff(root: Path, record: dict, raw: dict) -> None:
    binding = record.get('required_ci_handoff')
    if binding is None:
        return
    if (not isinstance(binding, dict)
            or any(binding.get(key) != record.get(key) for key in
                   ('repository', 'source_sha', 'branch', 'pr_number', 'workflow_id', 'run_id'))
            or type(binding.get('run_attempt')) is not int
            or type(raw.get('run_attempt')) is not int
            or binding['run_attempt'] != raw['run_attempt']
            or raw.get('id') != binding['run_id']):
        raise GitHubActionsError('CI24 required-CI handoff run/attempt conflict')
    origin = Path(record.get('required_ci_handoff_root', record.get('repo_root', str(root))))
    if not origin.is_absolute() or origin != origin.resolve():
        raise GitHubActionsError('CI24 required-CI handoff origin is unsafe')
    if origin != root.resolve():
        try:
            if (_identity(origin) != (record['source_sha'], record['branch'])
                    or tree_evidence.tree(origin, record['source_sha']) != tree_evidence.tree(root, record['source_sha'])):
                raise GitHubActionsError('CI24 handoff origin source differs')
        except (OSError, ValueError, GitHubActionsError) as exc:
            raise GitHubActionsError('CI24 handoff origin unavailable; verify a new exact native PR session before resume') from exc
    current = _required_ci_handoff(origin, binding.get('session_id'), record['repository'],
                                   record['source_sha'], record['branch'], record['pr_number'],
                                   record['workflow_id'])
    if current != binding or _identity(root) != (record['source_sha'], record['branch']):
        raise GitHubActionsError('CI24 required-CI handoff changed during observation')


# Observation budgets are independent of dispatch authority. Registration is
# bounded across invocations; evidence visibility is anchored to the provider's
# authenticated completion timestamp, not extended by each restart.
_CI24_REGISTRATION_SECONDS = 1800
_CI24_ARTIFACT_VISIBILITY_SECONDS = 300


class CI24ObservationError(GitHubActionsError):
    """Typed, sanitized observation failure; never grants a retry or acceptance."""
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def _registration_window(record):
    now = int(time())
    saved = record.get('registration')
    if saved is None:
        return {'started_at': now, 'deadline_at': now + _CI24_REGISTRATION_SECONDS}
    if (not isinstance(saved, dict) or type(saved.get('started_at')) is not int
            or type(saved.get('deadline_at')) is not int
            or saved['started_at'] > now + 120 or saved['started_at'] <= 0
            or saved['deadline_at'] - saved['started_at'] != _CI24_REGISTRATION_SECONDS
            or saved.get('status') not in ('pending', 'provider-unavailable', 'expired', 'adopted')):
        raise CI24ObservationError('CI24_REGISTRATION_EVIDENCE_REFUSED',
                                   'Invalid CI24 registration window')
    return {k: saved[k] for k in ('started_at', 'deadline_at')}


def _save_registration(root, head, branch, record, store, selected, *, unavailable=False):
    window = _registration_window(record)
    expired = int(time()) >= window['deadline_at']
    status = 'expired' if expired else 'provider-unavailable' if unavailable else 'pending'
    code = ('CI24_REGISTRATION_EXPIRED' if expired else
            'CI24_PROVIDER_GATEWAY_UNAVAILABLE' if unavailable else None)
    record['registration'] = {**window, 'status': status}
    record['last_observation'] = {'id': uuid.uuid4().hex,
        'status': 'FAILED' if expired or unavailable else 'PENDING',
        'error_code': code, 'run_id': None}
    if _identity(root) != (head, branch):
        raise GitHubActionsError('CI24 source drift during PR registration')
    _save(root, head, 'ci24', record, store=store, previous=selected)
    if expired:
        raise CI24ObservationError(code, 'CI24 PR registration deadline expired; inspect and resume exact context')
    return {**_public_ci(record), 'qualification_complete': False,
            'qualification_status': 'provider-unavailable' if unavailable else 'pending-pr-run'}


def _record_ci24_failure(root, head, branch, store, selected, exc, *, observation_id=None):
    if selected is None or not selected.canonical:
        return
    try:
        if _identity(root) != (head, branch):
            return
        current = store.select(event=selected.slot['event'], workflow=selected.slot['workflow'],
                               pr_number=selected.slot['pr_number'])
        # A previous checkpoint (including a registration deadline) is newer
        # than this failure handler. Never overwrite it or a concurrent writer.
        if current is None or current.path != selected.path or current.sha256 != selected.sha256:
            return
        row = deepcopy(current.row)
        row['last_observation'] = {'id': observation_id or uuid.uuid4().hex, 'status': 'FAILED',
                                   'error_code': _ci24_failure_code(exc), 'run_id': row.get('run_id')}
        from .ci24_shard_reuse import CI24ShardInvalidation, project_invalidation, project_recovery
        terminal = getattr(exc, 'terminal_binding', None)
        if isinstance(exc, CI24ObservationError) and isinstance(terminal, dict):
            prior = receipts.binding(row)
            receipts.require(all(k in ('run_id', 'run_attempt', 'repository_id') and receipts.positive(v)
                                 and prior[k] in (None, v) for k, v in terminal.items()),
                             'CI24 terminal attempt binding changed')
            row.update(terminal)
            row['last_observation']['run_id'] = row['run_id']
            row['source_tree'] = store.tree
            if project_recovery(getattr(exc, 'campaign_recovery', None), row) is not None:
                row['campaign_recovery'] = exc.campaign_recovery
                row['last_observation']['campaign_recovery_sha256'] = receipts.digest(receipts.canonical(exc.campaign_recovery))
            from .source_reuse import INVALIDATION_REASONS
            if getattr(exc, 'recovery_error', None) in INVALIDATION_REASONS:
                row['last_observation']['campaign_recovery_error'] = exc.recovery_error
        if isinstance(exc, CI24ShardInvalidation):
            plan = project_invalidation(exc.plan)
            if plan is not None:
                row['last_observation']['invalidation'] = plan
        _save(root, head, 'ci24', row, store=store, previous=current)
    except (GitHubActionsError, OSError, ValueError, RuntimeError):
        # Preserve the primary error, even if receipt storage is unavailable.
        print('CI24_OBSERVATION_FAILURE_RECEIPT_WRITE_FAILED', file=sys.stderr)


@contextmanager
def _record_adoption_failure(root, head, branch, store, selected):
    try:
        yield
    except (GitHubActionsError, OSError, ValueError, RuntimeError) as exc:
        # A conflicting adoption is an unaccepted candidate, not an observation
        # of the saved exact run. Leave its receipt byte-identical. Only
        # transport failures can update the existing context's read status.
        if _ci24_failure_code(exc).startswith('CI24_PROVIDER_'):
            _record_ci24_failure(root, head, branch, store, selected, exc)
        raise


def ci24_adopt_pr(root: Path, *, pr_number: int, client=None, slug=None,
                   required_ci_session_id: str | None = None):
    """Observe automatic PR CI24 without acquiring dispatch authority."""
    if not receipts.positive(pr_number):
        raise GitHubActionsError('Invalid CI24 PR identity')
    head, branch = _identity(root)
    if client is None or slug is None:
        client, slug = _client(root)
    provider=ci24_profiles.select(root,head,slug)
    workflow_name=provider.workflow_for('pull_request')
    store = _ci24_store(root, head, branch, slug)
    with store.locked():
        selected = store.select(event='pull_request', workflow=workflow_name, pr_number=pr_number)
        with _record_adoption_failure(root, head, branch, store, selected):
            if selected is not None and selected.row.get('run_id') is not None:
                record = selected.row
                if (record.get('event') != 'pull_request' or record.get('pr_number') != pr_number
                        or record.get('branch') != branch or record.get('repository','').casefold() != slug.casefold()):
                    raise GitHubActionsError('Existing CI24 receipt contradicts requested PR; no rebind')
                historical_updated = False
                from .ci24_historical import Profile as HistoricalProfile
                if isinstance(provider,HistoricalProfile) and record.get('provider')!=provider.id:
                    review=provider.review
                    if (record.get('request_id') is not None or record.get('run_id') not in (None,review['run_id'])
                            or record.get('workflow_id')!=review['workflow_id'] or record.get('workflow')!=review['workflow']):
                        raise GitHubActionsError('Historical CI24 receipt contradicts admitted observation; no rebind')
                    pr=_ci24_pr_binding(client,slug,pr_number,head,branch)
                    raw=client.get_run(slug,review['run_id'])
                    updated={**record,**provider.binding(),'provider':provider.id,'run_id':review['run_id'],
                             'state':'PR_RUN_ADOPTED','run_correlated':True,'run_attempt':review['run_attempt'],'historical_predecessor':deepcopy(record)}
                    receiver.remote_binding(client,provider,root,updated,raw)
                    _ci24_pr_run(client,raw,updated,pr)
                    _bind_remote_identity(updated, raw)
                    updated.pop('verification',None);updated.pop('last_observation',None)
                    if _identity(root)!=(head,branch):raise GitHubActionsError('CI24 source drift during historical reconciliation')
                    record=updated; historical_updated=True
                if required_ci_session_id is not None:
                    workflow = client.workflow(slug, workflow_name)
                    if (workflow.get('id') != record.get('workflow_id')
                            or workflow.get('path') != f'.github/workflows/{workflow_name}'
                            or workflow.get('state') != 'active'):
                        raise GitHubActionsError('CI24 PR workflow identity mismatch')
                    binding = _required_ci_handoff(root, required_ci_session_id, slug, head,
                                                   branch, pr_number, record['workflow_id'])
                    if binding is not None:
                        previous = record.get('required_ci_handoff')
                        verification = record.get('verification') or {}
                        if (record.get('run_id') != binding['run_id']
                                or record.get('run_attempt', binding['run_attempt']) != binding['run_attempt']
                                or verification.get('run_attempt', binding['run_attempt']) != binding['run_attempt']
                                ):
                            raise GitHubActionsError('Existing CI24 receipt contradicts required-CI handoff; no rebind')
                        origin = record.get('required_ci_handoff_root', record['repo_root'])
                        candidate = {**record, 'required_ci_handoff': binding,
                                     'required_ci_handoff_root': str(root.resolve())}
                        if previous is not None and previous != binding:
                            if (origin == str(root.resolve()) or
                                    {k: v for k, v in previous.items() if k != 'session_id'} !=
                                    {k: v for k, v in binding.items() if k != 'session_id'}):
                                raise GitHubActionsError('Existing CI24 receipt contradicts required-CI handoff; no rebind')
                            history = list(record.get('required_ci_handoff_history') or [])
                            if len(history) >= 32:
                                raise GitHubActionsError('CI24 handoff history exceeds safe bound')
                            candidate['required_ci_handoff_history'] = [*history, {'origin': origin, 'binding': previous}]
                        elif previous is not None and origin != str(root.resolve()):
                            # A session ID cannot be transplanted between worktrees.
                            raise GitHubActionsError('Existing CI24 required-CI session belongs to another worktree')
                        ci24_profiles.bind(root, head, provider)
                        raw = client.get_run(slug, binding['run_id'])
                        _normalize_run(raw, slug, binding['run_id'])
                        if receiver.is_protocol(provider):
                            receiver.remote_binding(client, provider, root, candidate, raw)
                        pr = _ci24_pr_binding(client, slug, pr_number, head, branch)
                        _ci24_pr_run(client, raw, candidate, pr)
                        _check_required_ci_handoff(root, candidate, raw)
                        _bind_remote_identity(candidate, raw)
                        if previous != binding or historical_updated or not selected.canonical:
                            _save(root, head, 'ci24', candidate, store=store, previous=selected)
                            historical_updated = False
                        record = candidate
                if historical_updated:
                    _save(root, head, 'ci24', record, store=store, previous=selected)
                return _public_ci(record)
            pr = _ci24_pr_binding(client, slug, pr_number, head, branch)
            ci24_profiles.bind(root,head,provider)
            workflow = client.workflow(slug, workflow_name)
            wid = workflow.get('id')
            if (type(wid) is not int or wid <= 0 or workflow.get('state') != 'active'
                    or workflow.get('path') != f'.github/workflows/{workflow_name}'):
                raise GitHubActionsError('CI24 PR workflow identity mismatch')
            record = {'schema': 1, 'kind': 'ci24', 'repo_root': str(root.resolve()),
                      'source_sha': head, 'branch': branch, 'repository': slug,
                      'workflow': workflow_name, 'provider':provider.id, 'workflow_id': wid, 'event': 'pull_request',
                      'pr_number': pr_number, 'state': 'WAITING_PR_RUN',
                      'qualified_release': False, 'run_id': None, 'request_id': None,
                      'run_correlated': False}
            if receiver.is_protocol(provider):
                record.update(provider.binding())
                receiver.remote_binding(client,provider,root,record)
            if selected is not None:
                prior = selected.row
                if (prior.get('state') != 'WAITING_PR_RUN' or prior.get('request_id') is not None
                        or prior.get('provider') != record['provider']
                        or prior.get('workflow_id') != wid
                        or any(value is not None and receipts.binding(record).get(key) != value
                               for key, value in receipts.binding(prior).items())):
                    raise CI24ObservationError('CI24_REGISTRATION_IDENTITY_CONFLICT',
                                               'CI24 pending registration identity changed; no rebind')
                record = {**prior, **record, 'repo_root': prior['repo_root']}
            binding = (_required_ci_handoff(root, required_ci_session_id, slug, head, branch,
                                            pr_number, wid) if required_ci_session_id is not None else None)
            if binding is None:
                try:
                    rows = client.exact_workflow_runs(slug, wid, head, branch, event='pull_request')
                except GitHubGatewayReadUnavailable:
                    _save_registration(root, head, branch, record, store, selected, unavailable=True)
                    raise
            else:
                # Direct exact-run read, not a second inventory search. Independent
                # provenance and archive verification below remain mandatory.
                rows = [client.get_run(slug, binding['run_id'])]
                _normalize_run(rows[0], slug, binding['run_id'])
                record.update(run_id=binding['run_id'], required_ci_handoff=binding, required_ci_handoff_root=str(root.resolve()))
                _check_required_ci_handoff(root, record, rows[0])
            from .ci24_historical import Profile as HistoricalProfile
            if isinstance(provider,HistoricalProfile):
                rows=[r for r in rows if r.get('id')==provider.review['run_id']]
            if not rows:
                if binding is not None:
                    raise GitHubActionsError('CI24 required-CI handoff contradicts reviewed historical run')
                # Only an authenticated empty inventory may reserve a pending slot.
                # No POST and no selected run; resume must re-observe this context.
                return _save_registration(root, head, branch, record, store, selected)
            # A source may legitimately have several PRs. Exclude only clearly
            # associated *other* PRs, never an unassociated or malformed candidate.
            # If the entire inventory is foreign, refuse rather than infer pending.
            def other_pr(row):
                associated = row.get('pull_requests')
                if not isinstance(associated, list) or len(associated) != 1:
                    return False
                embedded = _ci24_object(associated[0])
                return (receipts.positive(embedded.get('number')) and embedded['number'] != pr_number
                        and _ci24_object(embedded.get('head')).get('sha') == head
                        and _ci24_object(embedded.get('head')).get('ref') == branch
                        and _ci24_object(embedded.get('base')).get('ref') == 'main')
            if binding is None and len(rows) > 1:
                rows = [row for row in rows if not other_pr(row)]
            if len(rows) != 1:
                raise GitHubActionsError('CI24 PR run inventory ambiguous or foreign; no run guessed')
            rid = rows[0].get('id')
            if type(rid) is not int or rid <= 0:
                raise GitHubActionsError('CI24 PR run lacks exact identity')
            if receiver.is_protocol(provider): receiver.remote_binding(client,provider,root,record,rows[0])
            initial_pr_proof = _ci24_pr_run(client, rows[0], record, pr)
            initial = _bind_remote_identity({**record, 'run_id': rid}, rows[0])
            observed = client.get_run(slug, rid)
            _normalize_run(observed, slug, rid)
            if receiver.is_protocol(provider): receiver.remote_binding(client,provider,root,record,observed)
            _check_required_ci_handoff(root, record, observed)
            _bind_remote_identity(initial, observed)
            pr = _ci24_pr_binding(client, slug, pr_number, head, branch)
            if _ci24_pr_run(client, observed, record, pr) != initial_pr_proof:
                raise GitHubActionsError('CI24 PR provenance changed during adoption')
            if _identity(root) != (head, branch):
                raise GitHubActionsError('CI24 source drift during PR adoption')
            record.update(state='PR_RUN_ADOPTED', run_id=rid, run_correlated=True)
            if 'registration' in record:
                record['registration'] = {**_registration_window(record), 'status': 'adopted'}
                record['last_observation'] = {'id': uuid.uuid4().hex, 'status': 'PENDING',
                                              'error_code': None, 'run_id': rid}
            record['run_attempt'] = observed['run_attempt']
            _bind_remote_identity(record, observed)
            _save(root, head, 'ci24', record, store=store, previous=selected)
            return _public_ci(record)


def ci24_adopt_run(root: Path, *, run_id: int, client=None, slug=None):
    """Explicit read-only selection of an existing standalone v2 run."""
    head,branch=_identity(root)
    if client is None or slug is None:client,slug=_client(root)
    provider=ci24_profiles.select(root,head,slug)
    receiver.require(provider.id==receiver.PROVIDER and receiver.positive(run_id),'standalone adoption requires reviewed v2 and explicit run ID')
    route=provider.route('workflow_dispatch')
    store = _ci24_store(root, head, branch, slug)
    with store.locked():
        selected = store.select(event='workflow_dispatch', workflow=route['workflow'])
        if selected is not None:
            record=selected.row
            receiver.require(record.get('run_id')==run_id,'existing receipt contradicts adoption; no rebind')
            return _public_ci(record)
        raw=client.get_run(slug,run_id);_normalize_run(raw,slug,run_id)
        record={'schema':1,'kind':'ci24','repo_root':str(root.resolve()),'source_sha':head,'branch':branch,'repository':slug,
                'workflow':route['workflow'],'provider':provider.id,'workflow_id':route['workflow_id'],'event':'workflow_dispatch',
                'state':'EXISTING_RUN_ADOPTED','qualified_release':False,'run_id':run_id,'request_id':None,'run_correlated':True,
                'run_attempt':raw.get('run_attempt'),**provider.binding()}
        receiver.remote_binding(client,provider,root,record,raw)
        rows=client.exact_workflow_runs(slug,route['workflow_id'],head,branch)
        receiver.require(sum(x.get('id')==run_id for x in rows)==1 and _identity(root)==(head,branch),'existing exact-source run inventory differs')
        _bind_remote_identity(record, raw)
        _save(root,head,'ci24',record,store=store,previous=selected)
        return _public_ci(record)


def _public_ci(record: dict[str, Any]) -> dict[str, Any]:
    reused = record.get('state') == 'PASS_CI24_TREE_REUSED'
    exact = record['state'] == 'PASS_CI24_VERIFIED'
    latest = record.get('last_observation') or {}
    current_failed = latest.get('status') == 'FAILED'
    from .ci24_shard_reuse import project_invalidation, project_recovery
    recovery = project_recovery(record.get('campaign_recovery'), record)
    # A plan retained from a previous observation is not a fresh verdict.
    recovery = ({**recovery, 'last_recorded_only': True} if recovery is not None else None)
    invalidation = (project_invalidation(latest.get('invalidation'))
                    if current_failed and latest.get('error_code') == 'CI24_SHARD_REUSE_INVALIDATED'
                    and latest.get('run_id') == record.get('run_id') else None)
    return {'schema': 1, 'workflow': 'CI24', 'source_sha': record['source_sha'],
            'repository': record['repository'], 'run_id': record.get('run_id'),
            'workflow_id': record.get('workflow_id'),
            'run_attempt': record.get('run_attempt') or (record.get('verification') or {}).get('run_attempt'),
            'request_id': record.get('request_id'), 'state': record['state'],
            **({'event': 'pull_request', 'pr_number': record['pr_number']} if record.get('event') == 'pull_request' else {}),
            'run_correlated': record.get('run_correlated', False),
            **({'required_ci_handoff': deepcopy(record['required_ci_handoff'])}
               if record.get('required_ci_handoff') is not None else {}),
            'ci_verified': exact and not current_failed, 'tree_verified': (exact or reused) and not current_failed,
            'qualification_scope': 'tree-equivalent' if reused else 'exact-source',
            'tested_source_sha': (record.get('reused_from') or {}).get('source_sha', record['source_sha']),
            'source_tree': record.get('source_tree'),
            'formal_release_qualified': False,
            **({'invalidation': invalidation} if invalidation is not None else {}),
            **({'campaign_recovery': recovery} if recovery is not None else {}),
            'next_action': ('review tree-equivalent source evidence; exact commit/release gates remain separate'
                            if reused else 'g3r-native and g3r-verify' if exact and not current_failed else
                            'ci24-track --pr-number '+str(record['pr_number']) if record['state'] == 'WAITING_PR_RUN' else
                            'ci24-resume (provide DEVTOOL_CI24_RUN_ID for an uncorrelated 204 response)')}


def _ci24_try_tree_reuse(root, client, slug, head, branch, workflow_id, *, store, previous):
    """Reuse only original complete, authenticated artifacts; never redispatch old SHA."""
    try:
        identity = tree_evidence.tree(root, head)
        rows = tree_evidence.candidates(root, slug, head, identity, workflow_id)
    except (GitHubActionsError, OSError, ValueError):
        return None
    # An ambiguous provenance or unavailable artifact causes fresh CI for the
    # new commit, not a guessed PASS or an inherited old dispatch receipt.
    if len(rows) != 1:
        return None
    old = rows[0]
    try:
        outcome = _ci24_evaluate(client, slug, root, old, old['run_id'])
        if outcome.get('status') != 'PASS_CI24_VERIFIED' or outcome.get('complete') is not True:
            return None
    except (GitHubActionsError, OSError, ValueError, RuntimeError, BadZipFile):
        return None
    if _identity(root) != (head, branch) or not tree_evidence.equivalent(root, head, old['source_sha'], identity):
        raise GitHubActionsError('CI tree changed during historical verification')
    plan = dispatch_workflow(client, slug, WORKFLOW, branch, {}, execute=False, expected_source_sha=head)
    if plan.get('pre_dispatch_sha') != head or plan.get('workflow_id') != workflow_id or plan.get('workflow_path') != f'.github/workflows/{WORKFLOW}':
        raise GitHubActionsError('CI tree reuse remote identity changed')
    record = {'schema':1, 'kind':'ci24', 'repo_root':str(root.resolve()), 'source_sha':head,
              'source_tree':identity, 'branch':branch, 'repository':slug, 'workflow':WORKFLOW,
              'workflow_id':workflow_id, 'state':'PASS_CI24_TREE_REUSED', 'run_id':old['run_id'],
              'request_id':None, 'run_correlated':False, 'qualified_release':False,
              **({'repository_id': outcome['repository_id']} if outcome.get('repository_id') is not None else {}),
              'reused_from':old, 'verification':outcome,
              'last_observation':{'id':uuid.uuid4().hex,'status':'VERIFIED','error_code':None,'run_id':old['run_id']}}
    _save(root, head, 'ci24', record, store=store, previous=previous)
    return {**_public_ci(record), 'verification':outcome, 'qualification_complete':True}


def _ci24_revalidate_tree(root, client, slug, head, record, rid):
    old = record.get('reused_from') or {}
    if (record.get('branch') != 'main' or slug.casefold() != 'mikeyphw/devtool'
            or not tree_evidence._valid(old, slug, record.get('source_tree'))
            or old.get('run_id') != rid
            or old.get('workflow_id') != record.get('workflow_id')
            or not tree_evidence.equivalent(root, head, old.get('source_sha',''), record.get('source_tree',''))):
        raise GitHubActionsError('CI tree reuse identity no longer established')
    outcome = _ci24_evaluate(client, slug, root, old, rid)
    if (record.get('repository_id') is not None and outcome.get('repository_id') != record['repository_id']):
        raise GitHubActionsError('CI24 tree reuse repository identity changed')
    if outcome.get('status') != 'PASS_CI24_VERIFIED' or outcome.get('complete') is not True:
        raise GitHubActionsError('Historical CI tree evidence no longer complete')
    plan = dispatch_workflow(client, slug, WORKFLOW, 'main', {}, execute=False, expected_source_sha=head)
    if (plan.get('pre_dispatch_sha') != head or plan.get('workflow_id') != record['workflow_id']
            or plan.get('workflow_path') != f'.github/workflows/{WORKFLOW}' or _identity(root) != (head, 'main')
            or not tree_evidence.equivalent(root, head, old['source_sha'], record['source_tree'])):
        raise GitHubActionsError('CI tree reuse remote identity changed')
    return outcome



class _RunScopedClient:
    """Reuse one observed GitHub run *within a single* CI24 check.

    ACTIONS-04 deliberately rereads the remote run in artifact_list,
    download_artifact and verify_download. Here the caller already fetched and
    normalized that run. Sharing that immutable observation avoids redundant
    network round trips while retaining every ACTIONS-04 identity, digest,
    registry and archive validation. A fresh remote read after those validations
    rejects source/attempt/status changes observed during the operation.

    Never persist or share this object between commands or qualification runs.
    """
    def __init__(self, delegate: GitHubActionsClient, slug: str, run_id: int,
                 raw_run: dict[str, Any]) -> None:
        self._delegate = delegate
        self._slug = slug.lower()
        self._run_id = run_id
        self._raw_run = deepcopy(raw_run)

    def get_run(self, slug: str, run_id: int) -> dict[str, Any]:
        if slug.lower() != self._slug or run_id != self._run_id:
            raise GitHubActionsError('CI24 observed-run scope mismatch')
        return deepcopy(self._raw_run)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._delegate, name)


def _ci24_assert_same_remote_run(initial: dict[str, Any], final: dict[str, Any]) -> None:
    from .native_ci_observation import assert_same_run
    try:
        assert_same_run(initial, final)
    except GitHubActionsError as exc:
        raise GitHubActionsError('GitHub CI24 run identity/attempt/status changed during verification') from exc


def _ci24_verified_shard_receipt(file: Path, shard: int, source: str,
                                 slug: str) -> dict[str, Any]:
    """Prove a downloaded archive's own source, module inventory and logs.

    GitHub archive SHA-256 and attempt provenance are verified by ACTIONS-04
    before this function is called. Independent per-module hashes prevent a
    metadata-only PASS or a forged aggregate summary from qualifying shards.
    """
    try:
        with ZipFile(file) as z:
            names = z.namelist()
            if names.count('receipt.json') != 1 or z.getinfo('receipt.json').file_size > 512*1024:
                raise GitHubActionsError('CI24 shard receipt missing/duplicate/oversized')
            blob = z.read('receipt.json')
            if len(blob) > 512*1024:
                raise GitHubActionsError('CI24 shard receipt inflated beyond bound')
            record = json.loads(blob)
            if not isinstance(record, dict):
                raise GitHubActionsError('CI24 shard receipt is not an object')
            entries = record.get('modules')
            expected = record.get('modules_expected')
            if (record.get('schema_version') != 1 or
                record.get('source_sha') != source or
                record.get('shard') != shard or record.get('shards') != 24 or
                record.get('success') is not True or record.get('complete') is not True or
                record.get('formal_release_qualified') is not False or
                (record.get('repository') not in ('', slug)) or
                type(record.get('inventory_count')) is not int or record['inventory_count'] <= 0 or
                not re.fullmatch('[a-f0-9]{64}', str(record.get('inventory_sha256') or '')) or
                not isinstance(entries, list) or not entries or
                not isinstance(expected, list) or len(entries) != len(expected) or
                [e.get('module') if isinstance(e, dict) else None for e in entries] != expected):
                raise GitHubActionsError('CI24 shard source/inventory/success receipt invalid')
            test_sum = 0
            for entry in entries:
                if (not isinstance(entry, dict) or entry.get('status') != 'PASS' or
                    entry.get('exit_code') != 0 or entry.get('failures') != 0 or
                    entry.get('errors') != 0 or type(entry.get('tests')) is not int or
                    entry['tests'] <= 0):
                    raise GitHubActionsError('CI24 shard module did not pass')
                test_sum += entry['tests']
                for rel_key, digest_key, prefix in (
                    ('log', 'log_sha256', 'logs/'),
                    ('junit', 'junit_sha256', 'junit/')):
                    name = entry.get(rel_key)
                    if (not isinstance(name, str) or not name.startswith(prefix)
                        or '/' in name[len(prefix):] or '..' in name or '\\' in name
                        or names.count(name) != 1
                        or not re.fullmatch('[a-f0-9]{64}', str(entry.get(digest_key) or ''))):
                        raise GitHubActionsError('CI24 shard log/JUnit path or digest invalid')
                    info = z.getinfo(name)
                    if info.file_size > 64*1024*1024:
                        raise GitHubActionsError('CI24 shard log/JUnit exceeds safe size')
                    h = hashlib.sha256()
                    with z.open(info) as stream:
                        byte_count = 0
                        while part := stream.read(65536):
                            byte_count += len(part)
                            if byte_count > 64*1024*1024:
                                raise GitHubActionsError('CI24 shard log/JUnit inflated beyond bound')
                            h.update(part)
                    if h.hexdigest() != entry[digest_key]:
                        raise GitHubActionsError('CI24 shard log/JUnit SHA-256 mismatch')
            return {'shard': shard, 'modules': expected, 'tests': test_sum,
                    'inventory_count': record['inventory_count'],
                    'inventory_sha256': record['inventory_sha256']}
    except (BadZipFile, OSError, KeyError, ValueError) as exc:
        raise GitHubActionsError('CI24 shard evidence malformed: '+str(exc)) from None


def _bind_remote_identity(record, raw):
    """Pin numeric identities when authenticated metadata supplies them."""
    attempt = raw.get('run_attempt')
    saved = receipts.binding(record)
    if not receipts.positive(attempt) or saved['run_attempt'] not in (None, attempt):
        raise GitHubActionsError('CI24 receipt run attempt conflict; no rebind')
    if not receipts.positive(raw.get('id')) or saved['run_id'] not in (None, raw.get('id')):
        raise GitHubActionsError('CI24 receipt run ID conflict; no rebind')
    repo = _ci24_object(raw.get('repository'))
    rid = repo.get('id')
    if ((rid is not None and not receipts.positive(rid))
            or (saved['repository_id'] is not None and rid != saved['repository_id'])):
        raise GitHubActionsError('CI24 receipt repository ID conflict; no rebind')
    record['run_id'] = raw['id']
    record['run_attempt'] = attempt
    if rid is not None:
        record['repository_id'] = rid
    return record


def _artifact_visibility(record, run, catalog, expected):
    """Allow only a verified strict subset of the expected, digest-bearing inventory.

    An absent or malformed digest, foreign/duplicate name or ID, expired archive,
    previous verified receipt, or unproven completion time is not a transient race.
    """
    names = [a['name'] for a in catalog]
    ids = [a['id'] for a in catalog]
    if (len(set(names)) != len(names) or not set(names) <= expected
            or any(not receipts.positive(i) for i in ids) or len(set(ids)) != len(ids)):
        raise CI24ObservationError('CI24_ARTIFACT_INVENTORY_MISMATCH',
                                   'CI24 artifact set does not contain the exact reviewed provider evidence')
    if any(a.get('expired') is True for a in catalog):
        raise CI24ObservationError('CI24_ARTIFACT_EXPIRED', 'GitHub artifact has expired')
    if not all(re.fullmatch(r'sha256:[a-fA-F0-9]{64}', str(a.get('digest') or '')) for a in catalog):
        raise CI24ObservationError('CI24_ARTIFACT_DIGEST_MISSING',
                                   'CI24 artifact missing authenticated archive SHA256')
    inventory = {a['name']: {'id': a['id'], 'digest': a['digest'].lower()} for a in catalog}
    previous = (record.get('verification') or {}).get('artifact_visibility')
    if previous is not None:
        prior_inventory = previous.get('inventory') if isinstance(previous, dict) else None
        if (not isinstance(prior_inventory, dict) or not set(prior_inventory) <= expected
                or any(inventory.get(name) != evidence for name, evidence in prior_inventory.items())):
            raise CI24ObservationError('CI24_ARTIFACT_INVENTORY_CHANGED',
                                       'CI24 artifact set changed previously observed identities or digests')
    if set(names) == expected:
        return None
    now = int(time())
    try:
        completed = int(_ci24_timestamp(run.get('updated_at')).timestamp())
    except GitHubActionsError:
        completed = None
    if (completed is None or completed > now + 120 or completed <= 0
            or record.get('state') in ('PASS_CI24_VERIFIED', 'PASS_CI24_TREE_REUSED')):
        raise CI24ObservationError('CI24_ARTIFACT_INVENTORY_MISMATCH',
                                   'CI24 artifact set does not contain the exact reviewed provider evidence')
    deadline = completed + _CI24_ARTIFACT_VISIBILITY_SECONDS
    if previous is not None:
        if (not isinstance(previous, dict) or type(previous.get('deadline_at')) is not int
                or type(previous.get('completed_at')) is not int
                or previous['deadline_at'] != previous['completed_at'] + _CI24_ARTIFACT_VISIBILITY_SECONDS
                or previous.get('run_id') != run['id'] or previous.get('run_attempt') != run['run_attempt']):
            raise CI24ObservationError('CI24_ARTIFACT_INVENTORY_MISMATCH',
                                       'CI24 artifact set has invalid visibility evidence')
        # Never renew the window because the provider changed updated_at.
        completed = previous['completed_at']
        deadline = previous['deadline_at']
    if now >= deadline:
        raise CI24ObservationError('CI24_ARTIFACT_VISIBILITY_EXPIRED',
                                   'CI24 artifact set incomplete after publication deadline')
    return {'run_id': run['id'], 'run_attempt': run['run_attempt'], 'completed_at': completed,
            'deadline_at': deadline, 'expected_count': len(expected), 'visible_count': len(names),
            'missing_count': len(expected) - len(names), 'inventory': inventory}


def _ci24_evaluate(client: GitHubActionsClient, slug: str, root: Path, record: dict[str, Any],
                   identity: int, binding_checkpoint=None) -> dict[str, Any]:
    if type(identity) is not int or identity <= 0:
        raise GitHubActionsError('An explicit positive GitHub run ID is required')
    provider=ci24_profiles.select(root,record['source_sha'],slug)
    event=record.get('event','workflow_dispatch')
    expected_workflow=provider.workflow_for(event)
    if record.get('workflow',expected_workflow)!=expected_workflow or record.get('provider',provider.id)!=provider.id:
        raise GitHubActionsError('CI24 receipt provider differs')
    ci24_profiles.bind(root,record['source_sha'],provider)
    phase_started = monotonic()
    def checkpoint(name: str) -> None:
        nonlocal phase_started
        now = monotonic()
        _qualification_progress('ci24.' + name, 'complete', now - phase_started)
        phase_started = now
    raw_run = client.get_run(slug, identity)
    run = _normalize_run(raw_run, slug, identity)
    _check_required_ci_handoff(root, record, raw_run)
    bound = _bind_remote_identity(dict(record), raw_run)
    generic=receiver.is_protocol(provider)
    if not generic and bound['run_attempt'] != 1:
        raise GitHubActionsError('Rerun attempt requires an attempt-bound evidence contract; original attempt only')
    run_binding=receiver.remote_binding(client,provider,root,record,raw_run) if generic else None
    # Always rebind to remote source and workflow, even if the dispatch was uncorrelated.
    if run.get('head_sha') != record['source_sha'] or run.get('head_branch') != record['branch']:
        raise GitHubActionsError('GitHub run does not match exact source SHA/branch')
    if (run.get('event') != record.get('event', 'workflow_dispatch') or type(record.get('workflow_id')) is not int
        or run.get('workflow_id') != record['workflow_id']):
        raise GitHubActionsError('GitHub workflow/event identity mismatch')
    pr_proof = None
    if record.get('event') == 'pull_request':
        pr = _ci24_pr_binding(client, slug, record.get('pr_number'), record['source_sha'], record['branch'])
        pr_proof = _ci24_pr_run(client, raw_run, record, pr)
    presentation.observed(record, run=run)
    checkpoint('remote-run')
    if run['status'] == 'unknown' or (run['status'] != 'completed' and run.get('conclusion') is not None):
        raise CI24ObservationError('CI24_RUN_STATE_REFUSED', 'Invalid CI24 remote run state')
    if run['status'] != 'completed':
        if record.get('state') in ('WAITING_ARTIFACTS', 'PASS_CI24_VERIFIED', 'PASS_CI24_TREE_REUSED'):
            raise CI24ObservationError('CI24_RUN_STATE_REFUSED', 'CI24 completed run reverted to nonterminal state')
        if binding_checkpoint is not None:
            binding_checkpoint(bound)
        return {'status': 'WAITING_REMOTE', 'run_id': identity, 'run_attempt': bound['run_attempt'],
                **({'repository_id': bound['repository_id']} if 'repository_id' in bound else {}), 'complete': False}
    if run['conclusion'] != 'success':
        conclusion = run['conclusion']
        allowed = {'failure', 'cancelled', 'timed_out', 'action_required', 'neutral', 'skipped', 'stale', 'startup_failure'}
        if conclusion not in allowed:
            raise CI24ObservationError('CI24_RUN_STATE_REFUSED', 'Invalid CI24 completed run conclusion')
        failure = CI24ObservationError('CI24_REMOTE_RUN_' + conclusion.upper(),
                                      'GitHub 24-shard run failed: ' + conclusion)
        # Freeze the exact observed attempt before a later retry can be
        # mistaken for the original. Partial evidence is advisory only.
        failure.terminal_binding = {k: bound[k] for k in ('run_id', 'run_attempt', 'repository_id') if k in bound}
        if binding_checkpoint is not None:
            try:
                binding_checkpoint(bound)
            except (GitHubActionsError, OSError, ValueError, RuntimeError) as exc:
                # A terminal provider refusal remains primary if storage fails.
                # Never fetch recovery evidence without a durable attempt binding.
                raise failure from exc
        if generic and event == 'workflow_dispatch':
            from .ci24_shard_reuse import recover_campaign
            from .source_reuse import invalidation_reason
            try:
                failure.campaign_recovery = recover_campaign(root, client, provider, record, raw_run, run_binding)
            except (GitHubActionsError, OSError, ValueError, RuntimeError) as exc:
                failure.recovery_error = invalidation_reason(exc)
        raise failure
    # Fail closed on re-run ambiguity: the artifacts API can omit run_attempt.
    attempt=run.get('run_attempt')
    if (provider.id!=receiver.PROVIDER and attempt!=1) or type(attempt) is not int or attempt<=0:
        raise GitHubActionsError('Rerun attempt requires an attempt-bound evidence contract; original attempt only')
    if binding_checkpoint is not None:
        binding_checkpoint(bound)
    # The same authenticated observation is bound to all downstream artifact
    # checks; no bypass of those checks and no cross-invocation success cache.
    scoped_client = _RunScopedClient(client, slug, identity, raw_run)
    from .native_ci_observation import validate_jobs
    jobs = validate_jobs(scoped_client.run_attempt_jobs(slug, identity, attempt), identity, attempt,
                         require_ids=True)
    checkpoint('jobs-fetch')
    job_names=[]
    expected_jobs=provider.jobs(event)
    skipped_jobs=provider.skipped_jobs(event)
    for job in jobs:
        name=str(job.get('name') or '')
        if name not in expected_jobs:
            if event=='pull_request' and provider.pr_prefix and not name.startswith(provider.pr_prefix):
                continue  # unrelated parent-workflow jobs are not CI24 proof
            raise GitHubActionsError('Unexpected CI matrix job: '+name)
        expected_conclusion='skipped' if name in skipped_jobs else 'success'
        if job.get('run_attempt') not in (None,attempt) or job.get('conclusion') != expected_conclusion or job.get('status') != 'completed':
            raise GitHubActionsError('Non-success, wrong-attempt or incomplete CI job')
        if name in job_names:
            raise GitHubActionsError('Duplicate CI shard job')
        job_names.append(name)
    if set(job_names)!=expected_jobs:
        raise GitHubActionsError('CI is missing or duplicating shard/summary jobs')
    if generic:
        from .ci24_shard_reuse import verify_campaign_jobs
        verify_campaign_jobs(root,record['source_sha'],provider,jobs,event)
    presentation.observed(record, run=run, jobs=[j for j in jobs if j.get('name') in expected_jobs])
    catalog = artifact_list(scoped_client, slug, identity)['artifacts']
    checkpoint('artifact-list')
    if event=='pull_request' and provider.artifact_prefixes:
        catalog=[a for a in catalog if a['name'].startswith(provider.artifact_prefixes)]
    expected_artifacts=provider.artifacts(identity,attempt) if generic else provider.artifacts(identity)
    # Historical review binds the entire already-existing inventory; no grace window.
    from .ci24_historical import Profile as HistoricalProfile
    if isinstance(provider, HistoricalProfile) and {a['name'] for a in catalog} != expected_artifacts:
        raise CI24ObservationError('CI24_ARTIFACT_INVENTORY_MISMATCH',
                                   'CI24 artifact set does not contain the exact reviewed provider evidence')
    visibility = _artifact_visibility(record, run, catalog, expected_artifacts)
    if visibility is not None:
        final_raw = client.get_run(slug, identity)
        final_remote = _normalize_run(final_raw, slug, identity)
        _ci24_assert_same_remote_run(run, final_remote)
        _check_required_ci_handoff(root, record, final_raw)
        _bind_remote_identity(bound, final_raw)
        if record.get('event') == 'pull_request':
            pr = _ci24_pr_binding(client, slug, record['pr_number'], record['source_sha'], record['branch'])
            if _ci24_pr_run(client, final_raw, record, pr) != pr_proof:
                raise GitHubActionsError('CI24 PR provenance changed during verification')
        if generic:
            receiver.exact(receiver.remote_binding(client,provider,root,record,final_raw),run_binding,'run binding changed during verification')
        return {'status': 'WAITING_ARTIFACTS', 'run_id': identity, 'run_attempt': attempt,
                **({'repository_id': bound['repository_id']} if 'repository_id' in bound else {}),
                'complete': False, 'artifact_visibility': visibility}
    if isinstance(provider,HistoricalProfile):
        receiver.exact({a['name']:str(a.get('digest','')).removeprefix('sha256:') for a in catalog},provider.review['archive_sha256'],'historical archive metadata drift')
    # Every shard's archive is independently hashed against authenticated GitHub
    # metadata, rebound to this exact run and attempt, and registered durably.
    # The historical 25-metadata/1-archive receipt is preserved as historical
    # evidence; fresh qualification demands all 25 archive bytes.
    verified_archives = {}
    shard_receipts = []
    summary_name=provider.summary_name(identity,attempt) if generic else provider.summary_name(identity)
    summary_artifact = next(a for a in catalog if a['name'] == summary_name)
    archive_paths={}
    registered = None
    for index, artifact in enumerate(sorted(catalog, key=lambda a: a['name']), 1):
        try:
            proven = verify_download(scoped_client, slug, identity, artifact['id'], root)
        except GitHubActionsError as exc:
            if 'no registered download' not in str(exc).lower():
                raise
            download_artifact(scoped_client, slug, identity, artifact['id'], root)
            proven = verify_download(scoped_client, slug, identity, artifact['id'], root)
        if (proven.get('archive_verified') is not True or
            proven.get('sha256') != artifact['digest'].split(':', 1)[1].lower()):
            raise CI24ObservationError('CI24_ARTIFACT_DIGEST_MISMATCH', 'CI24 shard archive byte/digest verification failed')
        verified_archives[artifact['name']] = proven['sha256']
        archive_paths[artifact['name']]=Path(proven['file'])
        if artifact['id'] == summary_artifact['id']:
            registered = proven
        elif provider.id==ci24_profiles.DEVTOOL.id:
            shard_name = artifact['name']
            match = re.fullmatch(r'devtool-full-shard-([1-9]|1[0-9]|2[0-4])', shard_name)
            if not match:
                raise GitHubActionsError('Unexpected CI24 shard artifact identity')
            shard_receipts.append(_ci24_verified_shard_receipt(Path(proven['file']),
                                  int(match.group(1)), record['source_sha'], slug))
        presentation.observed(record, run=run, archives=(index, len(catalog)))
        if index % 6 == 0:
            checkpoint('artifact-bytes-'+str(index))
    checkpoint('all-'+str(len(catalog))+'-artifact-archives')
    if not registered or not registered.get('archive_verified'):
        raise GitHubActionsError('CI summary archive integrity not proven')
    if generic:
        evidence=receiver.verify(root,record['source_sha'],provider,run_binding,archive_paths,client=client)
    elif provider.id==ci24_profiles.ICERAVEN.id:
        evidence=ci24_profiles.verify_iceraven(root,record['source_sha'],identity,archive_paths)
    elif provider.id==ci24_profiles.HOOKLAB.id:
        from .ci24_hooklab import verify
        evidence=verify(root,record['source_sha'],identity,event,archive_paths)
    else:
        path = Path(registered['file'])
        with ZipFile(path) as z:
            if 'summary.json' not in z.namelist() or z.namelist().count('summary.json') != 1:
                raise GitHubActionsError('CI summary.json absent or ambiguous')
            if z.getinfo('summary.json').file_size > 128 * 1024:
                raise GitHubActionsError('CI24 summary exceeds bounded JSON size')
            with z.open('summary.json') as f:
                raw_summary = f.read(128 * 1024 + 1)
                if len(raw_summary) > 128 * 1024:
                    raise GitHubActionsError('CI24 summary inflated beyond bounded JSON size')
                data = json.loads(raw_summary)
        if not isinstance(data, dict) or any([
            data.get('schema_version') != 1, data.get('status') != 'PASS',
            data.get('source_sha') != record['source_sha'], data.get('expected_shards') != 24,
            data.get('present_shards') != 24, data.get('formal_release_qualified') is not False,
            type(data.get('total_modules')) is not int or data['total_modules'] <= 0,
            data.get('covered_modules') != data.get('total_modules'),
            type(data.get('tests')) is not int or data['tests'] <= 0,
            data.get('failures') != 0, data.get('errors') != 0,
            data.get('issues') != [], data.get('failed_modules') != [],
        ]):
            raise GitHubActionsError('CI summary is not a complete exact-source 24-shard PASS')
        if len(shard_receipts) != 24:
            raise GitHubActionsError('CI24 shard evidence inventory incomplete')
        all_modules = [name for r in shard_receipts for name in r['modules']]
        inventories = {(r['inventory_count'], r['inventory_sha256']) for r in shard_receipts}
        if (len(set(all_modules)) != len(all_modules) or
            len(inventories) != 1 or next(iter(inventories))[0] != data['total_modules'] or
            len(all_modules) != data['total_modules'] or
            sum(r['tests'] for r in shard_receipts) != data['tests']):
            raise GitHubActionsError('CI24 24 shard receipts disagree with complete summary')
        ci24_profiles.verify_devtool_roster(root,record['source_sha'],shard_receipts)
        evidence={'tests':data['tests'],'modules':data['total_modules'],'summary_json_sha256':hashlib.sha256(json.dumps(data,sort_keys=True).encode()).hexdigest()}
    # Reobserve the actual GitHub run after all local and remote artifact proofs.
    # The frozen snapshot is an optimization, NEVER an authority across runs.
    final_raw = client.get_run(slug, identity)
    final_remote = _normalize_run(final_raw, slug, identity)
    if record.get('event') == 'pull_request':
        pr = _ci24_pr_binding(client, slug, record.get('pr_number'), record['source_sha'], record['branch'])
        if _ci24_pr_run(client, final_raw, record, pr) != pr_proof:
            raise GitHubActionsError('CI24 PR provenance changed during verification')
    _ci24_assert_same_remote_run(run, final_remote)
    _check_required_ci_handoff(root, record, final_raw)
    _bind_remote_identity(bound, final_raw)
    if generic:
        ci24_profiles.bind(root,record['source_sha'],provider)
        receiver.exact(receiver.remote_binding(client,provider,root,record,final_raw),run_binding,'run binding changed during verification')
        if _identity(root)!=(record['source_sha'],record['branch']):
            raise GitHubActionsError('CI24 source drift during verification')
    checkpoint('final-remote')
    if bound.get('repository_id') is not None:
        from .qualification_trust import guard, reviewed_ci24
        guard(bound['repository_id'], bound, evidence, verified_archives,
              reviewed=reviewed_ci24(root,record['source_sha'],provider) if generic else ())
    return {'status': 'PASS_CI24_VERIFIED', 'run_id': identity,
            'run_attempt': attempt, **({'repository_id': bound['repository_id']} if 'repository_id' in bound else {}), 'jobs_verified': len(job_names), 'shards_verified': 24,
            'artifact_metadata_verified': len(catalog), 'artifact_archives_verified': len(verified_archives),
            'shard_archives_verified': 24,
            'artifact_archive_sha256': verified_archives,
            'summary_archives_verified': 1,
            'summary_archive_sha256': registered['sha256'],
            **({'pr_provenance': pr_proof} if pr_proof is not None else {}),
            **evidence, 'complete': True}


def _ci24_failure_code(exc: BaseException) -> str:
    """Bounded actionable classification; never persist provider text or secrets."""
    from .ci24_shard_reuse import CI24ShardInvalidation
    from .source_reuse import ReuseInvalidation
    if isinstance(exc, ReuseInvalidation) and exc.reason in ('EVIDENCE_REVOKED', 'TRUST_UNVERIFIABLE'):
        return 'CI24_' + exc.reason
    if isinstance(exc, CI24ShardInvalidation):
        return 'CI24_SHARD_REUSE_INVALIDATED'
    if isinstance(exc, CI24ObservationError):
        return exc.code
    if isinstance(exc, GitHubGatewayReadUnavailable):
        return 'CI24_PROVIDER_GATEWAY_UNAVAILABLE'
    if isinstance(exc, GitHubResourceUnavailable):
        return 'CI24_PROVIDER_RESOURCE_UNAVAILABLE'
    message = str(exc)
    failed = re.fullmatch(r'GitHub 24-shard run failed: (failure|cancelled|timed_out|action_required|neutral|skipped|stale|startup_failure)', message)
    if failed:
        return 'CI24_REMOTE_RUN_' + failed.group(1).upper()
    exact = {
        'GitHub authentication failed; check token': 'CI24_PROVIDER_AUTHENTICATION_FAILED',
        'GitHub API access denied; check token permissions and SSO': 'CI24_PROVIDER_ACCESS_DENIED',
        'GitHub API rate limit exceeded': 'CI24_PROVIDER_RATE_LIMITED',
        'GitHub API connection failed or timed out': 'CI24_PROVIDER_CONNECTION_FAILED',
        'CI24 PR source/repository/base identity mismatch': 'CI24_PR_PROVENANCE_MISMATCH',
        'GitHub CI24 run identity/attempt/status changed during verification': 'CI24_RUN_IDENTITY_CHANGED',
        'CI24 PR workflow identity mismatch': 'CI24_WORKFLOW_MISMATCH',
        'GitHub run does not match exact source SHA/branch': 'CI24_SOURCE_MISMATCH',
        'GitHub workflow/event identity mismatch': 'CI24_WORKFLOW_MISMATCH',
        'Rerun attempt requires an attempt-bound evidence contract; original attempt only': 'CI24_RUN_ATTEMPT_UNSUPPORTED',
        'Non-success, wrong-attempt or incomplete CI job': 'CI24_JOB_EVIDENCE_REFUSED',
        'Duplicate CI shard job': 'CI24_JOB_EVIDENCE_REFUSED',
        'CI is missing or duplicating shard/summary jobs': 'CI24_JOB_EVIDENCE_REFUSED',
        'CI24 artifact set does not contain exactly 24 shards and one summary': 'CI24_ARTIFACT_INVENTORY_MISMATCH',
        'CI24 artifact set does not contain the exact reviewed provider evidence': 'CI24_ARTIFACT_INVENTORY_MISMATCH',
        'GitHub artifact has expired': 'CI24_ARTIFACT_EXPIRED',
        'Artifact has no valid GitHub sha256 digest; refusing unverified download': 'CI24_ARTIFACT_DIGEST_MISSING',
        'CI24 artifact missing authenticated archive SHA256': 'CI24_ARTIFACT_DIGEST_MISSING',
        'CI24 shard archive byte/digest verification failed': 'CI24_ARTIFACT_DIGEST_MISMATCH',
        'CI summary is not a complete exact-source 24-shard PASS': 'CI24_SUMMARY_REFUSED',
        'CI24 24 shard receipts disagree with complete summary': 'CI24_SUMMARY_REFUSED',
        'CI24 PR provenance changed during verification': 'CI24_PR_PROVENANCE_CHANGED',
        'CI24 historical commit PR association mismatch': 'CI24_PR_PROVENANCE_MISMATCH',
        'CI24 historical commit PR association not unique': 'CI24_PR_PROVENANCE_MISMATCH',
        'CI24 historical PR run provenance mismatch': 'CI24_PR_PROVENANCE_MISMATCH',
        'CI24 required-CI handoff run/attempt conflict': 'CI24_HANDOFF_ATTEMPT_CONFLICT',
        'CI24 required-CI handoff changed during observation': 'CI24_HANDOFF_CHANGED',
        'CI24 PR run provenance mismatch': 'CI24_PR_PROVENANCE_MISMATCH',
        'CI receipt repository changed': 'CI24_REPOSITORY_MISMATCH',
        'Run ID contradicts correlated dispatch receipt': 'CI24_RUN_ID_CONFLICT',
        'GitHub 204 dispatch was uncorrelated; specify DEVTOOL_CI24_RUN_ID explicitly; do not guess or redispatch': 'CI24_EXPLICIT_RUN_ID_REQUIRED',
        'Dispatch outcome unknown; inspect ACTIONS-02 receipt before trying another run': 'CI24_DISPATCH_OUTCOME_UNKNOWN',
    }
    if message in exact:
        return exact[message]
    if isinstance(exc, TimeoutError):
        return 'CI24_OBSERVATION_TIMEOUT'
    if isinstance(exc, OSError):
        return 'CI24_OBSERVATION_IO_ERROR'
    return 'CI24_NATIVE_EVIDENCE_REFUSED'


def _recover_ci24_dispatch(root, store, selected, client, slug):
    from . import qualification_reservations as reservations
    record = selected.row
    if record.get('reserved_request_id') is None or record.get('run_id') is not None:
        return selected, None
    provider = ci24_profiles.select(root, store.head, slug)
    ci24_profiles.bind(root, store.head, provider)
    def verify_run(raw):
        if receiver.is_protocol(provider):
            receiver.remote_binding(client, provider, root, record, raw)
    recovered = reservations.recover_manual(selected, store, provider, client, slug, verify_run=verify_run)
    if _identity(root) != (store.head, store.branch):
        raise GitHubActionsError('CI24 source drift during dispatch recovery')
    if recovered is not None and recovered['state'] == 'RECOVERED_CORRELATED':
        row = {**record, 'state': 'DISPATCHED_UNOBSERVED', 'run_id': recovered['run_id'],
               'run_attempt': recovered['run_attempt'], 'run_correlated': True,
               'dispatch_recovery': {'state': recovered['state'], 'request_id': record['request_id'],
                                     'run_id': recovered['run_id'], 'run_attempt': recovered['run_attempt']}}
        selected = _save(root, store.head, 'ci24', row, store=store, previous=selected)
    return selected, recovered


def ci24_resume(root: Path, *, explicit_run_id: int | None = None, pr_number: int | None = None,
                client: GitHubActionsClient | None = None, slug: str | None = None) -> dict[str, Any]:
    head, branch = _identity(root)
    if client is None or slug is None:
        client, slug = _client(root)
    if explicit_run_id is not None and not receipts.positive(explicit_run_id):
        raise GitHubActionsError('Invalid explicit CI24 run identity')
    if pr_number is not None and not receipts.positive(pr_number):
        raise GitHubActionsError('Invalid CI24 PR identity')
    store = _ci24_store(root, head, branch, slug)
    pending = store.select(event='pull_request' if pr_number is not None else None,
                           pr_number=pr_number, run_id=explicit_run_id)
    if pending is not None and pending.row.get('state') == 'WAITING_PR_RUN':
        if explicit_run_id is not None:
            raise CI24ObservationError('CI24_RUN_ID_CONFLICT', 'Pending CI24 PR registration cannot select an explicit run')
        number = pending.slot['pr_number']
        adopted = ci24_adopt_pr(root, pr_number=number, client=client, slug=slug)
        if adopted.get('run_id') is None:
            presentation.observed(adopted, receipt=adopted)
            return adopted
        return ci24_resume(root, explicit_run_id=adopted['run_id'], pr_number=number,
                           client=client, slug=slug)
    with store.locked():
        selected = store.select(event='pull_request' if pr_number is not None else None,
                                pr_number=pr_number, run_id=explicit_run_id)
        if selected is None:
            raise GitHubActionsError('No saved ci24 receipt for current source/context')
        observation_id = uuid.uuid4().hex
        try:
            selected, recovery = _recover_ci24_dispatch(root, store, selected, client, slug)
            record = selected.row
            original = record.get('run_id')
            if recovery is not None and original is None and explicit_run_id is None:
                # Missing/uncertain response is not a failed remote run, and
                # neither a fresh observation nor permission to send a POST.
                return {**_public_ci(record), 'qualification_complete': False,
                        'qualification_status': 'pending-dispatch-reconciliation',
                        'dispatch_recovery': recovery}
            if explicit_run_id is not None and original is not None and explicit_run_id != original:
                raise GitHubActionsError('Run ID contradicts correlated dispatch receipt')
            if record.get('state') == 'DISPATCH_OUTCOME_UNKNOWN' and not record.get('workflow_id'):
                raise GitHubActionsError('Dispatch outcome unknown; inspect ACTIONS-02 receipt before trying another run')
            if record.get('repository', '').lower() != slug.lower():
                raise GitHubActionsError('CI receipt repository changed')
            rid = original if original is not None else explicit_run_id
            if rid is None:
                raise GitHubActionsError('GitHub 204 dispatch was uncorrelated; specify DEVTOOL_CI24_RUN_ID explicitly; do not guess or redispatch')
            # The native verifier owns every source/run/artifact check.
            def persist_first_attempt(bound):
                nonlocal selected, record
                ids = {k: bound[k] for k in ('run_id', 'run_attempt', 'repository_id') if k in bound}
                if all(record.get(k) == v for k, v in ids.items()):
                    return
                if _identity(root) != (head, branch):
                    raise GitHubActionsError('CI24 source drift before attempt checkpoint')
                row = deepcopy(record)
                row.update(ids, source_tree=store.tree,
                           selected_uncorrelated=not bool(row.get('run_correlated')),
                           last_observation={'id': observation_id, 'status': 'PENDING',
                                             'error_code': None, 'run_id': ids['run_id']})
                selected = _save(root, head, 'ci24', row, store=store, previous=selected)
                record = selected.row

            reused = record.get('state') == 'PASS_CI24_TREE_REUSED'
            outcome = (_ci24_revalidate_tree(root, client, slug, head, record, rid) if reused
                       else _ci24_evaluate(client, slug, root, record, rid, persist_first_attempt))
        except (GitHubActionsError, OSError, ValueError, RuntimeError) as exc:
            # Keep the previous successful observation and dispatch identity intact.
            # A failed fresh read is not WAITING_REMOTE and not fresh qualification.
            _record_ci24_failure(root, head, branch, store, selected, exc, observation_id=observation_id)
            raise
        record.update(state='PASS_CI24_TREE_REUSED' if reused else outcome['status'], run_id=rid,
                      run_correlated=bool(record.get('run_correlated')),
                      selected_uncorrelated=not reused and not bool(record.get('run_correlated')),
                      verification=outcome,
                      last_observation={'id': observation_id,
                          'status': 'VERIFIED' if outcome.get('complete') else 'PENDING',
                          'error_code': None, 'run_id': rid})
        if outcome.get('run_attempt') is not None:
            record['run_attempt'] = outcome['run_attempt']
        if outcome.get('repository_id') is not None:
            record['repository_id'] = outcome['repository_id']
        if _identity(root) != (head, branch):
            raise GitHubActionsError('CI24 source drift during observation')
        _save(root, head, 'ci24', record, store=store, previous=selected)
        if (not reused and record['state'] == 'PASS_CI24_VERIFIED' and record.get('provider',ci24_profiles.DEVTOOL.id)==ci24_profiles.DEVTOOL.id and slug.casefold() == 'mikeyphw/devtool'
                and record.get('event', 'workflow_dispatch') == 'workflow_dispatch'):
            try:
                tree_evidence.remember(root, record)
            except (GitHubActionsError, OSError, ValueError, RuntimeError):
                # Exact-source acceptance has already succeeded. A missing
                # optional locator cannot grant reuse or invalidate that proof.
                print('CI24_TREE_LOCATOR_NOT_RECORDED', file=sys.stderr)
        result = {**_public_ci(record), 'verification': outcome,
                'last_observation': record['last_observation'],
                'observation_completed': True, 'qualification_complete': bool(outcome.get('complete')),
                'qualification_status': ('verified' if outcome.get('complete') else
                                         'pending-artifacts' if outcome['status'] == 'WAITING_ARTIFACTS' else 'pending')}
        presentation.observed(record, receipt=result)
        return result



def _observe_ci24(step, *, checks, interval, pending_message):
    """Single bounded observation loop for both PR and manual routes."""
    consecutive_gateway_failures = 0
    for check in range(checks):
        try:
            result = step()
        except receipts.OperationActive:
            if check + 1 >= checks:
                raise
            message = 'CI24 native observer active; waiting to attach, no dispatch'
            delay = interval
        except GitHubGatewayReadUnavailable:
            consecutive_gateway_failures += 1
            if check + 1 >= checks or consecutive_gateway_failures >= 3:
                raise
            message = 'CI24 provider read unavailable; retrying observation only'
            delay = min(120, interval * (2 ** min(check, 3)))
        else:
            consecutive_gateway_failures = 0
            if (result.get('ci_verified') is True or
                    (result.get('state') == 'PASS_CI24_TREE_REUSED' and result.get('tree_verified') is True)):
                return result
            if check + 1 >= checks:
                return result
            message = ('CI24 artifact evidence pending' if result.get('state') == 'WAITING_ARTIFACTS'
                       else pending_message)
            delay = (min(120, interval * (2 ** min(check, 3)))
                     if result.get('state') in ('WAITING_PR_RUN', 'WAITING_ARTIFACTS') else interval)
        if not presentation.message(message):
            print(message, file=sys.stderr, flush=True)
        presentation.wait(delay, sleep=sleep)
    raise AssertionError('CI24 observation budget exhausted without a result')


def ci24_track(root: Path, *, approved: bool, explicit_run_id: int | None = None,
               checks: int = 960, interval: int = 15, auth: str = 'auto',
               pr_number: int | None = None,
               required_ci_session_id: str | None = None) -> dict[str, Any]:
    """One native foreground continuation, with no second dispatch authority."""
    if auth not in ('auto', 'app'):
        raise GitHubActionsError('Unsupported CI24 authentication mode')
    if type(checks) is not int or type(interval) is not int or not 1 <= checks <= 960 or not 1 <= interval <= 120:
        raise GitHubActionsError('CI24 polling bounds refused')
    if explicit_run_id is not None and (type(explicit_run_id) is not int or explicit_run_id<=0):
        raise GitHubActionsError('Invalid explicit CI24 run identity')
    head, branch = _identity(root)
    def scoped(capability: str) -> dict[str, Any]:
        if auth == 'auto':
            return {}
        from .github_app import make_app_client
        slug = resolve_repository('', root)
        return {'client': make_app_client(slug, capability), 'slug': slug}

    if required_ci_session_id is not None and pr_number is None:
        raise GitHubActionsError('CI24 required-CI handoff requires PR observation')
    if pr_number is not None:
        if approved or explicit_run_id is not None:
            raise GitHubActionsError('PR adoption cannot grant dispatch or explicit run selection')
        observation = scoped('checks_evidence')
        def observe_pr():
            if _identity(root) != (head, branch):
                raise GitHubActionsError('CI24 source drift during PR observation')
            handoff = ({'required_ci_session_id': required_ci_session_id}
                       if required_ci_session_id is not None else {})
            record = ci24_adopt_pr(root, pr_number=pr_number, **handoff, **observation)
            result = (ci24_resume(root, explicit_run_id=record['run_id'], pr_number=pr_number, **observation)
                      if record.get('run_id') is not None else record)
            if record.get('run_id') is None:
                presentation.observed(record, receipt=result)
            return result
        return _observe_ci24(observe_pr, checks=checks, interval=interval,
                             pending_message='CI24 PR run or qualification pending')
    slug = resolve_repository('', root)
    selected = _ci24_lookup(root, head, slug=slug, branch=branch,
                            event='workflow_dispatch' if approved else None, run_id=explicit_run_id)
    record = selected.row if selected else None
    if record is None and explicit_run_id is not None and not approved:
        record=ci24_adopt_run(root,run_id=explicit_run_id,**scoped('actions_read'))
    if record is None or record.get('state') == 'PREFLIGHT_REJECTED':
        if not approved or explicit_run_id is not None:
            raise GitHubActionsError('Explicit CI24 dispatch approval required; no run guessed')
        record = ci24_start(root, share_execution=True, **scoped('actions_dispatch'))
    rid = record.get('run_id') or explicit_run_id
    if rid is None:
        selected = _ci24_lookup(root, head, slug=slug, branch=branch, event='workflow_dispatch')
        if selected is None:
            raise GitHubActionsError('No saved CI24 dispatch receipt')
        if selected.row.get('reserved_request_id') is not None:
            # Use the same observer and receipt lock; no dispatch capability.
            observation = scoped('actions_read')
            return _observe_ci24(lambda: ci24_resume(root, **observation), checks=checks, interval=interval,
                                 pending_message='CI24 dispatch reconciliation pending; no redispatch')
        pending = {**_public_ci(selected.row), 'qualification_complete':False,
                   'qualification_status':'pending-explicit-run-id'}
        presentation.observed(record, receipt=pending)
        return pending
    if explicit_run_id is not None and explicit_run_id!=rid:
        raise GitHubActionsError('Explicit CI24 run contradicts saved receipt')
    observation = scoped('checks_evidence' if record.get('event') == 'pull_request' else 'actions_read')
    def observe_run():
        if _identity(root)!=(head,branch):
            raise GitHubActionsError('CI24 source drift during observation')
        return ci24_resume(root,explicit_run_id=rid, **observation)
    return _observe_ci24(observe_run, checks=checks, interval=interval,
                         pending_message='CI24 pending: run '+str(rid))

def _read_hosted_g1_archive(file: Path, *, source: str, tree: str,
                            run_id: int) -> dict[str, Any]:
    """Reject unbound, duplicate, oversized or forged hosted evidence claims.

    Live run/job/artifact metadata is verified independently by the caller.
    The archive's bytes are independently checked by ACTIONS-04 first.
    """
    try:
        with ZipFile(file) as z:
            items = z.infolist()
            if (len(items) != 2 or
                {x.filename for x in items} != {'android_g1_receipt.json', 'android_g1.log'} or
                any(x.file_size > 4*1024*1024 or x.file_size < 1 or
                    ((x.external_attr >> 16) & 0o170000) not in (0, 0o100000)
                    for x in items)):
                raise GitHubActionsError('Hosted G1 artifact inventory/size/mode invalid')
            receipt_raw = z.read('android_g1_receipt.json')
            log = z.read('android_g1.log')
    except (BadZipFile, KeyError, OSError) as exc:
        raise GitHubActionsError('Hosted G1 archive invalid: '+str(exc)) from None
    if len(receipt_raw) > 32768:
        raise GitHubActionsError('Hosted G1 receipt exceeds bound')
    try:
        receipt = json.loads(receipt_raw)
        output = json.loads(log.split(b'\nSTDERR:\n', 1)[0])
    except (ValueError, UnicodeDecodeError) as exc:
        raise GitHubActionsError('Hosted G1 receipt or execution JSON malformed') from None
    if (not isinstance(receipt, dict) or
        receipt.get('schema') != 'devtool.g3r.hosted-g1.v1' or
        receipt.get('source_commit') != source or receipt.get('source_tree') != tree or
        receipt.get('run_id') != run_id or receipt.get('run_attempt') != 1 or
        receipt.get('job') != G3R_REMOTE_JOB or receipt.get('runner_os') != 'Linux' or
        receipt.get('status') != 'PASS' or receipt.get('exit_code') != 0 or
        receipt.get('formal_release_qualified') is not False or
        receipt.get('output_sha256') != hashlib.sha256(log).hexdigest() or
        not isinstance(output, dict) or output.get('gate') != 'ANDROID-G1' or
        output.get('status') != 'passed' or
        output.get('host', {}).get('termux') is not False or
        not output.get('standalone_runtime_sealed') or
        receipt.get('gradle_receipt_id') != output.get('gradle_receipt_id') or
        receipt.get('artifact_sha256') != output.get('artifact_sha256')):
        raise GitHubActionsError('Hosted G1 source/attempt/Gradle proof mismatch')
    return {'source_commit': source, 'source_tree': tree,
            'status': 'PASS', 'run_id': run_id, 'run_attempt': 1,
            'receipt': receipt, 'log': log}


def g3r_remote_start(root: Path, *, client: GitHubActionsClient | None = None,
                     slug: str | None = None) -> dict[str, Any]:
    head, branch = _identity(root)
    with _lock(root, head, 'g3r-remote'):
        path = _state_path(root, head, 'g3r-remote')
        if path.exists() or path.is_symlink():
            raise GitHubActionsError('Existing G3R remote dispatch; resume, NEVER dispatch twice')
        if client is None or slug is None:
            client, slug = _client(root)
        plan = dispatch_workflow(client, slug, G3R_REMOTE_WORKFLOW, branch, {},
                                 execute=False, expected_source_sha=head)
        if (plan.get('pre_dispatch_sha') != head or type(plan.get('workflow_id')) is not int
            or plan.get('workflow_path') != f'.github/workflows/{G3R_REMOTE_WORKFLOW}'):
            raise GitHubActionsError('G3R remote preflight mismatch; no dispatch')
        record = {'schema': 1, 'kind': 'g3r-remote', 'repo_root': str(root.resolve()),
                  'source_sha': head, 'source_tree': _git(root, 'rev-parse', 'HEAD^{tree}'),
                  'branch': branch, 'repository': slug,
                  'workflow_id': plan['workflow_id'], 'workflow': G3R_REMOTE_WORKFLOW,
                  'run_id': None, 'request_id': None, 'state': 'DISPATCH_OUTCOME_UNKNOWN'}
        _save(root, head, 'g3r-remote', record)
        try:
            dispatched = dispatch_workflow(client, slug, G3R_REMOTE_WORKFLOW,
                                           branch, {}, execute=True, expected_source_sha=head)
            if (dispatched.get('pre_dispatch_sha') != head or
                dispatched.get('workflow_id') != record['workflow_id'] or
                dispatched.get('workflow_path') != f'.github/workflows/{G3R_REMOTE_WORKFLOW}'):
                raise GitHubActionsError('G3R dispatch identity changed after POST')
            record.update(state='DISPATCHED_UNOBSERVED',
                          run_id=dispatched.get('run_id'),
                          request_id=dispatched.get('request_id'))
        except GitHubDispatchPreflightError as exc:
            record['state'] = 'PREFLIGHT_REJECTED'
            _save(root, head, 'g3r-remote', record)
            raise GitHubActionsError('G3R pre-dispatch source drift; no POST: '+str(exc)) from None
        except Exception as exc:
            _save(root, head, 'g3r-remote', record)
            raise GitHubActionsError('G3R dispatch outcome uncertain; DO NOT REDISPATCH: '+str(exc)) from None
        _save(root, head, 'g3r-remote', record)
        return {'source_sha': head, 'run_id': record['run_id'],
                'request_id': record['request_id'], 'state': record['state'],
                'remote_verified': False, 'formal_release_qualified': False}


def _g3r_remote_evidence(root: Path, client: GitHubActionsClient,
                         slug: str, record: dict[str, Any], rid: int) -> dict[str, Any]:
    observed = _normalize_run(client.get_run(slug, rid), slug, rid)
    if (observed.get('head_sha') != record['source_sha'] or
        observed.get('head_branch') != record['branch'] or
        observed.get('event') != 'workflow_dispatch' or
        observed.get('workflow_id') != record['workflow_id'] or
        observed.get('run_attempt') != 1):
        raise GitHubActionsError('G3R remote run source/branch/workflow/attempt mismatch')
    if observed.get('status') != 'completed':
        return {'status': 'WAITING_REMOTE', 'complete': False, 'run_id': rid}
    if observed.get('conclusion') != 'success':
        raise GitHubActionsError('G3R remote run did not succeed')
    scoped = _RunScopedClient(client, slug, rid, client.get_run(slug, rid))
    jobs = scoped.run_attempt_jobs(slug, rid, 1)
    hosted = [j for j in jobs if j.get('name') == G3R_REMOTE_JOB]
    if (len(hosted) != 1 or hosted[0].get('status') != 'completed' or
        hosted[0].get('conclusion') != 'success' or
        hosted[0].get('run_attempt') not in (None, 1)):
        raise GitHubActionsError('G3R hosted Gradle job not independently successful')
    matches = [x for x in artifact_list(scoped, slug, rid)['artifacts']
               if x.get('name') == G3R_REMOTE_ARTIFACT]
    if len(matches) != 1 or not re.fullmatch(r'sha256:[a-fA-F0-9]{64}',
                                            str(matches[0].get('digest') or '')):
        raise GitHubActionsError('G3R hosted Gradle artifact missing/ambiguous/unhashed')
    item = matches[0]
    try:
        proven = verify_download(scoped, slug, rid, item['id'], root)
    except GitHubActionsError as exc:
        if 'no registered download' not in str(exc).lower():
            raise
        download_artifact(scoped, slug, rid, item['id'], root)
        proven = verify_download(scoped, slug, rid, item['id'], root)
    if (proven.get('archive_verified') is not True or
        proven.get('sha256') != item['digest'].split(':', 1)[1].lower()):
        raise GitHubActionsError('Hosted G1 archive does not match authenticated digest')
    tree = record['source_tree']
    result = _read_hosted_g1_archive(Path(proven['file']), source=record['source_sha'],
                                     tree=tree, run_id=rid)
    last = _normalize_run(client.get_run(slug, rid), slug, rid)
    _ci24_assert_same_remote_run(observed, last)
    result['artifact_sha256'] = proven['sha256']
    result['file'] = proven['file']
    result['complete'] = True
    return result


def g3r_remote_resume(root: Path, *, explicit_run_id: int | None = None,
                      client: GitHubActionsClient | None = None,
                      slug: str | None = None) -> dict[str, Any]:
    head, _ = _identity(root)
    with _lock(root, head, 'g3r-remote'):
        record = _load(root, head, 'g3r-remote')
        if client is None or slug is None:
            client, slug = _client(root)
        if record['repository'].lower() != slug.lower():
            raise GitHubActionsError('G3R remote repository identity changed')
        rid = record.get('run_id')
        if rid is not None and explicit_run_id is not None and rid != explicit_run_id:
            raise GitHubActionsError('G3R remote run ID contradicts dispatch receipt')
        rid = rid if rid is not None else explicit_run_id
        if type(rid) is not int or rid <= 0:
            raise GitHubActionsError('G3R dispatch uncorrelated; explicit run ID required; no redispatch')
        evidence = _g3r_remote_evidence(root, client, slug, record, rid)
        if evidence.get('complete'):
            old = record.get('artifact_sha256')
            if old is not None and old != evidence['artifact_sha256']:
                raise GitHubActionsError('G3R hosted artifact changed across receipts')
            record.update(state='PASS_HOSTED_G1_VERIFIED', run_id=rid,
                          artifact_sha256=evidence['artifact_sha256'])
        else:
            record.update(state='WAITING_REMOTE', run_id=rid)
        _save(root, head, 'g3r-remote', record)
        return {'source_sha': head, 'run_id': rid, 'state': record['state'],
                'remote_verified': evidence.get('complete') is True,
                'artifact_sha256': record.get('artifact_sha256'),
                'formal_release_qualified': False}


def _g3r_live_evidence(root: Path) -> dict[str, Any]:
    head, _ = _identity(root)
    record = _load(root, head, 'g3r-remote')
    if record.get('state') != 'PASS_HOSTED_G1_VERIFIED':
        raise GitHubActionsError('G3R hosted Gradle gate not yet verified')
    client, slug = _client(root)
    evidence = _g3r_remote_evidence(root, client, slug, record, record['run_id'])
    if not evidence.get('complete') or evidence['artifact_sha256'] != record['artifact_sha256']:
        raise GitHubActionsError('G3R hosted Gradle gate changed since receipt')
    return evidence


def g3r_native(root: Path) -> dict[str, Any]:
    head, _ = _identity(root)
    with _lock(root, head, 'g3r'):
        hosted = _g3r_live_evidence(root)
        archive = generate_native(root, _state_dir(root)/'native', run_tests=True,
                                  native_gates=True, remote_android_g1=hosted)
        result = verify_native(archive, root, require_native=True)
        if (result['source_commit'] != head or result['status'] != 'PASS_CURRENT_SOURCE_AND_NATIVE_LANES'
            or result.get('hosted_g1_run_id') != hosted['run_id'] or
            result.get('hosted_g1_receipt_sha256') != hashlib.sha256(
                (json.dumps(hosted['receipt'], sort_keys=True, indent=2)+'\n').encode()).hexdigest()):
            raise GitHubActionsError('Native 13-lane/hosted-source verification did not pass')
        record = {'schema':1,'kind':'g3r','repo_root':str(root.resolve()), 'source_sha':head,
                  'candidate':str(archive),'status':'PASS_G3R_VERIFIED',
                  'candidate_sha256':hashlib.sha256(archive.read_bytes()).hexdigest(),
                  'receipt':result,'formal_release_qualified':False}
        _save(root, head, 'g3r', record)
        return {'workflow':'G3R','candidate':str(archive),'status':record['status'],
                'source_sha':head, 'required_lanes':13,'formal_release_qualified':False}


def g3r_verify(root: Path, *, candidate: Path | None = None) -> dict[str, Any]:
    head, _ = _identity(root)
    with _lock(root, head, 'g3r'):
        try:
            existing = _load(root, head, 'g3r')
        except GitHubActionsError:
            existing = None
        archive = candidate if candidate is not None else (Path(existing['candidate']) if existing else None)
        if archive is None:
            raise GitHubActionsError('Missing G3R candidate; specify DEVTOOL_G3R_CANDIDATE or run g3r-native')
        result = verify_native(archive, root, require_native=True)
        hosted = _g3r_live_evidence(root)
        if (result['source_commit'] != head or result['status'] != 'PASS_CURRENT_SOURCE_AND_NATIVE_LANES'
            or result.get('hosted_g1_run_id') != hosted['run_id'] or
            result.get('hosted_g1_receipt_sha256') != hashlib.sha256(
                (json.dumps(hosted['receipt'], sort_keys=True, indent=2)+'\n').encode()).hexdigest()):
            raise GitHubActionsError('G3R exact-current-source 13-lane/hosted verification failed')
        record = {'schema':1,'kind':'g3r','repo_root':str(root.resolve()),'source_sha':head,
                  'candidate':str(archive.resolve()),'status':'PASS_G3R_VERIFIED',
                  'candidate_sha256':hashlib.sha256(archive.read_bytes()).hexdigest(),
                  'receipt':result,'formal_release_qualified':False}
        _save(root, head, 'g3r', record)
        return {'workflow':'G3R','status':record['status'], 'candidate':str(archive),
                'source_sha':head,'required_lanes':result['required_lanes'],
                'passed_lanes':result['passed_lanes'], 'formal_release_qualified':False}


def qualify_status(root: Path) -> dict[str, Any]:
    head, _ = _identity(root)
    state = {'schema':1,'workflow':'SOURCE_BOUND_QUALIFICATION','source_sha':head,
             'ci24':'NOT_VERIFIED','g3r':'NOT_VERIFIED', 'g3r_remote':'NOT_VERIFIED',
             'automated_milestone_verified':False,'formal_release_qualified':False,
             'open_real_substrate_obligations':list(G3R_REAL_SUBSTRATE_CARRY)}
    try:
        slug = resolve_repository('', root)
    except GitHubActionsError:
        slug = None
    if slug is not None:
        _, branch = _identity(root)
        try:
            contexts = [entry for entry in _ci24_store(root, head, branch, slug).entries()
                        if entry.slot['branch'] == branch]
            state['ci24_contexts'] = [{**entry.slot, **receipts.binding(entry.row),
                                       'state': entry.row['state'], 'last_recorded_only': True}
                                      for entry in contexts]
            if len(contexts) > 1:
                state['ci24'] = 'AMBIGUOUS_CONTEXTS'
        except (GitHubActionsError, OSError, ValueError):
            state['ci24'] = 'RECEIPT_IDENTITY_REFUSED'
    for kind in ('ci24','g3r','g3r-remote'):
        if kind == 'ci24' and state['ci24'] in ('AMBIGUOUS_CONTEXTS', 'RECEIPT_IDENTITY_REFUSED'):
            continue
        try:
            receipt = _load(root, head, kind)
        except GitHubActionsError:
            continue
        state[kind.replace('-', '_')] = receipt.get('status') if kind == 'g3r' else receipt.get('state')
        state[kind.replace('-', '_')+'_last_recorded_only'] = True
        if kind == 'ci24':
            rid = receipt.get('run_id')
            state['ci24_run_id'] = rid if type(rid) is int and rid > 0 else None
            state['ci24_run_correlated'] = receipt.get('run_correlated') is True
            registration = receipt.get('registration')
            if (isinstance(registration, dict) and registration.get('status') in
                    ('pending', 'provider-unavailable', 'expired', 'adopted') and
                    all(receipts.positive(registration.get(key)) for key in ('started_at', 'deadline_at'))):
                state['ci24_registration'] = {key: registration[key] for key in ('started_at', 'deadline_at', 'status')}
            visibility = (receipt.get('verification') or {}).get('artifact_visibility')
            visibility_keys = ('run_id', 'run_attempt', 'completed_at', 'deadline_at', 'expected_count', 'visible_count', 'missing_count')
            if (isinstance(visibility, dict) and all(type(visibility.get(key)) is int and visibility[key] >= 0
                                                   for key in visibility_keys)):
                state['ci24_artifact_visibility'] = {key: visibility[key] for key in visibility_keys}
            state['ci24_qualification_scope'] = _public_ci(receipt)['qualification_scope']
            state['ci24_tested_source_sha'] = _public_ci(receipt)['tested_source_sha']
            latest = receipt.get('last_observation')
            if isinstance(latest, dict) and re.fullmatch(r'[a-f0-9]{32}', str(latest.get('id') or '')) and latest.get('status') in ('FAILED', 'PENDING', 'VERIFIED'):
                error = latest.get('error_code')
                state['ci24_last_observation'] = {'id': latest['id'], 'status': latest['status'],
                    'error_code': error if isinstance(error, str) and re.fullmatch(r'CI24_[A-Z0-9_]{1,70}', error) else None,
                    'run_id': latest.get('run_id') if type(latest.get('run_id')) is int and latest['run_id'] > 0 else None}
                plan = _public_ci(receipt).get('invalidation')
                if plan is not None:
                    state['ci24_last_observation']['invalidation'] = plan
                recovery = _public_ci(receipt).get('campaign_recovery')
                if recovery is not None:
                    state['ci24_campaign_recovery'] = recovery
                from .source_reuse import INVALIDATION_REASONS
                if latest.get('campaign_recovery_error') in INVALIDATION_REASONS:
                    state['ci24_last_observation']['campaign_recovery_error'] = latest['campaign_recovery_error']
    state['automated_milestone_last_recorded'] = (state['ci24'] == 'PASS_CI24_VERIFIED'
                                                   and state['g3r'] == 'PASS_G3R_VERIFIED')
    return state


def _fs03_strict_in_process(root: Path) -> dict[str, Any]:
    """Execute the same deterministic FS03 auditor used by Devtool's CLI.

    Do not spawn ``python -m devtool`` from inside an active Devtool invoke.
    Native Termux can stall on nested frontend initialization; a process
    timeout used to hide the underlying seal output.  This is NOT a cached
    verdict or a weakened substitute for the canonical audit.
    """
    last_check = monotonic()
    def on_check(identifier: str) -> None:
        nonlocal last_check
        current = monotonic()
        _qualification_progress('fs03.' + identifier, 'complete', current - last_check)
        last_check = current

    try:
        report = final_seal_report(root, on_check=on_check)
    except Exception as exc:
        raise GitHubActionsError(
            f'FS03 final-seal gate failed to execute: {type(exc).__name__}: {exc}'
        ) from None
    if not isinstance(report, dict):
        raise GitHubActionsError('FS03 final-seal returned an invalid report')
    summary = report.get('summary')
    checks = report.get('checks')
    if not isinstance(summary, dict) or not isinstance(checks, list):
        raise GitHubActionsError('FS03 final-seal returned incomplete report/checks')
    if any(not isinstance(item, dict) for item in checks):
        raise GitHubActionsError('FS03 final-seal returned malformed checks')
    ids = [item.get('id') for item in checks]
    failures = [str(item.get('id')) for item in checks if item.get('status') != 'pass']
    valid = (
        report.get('schema_version') == FINAL_SEAL_SCHEMA_VERSION
        and report.get('gate_scope') == 'repository_contracts_only'
        and report.get('repo_root') == str(root.resolve())
        and report.get('formal_release_qualified') is False
        and report.get('status') == 'pass'
        and len(checks) >= len(FS03_REQUIRED_CHECKS)
        and all(isinstance(ident, str) for ident in ids)
        and len(ids) == len(set(ids))
        and FS03_REQUIRED_CHECKS.issubset(set(ids))
        and not failures
        and type(summary.get('checks')) is int
        and summary['checks'] == len(checks)
        and type(summary.get('passed')) is int
        and summary['passed'] == len(checks)
        and type(summary.get('failed')) is int
        and summary['failed'] == 0
        and type(summary.get('compatibility_entries')) is int
        and summary['compatibility_entries'] >= 24
    )
    if not valid:
        details = ','.join(failures[:8]) or 'report identity, check inventory, summary, or scope mismatch'
        raise GitHubActionsError(f'FS03 final-seal gate failed (strict): {details}')
    return {'status': 'PASS', 'checks': len(checks), 'passed': len(checks),
            'failed': 0, 'schema_version': report['schema_version']}


def _qualification_progress(stage: str, event: str, elapsed: float | None = None) -> None:
    # stderr is consumed by Devtool's live command output. This is observability,
    # never proof or a substitute for machine receipts.
    suffix = f' ({elapsed:.3f}s)' if elapsed is not None else ''
    line = f'[QUALIFICATION] {stage}: {event}{suffix}'
    if not presentation.message(line):
        print(line, file=sys.stderr, flush=True)


def qualify_seal(root: Path, *, client: GitHubActionsClient | None = None,
                 slug: str | None = None) -> dict[str, Any]:
    # Every gate still revalidates live evidence. No cached-success shortcut.
    started = monotonic()
    durations: dict[str, float] = {}
    def stage(name: str, operation):
        began = monotonic()
        _qualification_progress(name, 'starting')
        try:
            result = operation()
        except Exception:
            _qualification_progress(name, 'blocked', monotonic() - began)
            raise
        durations[name] = round(monotonic() - began, 3)
        _qualification_progress(name, 'complete', durations[name])
        return result

    ci = stage('ci24', lambda: ci24_resume(root, client=client, slug=slug))
    if not ci.get('ci_verified'):
        raise GitHubActionsError('CI24 is incomplete; automated seal blocked')
    native = stage('g3r', lambda: g3r_verify(root))
    if native['status'] != 'PASS_G3R_VERIFIED':
        raise GitHubActionsError('G3R native verification blocked')
    fs03 = stage('fs03', lambda: _fs03_strict_in_process(root))
    head, _ = _identity(root)
    durations['total'] = round(monotonic() - started, 3)
    return {'schema':1,'workflow':'SOURCE_BOUND_QUALIFICATION','status':'PASS_AUTOMATED_MILESTONE_ONLY',
            'source_sha':head,'ci24_run_id':ci['run_id'], 'ci24_shards':24,
            'g3r_lanes':13,'fs03_final_seal':'PASS', 'fs03_evidence':fs03,
            'stage_durations_seconds':durations, 'automated_milestone_verified':True,
            'formal_release_qualified':False,
            'open_real_substrate_obligations':list(G3R_REAL_SUBSTRATE_CARRY)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('command', choices=('ci24-policy-admit','ci24-start','ci24-resume','ci24-track','g3r-remote-start','g3r-remote-resume', 'g3r-native','g3r-verify','qualify-status','qualify-seal'))
    ap.add_argument('--repo', type=Path, default=_root())
    ap.add_argument('--auth', choices=('auto','app'), default='auto', help='CI24 native operation-scoped authentication')
    ap.add_argument('--run-id', type=int, default=None, help='Explicit CI run identity (never guessed)')
    ap.add_argument('--pr-number', type=int, default=None, help='Adopt automatic exact-head PR CI24 (read only)')
    ap.add_argument('--approve-dispatch',action='store_true')
    ap.add_argument('--share-execution',action='store_true', help='Attach only to an equivalent native CI24 dispatch reservation')
    ap.add_argument('--candidate-run', type=int, action='append', default=[], help='Explicit original CI24 shard evidence run (reviewed ci24-start only)')
    ap.add_argument('--review',type=Path)
    ap.add_argument('--review-sha256')
    ap.add_argument('--approve-policy',action='store_true')
    ap.add_argument('--checks',type=int,default=960)
    ap.add_argument('--interval',type=int,default=15)
    ap.add_argument('--candidate',type=Path,default=None,help='G3R evidence archive')
    args = ap.parse_args(argv)
    if args.share_execution and (args.command != 'ci24-start' or not args.approve_dispatch):
        ap.error('--share-execution requires ci24-start and --approve-dispatch')
    if args.candidate_run and (args.command != 'ci24-start' or not args.approve_dispatch):
        ap.error('--candidate-run requires ci24-start and --approve-dispatch')
    if args.pr_number is not None and args.command not in ('ci24-track', 'ci24-resume'):
        ap.error('--pr-number is valid only for ci24-track and ci24-resume')
    if args.command=='ci24-policy-admit':
        if not args.review or not args.review_sha256 or not args.approve_policy:
            ap.error('independently reviewed --review, --review-sha256 and --approve-policy required')
    elif args.review or args.review_sha256 or args.approve_policy:
        ap.error('policy admission options are valid only for ci24-policy-admit')
    root = args.repo.resolve()
    run_id = args.run_id
    if run_id is None and os.getenv('DEVTOOL_CI24_RUN_ID'):
        try: run_id = int(os.environ['DEVTOOL_CI24_RUN_ID'])
        except ValueError: ap.error('DEVTOOL_CI24_RUN_ID must be an integer')
    candidate = args.candidate or (Path(os.environ['DEVTOOL_G3R_CANDIDATE'])
                                   if os.environ.get('DEVTOOL_G3R_CANDIDATE') else None)
    try:
        kwargs={}
        if args.auth=='app':
            if args.command not in ('ci24-policy-admit','ci24-start','ci24-resume','ci24-track','qualify-status'):
                raise GitHubActionsError('App authentication is admitted here only for CI24')
            if args.command in ('ci24-start','ci24-resume'):
                from .github_app import make_app_client
                slug=resolve_repository('',root)
                capability = 'actions_dispatch' if args.command=='ci24-start' else 'actions_read'
                if args.command == 'ci24-resume':
                    head, _ = _identity(root)
                    selected = _ci24_lookup(root, head, slug=slug, pr_number=args.pr_number, run_id=run_id)
                    if selected is None:
                        raise GitHubActionsError('No saved CI24 receipt for current source/context')
                    if selected.slot['event'] == 'pull_request':
                        capability = 'checks_evidence'
                kwargs={'client':make_app_client(slug,capability),'slug':slug}
        if args.command=='ci24-policy-admit':
            source,_=_identity(root)
            if args.auth=='app':
                from .github_app import make_app_client
                slug=resolve_repository('',root);client=make_app_client(slug,'checks_evidence')
            else:client,slug=_client(root)
            output=receiver.admit(root,source,slug,client,args.review,args.review_sha256,approved=args.approve_policy)
        elif args.command == 'ci24-start': output = ci24_start(root, candidate_runs=args.candidate_run, **({'share_execution': True} if args.share_execution else {}), **kwargs)
        elif args.command == 'ci24-resume': output = ci24_resume(root, explicit_run_id=run_id, pr_number=args.pr_number, **kwargs)
        elif args.command == 'ci24-track':
            from .delivery_rich import terminal_rich_enabled
            if terminal_rich_enabled():
                from .lifecycle_live import ci24_display
                head, _ = _identity(root)
                with ci24_display(repository=resolve_repository('', root), source_sha=head, pr_number=args.pr_number):
                    output = ci24_track(root, approved=args.approve_dispatch, explicit_run_id=run_id,checks=args.checks,interval=args.interval,auth=args.auth,pr_number=args.pr_number)
            else:
                output = ci24_track(root, approved=args.approve_dispatch, explicit_run_id=run_id,checks=args.checks,interval=args.interval,auth=args.auth,pr_number=args.pr_number)
        elif args.command == 'g3r-remote-start': output = g3r_remote_start(root)
        elif args.command == 'g3r-remote-resume': output = g3r_remote_resume(root, explicit_run_id=run_id)
        elif args.command == 'g3r-native': output = g3r_native(root)
        elif args.command == 'g3r-verify': output = g3r_verify(root, candidate=candidate)
        elif args.command == 'qualify-status': output = qualify_status(root)
        else: output = qualify_seal(root)
        print(json.dumps(output, sort_keys=True, indent=2))
        # The observation command succeeded even when the *remote qualification*
        # is pending. Keep ci_verified=false and seal blocked in machine output.
        return 3 if args.command=='ci24-track' and output.get('ci_verified') is not True else 0
    except (GitHubActionsError, OSError, ValueError, RuntimeError) as exc:
        print(f'Qualification workflow blocked: {type(exc).__name__}: {exc}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
