"""QRE38-HF03: dependency-ready campaign selection and guarded native apply.

The workflow scheduler supplies conflict analysis. Native apply retains its
own reservations, validation and recovery authority. A candidate parallel
wave is not permission to run simultaneous native mutations. This serial
entrypoint dispatches one explicitly approved item at a time. A separately
reviewed partitioned wave uses git_campaign_wave and the same native lifecycle.
"""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
from uuid import uuid4

from . import git_campaign_lanes as lanes, milestone_ledger as ledger
from . import milestone_roadmap as roadmap, workflow_scheduler as scheduler
from . import launcher_v4_package as packages
from .native_source_identity import separate
from .native_runtime_preflight import attest_runtime, _git_env
from .single_run import SingleRunLock

PLAN = 'devtool.git-campaign-execution-plan.v1'
INTENT = 'devtool.git-campaign-execution-intent.v1'
INTENT_V2 = 'devtool.git-campaign-execution-intent.v2'
FAILED = 'devtool.git-campaign-execution-rollback.v1'
WAVE = 'devtool.git-campaign-execution-wave-intent.v1'
MAX_RUN_SNAPSHOT = 4096
MODES = ('sequential', 'parallel', 'hybrid')
# Existing common-Git RUN lease, shared by all same-repository campaign
# dispatchers even when their primary worktrees or state roots differ.
DISPATCH_RUN_ID = 'same-repository-campaign-dispatch'


def _pending(cid):
    return lanes.campaign.campaign_root(cid) / 'lane-execution-pending.json'


def _statuses(plan):
    return {item['id']: item['source'] for key in ('ready', 'blocked', 'settled') for item in plan[key]}


def _target(plan, target):
    seen = set()
    while target in plan['superseded']:
        lanes.need(target not in seen, 'Cyclic roadmap supersession')
        seen.add(target)
        target = plan['superseded'][target]
    return target


def _dependency_reasons(definition, local, state, lane):
    reasons = []
    statuses = _statuses(local)
    for edge in definition['dependencies']:
        kind = edge['kind']
        if kind == 'ADVISORY':
            continue
        if edge['target_type'] == 'EXTERNAL' or kind != 'IMPLEMENTATION':
            reasons.append({'code': 'INDEPENDENT_PREREQUISITE_REQUIRED', 'dependency': edge})
            continue
        target = _target(local, edge['target'])
        value = statuses.get(target)
        required = [i for i, inc in enumerate(lane['increments']) if target in inc['milestones']]
        completed = len(lane['generations']) - 1
        source_ready = value == 'SOURCE_COMPLETE' or edge['state'] == 'PARTIAL' and value == 'PARTIAL'
        planned_ready = (not required or (all(i < completed for i in required) if edge['state'] == 'SOURCE_COMPLETE'
                                          else any(i < completed for i in required)))
        if target in local['definitions'] and source_ready and planned_ready:
            continue
        other = sorted(row['id'] for row in state['lanes'] if row['id'] != lane['id'] and target in row['milestones'])
        reasons.append({'code': 'CROSS_LANE_INTEGRATION_REQUIRED' if other else 'SOURCE_PREREQUISITE_NOT_MET',
                        'dependency': edge, 'target': target, 'provider_lanes': other})
    return reasons


def _node(row):
    scope = row['scope']
    return scheduler.WorkflowScheduleNode(
        key=row['id'], target=row['branch'], workflow='campaign', runner='native', action='apply',
        job_scope='', job_target='', job_local_name='', job_key='', depends_on=(), spec_indexes=(), spec_names=(),
        reads=tuple(scope['reads']), writes=tuple(scope['writes']), writes_known=scope['known'], read_only=False,
        resource_class='normal', global_reservations=tuple(scope['resources']),
        scope_reason='unknown lane scope' if not scope['known'] else '')


