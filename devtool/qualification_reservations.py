"""QRE14 shared execution locators; never qualification or dispatch authority.

The CI24 slot remains the only dispatch reservation. Release preparation uses
an output-scoped host lock and independently revalidates the signing and build
proofs before attaching to a prior output. No cross-host lease is inferred.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import replace
import re
from importlib.resources import files
from pathlib import Path
import os
import stat
from time import monotonic, sleep

from . import ci24_receipts as receipts
from . import host_file_lock as locks
from .actions_dispatch import _inputs_digest, dispatch_resume_decision
from .actions_runs import _read_dispatch_receipt
from .github_actions import GitHubActionsError
from .xdg import state_roots

SCHEMA = 'devtool.qualification-execution-reservation.v1'
WAIT_SECONDS = 30


def manual_identity(store, provider, plan, inputs):
    """A compatibility key includes the exact reviewed route and inputs."""
    if not receipts.positive(plan.get('repository_id')):
        return None  # historical incomplete provider identity is not shareable
    package = files('devtool')
    native = {name: receipts.digest(package.joinpath(name).read_bytes()) for name in (
        'qualification_reservations.py', 'qualification_workflows.py', 'ci24_receipts.py',
        'ci24_profiles.py', 'ci24_receiver.py', 'ci24_shard_reuse.py', 'source_reuse.py',
        'actions_dispatch.py', 'actions_runs.py', 'actions_artifacts.py', 'github_actions.py',
        'host_file_lock.py', 'xdg.py', 'native_source_identity.py', 'native_ci_observation.py')}
    reviewed = provider.binding() if hasattr(provider, 'binding') else None
    return {'schema': SCHEMA, 'repository': store.slug,
            'repository_id': plan['repository_id'], 'source_sha': store.head,
            'source_tree': store.tree, 'branch': store.branch,
            'workflow': plan['workflow_path'], 'workflow_id': plan['workflow_id'],
            'event': 'workflow_dispatch', 'provider': provider.id,
            'provider_sha256': receipts.digest(receipts.canonical({'pins': dict(provider.pins), 'reviewed': reviewed})),
            'native_sha256': receipts.digest(receipts.canonical(native)),
            'inputs_sha256': _inputs_digest(inputs)}


def bound_journal(request, identity):
    path, journal = _read_dispatch_receipt(request)
    receipts.require(receipts.read(path)[1] == journal
                     and journal.get('repository_id') == identity['repository_id']
                     and str(journal.get('repository', '')).casefold() == identity['repository']
                     and journal.get('workflow_id') == identity['workflow_id']
                     and journal.get('workflow_path') == identity['workflow']
                     and journal.get('pre_dispatch_sha') == identity['source_sha']
                     and journal.get('ref') == identity['branch']
                     and journal.get('inputs_sha256') == identity['inputs_sha256'],
                     'CI24 dispatch journal does not bind the shared execution')
    return path, journal


def recover_manual(entry, store, provider, client, slug, *, verify_run=None):
    """Only recover a pre-reserved, journal-correlated request. No POST.

    The caller holds the native slot lock and persists the returned binding.
    Missing and uncertain responses remain pending; no candidate enumeration.
    """
    row = entry.row
    request = row.get('reserved_request_id')
    if request is None or row.get('run_id') is not None:
        return None
    receipts.require(entry.canonical and row.get('event') == 'workflow_dispatch'
                     and row.get('state') in ('DISPATCH_OUTCOME_UNKNOWN', 'DISPATCHED_UNOBSERVED')
                     and isinstance(request, str) and re.fullmatch(r'[a-f0-9]{32}', request)
                     and row.get('request_id') == request,
                     'CI24 interrupted reservation identity differs')
    candidates = row.get('candidate_runs', [])
    receipts.require(isinstance(candidates, list) and len(candidates) <= 24
                     and all(receipts.positive(n) for n in candidates)
                     and len(set(candidates)) == len(candidates), 'Invalid CI24 reserved candidate roster')
    inputs = {'devtool_candidate_runs': ','.join(map(str, candidates))} if candidates else {}
    identity = manual_identity(store, provider, {
        'repository_id': row.get('repository_id'), 'workflow_id': row['workflow_id'],
        'workflow_path': '.github/workflows/' + row['workflow']}, inputs)
    receipts.require(identity is not None and row.get('execution_reservation') == identity,
                     'CI24 interrupted execution compatibility changed; explicit review required')
    decision = dispatch_resume_decision(request)
    if decision['decision'] == 'NO_MATCH':
        return {'state': 'PENDING_RECONCILIATION', 'journal_state': None, 'run_id': None}
    _, journal = bound_journal(request, identity)
    receipts.require(decision['journal_state'] == journal.get('state'), 'CI24 dispatch journal changed during recovery')
    if decision['decision'] != 'EXISTING_CORRELATED':
        return {'state': 'PENDING_RECONCILIATION', 'journal_state': decision['journal_state'], 'run_id': None}
    rid = decision['run_id']
    receipts.require(receipts.positive(rid) and journal.get('run_id') == rid,
                     'CI24 dispatch response changed during recovery')
    correlated = replace(entry, row={**row, 'run_id': rid, 'run_correlated': True})
    attached = attach_manual(correlated, identity, client, slug, verify_run=verify_run)
    # Re-read the exact journal after the remote observation.
    receipts.require(bound_journal(request, identity)[1] == journal,
                     'CI24 dispatch journal changed during recovery')
    return {**attached, 'state': 'RECOVERED_CORRELATED', 'journal_state': 'accepted-correlated'}


def attach_manual(entry, identity, client, slug, *, verify_run=None):
    """Correlate the exact saved native slot and dispatch journal to a live run.

    An uncertain or uncorrelated dispatch remains unresolved. Never guess a
    run from a list, replace a receipt, or return qualification from a locator.
    """
    row = entry.row
    receipts.require(entry.canonical and identity is not None
                     and row.get('execution_reservation') == identity,
                     'Existing CI24 reservation is not proven equivalent; inspect, NEVER dispatch twice')
    rid, request = row.get('run_id'), row.get('request_id')
    if rid is None:
        if verify_run is not None:
            verify_run(None)
        return {'state': 'PENDING_RECONCILIATION', 'run_id': None,
                'run_attempt': None, 'request_id': request,
                'qualification_conferred': False}
    receipts.require(receipts.positive(rid) and row.get('run_correlated') is True
                     and isinstance(request, str), 'CI24 attachment requires correlated native dispatch')
    _, journal = bound_journal(request, identity)
    receipts.require(journal.get('state') == 'accepted-correlated' and journal.get('run_id') == rid,
                     'CI24 dispatch journal does not bind the shared execution')
    run = client.get_run(slug, rid)
    repository, head_repository = run.get('repository'), run.get('head_repository')
    def same_repo(repo):
        return (isinstance(repo, dict) and receipts.positive(repo.get('id')) and repo['id'] == identity['repository_id']
                and str(repo.get('full_name', '')).casefold() == identity['repository'])
    attempt = run.get('run_attempt')
    receipts.require(same_repo(repository) and same_repo(head_repository)
                     and receipts.positive(run.get('id')) and run['id'] == rid and receipts.positive(attempt)
                     and receipts.binding(row)['run_attempt'] in (None, attempt)
                     and receipts.positive(run.get('workflow_id')) and run['workflow_id'] == identity['workflow_id']
                     and run.get('path') == identity['workflow']
                     and run.get('event') == identity['event']
                     and run.get('head_sha') == identity['source_sha']
                     and run.get('head_branch') == identity['branch'],
                     'CI24 shared run identity drift; no attachment')
    # Non-generic historical CI24 profiles require original attempt one.
    receipts.require(attempt == 1 or row.get('run_attempt') == attempt,
                     'CI24 shared run attempt requires independently bound evidence')
    receipts.require(run.get('status') in ('queued', 'in_progress', 'requested', 'waiting', 'pending', 'completed')
                     and (run.get('status') == 'completed' or run.get('conclusion') is None),
                     'CI24 shared run status is not observable')
    if verify_run is not None:
        verify_run(run)
    return {'state': 'ATTACHED', 'run_id': rid, 'run_attempt': attempt,
            'execution_disposition': 'REVERIFY_REQUIRED' if run['status'] == 'completed' else 'RUNNING_SHARED',
            'request_id': request, 'remote_status': run['status'],
            'remote_conclusion': run.get('conclusion'), 'qualification_conferred': False}


@contextmanager
def output_lock(destination):
    """Serialize native merge/release preparation publication, not remote mutation.

    The lock inode is never unlinked; process death releases the kernel lock.
    An incomplete destination is deliberately not repaired by QRE14.
    """
    destination = Path(destination)
    receipts.require(destination.is_absolute() and destination.parent.is_dir()
                     and destination.parent.resolve() == destination.parent,
                     'Unsafe qualification preparation destination')
    key = receipts.digest(str(destination).encode())
    deadline = monotonic() + WAIT_SECONDS
    with ExitStack() as stack:
        for base in sorted(state_roots(), key=str):
            receipts.require(not base.is_symlink(), 'Unsafe qualification state root')
            folder = base / 'qualification-execution-v1'
            receipts.directory(folder, create=True)
            path = folder / (key + '.lock')
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NONBLOCK | getattr(os, 'O_NOFOLLOW', 0), 0o600)
            stack.callback(os.close, fd)
            info, current = os.fstat(fd), path.lstat()
            receipts.require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                             and info.st_nlink == 1 and not info.st_mode & 0o077
                             and (info.st_dev, info.st_ino) == (current.st_dev, current.st_ino),
                             'Unsafe qualification preparation lock')
            while True:
                try:
                    locks.flock(fd, locks.LOCK_EX | locks.LOCK_NB)
                    break
                except BlockingIOError as exc:
                    if monotonic() >= deadline:
                        raise GitHubActionsError('Equivalent qualification preparation active; observe later') from exc
                    sleep(min(0.05, max(0, deadline - monotonic())))
        yield
