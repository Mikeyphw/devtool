"""Same-repository campaign command adapter; no new lifecycle authority.

All observations and mutations delegate to the existing native campaign,
ledger and launcher entrypoints. JSON plans retain their exact digest and
are suitable for independent review, not execution or qualification proof.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import sys

from . import git_campaign as campaign, git_campaign_lanes as lanes
from . import milestone_ledger as ledger
from .native_refusal import typed_projection
from .native_refusal_transport import record_exception

READ_ONLY = frozenset({
    'roadmap-plan', 'lane-plan', 'lane-status', 'execution-plan', 'execution-status',
    'integration-plan', 'integration-status', 'integration-review', 'execution-wave-plan',
})
MUTATIONS = frozenset({
    'lane-start', 'lane-checkpoint', 'lane-reconcile', 'execution-apply',
    'execution-reconcile', 'integration-prepare', 'integration-apply',
    'integration-rollback', 'integration-reconcile', 'execution-wave-apply', 'execution-wave-reconcile',
})
ACTIONS = READ_ONLY | MUTATIONS


def _input(path):
    """Bounded duplicate-key-free JSON, no symlinks, pipes or changed reads."""
    file = lanes._path_safe(Path(path).expanduser().absolute())
    fd = os.open(file, os.O_RDONLY | os.O_NONBLOCK | getattr(os, 'O_NOFOLLOW', 0))
    with os.fdopen(fd, 'rb') as stream:
        before = os.fstat(stream.fileno())
        lanes.need(stat.S_ISREG(before.st_mode) and 0 < before.st_size <= lanes.LIMIT,
                   'Unsafe or oversized campaign input')
        raw = stream.read(lanes.LIMIT + 1)
        after = os.fstat(stream.fileno())
        lanes.need(len(raw) == before.st_size and
                   (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) ==
                   (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns),
                   'Campaign input changed during read')
    return ledger.decode(raw)


def _root(args, action):
    lanes.need(bool(args.repo), 'Explicit --repo primary checkout required')
    root = Path(args.repo).expanduser().absolute()
    current = lanes._worktree(root, clean=False)
    if action in {'roadmap-plan', 'lane-plan', 'lane-start'}:
        return Path(current['root'])
    cid = lanes.identifier(args.campaign_id)
    state = lanes._state(cid, optional=action in {'lane-status', 'lane-reconcile'})
    if state is None:
        # Registration may have stopped before state publication. Only the
        # original pending transition can identify the primary in this case.
        pending = lanes._read(lanes._pending(cid), optional=True)
        if pending is None:
            from .git_campaign_successor import _read_link, _incoming
            incoming = _read_link(_incoming(cid))
            lanes.need(action == 'lane-status' and incoming is not None
                       and incoming['successor_campaign'] == cid,
                       'No native registration journal; retry only the reviewed successor registration')
            state = incoming['registration']
        else:
            lanes.fields(pending, 'schema campaign_id transition_id old next digest')
            lanes.need(pending['schema'] == 'devtool.git-campaign-lane-transition.v1' and
                       pending['campaign_id'] == cid and pending['old'] is None,
                       'Invalid pending campaign registration')
            state = pending['next']
            lanes._validate_state(cid, state)
    lanes.need(lanes._binding(current) == lanes._binding(state['primary']),
               'Explicit repository differs from registered primary checkout')
    return Path(current['root'])


def _proposal(args):
    proposal = lanes.verified(_input(args.proposal_file))
    lanes.need(proposal.get('schema') == 'devtool.git-campaign-integration-plan.v1' and
               proposal.get('campaign_id') == args.campaign_id and
               isinstance(proposal.get('selected'), list) and
               all(isinstance(row, dict) and isinstance(row.get('id'), str) for row in proposal['selected']) and
               isinstance(proposal.get('required_gates'), list), 'Malformed integration proposal')
    # The native review/prepare/publish entrypoints independently reproduce
    # the complete plan. This preliminary check is not an admission decision.
    return proposal


def _dispatch(args, action):
    approved = bool(args.yes)
    lanes.need(action in ACTIONS, 'Unsupported same-repository campaign operation')
    if action in MUTATIONS:
        lanes.need(approved, 'Explicit --yes approval required for campaign mutation')
    for name in ('plan_sha256', 'state_sha256', 'journal_sha256', 'package_sha256',
                 'launcher_sha256', 'intent_sha256', 'review_sha256'):
        if hasattr(args, name):
            lanes.need(ledger.SHA.fullmatch(getattr(args, name)), 'Exact SHA-256 required: ' + name)
    for name in ('source_commit', 'runtime_commit', 'runtime_tree'):
        if hasattr(args, name):
            lanes.need(ledger.GIT.fullmatch(getattr(args, name)), 'Exact Git SHA required: ' + name)
    if hasattr(args, 'merge_commit'):
        lanes.need(all(ledger.GIT.fullmatch(value) for value in args.merge_commit), 'Exact merge commit SHA required')
    root = _root(args, action)
    if action == 'roadmap-plan':
        return ledger.roadmap_plan(root, commit=args.source_commit)
    cid = lanes.identifier(args.campaign_id)
    if action == 'lane-plan':
        return campaign.plan_lane_campaign(root, cid, _input(args.lanes_file))
    if action == 'lane-start':
        return campaign.start_lane_campaign(root, cid, _input(args.lanes_file),
                                            plan_sha256=args.plan_sha256, approved=approved)
    if action == 'lane-status':
        return campaign.inspect_lane_campaign(cid)
    if action == 'lane-checkpoint':
        return campaign.checkpoint_lane_campaign(cid, args.lane_id, expected_revision=args.expected_revision,
            expected_generation=args.expected_generation, state_sha256=args.state_sha256,
            package_path=Path(args.package), package_sha256=args.package_sha256, approved=approved)
    if action == 'lane-reconcile':
        return campaign.reconcile_lane_campaign(cid, journal_sha256=args.journal_sha256, approved=approved)
    if action == 'execution-plan':
        return campaign.plan_lane_execution(cid, mode=args.mode, max_parallel=args.max_parallel)
    if action == 'execution-status':
        return campaign.inspect_lane_execution(cid)
    if action == 'execution-apply':
        return campaign.dispatch_lane_execution(cid, plan_sha256=args.plan_sha256, lane_id=args.lane_id,
            mode=args.mode, max_parallel=args.max_parallel, package_path=Path(args.package),
            package_sha256=args.package_sha256, runtime=Path(args.runtime), runtime_commit=args.runtime_commit,
            runtime_tree=args.runtime_tree, launcher_sha256=args.launcher_sha256, approved=approved)
    if action == 'execution-reconcile':
        return campaign.reconcile_lane_execution(cid, intent_sha256=args.intent_sha256,
                                                 package_path=Path(args.package), approved=approved)
    if action == 'execution-wave-plan':
        return campaign.plan_lane_wave(cid, spec=_input(args.wave_file))
    if action == 'execution-wave-apply':
        return campaign.dispatch_lane_wave(cid, spec=_input(args.wave_file), plan_sha256=args.plan_sha256, approved=approved)
    if action == 'execution-wave-reconcile':
        return campaign.reconcile_lane_wave(cid, intent_sha256=args.intent_sha256, approved=approved)
    if action == 'integration-plan':
        return campaign.plan_lane_integration(cid, selected_lanes=args.lane, required_gates=args.gate)
    if action == 'integration-status':
        return campaign.inspect_lane_integration(cid)
    if action == 'integration-prepare':
        return campaign.prepare_lane_integration(cid, proposal=_proposal(args), plan_sha256=args.plan_sha256,
            destination=Path(args.destination), branch=args.branch, approved=approved)
    if action == 'integration-review':
        return campaign.review_lane_integration(cid, proposal=_proposal(args),
            candidate_root=Path(args.candidate_root), merge_commits=args.merge_commit)
    if action == 'integration-apply':
        return campaign.publish_lane_integration(cid, proposal=_proposal(args),
            candidate_root=Path(args.candidate_root), merge_commits=args.merge_commit,
            review_sha256=args.review_sha256, approved=approved)
    if action == 'integration-rollback':
        return campaign.rollback_lane_integration(cid, state_sha256=args.state_sha256, approved=approved)
    return campaign.reconcile_lane_integration(cid, journal_sha256=args.journal_sha256, approved=approved)


def run(args, action, *, parser, passthrough):
    """Emit the exact native result, and preserve nonzero/refusal semantics."""
    from .clipboard import copy_text, prepare_clipboard_text
    from .logstore import redact_sensitive_text

    try:
        # Early dispatch deliberately bypasses generic workspace/SSH/runner
        # initialization. Never silently ignore a requested conflicting mode
        # such as --dry-run, --force, --ssh or --offline.
        allowed = {'repo', 'yes', 'copy', 'no_clipboard', 'copy_via', 'quiet', 'verbose'}
        seen = set()
        for option in parser._actions:
            dest = option.dest
            if dest not in seen and dest not in allowed and option.option_strings:
                lanes.need(getattr(args, dest, option.default) == option.default,
                           'Unsupported global option for native campaign route: ' + option.option_strings[-1])
            seen.add(dest)
        lanes.need(not passthrough, 'Runner passthrough is not admitted for native campaign commands')
        payload = _dispatch(args, action)
        rc = 0
        if payload.get('status') in ('NATIVE_RECONCILIATION_REQUIRED', 'NATIVE_INCREMENT_ROLLED_BACK',
                                     'NATIVE_WAVE_RECONCILIATION_REQUIRED', 'NATIVE_WAVE_ROLLED_BACK',
                                     'NATIVE_WAVE_PARTIAL_ROLLBACK'):
            child = payload.get('exit_code')
            # A successful process exit without a verified result still fails
            # closed. Preserve actual nonzero child/signal exit semantics.
            rc = child if type(child) is int and 0 < child <= 255 else (
                128 - child if type(child) is int and -127 <= child < 0 else 2)
    except (campaign.GitCampaignError, OSError, ValueError, RuntimeError) as exc:
        record_exception(exc)
        diagnostic = typed_projection(exc)
        # Only reviewed campaign/ledger guard messages are included directly;
        # arbitrary lower-level subprocess or filesystem exceptions can carry
        # sensitive command details and are not copied into the public result.
        reason = (redact_sensitive_text(str(exc))[:1000] if isinstance(exc, (campaign.GitCampaignError, ledger.LedgerError))
                  else diagnostic['remediation'] if diagnostic else type(exc).__name__)
        payload = {'schema': 'devtool.git-campaign-cli-refusal.v1', 'operation': action,
                   'status': 'REFUSED', 'reason': reason, 'acceptance_verified': False,
                   'replay_authorized': False, 'dispatch_authorized': False}
        if diagnostic is not None:
            payload['diagnostic'] = diagnostic
        rc = 2
    raw = json.dumps(payload, indent=2, ensure_ascii=True, sort_keys=True, allow_nan=False)
    print(raw)
    # Explicit-only clipboard. Standard output is always the fallback and
    # remains parseable JSON, including when clipboard transport fails.
    if args.copy and not args.no_clipboard:
        try:
            copied = copy_text(prepare_clipboard_text(raw), preferred=args.copy_via).success
        except (OSError, RuntimeError, ValueError):
            copied = False
        print('Campaign result copied to clipboard.' if copied else
              'Clipboard copy unavailable; use the JSON on stdout.', file=sys.stderr)
    return rc