def plan(campaign_id, *, mode='sequential', max_parallel=2):
    """Observe actual private refs and source-bound dependency state, no mutations."""
    cid = lanes.identifier(campaign_id)
    lanes.need(mode in MODES and type(max_parallel) is int and 1 <= max_parallel <= lanes.MAX_LANES,
               'Invalid execution mode or parallel limit')
    obs = lanes.inspect(cid)
    lanes.need(not obs['pending'] and obs['state'] is not None and obs['refs_match'] and obs['primary_matches'],
               'Campaign refs, primary base or transition require reconciliation')
    lanes.need(lanes._read(_pending(cid), optional=True) is None, 'Pending execution requires native reconciliation')
    state = obs['state']; primary = Path(state['primary']['root'])
    from .git_campaign_integration import require_lane_advance
    require_lane_advance(cid, state)
    lanes.need(lanes._worktree(primary) == state['primary'], 'Primary base or dirty state changed')
    base = ledger.roadmap_plan(primary, commit=state['primary']['source_sha'])
    lanes.need(base['plan_sha256'] == state['roadmap_plan_sha256'] and base['ledger_sha256'] == state['roadmap_sha256'],
               'Campaign roadmap binding changed')
    rows = []
    for lane in state['lanes']:
        tip = lane['generations'][-1]; index = tip['generation']; lid = lane['id']
        root = Path(lane['worktree']['root'])
        row = {'id': lid, 'branch': lane['worktree']['branch'], 'generation': index, 'commit': tip['commit'],
               'tree': tip['tree'], 'scope': lane['scope'], 'increment': None, 'reasons': [], 'status': 'COMPLETE_SOURCE_SEQUENCE'}
        current = next(item for item in obs['lanes'] if item['id'] == lid)
        try:
            work = lanes._worktree(root)
            lanes.need(current['checkout_matches'] and current['head_matches'] and current['tree_matches'] and
                       lanes._binding(work) == lanes._binding(lane['worktree']) and
                       work['source_sha'] == tip['commit'] and work['source_tree'] == tip['tree'], 'Lane source changed')
            lanes._quiet_native(root)
        except (OSError, ValueError, RuntimeError) as exc:
            row.update(status='BLOCKED', reasons=[{'code': 'LANE_SOURCE_OR_NATIVE_STATE_UNPROVEN', 'type': type(exc).__name__}])
            rows.append(row); continue
        if index < len(lane['increments']):
            inc = lane['increments'][index]; row['increment'] = inc
            local = ledger.roadmap_plan(root, commit=tip['commit'])
            # A lane may advance implementation status but must not silently
            # change the approved definition/dependency graph mid-campaign.
            if (local['definitions'] != base['definitions'] or local['aliases'] != base['aliases'] or
                    local['superseded'] != base['superseded']):
                row['reasons'].append({'code': 'ROADMAP_REVIEW_REQUIRED'})
            for mid in inc['milestones']:
                if mid not in local['definitions'] or local['definitions'][mid] != lane['definitions'][mid]:
                    row['reasons'].append({'code': 'MILESTONE_DEFINITION_CHANGED', 'milestone': mid})
                    continue
                row['reasons'].extend(_dependency_reasons(lane['definitions'][mid], local, state, lane))
            row['status'] = 'BLOCKED' if row['reasons'] else 'READY'
            row['priority'] = min((roadmap.PRIORITY[lane['definitions'][mid]['priority']],
                                   lane['definitions'][mid]['owner_order'], mid) for mid in inc['milestones'])
            row['priority'] = list(row['priority'])
        rows.append(row)
    ready = sorted((row for row in rows if row['status'] == 'READY'), key=lambda row: (row['priority'], row['id']))
    nodes = [_node(row) for row in ready]
    waves, notes = scheduler.build_safe_schedule_waves(nodes, parallel_requested=mode != 'sequential', max_parallel_nodes=max_parallel)
    conflicts = [{'left': a.key, 'right': b.key, 'reason': reason} for i, a in enumerate(nodes) for b in nodes[i+1:]
                 if (reason := scheduler.scheduling_conflict(a, b))]
    # Legacy enrolled increments share one tracked ledger write. Partitioned
    # enrollment removes that particular overlap, but advisory scheduling
    # still cannot admit simultaneous mutation without exact package review.
    # This serial planner retains its previous native execution limit.
    native_conflicts = [{'left': left['id'], 'right': right['id'],
                         'code': 'REQUIRED_LEDGER_WRITE_OVERLAP', 'path': ledger.LEDGER}
                        for i, left in enumerate(ready) for right in ready[i+1:] if not base.get('partitioned')]
    return lanes.sealed({'schema': PLAN, 'campaign_id': cid, 'campaign_revision': state['revision'],
        'state_sha256': state['digest'], 'mode': mode, 'max_parallel': max_parallel,
        'lanes': rows, 'candidate_waves': [list(w.nodes) for w in waves], 'conflicts': conflicts,
        'notes': list(notes), 'execution_limit': 1,
        'native_waves': [[row['id']] for row in ready], 'native_conflicts': native_conflicts,
        'parallel_native_admitted': False,
        'execution_reason': ('REQUIRED_LEDGER_WRITE_OVERLAP' if native_conflicts
                             else 'EXACT_PARTITION_WAVE_REVIEW_REQUIRED' if base.get('partitioned')
                             else 'NATIVE_SHARED_RESOURCE_ADMISSION_UNPROVEN'),
        'next_lane': ready[0]['id'] if ready else None,
        'integration_required': any(any(x['code'] == 'CROSS_LANE_INTEGRATION_REQUIRED' for x in row['reasons']) for row in rows),
        'dispatch_authorized': False, 'qualification_verified': False, 'acceptance_verified': False})


