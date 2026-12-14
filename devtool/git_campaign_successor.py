"""Re-author unfinished lane increments on a reviewed private integration.

The existing lane registration and native package author/apply APIs remain
sole mutation authorities.  A linked successor is a new campaign generation,
not a reset of the original branches or an adoption of old package evidence.
"""
from __future__ import annotations

from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path

from . import git_campaign_lanes as lanes, git_campaign_integration as integration
from . import git_campaign_execution as execution, milestone_ledger as ledger
from .single_run import SingleRunLock

SPEC = 'devtool.git-campaign-successor-spec.v1'
LINK = 'devtool.git-campaign-successor-plan.v1'


def _outgoing(cid):
    return lanes.campaign.campaign_root(cid) / 'successor-plan.json'


def _incoming(cid):
    return lanes.campaign.campaign_root(cid) / 'predecessor-plan.json'


def _read_link(path):
    value = lanes._read(path, optional=True)
    if value is not None:
        lanes.verified(value)
        lanes.fields(value, 'schema predecessor_campaign successor_campaign predecessor_sha256 integration_sha256 registration carried digest')
        lanes.need(value['schema'] == LINK and value['predecessor_campaign'] != value['successor_campaign']
                   and all(isinstance(value[k], str) and ledger.SHA.fullmatch(value[k])
                           for k in ('predecessor_sha256', 'integration_sha256')),
                   'Invalid successor campaign link')
        for k in ('predecessor_campaign', 'successor_campaign'):
            lanes.identifier(value[k])
        lanes.need(value['registration']['campaign_id'] == value['successor_campaign'], 'Foreign successor registration')
        lanes.verified(value['registration'])
    return value


def require_current(cid, state, *, _seen=()):
    """A child may execute only while the exact parent integration is retained."""
    link = _read_link(_incoming(cid))
    if state.get('schema_version') != lanes.LINKED_SCHEMA:
        lanes.need(link is None, 'Unexpected predecessor link on ordinary campaign')
        return
    lanes.need(link is not None and link['digest'] == state['predecessor_plan_sha256'],
               'Missing or conflicting predecessor link')
    parent = link['predecessor_campaign']
    lanes.need(cid not in _seen and len(_seen) < lanes.MAX_LANES, 'Cyclic or excessive successor lineage')
    lanes.need(link['successor_campaign'] == cid and _read_link(_outgoing(parent)) == link,
               'Missing or conflicting predecessor link')
    prior = lanes._state(parent)
    require_current(parent, prior, _seen=(*_seen, cid))
    old = integration._state(parent, prior)
    root = Path(prior['primary']['root'])
    lanes.need(prior['digest'] == link['predecessor_sha256'] and old['digest'] == link['integration_sha256']
               and old['active'] is not None and not integration._pending(parent).exists()
               and not lanes._pending(parent).exists() and not execution._pending(parent).exists()
               and lanes._ref_match(root, lanes._refs(prior))
               and integration._ref_match(root, parent, integration._refs(parent, old)),
               'Predecessor integration changed or requires recovery')
    reg = link['registration']
    active = integration._candidate(old, old['active'])
    lanes.need(state['primary'] == reg['primary'] and state['primary']['source_sha'] == active['commit']
               and state['primary']['source_tree'] == active['tree']
               and state['roadmap_sha256'] == reg['roadmap_sha256']
               and state['roadmap_plan_sha256'] == reg['roadmap_plan_sha256']
               and [{k: v for k, v in row.items() if k != 'generations'} for row in state['lanes']] == reg['lanes'],
               'Successor state differs from reviewed registration')


