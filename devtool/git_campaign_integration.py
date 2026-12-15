"""QRE38-HF04: source-bound, private same-repository integration.

Use the existing campaign store, registered worktrees and native locks. An
explicitly reviewed merge chain is composed by Git in a separate candidate
worktree. This module verifies its full tree and retains it with an atomic
private-ref transaction. Neither a source review nor a private integration
receipt grants native delivery, qualification or permission to update main.
"""
from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path
import os
from uuid import uuid4

from . import git_campaign_lanes as lanes, git_campaign_execution as execution
from . import milestone_ledger as ledger, workflow_scheduler as scheduler
from .native_repository import candidate_worktree
from .native_source_identity import separate
from .single_run import SingleRunLock

PLAN = 'devtool.git-campaign-integration-plan.v1'
REVIEW = 'devtool.git-campaign-integration-review.v1'
STATE = 'devtool.git-campaign-integration-state.v1'
JOURNAL = 'devtool.git-campaign-integration-transition.v1'


def _path(cid):
    return lanes.campaign.campaign_root(cid) / 'integration.json'


def _pending(cid):
    return lanes.campaign.campaign_root(cid) / 'integration-pending.json'


def _ref(cid, suffix):
    return f'refs/devtool/campaigns/{lanes.identifier(cid)}/integration/{suffix}'


def _commit(root, value):
    lanes.need(isinstance(value, str) and ledger.GIT.fullmatch(value) and
               lanes._git(root, 'rev-parse', '--verify', value + '^{commit}').strip() == value,
               'Missing or invalid integration commit')
    return value


def _tree(root, commit):
    return lanes._git(root, 'rev-parse', '--verify', _commit(root, commit) + '^{tree}').strip()


def _ancestor(root, left, right):
    # Failure or missing objects never produces a positive ancestry proof.
    return lanes._git(root, 'merge-base', '--all', left, right).splitlines() == [left]


def _initial(campaign):
    return lanes.sealed({'schema': STATE, 'campaign_id': campaign['campaign_id'],
                         'primary': campaign['primary'], 'revision': 0,
                         'active': None, 'events': [], 'previous_digest': ''})


def _candidate(state, revision):
    if revision is None:
        return {'commit': state['primary']['source_sha'], 'tree': state['primary']['source_tree']}
    events = state['events']
    lanes.need(type(revision) is int and 0 < revision <= len(events) and
               events[revision - 1]['action'] == 'publish', 'Invalid integration generation')
    return events[revision - 1]['review']['candidate']


def _refs(cid, state):
    if not state or not state['events']:
        return {}
    refs = {_ref(cid, 'tip'): _candidate(state, state['active'])['commit']}
    for event in state['events']:
        if event['action'] == 'publish':
            refs[_ref(cid, f'generations/{event["revision"]}')] = event['review']['candidate']['commit']
    return refs


def _ref_match(root, cid, expected):
    prefix = _ref(cid, '')
    lines = lanes._git(root, 'for-each-ref', '--format=%(refname) %(objectname)', prefix).splitlines()
    actual = dict(line.split(' ', 1) for line in lines)
    return (actual == {ref: value for ref, value in expected.items() if value != lanes.ZERO}
            and lanes._ref_match(root, expected))