def _review_package(state, lane, row, path, digest):
    from .launcher_v4_native import prove_post_tree
    package = packages.load(Path(path), digest)
    manifest, payload = package.native()
    source = manifest['source']; work = lane['worktree']
    lanes.need(package.protocol == packages.PROJECT_SCHEMA and package.entry()['milestone'] == row['increment']['native_milestone'],
               'Not the exact next declarative native increment')
    lanes.need(source['repository'].casefold() == work['repository'].casefold() and source['branch'] == work['branch'] and
               source['source_sha'] == row['commit'] and source['source_tree'] == row['tree'], 'Package source differs from selected lane')
    if lane['scope']['known']:
        lanes.need(all(any(item['path'] == p or item['path'].startswith(p + '/') for p in lane['scope']['writes'])
                       for item in manifest['inventory']), 'Package writes exceed reviewed lane scope')
    root = Path(work['root'])
    prove_post_tree(root, manifest, payload, package.entry()['post_tree'])
    review = ledger.review_package(root, manifest, payload)
    base = ledger.roadmap_plan(Path(state['primary']['root']), commit=state['primary']['source_sha'])
    proposed = review.get('roadmap_plan') if review else None
    if base.get('partitioned'):
        from .milestone_partitions import record_path
        partition_path = record_path(row['increment']['native_milestone'])
        lanes.need(review and review.get('partition_path') == partition_path and
                   any(item['path'] == partition_path and item['action'] == 'add' for item in manifest['inventory']) and
                   not any(item['path'] in (ledger.LEDGER, ledger.IMPROVEMENTS) for item in manifest['inventory']),
                   'Native increment must append its exact partition record without shared ledger writes')
    else:
        lanes.need(any(item['path'] == ledger.LEDGER for item in manifest['inventory']),
                   'Enrolled native increment must include its shared ledger write')
    lanes.need(proposed is not None and all(proposed[key] == base[key] for key in ('definitions', 'aliases', 'superseded')),
               'Package changes the approved roadmap graph; review a new campaign generation')
    return package, manifest


