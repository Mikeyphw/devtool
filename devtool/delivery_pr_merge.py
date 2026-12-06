"""Explicit, source-bound GitHub merge lane over the existing delivery journal.

GitHub's merge endpoint guards the expected *head*, not the base atomically.
Only reviewed, non-bypassing policy shapes are admitted; the caller must
acknowledge the residual base race. Never replay an indeterminate mutation.
"""
from __future__ import annotations

from pathlib import Path
from urllib.parse import quote
import re

from . import delivery_session as journal
from .delivery_github import _checked, _remote_head, observe_ci
from .delivery_ci_policy import load_policy, assert_observation
from .delivery_provider import request_json
from .github_actions import GitHubActionsClient, resolve_token


def _require(ok, message):
    if not ok:
        raise journal.DeliverySessionError(message)


def _sha(value):
    _require(isinstance(value, str) and re.fullmatch(r'[0-9a-f]{40}', value),
             'Exact merge commit identity required')
    return value


def _positive(value):
    _require(type(value) is int and value > 0, 'Exact positive provider identity required')
    return value


def _client(auth):
    # App issuance requires a separate, reviewed merge-specific permission.
    _require(auth == 'auto', 'Merge-specific GitHub App admission not qualified')
    token, _ = resolve_token(auth)
    _require(bool(token), 'Authenticated merge provider required')
    return GitHubActionsClient(token)


def _binding(sid, root, state_root):
    record = _checked(sid, state_root=state_root)
    slug = record['repository']
    _require(Path(record['repo_root']).resolve() == root.resolve() and
             not journal._git(root, 'status', '--porcelain'), 'Merge worktree binding or cleanliness differs')
    _require(record.get('head_repository') == slug == record.get('base_repository'),
             'Fork merge is not admitted by this lane')
    saved = record.get('pr') or {}
    head = _sha(record['head_sha']); base = _sha(saved.get('base_sha'))
    _require(record.get('remote_verified') is True and saved.get('head_sha') == head and
             all(saved.get(k) == record.get(k) for k in ('head','base','head_repository','base_repository')) and
             record.get('base_sha') in (None, base), 'Exact native PR/base receipt required')
    tree = _sha(journal._git(root, 'rev-parse', head+'^{tree}'))
    _require(journal._git(root, 'merge-base', head, base) == base and head != base,
             'Base must be an exact ancestor of the reviewed source')
    return {'session_id': sid, 'repository': slug, 'number': _positive(saved.get('number')),
            'head_sha': head, 'base_sha': base, 'source_tree': tree, 'head': record['head'],
            'base': record['base'], 'merge_method': 'merge'}, record


def _repo(client, binding):
    slug = binding['repository']
    info = client._get('/repos/'+slug)
    _require(info.get('full_name') == slug, 'Provider repository identity differs')
    return _positive(info.get('id')), info


def _pr(client, binding, rid):
    slug = binding['repository']; number = binding['number']
    row = client._get(f'/repos/{slug}/pulls/{number}')
    _require(type(row.get('number')) is int and row['number'] == number, 'Provider PR number differs')
    for name in ('head','base'):
        ref = row.get(name) or {}; repo = ref.get('repo') or {}
        _require(repo.get('id') == rid and repo.get('full_name') == slug and
                 ref.get('ref') == binding[name], 'Provider PR repository or ref differs')
    _require(row['head'].get('sha') == binding['head_sha'], 'Provider PR head drift')
    return row


def _commit(client, binding, sha):
    obj = client._get(f"/repos/{binding['repository']}/git/commits/{_sha(sha)}")
    _require(obj.get('sha') == sha and (obj.get('tree') or {}).get('sha') == binding['source_tree']
             and [p.get('sha') for p in obj.get('parents', [])] == [binding['base_sha'], binding['head_sha']],
             'Merge commit tree or ordered parents differ')
    return sha


