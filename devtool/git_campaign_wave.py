"""Reviewed two-lane native wave over the existing campaign/launcher lifecycle.

One durable wave intent owns the existing common Git dispatch lease. Children
use their normal native transactions. A child exit or scheduling receipt is not
qualification; each actual apply or rollback is independently reconciled.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
import os

from . import git_campaign_execution as execution, git_campaign_lanes as lanes
from . import launcher_v4_package as packages, milestone_ledger as ledger
from . import milestone_partitions as partitions, workflow_scheduler as scheduler
from .native_runtime_preflight import attest_runtime
from .native_source_identity import separate
from .single_run import SingleRunLock

SPEC = 'devtool.git-campaign-execution-wave-spec.v1'
PLAN = 'devtool.git-campaign-execution-wave-plan.v1'


def _spec(value):
    lanes.fields(value, 'schema mode packages runtime runtime_commit runtime_tree launcher_sha256')
    lanes.need(value['schema'] == SPEC and value['mode'] in ('parallel', 'hybrid'), 'Invalid native wave specification')
    lanes.need(isinstance(value['packages'], list) and len(value['packages']) == 2, 'Exactly two native wave packages required')
    for key in ('runtime_commit', 'runtime_tree'):
        lanes.need(isinstance(value[key], str) and ledger.GIT.fullmatch(value[key]), 'Invalid native wave runtime identity')
    lanes.need(isinstance(value['launcher_sha256'], str) and ledger.SHA.fullmatch(value['launcher_sha256']), 'Invalid wave launcher pin')
    runtime = lanes._path_safe(Path(value['runtime']).absolute())
    lanes.need(str(runtime) == value['runtime'], 'Exact absolute runtime path required')
    for item in value['packages']:
        lanes.fields(item, 'lane_id package_path package_sha256')
        lanes.identifier(item['lane_id'])
        path = lanes._path_safe(Path(item['package_path']).absolute())
        lanes.need(str(path) == item['package_path'] and isinstance(item['package_sha256'], str)
                   and ledger.SHA.fullmatch(item['package_sha256']), 'Invalid exact wave package binding')
    for key in ('lane_id', 'package_path', 'package_sha256'):
        lanes.need(len({item[key] for item in value['packages']}) == 2, 'Duplicate native wave package or lane')
    return value


def _review(cid, value):
    from .launcher_v4_install import build
    spec = _spec(value)
    selected = execution.plan(cid, mode=spec['mode'], max_parallel=2)
    state = lanes._state(cid)
    primary = Path(state['primary']['root'])
    base = state['primary']['source_sha']
    roadmap = ledger.roadmap_plan(primary, commit=base)
    lanes.need(roadmap.get('partitioned') is True, 'Reviewed partition enrollment required for simultaneous native execution')
    ids = [item['lane_id'] for item in spec['packages']]
    lanes.need(selected['candidate_waves'] and selected['candidate_waves'][0] == ids,
               'Wave must match the first complete dependency-ready independent pair')
    rows = [next(row for row in selected['lanes'] if row['id'] == lid) for lid in ids]
    lanes.need(all(row['status'] == 'READY' and row['scope']['known'] and row['commit'] == base for row in rows),
               'Initial native wave requires known scopes on the same integrated base')
    lanes.need(not scheduler.scheduling_conflict(*(execution._node(row) for row in rows)), 'Native wave has overlapping declared scope')
    runtime = Path(spec['runtime'])
    lanes.need(all(separate(runtime, Path(root)) for root in [state['primary']['root'],
                  *(lane['worktree']['root'] for lane in state['lanes'])]), 'Runtime overlaps campaign checkout')
    anchor = ledger.git_file(primary, base, ledger.LEDGER)
    view = partitions.view(primary, anchor, partitions.tree_files(primary, base),
                           lambda path: ledger.git_file(primary, base, path), ancestor=base)
    jobs = []; descriptions = []; effects = set()
    for row, item in zip(rows, spec['packages'], strict=True):
        lane = lanes._lane(state, row['id'])
        lanes.need(lanes._read(execution._failure_path(cid, item['package_sha256']), optional=True) is None,
                   'Previously failed native wave package cannot be replayed')
        package, manifest = execution._review_package(state, lane, row, item['package_path'], item['package_sha256'])
        attested = attest_runtime(runtime, manifest['devtool']['runtime_compatibility'], mutation=True)
        lanes.need(attested.commit == spec['runtime_commit'] and attested.tree == spec['runtime_tree'], 'Wave runtime pin mismatch')
        _, payload = package.native()
        path = partitions.record_path(row['increment']['native_milestone'])
        record = ledger.decode(payload[path])['record']
        changes = {(section, key.casefold()) for section, key, _, _ in partitions._delta(view['effective'], record)}
        lanes.need(not effects.intersection(changes), 'Wave has conflicting semantic ledger writes')
        effects.update(changes)
        writes = sorted(entry['path'] for entry in manifest['inventory'])
        descriptions.append({'lane_id': row['id'], 'package_sha256': package.digest, 'post_tree': package.entry()['post_tree'],
                             'partition_path': path, 'actual_writes': writes,
                             'ledger_effects': [list(x) for x in sorted(changes)]})
        jobs.append((row, item, package, Path(lane['worktree']['root'])))
    from .reservations import reservation_conflicting_paths
    lanes.need(reservation_conflicting_paths(descriptions[0]['actual_writes'], descriptions[1]['actual_writes']) is None,
               'Native wave actual write overlap')
    raw = build(runtime)
    lanes.need(packages.sha(raw) == spec['launcher_sha256'], 'Wave launcher build differs from reviewed pin')
    plan = lanes.sealed({'schema': PLAN, 'campaign_id': cid, 'state_sha256': state['digest'],
                        'execution_plan_sha256': selected['digest'], 'spec': spec, 'jobs': descriptions,
                        'native_wave_reviewed': True, 'dispatch_authorized': False,
                        'qualification_verified': False, 'acceptance_verified': False})
    return plan, state, selected, raw, jobs


def plan(campaign_id, *, spec):
    return _review(lanes.identifier(campaign_id), spec)[0]


def validate_intent(cid, wave):
    lanes.verified(wave)
    lanes.fields(wave, 'schema campaign_id plan initial intents digest')
    lanes.need(wave['schema'] == execution.WAVE and wave['campaign_id'] == cid, 'Invalid wave intent')
    initial = lanes._validate_state(cid, wave['initial'])
    proposal = lanes.verified(wave['plan'])
    lanes.fields(proposal, 'schema campaign_id state_sha256 execution_plan_sha256 spec jobs native_wave_reviewed dispatch_authorized qualification_verified acceptance_verified digest')
    spec = _spec(proposal['spec'])
    lanes.need(proposal['schema'] == PLAN and proposal['campaign_id'] == cid and
               proposal['state_sha256'] == initial['digest'] and proposal['native_wave_reviewed'] is True and
               all(proposal[key] is False for key in ('dispatch_authorized', 'qualification_verified', 'acceptance_verified')),
               'Wave plan binding differs')
    lanes.need(isinstance(wave['intents'], list) and len(wave['intents']) == len(proposal['jobs']) == 2, 'Invalid wave intent roster')
    for intent, item, job in zip(wave['intents'], spec['packages'], proposal['jobs'], strict=True):
        execution._validate_intent(cid, intent)
        lane = lanes._lane(initial, item['lane_id']); tip = lane['generations'][-1]
        lanes.need(intent['schema'] == execution.INTENT_V2 and intent['lane_id'] == job['lane_id'] == item['lane_id'] and
                   intent['state_sha256'] == initial['digest'] and intent['revision'] == initial['revision'] and
                   intent['plan_sha256'] == proposal['execution_plan_sha256'] and
                   intent['mode'] == spec['mode'] and intent['max_parallel'] == 2 and
                   intent['package_sha256'] == item['package_sha256'] == job['package_sha256'] and
                   intent['post_tree'] == job['post_tree'] and intent['generation'] == tip['generation'] and
                   intent['commit'] == tip['commit'] and intent['tree'] == tip['tree'] and
                   intent['increment_id'] == lane['increments'][tip['generation']]['id'] and
                   all(intent[key] == spec[key] for key in ('runtime', 'runtime_commit', 'runtime_tree', 'launcher_sha256')),
                   'Wave member intent differs from original source and package')
    return wave


def _check_generation(gen, intent):
    lanes.need(gen['generation'] == intent['generation'] + 1 and gen['increment_id'] == intent['increment_id'] and
               gen['tree'] == intent['post_tree'] and gen['native']['package_sha256'] == intent['package_sha256'] and
               gen['native']['receipt']['source_commit'] == intent['commit'], 'Wave checkpoint does not bind original intent')


def _state_progress(cid, wave):
    state = lanes._state(cid)
    initial = wave['initial']; projection = deepcopy(state)
    intents = {item['lane_id']: item for item in wave['intents']}
    advanced = []
    for current, prior in zip(projection['lanes'], initial['lanes'], strict=True):
        extra = len(current['generations']) - len(prior['generations'])
        lanes.need(extra in (0, 1), 'Unexpected wave generation change')
        if extra:
            lanes.need(current['id'] in intents, 'Unrelated lane advanced during wave')
            _check_generation(current['generations'].pop(), intents[current['id']])
            advanced.append(current['id'])
    lanes.need(state['revision'] == initial['revision'] + len(advanced), 'Wave campaign revision differs')
    projection.update(revision=initial['revision'], previous_digest=initial['previous_digest'], digest=initial['digest'])
    lanes.need(projection == initial, 'Wave original campaign history changed')
    observation = lanes.inspect(cid)
    lanes.need(not observation['pending'] and observation['refs_match'] and observation['primary_matches'],
               'Wave lane transition requires original journal reconciliation')
    from .git_campaign_integration import require_lane_advance
    require_lane_advance(cid, state)
    return state, advanced


def _rollback(cid, state, intent, path):
    from .launcher_v4_failure import observe_failed_apply
    from .native_interruption import _catalog
    lane = lanes._lane(state, intent['lane_id']); root = Path(lane['worktree']['root'])
    primary = Path(state['primary']['root'])
    with SingleRunLock(primary, command='git-campaign-wave-reconcile', run_id=execution.DISPATCH_RUN_ID):
        lanes._quiet_native(root)
        with lanes._native_lock(root):
            actual = lanes._worktree(root)
            lanes.need(lanes._binding(actual) == lanes._binding(lane['worktree']) and
                       actual['source_sha'] == intent['commit'] and actual['source_tree'] == intent['tree'],
                       'Wave rollback did not restore exact preimage')
            package = packages.load(path, intent['package_sha256'])
            manifest, payload = package.native()
            lanes.need(package.protocol == packages.PROJECT_SCHEMA and package.entry()['post_tree'] == intent['post_tree'],
                       'Wave rollback package differs')
            before = frozenset(intent['before_runs']); current = _catalog(root).runs
            apply_run = execution._fresh_apply_run(root, before, current)
            failure = observe_failed_apply(root, manifest, payload, before=before, fresh=True)
            lanes.need(failure.get('status') == 'NATIVE_FAILURE_OBSERVED' and failure.get('run_id') == apply_run and
                       failure.get('rollback_current_verified') is True and failure.get('rollback_receipt_recorded') is True and
                       failure.get('retry_authorized') is False and _catalog(root).runs == current,
                       'Wave native rollback not independently verified')
            record = lanes.sealed({'schema': execution.FAILED, 'intent': intent, 'failure': failure,
                                   'state_sha256': intent['state_sha256'], 'replay_authorized': False})
            destination = execution._failure_path(cid, intent['package_sha256'])
            previous = lanes._read(destination, optional=True)
            lanes.need(previous is None or previous == record, 'Conflicting wave rollback record')
            if previous is None:
                lanes._write(destination, record)
            return record


def reconcile(campaign_id, *, intent_sha256, approved=False):
    """Observe each original child independently; never run a launcher here."""
    from .launcher_v4_owner_adoption import observe
    cid = lanes.identifier(campaign_id)
    lanes.need(approved is True, 'Explicit native wave reconciliation approval required')
    with lanes.campaign_lock(cid):
        wave = validate_intent(cid, lanes._read(execution._pending(cid)))
        lanes.need(wave['digest'] == intent_sha256, 'Wave intent digest differs')
        outcomes = []
        for intent, item in zip(wave['intents'], wave['plan']['spec']['packages'], strict=True):
            state, advanced = _state_progress(cid, wave)
            lid = intent['lane_id']; lane = lanes._lane(state, lid); root = Path(lane['worktree']['root'])
            try:
                path = Path(item['package_path']); package = packages.load(path, intent['package_sha256'])
                actual = lanes._worktree(root)
                lanes.need(lanes._binding(actual) == lanes._binding(lane['worktree']), 'Wave checkout identity changed')
                if lid in advanced:
                    tip = lane['generations'][-1]
                    lanes.need(actual['source_sha'] == tip['commit'] and actual['source_tree'] == tip['tree'] and
                               observe(root, package)['receipt'] == tip['native']['receipt'], 'Checkpointed wave receipt changed')
                elif actual['source_sha'] == intent['commit']:
                    failed = _rollback(cid, state, intent, path)
                    outcomes.append({'lane_id': lid, 'status': 'ROLLED_BACK', 'rollback_sha256': failed['digest']})
                    continue
                else:
                    lanes.need(actual['source_tree'] == intent['post_tree'], 'Wave native postimage differs')
                    state = lanes._checkpoint_locked(cid, lid, expected_revision=state['revision'],
                        expected_generation=intent['generation'], state_sha256=state['digest'],
                        package_path=path, package_sha256=intent['package_sha256'])
                    tip = lanes._lane(state, lid)['generations'][-1]
                    _check_generation(tip, intent)
                outcomes.append({'lane_id': lid, 'status': 'CHECKPOINTED', 'commit': tip['commit'], 'tree': tip['tree']})
            except (OSError, RuntimeError, ValueError) as exc:
                # A refusal leaves the original wave pending. It is not a
                # successful rollback or permission to replay the child.
                outcomes.append({'lane_id': lid, 'status': 'RECONCILIATION_REQUIRED', 'error_type': type(exc).__name__})
                if lanes._pending(cid).exists():
                    break
        state, _ = _state_progress(cid, wave)
        terminal = len(outcomes) == 2 and all(row['status'] in ('CHECKPOINTED', 'ROLLED_BACK') for row in outcomes)
        status = 'NATIVE_WAVE_RECONCILIATION_REQUIRED'
        if terminal:
            archive = execution._pending(cid).with_name('lane-execution-wave-' + wave['digest'] + '.json')
            lanes.need(not archive.exists() and lanes._read(execution._pending(cid)) == wave, 'Wave intent archive conflict')
            os.replace(execution._pending(cid), archive); lanes._sync_dir(archive.parent)
            completed = sum(row['status'] == 'CHECKPOINTED' for row in outcomes)
            status = ('NATIVE_WAVE_CHECKPOINTED' if completed == 2 else
                      'NATIVE_WAVE_PARTIAL_ROLLBACK' if completed else 'NATIVE_WAVE_ROLLED_BACK')
        return {'status': status, 'intent_sha256': wave['digest'], 'outcomes': outcomes,
                'state': state, 'exit_code': 0 if status == 'NATIVE_WAVE_CHECKPOINTED' else 2,
                'replay_authorized': False, 'acceptance_verified': False}


def dispatch(campaign_id, *, spec, plan_sha256, approved=False):
    """Dispatch exactly the reviewed two-package wave with normal child locks."""
    from .launcher_v4_failure import run_snapshot
    cid = lanes.identifier(campaign_id)
    lanes.need(approved is True, 'Explicit native wave apply approval required')
    with lanes.campaign_lock(cid):
        proposal, state, selected, raw, jobs = _review(cid, spec)
        lanes.need(proposal['digest'] == plan_sha256, 'Stale or unreviewed native wave plan')
        primary = Path(state['primary']['root']); lanes._quiet_native(primary)
        with SingleRunLock(primary, command='git-campaign-wave-dispatch', run_id=execution.DISPATCH_RUN_ID):
            for lane in state['lanes']:
                lanes._quiet_native(Path(lane['worktree']['root']))
            lanes.need(execution.plan(cid, mode=spec['mode'], max_parallel=2) == selected,
                       'Native wave changed before dispatch')
            intents = []
            for row, item, package, root in jobs:
                before = run_snapshot(root)
                lanes.need(before is not None and len(before) <= execution.MAX_RUN_SNAPSHOT,
                           'Native wave RUN inventory unavailable or exceeds bound')
                intents.append(execution._intent(cid, state, row, package, selected=selected,
                    runtime=spec['runtime'], runtime_commit=spec['runtime_commit'], runtime_tree=spec['runtime_tree'],
                    launcher_sha256=spec['launcher_sha256'], before_runs=before))
            wave = lanes.sealed({'schema': execution.WAVE, 'campaign_id': cid, 'plan': proposal,
                                 'initial': state, 'intents': intents})
            validate_intent(cid, wave)
            lanes.need(not execution._pending(cid).exists(), 'Original native intent pending')
            lanes._write(execution._pending(cid), wave)
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(execution._native_apply, raw, root, item['package_path'], item['package_sha256'],
                    Path(spec['runtime']), spec['runtime_commit'], spec['runtime_tree']) for _, item, _, root in jobs]
                # Return codes are not receipts; even exceptions leave the
                # original durable intent in place for independent observation.
                for future in futures:
                    try:
                        future.result()
                    except (OSError, RuntimeError, ValueError):
                        pass
    return reconcile(cid, intent_sha256=wave['digest'], approved=True)