def _intent(cid, state, row, package, *, selected, runtime, runtime_commit, runtime_tree, launcher_sha256, before_runs):
    return lanes.sealed({'schema': INTENT_V2, 'before_runs': sorted(before_runs), 'campaign_id': cid, 'execution_id': uuid4().hex,
        'state_sha256': state['digest'], 'revision': state['revision'], 'lane_id': row['id'],
        'plan_sha256': selected['digest'], 'mode': selected['mode'], 'max_parallel': selected['max_parallel'],
        'generation': row['generation'], 'commit': row['commit'], 'tree': row['tree'],
        'increment_id': row['increment']['id'], 'package_sha256': package.digest,
        'post_tree': package.entry()['post_tree'], 'runtime': str(runtime), 'runtime_commit': runtime_commit,
        'runtime_tree': runtime_tree, 'launcher_sha256': launcher_sha256})


def _validate_intent(cid, intent):
    lanes.verified(intent)
    schema = intent.get('schema')
    lanes.fields(intent, 'schema campaign_id execution_id state_sha256 revision lane_id plan_sha256 mode max_parallel '
                 'generation commit tree increment_id package_sha256 post_tree runtime runtime_commit runtime_tree launcher_sha256 digest'
                 + (' before_runs' if schema == INTENT_V2 else ''))
    if schema == INTENT_V2:
        before = intent['before_runs']
        lanes.need(isinstance(before, list) and len(before) <= MAX_RUN_SNAPSHOT and
                   all(isinstance(x, str) and len(x) == 32 and all(c in '0123456789abcdef' for c in x) for x in before) and
                   before == sorted(set(before)), 'Invalid pre-dispatch native RUN inventory')
    lanes.need(schema in (INTENT, INTENT_V2) and intent['campaign_id'] == cid and intent['mode'] in MODES and
               type(intent['revision']) is int and intent['revision'] >= 0 and
               type(intent['generation']) is int and intent['generation'] >= 0 and
               type(intent['max_parallel']) is int and 1 <= intent['max_parallel'] <= lanes.MAX_LANES and
               all(ledger.SHA.fullmatch(intent[key]) for key in ('state_sha256', 'plan_sha256', 'package_sha256', 'launcher_sha256')) and
               all(ledger.GIT.fullmatch(intent[key]) for key in ('commit', 'tree', 'post_tree', 'runtime_commit', 'runtime_tree')),
               'Invalid execution intent binding')
    for key in ('lane_id', 'increment_id', 'execution_id'):
        lanes.identifier(intent[key])
    return intent


def inspect(campaign_id):
    """Expose pending durable intent without recovering or changing anything."""
    cid = lanes.identifier(campaign_id)
    intent = lanes._read(_pending(cid), optional=True)
    if intent is not None:
        if intent.get('schema') == WAVE:
            from .git_campaign_wave import validate_intent
            validate_intent(cid, intent)
        else:
            _validate_intent(cid, intent)
    return {'campaign_id': cid, 'pending_intent': intent, 'replay_authorized': False,
            'dispatch_authorized': False, 'acceptance_verified': False}


def _finish(cid, intent, path):
    """Only authenticated native apply receipts can close an execution intent."""
    from .launcher_v4_owner_adoption import observe
    _validate_intent(cid, intent)
    state = lanes._state(cid); lane = lanes._lane(state, intent['lane_id']); tip = lane['generations'][-1]
    if state['digest'] == intent['state_sha256']:
        state = lanes.checkpoint(cid, intent['lane_id'], expected_revision=intent['revision'],
            expected_generation=intent['generation'], state_sha256=intent['state_sha256'],
            package_path=path, package_sha256=intent['package_sha256'], approved=True)
        tip = lanes._lane(state, intent['lane_id'])['generations'][-1]
    lanes.need(state['revision'] == intent['revision'] + 1 and state['previous_digest'] == intent['state_sha256'] and
               tip['generation'] == intent['generation'] + 1 and tip['increment_id'] == intent['increment_id'] and
               tip['tree'] == intent['post_tree'] and tip['native']['package_sha256'] == intent['package_sha256'] and
               tip['native']['receipt']['source_commit'] == intent['commit'], 'Execution receipt does not bind pending intent')
    with lanes.campaign_lock(cid):
        lanes.need(lanes._read(_pending(cid)) == intent and lanes._state(cid) == state, 'Execution intent or campaign changed')
        observation = lanes.inspect(cid)
        lanes.need(not observation['pending'] and observation['refs_match'] and observation['primary_matches'],
                   'Campaign ref or primary drift during execution reconciliation')
        target = lanes._lane(state, intent['lane_id'])
        actual = lanes._worktree(Path(target['worktree']['root']))
        lanes.need(lanes._binding(actual) == lanes._binding(target['worktree']) and
                   actual['source_sha'] == tip['commit'] and actual['source_tree'] == tip['tree'],
                   'Checkpointed lane source changed during execution reconciliation')
        package = packages.load(Path(path), intent['package_sha256'])
        lanes.need(observe(Path(actual['root']), package)['receipt'] == tip['native']['receipt'],
                   'Checkpointed native receipt changed during execution reconciliation')
        destination = _pending(cid).with_name('lane-execution-' + intent['digest'] + '.json')
        lanes.need(not destination.exists(), 'Execution intent already archived')
        # Archive the immutable intent; the independently persisted campaign
        # generation is the result authority. No duplicate result journal.
        os.replace(_pending(cid), destination); lanes._sync_dir(destination.parent)
    return {'status': 'NATIVE_INCREMENT_CHECKPOINTED', 'intent_sha256': intent['digest'], 'state': state,
            'replay_authorized': False, 'acceptance_verified': False}