def _rules(client, binding, branch):
    slug = binding['repository']; base = quote(binding['base'], safe='')
    protected = branch.get('protected')
    _require(type(protected) is bool, 'Branch protection unavailable')
    rules = request_json(client, 'GET', f'/repos/{slug}/rules/branches/{base}')
    _require(isinstance(rules, list) and len(rules) < 100 and all(isinstance(r, dict) for r in rules),
             'Incomplete effective branch rules')
    if protected:
        classic = branch.get('protection') or {}; checks = classic.get('required_status_checks') or {}
        _require(classic.get('enabled') is False and checks.get('enforcement_level') == 'off'
                 and checks.get('contexts') == [] and checks.get('checks') == [] and bool(rules),
                 'Classic or ambiguous branch protection requires separate admission')
    else:
        _require(not rules, 'Inconsistent effective branch protection')
    allowed = {'non_fast_forward', 'deletion', 'creation', 'required_status_checks', 'pull_request'}
    ids = set()
    for rule in rules:
        kind = rule.get('type')
        _require(kind in allowed, 'Merge queue or unsupported effective rule requires manual merge')
        ids.add(_positive(rule.get('ruleset_id')))
        if kind == 'pull_request':
            params = rule.get('parameters') or {}
            _require('merge' in params.get('allowed_merge_methods', []), 'Merge commit method is not allowed')
    reviewed = []
    for identity in sorted(ids):
        row = client._get(f'/repos/{slug}/rulesets/{identity}')
        _require(row.get('id') == identity and row.get('enforcement') == 'active'
                 and row.get('bypass_actors') == [] and isinstance(row.get('rules'), list),
                 'Ruleset bypass authority or rule inventory is unverified')
        for rule in rules:
            if rule['ruleset_id'] == identity:
                _require(any(r.get('type') == rule['type'] and r.get('parameters') == rule.get('parameters')
                             for r in row['rules'] if isinstance(r, dict)), 'Effective ruleset differs from reviewed rule')
        reviewed.append({'id': identity, 'rules': row['rules'], 'conditions': row.get('conditions')})
    return journal._digest({'protected': protected, 'effective': rules, 'rulesets': reviewed})


def _open_plan(client, binding, root):
    rid, info = _repo(client, binding)
    _require(info.get('allow_merge_commit') is True and info.get('archived') is False
             and info.get('disabled') is False and (info.get('permissions') or {}).get('push') is True,
             'Merge method or provider permission unavailable')
    pr = _pr(client, binding, rid)
    _require(pr.get('state') == 'open' and pr.get('merged') is False and pr.get('draft') is False
             and pr.get('mergeable') is True and pr.get('mergeable_state') == 'clean'
             and 'auto_merge' in pr and pr['auto_merge'] is None,
             'PR is draft, closed, blocked, queued or not conclusively mergeable')
    _require(pr['base'].get('sha') == binding['base_sha'], 'PR base drift')
    slug = binding['repository']
    branch = client._get(f"/repos/{slug}/branches/{quote(binding['base'], safe='')}")
    _require((branch.get('commit') or {}).get('sha') == binding['base_sha']
             and _remote_head(client, slug, binding['head']) == binding['head_sha'], 'Remote branch drift')
    _commit(client, binding, pr.get('merge_commit_sha'))
    rules = _rules(client, binding, branch)
    policy = load_policy(root, expected_repository=slug, expected_base=binding['base'])
    from .ci24_profiles import select, bind
    profile = select(root, binding['head_sha'], slug)
    bind(root, binding['head_sha'], profile)
    plan = {**binding, 'repository_id': rid, 'policy_sha256': policy.sha256, 'rules_sha256': rules,
            'ci24_provider': profile.id, 'atomic_base_guard': False,
            'expected_head_guard': True}
    return plan, policy


def _merged(client, binding, rid, pr):
    _require(pr.get('state') == 'closed' and pr.get('merged') is True, 'PR merge not independently observed')
    commit = _commit(client, binding, pr.get('merge_commit_sha'))
    _require(_remote_head(client, binding['repository'], binding['base']) == commit,
             'Current base is not the exact verified merge commit')
    return {'head_sha': binding['head_sha'], 'base_sha': binding['base_sha'],
            'pr_number': binding['number'], 'merge_commit': commit, 'source_tree': binding['source_tree'],
            'repository_id': rid}