def _validate_state(cid, state, campaign):
    lanes.verified(state)
    lanes.fields(state, 'schema campaign_id primary revision active events previous_digest digest')
    lanes.need(state['schema'] == STATE and state['campaign_id'] == cid and state['primary'] == campaign['primary']
               and type(state['revision']) is int and state['revision'] == len(state['events'])
               and len(state['events']) <= lanes.MAX_TRANSITIONS, 'Invalid integration state or campaign binding')
    prior = _initial(campaign)
    root = Path(campaign['primary']['root'])
    for index, event in enumerate(state['events'], 1):
        lanes.verified(event)
        lanes.fields(event, 'action revision previous_active active review digest')
        lanes.need(event['revision'] == index and event['previous_active'] == prior['active'],
                   'Integration event continuity differs')
        if event['action'] == 'publish':
            review = lanes.verified(event['review']); plan = lanes.verified(review['plan'])
            lanes.need(review['schema'] == REVIEW and plan['schema'] == PLAN and plan['campaign_id'] == cid
                       and plan['integration_sha256'] == prior['digest'] and plan['base'] == _candidate(prior, prior['active'])
                       and event['active'] == index and review['acceptance_verified'] is False
                       and review['qualification_verified'] is False, 'Integration review lineage differs')
            commit = plan['base']['commit']
            lanes.need(len(review['steps']) == len(plan['selected']), 'Missing integration merge step')
            for step, selected in zip(review['steps'], plan['selected'], strict=True):
                lanes.need(step['lane'] == selected['id'] and step['left'] == commit and
                           step['right'] == selected['commit'] and _tree(root, step['commit']) == step['tree'] and
                           lanes._git(root, 'rev-list', '--parents', '-n', '1', step['commit']).strip()
                           == f'{step["commit"]} {commit} {selected["commit"]}', 'Retained integration merge ancestry differs')
                commit = step['commit']
            lanes.need(review['candidate'] == {'commit': commit, 'tree': _tree(root, commit)},
                       'Retained integration candidate differs')
        else:
            lanes.need(event['action'] == 'rollback' and event['review'] is None and prior['active'] is not None
                       and event['active'] == prior['events'][prior['active'] - 1]['previous_active'],
                       'Invalid integration rollback target')
        prior = lanes.sealed({'schema': STATE, 'campaign_id': cid, 'primary': state['primary'], 'revision': index,
                              'active': event['active'], 'events': state['events'][:index], 'previous_digest': prior['digest']})
    lanes.need(state == prior, 'Integration state history digest differs')
    return state


def _state(cid, campaign):
    return _validate_state(cid, lanes._read(_path(cid), optional=True) or _initial(campaign), campaign)


def _clean_worktree(root):
    work = lanes._worktree(root)
    for marker in ('MERGE_HEAD', 'CHERRY_PICK_HEAD', 'REVERT_HEAD', 'rebase-merge',
                   'rebase-apply', 'sequencer', 'BISECT_LOG'):
        path = Path(lanes._git(work['root'], 'rev-parse', '--path-format=absolute', '--git-path', marker).strip())
        lanes.need(not path.exists() and not path.is_symlink(), 'Unfinished Git operation requires integration reconciliation')
    return work


def _checked_campaign(cid, *, allow_successor=False):
    obs = lanes.inspect(cid)
    lanes.need(obs['state'] is not None and not obs['pending'] and obs['refs_match'] and obs['primary_matches']
               and not execution._pending(cid).exists() and not _pending(cid).exists(),
               'Pending campaign work or primary drift requires reconciliation')
    campaign = obs['state']
    from .git_campaign_successor import require_current, _outgoing
    require_current(cid, campaign)
    lanes.need(allow_successor or not _outgoing(cid).exists(), 'Integration frozen by linked successor campaign')
    lanes.need(_clean_worktree(campaign['primary']['root']) == campaign['primary'], 'Primary source or dirty state changed')
    current = _state(cid, campaign)
    lanes.need(_ref_match(Path(campaign['primary']['root']), cid, _refs(cid, current)),
               'Integration private refs differ')
    return campaign, current


def inspect(campaign_id):
    cid = lanes.identifier(campaign_id)
    campaign = lanes._state(cid)
    state = _state(cid, campaign)
    journal = lanes._read(_pending(cid), optional=True)
    root = Path(campaign['primary']['root'])
    active = _candidate(state, state['active'])
    remainder = [{'id': lane['id'], 'commit': lane['generations'][-1]['commit'],
                  'source_included': _ancestor(root, lane['generations'][-1]['commit'], active['commit']),
                  'remaining_increments': len(lane['increments']) - len(lane['generations']) + 1}
                 for lane in campaign['lanes']]
    for row in remainder:
        row['review_required'] = state['active'] is not None and (not row['source_included'] or row['remaining_increments'] > 0)
    return {'state': state, 'candidate': active, 'pending': journal is not None,
            'journal_sha256': journal['digest'] if journal else None,
            'refs_match': _ref_match(root, cid, _refs(cid, state)), 'remaining_lanes': remainder,
            'primary_mutated': False, 'replay_authorized': False, 'qualification_verified': False,
            'acceptance_verified': False}


def require_lane_advance(cid, campaign):
    """Do not apply stale pre-integration lane packages after composition."""
    from .git_campaign_successor import require_current, _outgoing
    require_current(cid, campaign)
    lanes.need(not _outgoing(cid).exists(), 'Integration frozen by linked successor campaign')
    lanes.need(not _pending(cid).exists(), 'Pending integration requires reconciliation')
    state = _state(cid, campaign)
    lanes.need(_ref_match(Path(campaign['primary']['root']), cid, _refs(cid, state)),
               'Integration private refs differ')
    lanes.need(state['active'] is None, 'ACTIVE_INTEGRATION_REAUTHOR_REQUIRED: review remaining lanes against integrated source')