def _failure_path(cid, package_sha256):
    lanes.need(isinstance(package_sha256, str) and ledger.SHA.fullmatch(package_sha256), 'Invalid package digest')
    return _pending(cid).with_name('lane-rollback-' + package_sha256 + '.json')


def _fresh_apply_run(root, before, rows):
    """Accept one fresh failed apply and its bounded successful validation RUN.

    Catalog membership alone is not mutation evidence. Every new record must
    belong to this exact checkout and be terminal; the apply's artifact and
    rollback are verified independently by the native failure observer.
    """
    lanes.need(before <= rows.keys(), 'Fresh native RUN missing or ambiguous')
    fresh = {rid: row for rid, row in rows.items() if rid not in before}
    applies = []
    validations = []
    for rid, row in fresh.items():
        lanes.need(row.get('run_id') == rid and row.get('repo_root') == str(root) and
                   row.get('dispatch_state') == 'terminal', 'Unrelated or nonterminal fresh native RUN')
        if row.get('command_id') == 'apply':
            applies.append(rid)
        elif (row.get('command_id') == 'validate-overlay' and row.get('status') == 'succeeded' and
              type(row.get('exit_code')) is int and row['exit_code'] == 0 and
              row.get('transaction_intents') == []):
            validations.append(rid)
        else:
            lanes.need(False, 'Unrelated or unsuccessful auxiliary native RUN')
    lanes.need(len(applies) == 1 and len(validations) <= 1, 'Fresh native RUN missing or ambiguous')
    return applies[0]