def _postmerge(client, binding, proof, root):
    """Observe exact push attempts separately; PR policy never implies push CI PASS."""
    from .delivery_github import _ci_candidate
    from .delivery_ci_evidence import verify_exact_attempts
    policy = load_policy(root, expected_repository=binding['repository'], expected_base=binding['base'])
    source = {**binding, 'head_sha': proof['merge_commit'], 'head': binding['base'],
              'head_repository': binding['repository']}
    def validate(row):
        # Require explicit provider repository, event and attempt provenance.
        repo = row.get('repository') or {}; head_repo = row.get('head_repository') or {}
        if (repo.get('full_name') != binding['repository'] or head_repo.get('full_name') != binding['repository']
                or type(row.get('run_attempt')) is not int or row['run_attempt'] < 1 or row.get('event') != 'push'):
            return None
        return _ci_candidate(row, source, None, None)
    records = []
    for workflow_id in policy.workflow_ids.values():
        rows = client.exact_workflow_runs(binding['repository'], workflow_id, proof['merge_commit'], binding['base'], event='push')
        if len(rows) == 1:
            row = validate(rows[0])
            if row is not None:
                records.append(row)
    evidence = verify_exact_attempts(client, binding['repository'], records, policy.workflow_ids, validate_run=validate)
    return {'state': 'POSTMERGE_PUSH_OBSERVED' if evidence['verified'] else 'POSTMERGE_PUSH_PENDING',
            'push_workflows_verified': evidence['verified'], 'exact_run_evidence': evidence,
            'postmerge_policy_qualified': False}