def plan(campaign_id, *, selected_lanes, required_gates):
    """Read-only ordered input inventory; no merge objects, refs or checkout writes."""
    cid = lanes.identifier(campaign_id)
    campaign, state = _checked_campaign(cid)
    root = Path(campaign['primary']['root']); base = _candidate(state, state['active'])
    lanes.need(isinstance(selected_lanes, list) and 0 < len(selected_lanes) <= lanes.MAX_LANES and
               all(isinstance(x, str) for x in selected_lanes) and len(set(selected_lanes)) == len(selected_lanes),
               'Invalid or duplicate integration lane selection')
    lanes.need(isinstance(required_gates, list) and 2 <= len(required_gates) <= 256 and
               all(isinstance(x, str) and lanes.ID.fullmatch(x) for x in required_gates) and
               len(set(required_gates)) == len(required_gates) and {'source', 'integration'} <= set(required_gates),
               'Integration must retain source and integration qualification obligations')
    rows = []
    for lid in selected_lanes:
        lane = lanes._lane(campaign, lid); tip = lane['generations'][-1]
        work = _clean_worktree(lane['worktree']['root'])
        lanes.need(lanes._binding(work) == lanes._binding(lane['worktree']) and work['source_sha'] == tip['commit']
                   and work['source_tree'] == tip['tree'] and tip['generation'] > 0,
                   'Integration lane must bind a completed, clean native increment')
        lanes.need(not _ancestor(root, tip['commit'], base['commit']), 'Lane source already integrated')
        lanes.need(all(not _ancestor(root, tip['commit'], row['commit']) and
                       not _ancestor(root, row['commit'], tip['commit']) for row in rows), 'Duplicate or contained lane source')
        merge_base = lanes._git(root, 'merge-base', '--all', base['commit'], tip['commit']).splitlines()
        lanes.need(len(merge_base) == 1 and _ancestor(root, campaign['primary']['source_sha'], merge_base[0]),
                   'Missing, ambiguous or unrelated integration merge base')
        for before, after in zip(lane['generations'], lane['generations'][1:]):
            lanes.need(after['changes'] == lanes._changed_inventory(root, before['commit'], after['commit']),
                       'Recorded lane change inventory differs from Git')
        rows.append({'id': lid, 'worktree': work, 'generation': tip['generation'], 'generation_sha256': tip['digest'],
                     'commit': tip['commit'], 'tree': tip['tree'], 'merge_base': merge_base[0],
                     'scope': lane['scope'], 'changes': lanes._changed_inventory(root, merge_base[0], tip['commit']),
                     'milestones': lane['milestones'], 'increments': lane['increments'], 'definitions': lane['definitions'],
                     'native_receipts': [g['native'] for g in lane['generations'][1:]]})
    conflicts = []
    for index, row in enumerate(rows):
        a = execution._node({'id': row['id'], 'branch': row['worktree']['branch'], 'scope': row['scope']})
        for other in rows[index+1:]:
            b = execution._node({'id': other['id'], 'branch': other['worktree']['branch'], 'scope': other['scope']})
            reason = scheduler.scheduling_conflict(a, b)
            if reason:
                conflicts.append({'left': row['id'], 'right': other['id'], 'reason': reason})
    return lanes.sealed({'schema': PLAN, 'campaign_id': cid, 'campaign_sha256': campaign['digest'],
                         'campaign_revision': campaign['revision'], 'integration_sha256': state['digest'],
                         'primary': campaign['primary'], 'base': base, 'roadmap_sha256': campaign['roadmap_sha256'],
                         'roadmap_plan_sha256': campaign['roadmap_plan_sha256'],
                         'selected': rows, 'scope_conflicts': conflicts,
                         'excluded': [{'id': x['id'], 'commit': x['generations'][-1]['commit'],
                                       'generation_sha256': x['generations'][-1]['digest']} for x in campaign['lanes']
                                      if x['id'] not in selected_lanes],
                         'required_gates': sorted(required_gates), 'semantic_review_required': True,
                         'qualification_verified': False, 'dispatch_authorized': False})