def _finish_rollback(cid, intent, path):
    """Retire only a fresh, independently verified terminal native rollback.

    The result is evidence of failure, never qualification or retry authority.
    A write-ahead rollback record permits recovery of the intent archive step.
    Legacy intents without a pre-dispatch inventory cannot take this route.
    """
    from .launcher_v4_failure import observe_failed_apply
    from .native_interruption import _catalog
    _validate_intent(cid, intent)
    lanes.need(intent['schema'] == INTENT_V2, 'Legacy intent lacks fresh RUN binding; native review required')
    with lanes.campaign_lock(cid):
        state = lanes._state(cid)
        lane = lanes._lane(state, intent['lane_id'])
        tip = lane['generations'][-1]
        primary = Path(state['primary']['root'])
        root = Path(lane['worktree']['root'])
        lanes.need(lanes._read(_pending(cid)) == intent and state['digest'] == intent['state_sha256'] and
                   state['revision'] == intent['revision'] and tip['generation'] == intent['generation'] and
                   tip['commit'] == intent['commit'] and tip['tree'] == intent['tree'],
                   'Rollback intent no longer binds the original campaign generation')
        with SingleRunLock(primary, command='git-campaign-lane-reconcile', run_id=DISPATCH_RUN_ID):
            lanes._quiet_native(root)
            with lanes._native_lock(root):
                observation = lanes.inspect(cid)
                lanes.need(not observation['pending'] and observation['refs_match'] and observation['primary_matches'],
                           'Campaign ref or primary drift during rollback reconciliation')
                actual = lanes._worktree(root)
                lanes.need(lanes._binding(actual) == lanes._binding(lane['worktree']) and
                           actual['source_sha'] == intent['commit'] and actual['source_tree'] == intent['tree'],
                           'Rollback did not restore exact lane preimage')
                package = packages.load(Path(path), intent['package_sha256'])
                manifest, payload = package.native()
                lanes.need(package.protocol == packages.PROJECT_SCHEMA and package.entry()['post_tree'] == intent['post_tree'],
                           'Rollback package differs from original intent')
                before = frozenset(intent['before_runs'])
                current = _catalog(root).runs
                apply_run = _fresh_apply_run(root, before, current)
                failure = observe_failed_apply(root, manifest, payload, before=before, fresh=True)
                lanes.need(failure.get('status') == 'NATIVE_FAILURE_OBSERVED' and
                           failure.get('run_id') == apply_run and failure.get('rollback_current_verified') is True and
                           failure.get('rollback_receipt_recorded') is True and failure.get('retry_authorized') is False and
                           _catalog(root).runs == current, 'Original native rollback not independently verified')
                record = lanes.sealed({'schema': FAILED, 'intent': intent, 'failure': failure,
                                       'state_sha256': state['digest'], 'replay_authorized': False})
                destination = _failure_path(cid, intent['package_sha256'])
                previous = lanes._read(destination, optional=True)
                lanes.need(previous is None or previous == record, 'Conflicting native rollback record')
                if previous is None:
                    lanes._write(destination, record)
                archive = _pending(cid).with_name('lane-execution-' + intent['digest'] + '.json')
                lanes.need(not archive.exists(), 'Execution intent already archived')
                os.replace(_pending(cid), archive)
                lanes._sync_dir(archive.parent)
    return {'status': 'NATIVE_INCREMENT_ROLLED_BACK', 'intent_sha256': intent['digest'],
            'rollback_sha256': record['digest'], 'exit_code': failure['native_exit'],
            'state': state, 'replay_authorized': False, 'acceptance_verified': False}

def dispatch(campaign_id, *, plan_sha256, lane_id, mode, max_parallel, package_path, package_sha256,
             runtime, runtime_commit, runtime_tree, launcher_sha256, approved=False):
    """One guarded native apply, no remote approval, no implicit retry."""
    from .launcher_v4_install import build
    cid = lanes.identifier(campaign_id)
    lanes.need(approved is True, 'Explicit native lane apply approval required')
    with lanes.campaign_lock(cid):
        selected = plan(cid, mode=mode, max_parallel=max_parallel)
        lanes.need(selected['digest'] == plan_sha256 and selected['next_lane'] == lane_id,
                   'Stale plan or lane is not the deterministic next ready increment')
        state = lanes._state(cid); lane = lanes._lane(state, lane_id)
        row = next(x for x in selected['lanes'] if x['id'] == lane_id)
        lanes.need(lanes._read(_failure_path(cid, package_sha256), optional=True) is None,
                   'Previously failed package cannot be replayed; author a reviewed successor')
        package, manifest = _review_package(state, lane, row, package_path, package_sha256)
        root = Path(lane['worktree']['root']); runtime = Path(runtime).absolute()
        lanes.need(all(separate(runtime, Path(x)) for x in [state['primary']['root'], *(y['worktree']['root'] for y in state['lanes'])]),
                   'Runtime overlaps campaign checkout')
        attested = attest_runtime(runtime, manifest['devtool']['runtime_compatibility'], mutation=True)
        lanes.need(attested.commit == runtime_commit and attested.tree == runtime_tree, 'Runtime pin mismatch')
        raw = build(runtime)
        lanes.need(packages.sha(raw) == launcher_sha256, 'Independently pinned launcher build differs')
        primary = Path(state['primary']['root'])
        lanes._quiet_native(primary)
        # This lease belongs to the primary/common Git resource, never the
        # selected native target. The child still acquires its own native lock.
        with SingleRunLock(primary, command='git-campaign-lane-dispatch', run_id=DISPATCH_RUN_ID):
            for sibling in state['lanes']:
                lanes._quiet_native(Path(sibling['worktree']['root']))
            lanes.need(plan(cid, mode=mode, max_parallel=max_parallel) == selected, 'Campaign changed before execution')
            from .launcher_v4_failure import run_snapshot
            before = run_snapshot(root)
            lanes.need(before is not None and len(before) <= MAX_RUN_SNAPSHOT, 'Native RUN inventory unavailable or exceeds bound')
            intent = _intent(cid, state, row, package, selected=selected, runtime=runtime, runtime_commit=runtime_commit,
                             runtime_tree=runtime_tree, launcher_sha256=launcher_sha256, before_runs=before)
            _validate_intent(cid, intent)
            lanes._write(_pending(cid), intent)
            result = _native_apply(raw, root, package_path, package_sha256, runtime, runtime_commit, runtime_tree)
            if result['status'] != 'NATIVE_RESULT_VERIFIED':
                return {**result, 'intent_sha256': intent['digest'], 'replay_authorized': False}
    return _finish(cid, intent, Path(package_path))