def run(operation, sid, root, *, approved=False, expected_plan=None, acknowledge_base_race=False,
        auth='auto', state_root=None, client=None, progress=None):
    """One explicit lane. No ordinary delivery/remote approval invokes it."""
    root = Path(root)
    binding, record = _binding(sid, root, state_root)
    _require(operation in ('merge-plan','merge','merge-status','postmerge'), 'Unknown merge route')
    client = client if client is not None else _client(auth)
    rid, _ = _repo(client, binding)
    live = _pr(client, binding, rid)
    key = journal.pr_merge_key(record)
    previous = [x for x in record['intents'] if x['operation'] == 'pr_merge']
    if previous:
        retained = record.get('pr_merge_intent') or {}
        _require(len(previous) == 1 and retained.get('id') == previous[0]['id']
                 and retained.get('repository_id') == rid, 'Original merge provider identity differs')
    result = {'schema': 'devtool.delivery-pr-merge.v1', **binding, 'release_qualified': False,
              'device_qualified': False, 'remote_mutation_requested': False}
    if live.get('merged') is True:
        proof = _merged(client, binding, rid, live)
        if operation == 'merge' and previous:
            _require(approved is True and expected_plan == retained.get('plan_sha256'),
                     'Reconcile the original exact merge intent with separate approval')
            journal.confirm_intent(sid,'pr_merge',key,proof,state_root=state_root,
                                   expected_intent_id=previous[0]['id'])
        result.update(state='MERGED_VERIFIED', merge=proof)
        if operation == 'postmerge':
            result.update(_postmerge(client, binding, proof, root))
            _require(_merged(client, binding, rid, _pr(client, binding, rid)) == proof,
                     'Postmerge identity changed during observation')
        return result
    if operation in ('merge-status', 'postmerge') or previous:
        return {**result, 'state': 'MERGE_RECONCILIATION_REQUIRED' if previous else 'MERGE_NOT_OBSERVED'}
    plan, policy = _open_plan(client, binding, root)
    digest = journal._digest(plan)
    result.update(plan_sha256=digest, plan=plan, state='MERGE_PLAN_REQUIRES_FRESH_QUALIFICATION')
    if operation == 'merge-plan':
        return result
    _require(approved is True and acknowledge_base_race is True and expected_plan == digest,
             'Separate merge approval, exact plan SHA256 and base-race acknowledgement required')
    _require(record.get('resumable') is True, 'Existing session mutations require reconciliation')
    def guard():
        current, _ = _binding(sid, root, state_root)
        _require(current == binding, 'Native merge source binding drift')
        fresh, _ = _open_plan(client, binding, root)
        _require(fresh == plan, 'Merge plan or provider policy drift')
    def required_ci():
        ci = observe_ci(sid, required=policy.names, workflow_ids=policy.workflow_ids,
                        required_event='pull_request', policy_sha256=policy.sha256, policy_guard=guard,
                        strict_registration=True, checks=1, interval=1, state_root=state_root,
                        client=client, auth=auth, progress=progress)
        assert_observation(ci, policy)
        _require(ci.get('state') == 'REQUIRED_CHECKS_PASSED' and ci.get('checks_qualified') is True
                 and ci.get('source_sha') == binding['head_sha'], 'Fresh required CI not qualified')
        return ci
    guard()
    required_ci()
    if progress:
        progress({'state':'MERGE_CI24_VERIFYING', 'repository':binding['repository'],
                  'source_sha':binding['head_sha'], 'branch':binding['head'], 'runs':[]})
    from .qualification_workflows import ci24_track
    ci24 = ci24_track(root, approved=False, pr_number=binding['number'], checks=1, interval=1, auth=auth)
    verification = ci24.get('verification') or {}
    latest = ci24.get('last_observation') or {}
    run_id = _positive(ci24.get('run_id'))
    attempt = _positive(verification.get('run_attempt'))
    # Legacy exact receipts omit the tree; the verified commit binds its tree.
    _require(ci24.get('state') == 'PASS_CI24_VERIFIED' and ci24.get('ci_verified') is True
             and ci24.get('qualification_scope') == 'exact-source' and ci24.get('qualification_complete') is True
             and ci24.get('tested_source_sha') == ci24.get('source_sha') == binding['head_sha']
             and ci24.get('source_tree') in (None, binding['source_tree'])
             and ci24.get('repository') == binding['repository']
             and ci24.get('event') == 'pull_request' and ci24.get('pr_number') == binding['number']
             and verification.get('status') == 'PASS_CI24_VERIFIED' and verification.get('complete') is True
             and verification.get('run_id') == latest.get('run_id') == run_id
             and latest.get('status') == 'VERIFIED', 'Fresh native exact-source CI24 not qualified')
    guard()
    required_ci()
    def ci24_guard():
        remote = client.get_run(binding['repository'], run_id)
        _require(remote.get('id') == run_id and remote.get('run_attempt') == attempt
                 and remote.get('event') == 'pull_request' and remote.get('head_sha') == binding['head_sha']
                 and remote.get('head_branch') == binding['head']
                 and (remote.get('repository') or {}).get('id') == rid
                 and (remote.get('head_repository') or {}).get('id') == rid
                 and remote.get('status') == 'completed' and remote.get('conclusion') == 'success',
                 'Verified CI24 run or attempt changed before merge')
    guard()
    ci24_guard()
    if progress:
        progress({'state':'MERGE_WRITE_INTENT', 'repository':binding['repository'],
                  'source_sha':binding['head_sha'], 'branch':binding['head'], 'runs':[]})
    intent = journal.record_intent(sid, 'pr_merge', key, approved=True, state_root=state_root,
                                   request_sha256=digest, merge_repository_id=rid)
    if not intent['new']:
        return {**result, 'state':'MERGE_RECONCILIATION_REQUIRED'}
    # Any refusal after the journal write preserves the original unresolved
    # intent; an uncertain response cannot license a retry.
    guard()
    ci24_guard()
    from .delivery_provider import merge_pr_once
    response = merge_pr_once(client, binding['repository'], binding['number'], binding['head_sha'])
    _require(isinstance(response, dict) and response.get('merged') is True,
             'Merge response unconfirmed; reconcile original intent')
    proof = _merged(client, binding, rid, _pr(client, binding, rid))
    _require(response.get('sha') == proof['merge_commit'], 'Merge response differs from independent readback')
    journal.confirm_intent(sid,'pr_merge',key,proof,state_root=state_root,expected_intent_id=intent['intent_id'])
    return {**result, 'state':'MERGED_VERIFIED', 'merge':proof, 'remote_mutation_requested':True}