def plan(primary, campaign_id, spec):
    """Derive, never accept caller-invented, remaining increments and scopes."""
    cid = lanes.identifier(campaign_id)
    lanes.fields(spec, 'schema predecessor_campaign predecessor_sha256 integration_sha256 roots')
    lanes.need(spec['schema'] == SPEC, 'Unsupported successor specification')
    parent = lanes.identifier(spec['predecessor_campaign'])
    lanes.need(parent != cid, 'Successor requires a distinct campaign identity')
    prior, integrated = integration._checked_campaign(parent, allow_successor=True)
    lanes.need(prior['digest'] == spec['predecessor_sha256'] and integrated['digest'] == spec['integration_sha256']
               and integrated['active'] is not None, 'Stale or absent reviewed integration')
    work = integration._clean_worktree(primary)
    active = integration._candidate(integrated, integrated['active'])
    root = Path(prior['primary']['root'])
    lanes.need(lanes._same_repo(prior['primary'], work) and work['source_sha'] == active['commit']
               and work['source_tree'] == active['tree'], 'Successor primary is not the exact integrated source')
    # Do not drop or silently duplicate previously completed source. If an
    # unselected lane has advanced, integrate its retained tip first.
    carried, roster = [], []
    occupied = {prior['primary']['root'], *(row['worktree']['root'] for row in prior['lanes'])}
    lanes.need(work['root'] not in occupied, 'Successor must use a distinct registered primary checkout')
    for row in prior['lanes']:
        tip = row['generations'][-1]
        former_work = integration._clean_worktree(row['worktree']['root'])
        lanes.need(lanes._binding(former_work) == lanes._binding(row['worktree'])
                   and former_work['source_sha'] == tip['commit'] and former_work['source_tree'] == tip['tree'],
                   'Original lane has unrecorded source or checkout drift')
        lanes.need(integration._ancestor(root, tip['commit'], active['commit']),
                   'Completed lane source not integrated; include its exact tip before re-authoring')
        suffix = deepcopy(row['increments'][tip['generation']:])
        if not suffix:
            continue
        mids = [mid for mid in row['milestones'] if any(mid in inc['milestones'] for inc in suffix)]
        carried.append({'id': row['id'], 'prior_generation': tip['generation'], 'prior_tip': tip['commit'],
                        'prior_generation_sha256': tip['digest'], 'increments': suffix})
        roster.append({'id': row['id'], 'milestones': mids, 'scope': deepcopy(row['scope']), 'increments': suffix})
    roots = spec['roots']
    lanes.need(isinstance(roots, dict) and roster and set(roots) == {row['id'] for row in roster},
               'Successor roots must cover every unfinished lane exactly once')
    for row in roster:
        new = lanes._worktree(roots[row['id']])
        lanes.need(new['root'] not in occupied, 'Original lane checkout cannot be reused as successor')
        row['root'] = new['root']
    registration = lanes.plan(Path(work['root']), cid, roster)
    for row in registration['lanes']:
        former = lanes._lane(prior, row['id'])
        lanes.need(all(former['definitions'][mid] == value for mid, value in row['definitions'].items()),
                   'Remaining requirement definition changed; independent roadmap review required')
    result = lanes.sealed({'schema': LINK, 'predecessor_campaign': parent, 'successor_campaign': cid,
                           'predecessor_sha256': prior['digest'], 'integration_sha256': integrated['digest'],
                           'registration': registration, 'carried': carried})
    existing_child = lanes._state(cid, optional=True)
    existing_incoming = _read_link(_incoming(cid))
    lanes.need(existing_child is None or existing_incoming == result, 'Successor campaign ID already occupied')
    lanes.need(not lanes._pending(cid).exists() or existing_incoming == result, 'Foreign successor registration pending')
    for path in (_outgoing(parent), _incoming(cid)):
        existing = _read_link(path)
        lanes.need(existing is None or existing == result, 'Different successor already selected')
    return result


def start(primary, campaign_id, spec, *, plan_sha256, approved=False):
    """Link then register; interruption retains the same plan, never replays.

    Registration uses the original native private-ref journal.  If that
    journal is pending, use lane-reconcile first and then repeat this exact
    registration request; no source mutation is repeated.
    """
    lanes.need(approved is True, 'Explicit successor registration approval required')
    proposal = plan(primary, campaign_id, spec)
    lanes.need(proposal['digest'] == plan_sha256, 'Successor plan digest changed')
    parent, cid = proposal['predecessor_campaign'], proposal['successor_campaign']
    with lanes.campaign_lock(parent), ExitStack() as locks:
        prior = lanes._state(parent)
        old_roots = [Path(prior['primary']['root']), *(Path(row['worktree']['root']) for row in prior['lanes'])]
        for root in old_roots:
            lanes._quiet_native(root)
        locks.enter_context(SingleRunLock(old_roots[0], command='git-campaign-successor', run_id=execution.DISPATCH_RUN_ID))
        for root in sorted(old_roots[1:]):
            locks.enter_context(lanes._native_lock(root))
        lanes.need(plan(primary, cid, spec) == proposal, 'Predecessor or successor source changed')
        # Reserve the child identity before freezing the parent. An interrupted
        # one-sided incoming link cannot authorize registration or execution.
        # Both locks are nonblocking; legacy registration uses the child lock.
        with lanes.campaign_lock(cid):
            lanes.need(plan(primary, cid, spec) == proposal, 'Successor registration changed')
            if _read_link(_incoming(cid)) is None:
                lanes._write(_incoming(cid), proposal)
            if _read_link(_outgoing(parent)) is None:
                lanes._write(_outgoing(parent), proposal)
            lanes.need(_read_link(_outgoing(parent)) == _read_link(_incoming(cid)) == proposal,
                       'Successor link readback differs')
        registration = proposal['registration']
        if lanes._state(cid, optional=True) is None:
            roster = [{'id': row['id'], 'root': row['worktree']['root'], 'milestones': row['milestones'],
                       'scope': row['scope'], 'increments': row['increments']} for row in registration['lanes']]
            result = lanes.start(primary, cid, roster, plan_sha256=registration['digest'], approved=True)
        else:
            result = lanes._state(cid)
        require_current(cid, result)
        obs = lanes.inspect(cid)
        lanes.need(not obs['pending'] and obs['refs_match'] and obs['primary_matches'],
                   'Successor registration requires native reconciliation')
        return result


def require_registration(cid, registration):
    """Block ordinary registration from replacing a reserved successor."""
    link = _read_link(_incoming(cid))
    if link is None:
        return
    parent = link['predecessor_campaign']
    lanes.need(link['registration'] == registration and _read_link(_outgoing(parent)) == link,
               'Successor registration differs from linked plan')
    prior, old = integration._checked_campaign(parent, allow_successor=True)
    lanes.need(prior['digest'] == link['predecessor_sha256'] and old['digest'] == link['integration_sha256'],
               'Predecessor changed before successor registration')
    return link