def _native_apply(raw, root, package_path, package_sha256, runtime, runtime_commit, runtime_tree):
    # Child owns normal native mutation/validation, cancellation, transcript
    # and reservations. Do not retry or kill on a campaign scheduling timeout.
    with tempfile.TemporaryDirectory(prefix='devtool-lane-dispatch-') as temp:
        exe = Path(temp) / 'launcher.pyz'; exe.write_bytes(raw)
        argv = [sys.executable, '-I', '-B', str(exe), 'apply', '--package', str(Path(package_path).absolute()),
                '--sha256', package_sha256, '--repo', str(root), '--runtime', str(runtime),
                '--runtime-commit', runtime_commit, '--runtime-tree', runtime_tree, '--json', '--approve-apply']
        with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
            result = subprocess.run(argv, env=_git_env(), stdout=stdout, stderr=stderr, check=False)
            stdout.seek(0)
            raw_reply = stdout.read(packages.MAX_JSON + 1)
        if result.returncode != 0:
            return {'status': 'NATIVE_RECONCILIATION_REQUIRED', 'exit_code': result.returncode}
        try:
            reply = packages.strict_json(raw_reply)
        except (ValueError, RuntimeError):
            return {'status': 'NATIVE_RECONCILIATION_REQUIRED', 'exit_code': 0}
        lanes.need(reply.get('native_result_verified') is True and reply.get('exit_code') == 0,
                   'Native result unavailable; reconcile execution intent')
        return {'status': 'NATIVE_RESULT_VERIFIED', 'exit_code': 0}


def reconcile(campaign_id, *, intent_sha256, package_path, approved=False):
    """Observe a completed apply, or fail closed; never re-execute native work."""
    cid = lanes.identifier(campaign_id)
    lanes.need(approved is True, 'Explicit lane execution reconciliation approval required')
    intent = lanes._read(_pending(cid))
    lanes.need(intent.get('schema') != WAVE, 'Use the original wave reconciliation route')
    _validate_intent(cid, intent)
    lanes.need(intent['digest'] == intent_sha256,
               'Execution intent binding mismatch')
    packages.load(Path(package_path), intent['package_sha256'])
    state = lanes._state(cid)
    lane = lanes._lane(state, intent['lane_id'])
    actual = lanes._worktree(Path(lane['worktree']['root']))
    if state['digest'] == intent['state_sha256'] and actual['source_sha'] == intent['commit']:
        return _finish_rollback(cid, intent, Path(package_path))
    return _finish(cid, intent, Path(package_path))