def _repeat_plan(cid, proposal):
    lanes.verified(proposal)
    actual = plan(cid, selected_lanes=[x['id'] for x in proposal['selected']], required_gates=proposal['required_gates'])
    lanes.need(actual == proposal, 'Stale integration plan')
    return actual


def prepare(campaign_id, *, proposal, plan_sha256, destination, branch, approved=False):
    """Prepare a separate candidate with the existing native worktree authority."""
    cid = lanes.identifier(campaign_id)
    lanes.need(approved is True and proposal.get('digest') == plan_sha256, 'Explicit pinned preparation approval required')
    with lanes.campaign_lock(cid):
        p = _repeat_plan(cid, proposal); campaign = lanes._state(cid)
        roots = [p['primary']['root'], *(x['worktree']['root'] for x in campaign['lanes'])]
        destination = Path(destination).absolute()
        lanes.need(isinstance(branch, str) and branch and all(separate(destination, Path(x)) for x in roots) and
                   branch.casefold() not in {x['worktree']['branch'].casefold() for x in campaign['lanes']} |
                   {p['primary']['branch'].casefold()}, 'Candidate overlaps a campaign lane or primary')
        root = Path(p['primary']['root'])
        for item in roots:
            lanes._quiet_native(Path(item))
        # Native preparation acquires the existing common-Git dispatcher lease
        # itself: no nested lock on the same target and no competing executor.
        result = candidate_worktree(root, destination, {'repository': p['primary']['repository'], 'branch': branch,
                                    'source_sha': p['base']['commit'], 'source_tree': p['base']['tree']}, approved=True,
                                    reservation_run_id=execution.DISPATCH_RUN_ID)
        _repeat_plan(cid, proposal)
        lanes.need(result['disposition'] == 'MATCHING', 'Integration candidate checkout not prepared')
        return result


def _entry(change, side):
    return [change[side + '_mode'], change[side + '_blob']]


def _resolution_inventory(root, base, left, right, merged):
    """Compare full Git blob/mode/gitlink inventories, not merge command status."""
    lc = {x['path']: x for x in lanes._changed_inventory(root, base, left)}
    rc = {x['path']: x for x in lanes._changed_inventory(root, base, right)}
    mc = {x['path']: x for x in lanes._changed_inventory(root, base, merged)}
    paths = sorted(set(lc) | set(rc) | set(mc))
    structural = set()
    for changed, other in ((lc, rc), (rc, lc)):
        for path in changed:
            parts = path.split('/')
            for i in range(1, len(parts)):
                prefix = '/'.join(parts[:i])
                if prefix in other:
                    structural.update((path, prefix))
    out = []
    for path in paths:
        before = _entry((lc.get(path) or rc.get(path) or mc[path]), 'old')
        a = _entry(lc[path], 'new') if path in lc else before
        b = _entry(rc[path], 'new') if path in rc else before
        actual = _entry(mc[path], 'new') if path in mc else before
        reason = ('PATH_STRUCTURE_CONFLICT' if path in structural else
                  'BOTH_PARENTS_CHANGED' if path in lc and path in rc and a != b else None)
        expected = a if path in lc else b
        if not reason and actual != expected:
            reason = 'ADDITIONAL_OR_DROPPED_SOURCE'
        if reason:
            out.append({'path': path, 'reason': reason, 'base': before, 'left': a, 'right': b, 'merged': actual})
    return out


