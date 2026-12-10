"""Opt-in native merge continuation; the existing merge lane owns all writes.

A newly observed plan is not approval. Only a separately supplied exact plan
hash can authorize the guarded merge. Uncertain intents are read back, never
replayed. A successful PR merge is distinct from post-merge CI and release.
"""
from __future__ import annotations

from . import delivery_pr_merge as lane
from .launcher_v4_package import require
from .native_interfaces import bound_session
from .native_lifecycle_events import active_observation, boundary


def selected(args):
    return bool(getattr(args, 'merge_after_ci', False))


def _approved(args):
    return (getattr(args, 'approve_merge', False) is True
            and getattr(args, 'acknowledge_base_race', False) is True
            and bool(getattr(args, 'expected_plan', None)))


def _run(operation, repo, sid, args):
    options = {'durable': True}
    if operation == 'merge':
        require(_approved(args), 'Separate exact merge plan approval required')
        options.update(approved=True, expected_plan=args.expected_plan,
                       acknowledge_base_race=True)
    if operation == 'postmerge':
        options.update(postmerge_checks=args.checks, postmerge_interval=args.interval)
    return lane.run(operation, sid, repo, **options)


def _pending(state, **facts):
    return 3, {'state': state, 'release_qualified': False,
               'device_qualified': False, **facts}


def _postmerge(repo, sid, args, merged):
    require(merged.get('state') == 'MERGED_VERIFIED', 'Merge not independently verified')
    post = _run('postmerge', repo, sid, args)
    require(post.get('merge') == merged.get('merge') and isinstance(post.get('merge'), dict),
            'Postmerge proof differs from verified merge')
    qualified = post.get('postmerge_policy_qualified') is True
    return (0 if qualified else 3), {
        'state': 'MERGED_POSTMERGE_VERIFIED' if qualified else 'MERGED_POSTMERGE_PENDING',
        'merge': merged, 'postmerge': post,
        'release_qualified': False, 'device_qualified': False,
    }


def _resume(repo, sid, args, record, observed):
    # Refresh the journal after provider readback; a concurrent intent must
    # not be hidden by the pre-observation snapshot.
    current = bound_session(repo, sid)
    require(current['head_sha'] == record['head_sha'] and current.get('pr') == record.get('pr'),
            'Merge session changed during observation')
    intent = current.get('pr_merge_intent')
    if observed.get('state') == 'MERGE_RECONCILIATION_REQUIRED':
        return _pending('MERGE_RECONCILIATION_REQUIRED', observation=observed)
    if observed.get('state') != 'MERGED_VERIFIED':
        require(observed.get('state') == 'MERGE_NOT_OBSERVED' and not intent,
                'Unexpected merge observation; no replay')
        return None
    if intent and intent.get('state') != 'confirmed':
        # The original plan, not a replacement plan or a newly generated
        # approval, is required to reconcile an indeterminate native write.
        if not _approved(args) or args.expected_plan != intent.get('plan_sha256'):
            return _pending('MERGE_RECONCILIATION_REQUIRED', observation=observed,
                            original_plan_sha256=intent.get('plan_sha256'))
        observed = _run('merge', repo, sid, args)
    return _postmerge(repo, sid, args, observed)


def _with_boundary(fn):
    with boundary('guarded-merge') as done:
        result = fn()
        rc, data = result
        done(status='succeeded' if rc == 0 else 'blocked', rc=rc,
             metadata={'provider_state': data['state']})
        return result


def existing(repo, sid, args):
    """Check a verified existing PR before any delivery or CI replay.

    Returns a completed/pending continuation or None when normal PR CI is
    still needed. The native merge-status lane verifies the exact identities.
    """
    if not selected(args):
        return None
    record = bound_session(repo, sid)
    if record.get('remote_verified') is not True:
        require(not record.get('pr_merge_intent'), 'Merge intent requires original verified PR')
        return None
    observed = _run('merge-status', repo, sid, args)
    current = bound_session(repo, sid)
    require(current['head_sha'] == record['head_sha'] and current.get('pr') == record.get('pr'),
            'Merge session changed during observation')
    if observed.get('state') == 'MERGE_NOT_OBSERVED' and not current.get('pr_merge_intent'):
        return None
    if observed.get('state') == 'MERGE_NOT_OBSERVED':
        observed = {**observed, 'state': 'MERGE_RECONCILIATION_REQUIRED'}
    return _with_boundary(lambda: _resume(repo, sid, args, record, observed))


def after_ci(repo, sid, args, observation):
    """Enter the native merge lane only after fresh successful observation."""
    if not selected(args):
        return 0, observation
    if not (observation.get('required_ci_selected') is True
            and type(observation.get('required_ci_exit')) is int and observation['required_ci_exit'] == 0
            and observation.get('ci24_selected') is True
            and type(observation.get('ci24_exit')) is int and observation['ci24_exit'] == 0):
        return 3, {**observation, 'merge_after_ci': {'state': 'MERGE_CI_NOT_QUALIFIED'}}

    def advance():
        record = bound_session(repo, sid)
        proof = observation.get('ci24') or {}
        require(proof.get('state') == 'PASS_CI24_VERIFIED'
                and proof.get('ci_verified') is True and proof.get('qualification_complete') is True
                and proof.get('qualification_scope') == 'exact-source'
                and proof.get('tested_source_sha') == proof.get('source_sha') == record['head_sha']
                and proof.get('repository', '').casefold() == record['repository'].casefold()
                and proof.get('event') == 'pull_request'
                and proof.get('pr_number') == (record.get('pr') or {}).get('number'),
                'Exact CI24 proof required before guarded merge continuation')
        plan = _run('merge-plan', repo, sid, args)
        if plan.get('state') != 'MERGE_PLAN_REQUIRES_FRESH_QUALIFICATION':
            return _resume(repo, sid, args, record, plan) or _pending('MERGE_PLAN_UNAVAILABLE', observation=plan)
        if not _approved(args):
            return _pending('MERGE_PLAN_REVIEW_REQUIRED', plan=plan)
        require(args.expected_plan == plan.get('plan_sha256'), 'Approved merge plan differs from fresh native plan')
        merged = _run('merge', repo, sid, args)
        if merged.get('state') != 'MERGED_VERIFIED':
            return _pending('MERGE_RECONCILIATION_REQUIRED', observation=merged)
        return _postmerge(repo, sid, args, merged)

    rc, result = _with_boundary(advance)
    return rc, {**observation, 'merge_after_ci': result}


def skip_delivery(record, args):
    # Only the opt-in route may skip replay of a verified native PR; normal
    # delivery retains its previous behavior. Fresh provider checks still run.
    return selected(args) and record.get('remote_verified') is True


def resumed_observation(result):
    rc, data = result
    observer = active_observation()
    if observer is not None:
        for stage in ('deliver', 'required-ci', 'ci24'):
            if stage in observer.nodes:
                observer.observed(stage, status='skipped', metadata={'provider_state': 'MERGE_CONTINUATION_NO_REPLAY'})
    return rc, {'required_ci_selected': False, 'ci24_selected': False,
                'merge_after_ci': data, 'observation_replayed': False}