def review(campaign_id, *, proposal, candidate_root, merge_commits):
    """Observe exact Git merge chain and enumerate all explicit review obligations."""
    cid = lanes.identifier(campaign_id); p = _repeat_plan(cid, proposal)
    campaign = lanes._state(cid); root = Path(p['primary']['root'])
    work = _clean_worktree(candidate_root)
    lanes.need(lanes._same_repo(p['primary'], work) and all(separate(Path(work['root']), Path(x)) for x in
               [p['primary']['root'], *(x['worktree']['root'] for x in campaign['lanes'])]) and
               work['branch'] not in ('main', 'master'), 'Candidate not an independent registered worktree')
    lanes.need(isinstance(merge_commits, list) and len(merge_commits) == len(p['selected']) and
               all(isinstance(x, str) for x in merge_commits) and len(set(merge_commits)) == len(merge_commits),
               'Exactly one merge commit required for each selected lane')
    prior = p['base']['commit']; steps = []
    for row, merged in zip(p['selected'], merge_commits, strict=True):
        tip = row['commit']; _commit(root, merged)
        lanes.need(lanes._git(root, 'rev-list', '--parents', '-n', '1', merged).strip() == f'{merged} {prior} {tip}',
                   'Integration must retain exact ordered two-parent lineage')
        merge_base = lanes._git(root, 'merge-base', '--all', prior, tip).splitlines()
        lanes.need(len(merge_base) == 1 and _ancestor(root, p['primary']['source_sha'], merge_base[0]),
                   'Ambiguous integration step ancestry')
        continuity = ledger.integration_continuity(root, left=prior, right=tip, merged=merged)
        steps.append({'lane': row['id'], 'left': prior, 'right': tip, 'commit': merged, 'tree': _tree(root, merged),
                      'merge_base': merge_base[0], 'changes': lanes._changed_inventory(root, prior, merged),
                      'resolutions': _resolution_inventory(root, merge_base[0], prior, tip, merged),
                      'ledger_continuity': continuity})
        prior = merged
    candidate = {'commit': prior, 'tree': _tree(root, prior)}
    lanes.need((work['source_sha'], work['source_tree']) == (candidate['commit'], candidate['tree']), 'Candidate HEAD or tree differs')
    lanes.need(all(_ancestor(root, row['commit'], prior) for row in p['selected']), 'Candidate loses selected source ancestry')
    return lanes.sealed({'schema': REVIEW, 'plan': p, 'candidate': candidate, 'worktree': work, 'steps': steps,
                         'changes': lanes._changed_inventory(root, p['primary']['source_sha'], prior),
                         'semantic_review_required': True, 'qualification_verified': False, 'acceptance_verified': False,
                         'native_delivery_authorized': False})


def _next(old, event):
    return lanes.sealed({**{k: v for k, v in old.items() if k != 'digest'}, 'revision': old['revision'] + 1,
                         'active': event['active'], 'events': old['events'] + [lanes.sealed(event)], 'previous_digest': old['digest']})


def _archive(cid, journal):
    dest = _pending(cid).with_name('integration-transition-' + journal['digest'] + '.json')
    lanes.need(not dest.exists(), 'Integration transition already archived')
    os.replace(_pending(cid), dest); lanes._sync_dir(dest.parent)


def _validate_transition(cid, campaign, old, new):
    _validate_state(cid, old, campaign); _validate_state(cid, new, campaign)
    lanes.need(new['revision'] == old['revision'] + 1 and new['previous_digest'] == old['digest'] and
               new['events'][:-1] == old['events'], 'Integration transition rewrites history')


def _transition(cid, campaign, old, new, checked):
    root = Path(campaign['primary']['root']); _validate_transition(cid, campaign, old, new)
    before, after = _refs(cid, old), _refs(cid, new)
    baseline = {ref: before.get(ref, lanes.ZERO) for ref in after}
    lanes.need(_ref_match(root, cid, baseline) and not _pending(cid).exists() and
               lanes._ref_match(root, lanes._refs(campaign)), 'Integration ref baseline drift')
    lanes.need(sum(1 for _ in lanes.campaign.campaign_root(cid).glob('integration-transition-*.json')) < lanes.MAX_TRANSITIONS,
               'Integration journal retention limit')
    journal = lanes.sealed({'schema': JOURNAL, 'campaign_id': cid, 'campaign_sha256': campaign['digest'],
                            'transaction_id': uuid4().hex, 'old': old, 'next': new})
    lanes._write(_pending(cid), journal)
    commands = ['start']
    for work in checked:
        commands.extend(['option no-deref', f'verify refs/heads/{work["branch"]} {work["source_sha"]}'])
    for ref, value in sorted(lanes._refs(campaign).items()):
        commands.extend(['option no-deref', f'verify {ref} {value}'])
    for ref, value in sorted(after.items()):
        commands.extend(['option no-deref', f'update {ref} {value} {baseline[ref]}' if value != baseline[ref]
                         else f'verify {ref} {value}'])
    commands.extend(['prepare', 'commit', ''])
    lanes._git(root, 'update-ref', '--stdin', input_text='\n'.join(commands))
    lanes.need(_ref_match(root, cid, after), 'Integration ref publication unverified')
    lanes._write(_path(cid), new)
    lanes.need(_state(cid, campaign) == new, 'Integration state readback differs')
    _archive(cid, journal)
    return inspect(cid)


def _locked(campaign, extra=()):
    """Use the existing common-Git dispatcher lease and native reservations."""
    stack = ExitStack()
    try:
        root = Path(campaign['primary']['root'])
        roots = {root, *(Path(x['worktree']['root']) for x in campaign['lanes']), *map(Path, extra)}
        for work in sorted(roots):
            lanes._quiet_native(work)
        stack.enter_context(SingleRunLock(root, command='git-campaign-integration', run_id=execution.DISPATCH_RUN_ID))
        for work in sorted(roots - {root}):
            stack.enter_context(lanes._native_lock(work))
        return stack
    except BaseException:
        stack.close()
        raise


def publish(campaign_id, *, proposal, candidate_root, merge_commits, review_sha256, approved=False):
    """Publish only the exact independently reviewed *private* candidate ref."""
    cid = lanes.identifier(campaign_id)
    lanes.need(approved is True, 'Explicit integration review approval required')
    with lanes.campaign_lock(cid):
        campaign, old = _checked_campaign(cid)
        observed = review(cid, proposal=proposal, candidate_root=candidate_root, merge_commits=merge_commits)
        lanes.need(observed['digest'] == review_sha256, 'Integration review pin differs')
        with _locked(campaign, [observed['worktree']['root']]):
            lanes.need(review(cid, proposal=proposal, candidate_root=candidate_root, merge_commits=merge_commits) == observed,
                       'Integration source or resolution changed before publication')
            event = {'action': 'publish', 'revision': old['revision'] + 1, 'previous_active': old['active'],
                     'active': old['revision'] + 1, 'review': observed}
            return _transition(cid, campaign, old, _next(old, event),
                               [campaign['primary'], *(x['worktree'] for x in proposal['selected']), observed['worktree']])


def rollback(campaign_id, *, state_sha256, approved=False):
    """Rewind only the active private integration pointer; preserve all objects/lanes."""
    cid = lanes.identifier(campaign_id)
    lanes.need(approved is True, 'Explicit integration rollback approval required')
    with lanes.campaign_lock(cid):
        campaign, old = _checked_campaign(cid)
        lanes.need(old['digest'] == state_sha256 and old['active'] is not None, 'Stale or absent active integration')
        with _locked(campaign):
            lanes.need(_checked_campaign(cid) == (campaign, old), 'Integration state changed before rollback')
            event = {'action': 'rollback', 'revision': old['revision'] + 1, 'previous_active': old['active'],
                     'active': old['events'][old['active'] - 1]['previous_active'], 'review': None}
            return _transition(cid, campaign, old, _next(old, event), [campaign['primary']])


def reconcile(campaign_id, *, journal_sha256, approved=False):
    """Reconcile observation only. Never recreate a merge or replay ref mutation."""
    cid = lanes.identifier(campaign_id)
    lanes.need(approved is True, 'Explicit integration reconciliation approval required')
    with lanes.campaign_lock(cid):
        journal = lanes._read(_pending(cid)); campaign = lanes._state(cid)
        lanes.fields(journal, 'schema campaign_id campaign_sha256 transaction_id old next digest')
        lanes.need(journal['schema'] == JOURNAL and journal['campaign_id'] == cid and
                   journal['campaign_sha256'] == campaign['digest'] and journal['digest'] == journal_sha256,
                   'Integration recovery journal differs')
        old, new = journal['old'], journal['next']; _validate_transition(cid, campaign, old, new)
        current = _state(cid, campaign); root = Path(campaign['primary']['root'])
        lanes.need(current in (old, new) and lanes._binding(lanes._worktree(root, clean=False)) == lanes._binding(campaign['primary'])
                   and lanes._ref_match(root, lanes._refs(campaign)), 'Unrelated campaign or Git refs during reconciliation')
        with _locked(campaign):
            lanes.need(_state(cid, campaign) == current and lanes._read(_pending(cid)) == journal,
                       'Integration recovery state changed')
            after = _refs(cid, new); before = _refs(cid, old)
            if _ref_match(root, cid, after):
                if current != new:
                    lanes._write(_path(cid), new)
                lanes.need(_state(cid, campaign) == new, 'Recovered integration state differs')
                status = 'OBSERVED_COMMITTED_REFS'
            else:
                lanes.need(current == old and _ref_match(root, cid, {ref: before.get(ref, lanes.ZERO) for ref in after}),
                           'Mixed or divergent integration refs require manual reconciliation')
                status = 'OBSERVED_NO_REF_EFFECT'
            _archive(cid, journal)
        return {'status': status, 'journal_sha256': journal_sha256, 'replay_authorized': False,
                'native_mutation_performed': False, 'integration': inspect(cid)}
