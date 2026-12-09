"""Explicit, source-bound GitHub merge lane over the existing delivery journal.

GitHub's merge endpoint guards the expected *head*, not the base atomically.
Only reviewed, non-bypassing policy shapes are admitted; the caller must
acknowledge the residual base race. Never replay an indeterminate mutation.
"""
from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path
from urllib.parse import quote
import re
from time import sleep as _postmerge_sleep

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


def _reviewed_merge_policy(root, binding):
    """The candidate cannot authorize its own reduced CI policy."""
    from .delivery_ci_policy import POLICY_PATH

    def entry(commit):
        row = journal._git(root, 'ls-tree', commit, '--', POLICY_PATH)
        _require(re.fullmatch(r'100644 blob [0-9a-f]{40}\t' + re.escape(POLICY_PATH), row),
                 'Exact regular committed required CI policy required on both sides')
        return row

    _require(entry(binding['base_sha']) == entry(binding['head_sha']),
             'Required CI policy changed from reviewed target; separate review required')
    _require(journal._git(root, 'rev-parse', 'HEAD') == binding['head_sha'], 'Required CI policy source drift')
    policy = load_policy(root, expected_repository=binding['repository'], expected_base=binding['base'])
    _require(journal._git(root, 'rev-parse', 'HEAD') == binding['head_sha'], 'Required CI policy source drift')
    return policy


def _pr_association(row, binding, rid, *, pr_id, strict):
    """Recheck the verified PR relationship on every final provider read.

    Required CI retains its pinned synthetic-merge fallback for an empty
    association. CI24 open-PR adoption does not. Contradictions never fall back.
    """
    associations = row.get('pull_requests')
    if not isinstance(associations, list):
        return False
    if not associations:
        return not strict
    if len(associations) != 1 or not isinstance(associations[0], dict):
        return False
    pr = associations[0]
    head, base = pr.get('head'), pr.get('base')
    if (type(pr.get('number')) is not int or pr['number'] != binding['number']
            or ('id' in pr and (type(pr['id']) is not int or pr['id'] != pr_id))
            or not isinstance(head, dict) or head.get('sha') != binding['head_sha']
            or (base is not None and not isinstance(base, dict))):
        return False
    if strict and (head.get('ref') != binding['head'] or not isinstance(base, dict)
                   or base.get('ref') != binding['base']):
        return False
    for side, ref, sha in ((head, binding['head'], binding['head_sha']),
                           (base or {}, binding['base'], binding['base_sha'])):
        if ('ref' in side and side['ref'] != ref) or ('sha' in side and side['sha'] != sha):
            return False
        if 'repo' in side:
            repo = side['repo']
            if (not isinstance(repo, dict) or type(repo.get('id')) is not int or repo['id'] != rid
                    or ('full_name' in repo and repo['full_name'] != binding['repository'])):
                return False
    return True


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
    synthetic = _commit(client, binding, pr.get('merge_commit_sha'))
    rules = _rules(client, binding, branch)
    policy = _reviewed_merge_policy(root, binding)
    from .ci24_profiles import select, bind
    profile = select(root, binding['head_sha'], slug)
    bind(root, binding['head_sha'], profile)
    plan = {**binding, 'repository_id': rid, 'pr_id': _positive(pr.get('id')),
            'policy_sha256': policy.sha256, 'rules_sha256': rules,
            'ci24_provider': profile.id, 'synthetic_merge_sha': synthetic, 'atomic_base_guard': False,
            'expected_head_guard': True}
    return plan, policy


def _merged(client, binding, rid, pr):
    _require(pr.get('state') == 'closed' and pr.get('merged') is True, 'PR merge not independently observed')
    commit = _commit(client, binding, pr.get('merge_commit_sha'))
    _require(_remote_head(client, binding['repository'], binding['base']) == commit,
             'Current base is not the exact verified merge commit')
    _require(_repo(client, binding)[0] == rid, 'Merge readback repository identity changed')
    return {'head_sha': binding['head_sha'], 'base_sha': binding['base_sha'],
            'pr_number': binding['number'], 'merge_commit': commit, 'source_tree': binding['source_tree'],
            'repository_id': rid}


def _postmerge(client, binding, proof, root):
    """Observe exact push attempts separately; PR policy never implies push CI PASS."""
    from .delivery_github import _ci_candidate
    from .delivery_ci_evidence import verify_exact_attempts
    policy = load_policy(root, expected_repository=binding['repository'], expected_base=binding['base'])
    from .delivery_postmerge_policy import load_push_policy
    push_policy = load_push_policy(root, binding, policy, client)
    required = push_policy['required'] if push_policy is not None else policy.workflow_ids
    source = {**binding, 'head_sha': proof['merge_commit'], 'head': binding['base'],
              'head_repository': binding['repository']}
    exact_rows = {}
    pending_states = ('queued','in_progress','waiting','pending','requested')
    def validate(row):
        if not isinstance(row, dict):
            return None
        # Require explicit provider repository, event and attempt provenance.
        repo = row.get('repository') or {}; head_repo = row.get('head_repository') or {}
        if (repo.get('full_name') != binding['repository'] or head_repo.get('full_name') != binding['repository']
                or type(row.get('run_attempt')) is not int or row['run_attempt'] < 1 or row.get('event') != 'push'):
            return None
        if push_policy is not None and (repo.get('id') != proof['repository_id'] or
                                        head_repo.get('id') != proof['repository_id']):
            return None
        candidate = _ci_candidate(row, source, None, None)
        if candidate is not None:
            exact_rows[(candidate['id'], candidate['attempt'], candidate['workflow_id'])] = candidate
        return candidate
    records = []
    pending = {}
    for name, workflow_id in required.items():
        rows = client.exact_workflow_runs(binding['repository'], workflow_id, proof['merge_commit'], binding['base'], event='push')
        if isinstance(rows, list) and not rows:
            pending[name] = 'policy-workflow-mismatch'
        elif isinstance(rows, list) and len(rows) == 1:
            row = validate(rows[0])
            if row is not None and row['name'] == name and row['workflow_id'] == workflow_id:
                records.append(row)
    exact_rows.clear()
    evidence = verify_exact_attempts(client, binding['repository'], records, required, validate_run=validate)
    for row in records:
        matched = exact_rows.get((row['id'], row['attempt'], row['workflow_id']))
        if (row['status'] in pending_states and matched is not None
                and matched['status'] in pending_states):
            pending[row['name']] = 'run-not-successful'
    bindings = {row['name']: {'run_id': row['id'], 'attempt': row['attempt'],
                              'workflow_id': row['workflow_id']} for row in records}
    # Recheck the exact inventory after observing attempts; never promote a
    # historical attempt or newly ambiguous registration. Absent policy can
    # produce read-only observations but never a push-policy qualification.
    qualified = bool(push_policy is not None and evidence['verified'] and
                     all(r['jobs_skipped_or_neutral'] == 0 for r in evidence['runs']))
    if qualified:
        for row in evidence['runs']:
            latest = client.exact_workflow_runs(binding['repository'], row['workflow_id'], proof['merge_commit'], binding['base'], event='push')
            qualified = qualified and len(latest) == 1 and validate(latest[0]) is not None and (
                latest[0].get('id'), latest[0].get('run_attempt'), latest[0].get('status'), latest[0].get('conclusion')) == (
                row['run_id'], row['attempt'], 'completed', 'success')
        qualified = qualified and load_push_policy(root, binding, policy, client) == push_policy
    # An enrolled source-only gate must prove its own executed/reused capsule.
    # Provider push success remains mandatory and is never fabricated by reuse.
    from .source_reuse import observe as observe_source_reuse
    reuse = observe_source_reuse(root, client, binding, proof, push_policy, evidence)
    if reuse is not None:
        qualified = qualified and reuse['qualified']
    # Retry only a genuinely absent registration or a still-pending exact
    # run. Unknown identity, ambiguous inventories, completed failure, job
    # failures, provider errors and policy drift require explicit inspection.
    retryable = bool(push_policy is not None and not qualified and evidence['issues']
                     and all(pending.get(issue['workflow']) == issue['reason']
                             for issue in evidence['issues']))
    return {'state': 'POSTMERGE_PUSH_OBSERVED' if evidence['verified'] else 'POSTMERGE_PUSH_PENDING',
            'push_workflows_verified': evidence['verified'], 'exact_run_evidence': evidence,
            'postmerge_policy': push_policy, 'postmerge_policy_qualified': qualified,
            **({'source_reuse': reuse} if reuse is not None else {}),
            'postmerge_retryable': retryable, 'postmerge_run_bindings': bindings,
            'postmerge_observation': ('qualified' if qualified else 'pending' if retryable else
                                      'policy-absent' if push_policy is None else 'not-qualified')}


def run(operation, sid, root, *, approved=False, expected_plan=None, acknowledge_base_race=False,
        auth='auto', state_root=None, client=None, progress=None, display=False, durable=False,
        postmerge_checks=1, postmerge_interval=8):
    """Explicit continuation of an existing native session, not an apply route.

    Read-only routes never create a durable execution journal. The existing
    merge intent journal remains the sole write/recovery authority.
    """
    _require(type(postmerge_checks) is int and 1 <= postmerge_checks <= 60
             and type(postmerge_interval) is int and 1 <= postmerge_interval <= 120
             and (operation == 'postmerge' or postmerge_checks == 1),
             'Invalid bounded postmerge observation')
    root = Path(root)
    binding, record = _binding(sid, root, state_root)
    from .launcher_v4_lifecycle_graph import build_merge_continuation
    from .native_lifecycle_events import LifecycleObservation, lifecycle_observation
    from .lifecycle_live import lifecycle_display, lifecycle_notice
    graph = build_merge_continuation(operation, binding, record, approved=approved,
                                     acknowledged=acknowledge_base_race)
    # No durable journal for an unapproved or read-only query. CLI owns the
    # ordinary protected EXO path; injected/test clients may use memory only.
    obs = (lifecycle_observation(graph, Path(__file__).resolve().parents[1], root)
           if durable and graph.permissions['merge'] else LifecycleObservation(graph))
    def on_progress(value):
        if progress is not None:
            progress(value)
        if display:
            lifecycle_notice(str(value.get('state', '')))
    with (lifecycle_display(obs) if display else nullcontext()), obs:
        obs.observed('session', metadata={'session_id': sid, 'commit': binding['head_sha']})
        result = _run(operation, sid, root, binding, record, approved=approved,
                      expected_plan=expected_plan, acknowledge_base_race=acknowledge_base_race,
                      auth=auth, state_root=state_root, client=client, progress=on_progress, obs=obs,
                      postmerge_checks=postmerge_checks, postmerge_interval=postmerge_interval)
        ok = (result['state'] == 'MERGED_VERIFIED' or
              operation == 'postmerge' and result.get('postmerge_policy_qualified') is True or
              operation == 'merge-plan' and result['state'] == 'MERGE_PLAN_REQUIRES_FRESH_QUALIFICATION')
        obs.observed('reconcile', status='succeeded' if ok else 'blocked', rc=0 if ok else 2,
                     metadata={'session_id': sid, 'provider_state': result['state']})
        obs.finish(0 if ok else 2, status='succeeded' if ok else 'blocked')
        return {**result, 'lifecycle_plan': graph.to_dict(), 'execution_ref': obs.reference()}


def _run(operation, sid, root, binding, record, *, approved, expected_plan,
         acknowledge_base_race, auth, state_root, client, progress, obs,
         postmerge_checks=1, postmerge_interval=8):
    with obs.boundary('provider') as complete:
        client = client if client is not None else _client(auth)
        rid, _ = _repo(client, binding)
        live = _pr(client, binding, rid)
        complete(metadata={'session_id': sid, 'head_sha': binding['head_sha']})
    key = journal.pr_merge_key(record)
    previous = [x for x in record['intents'] if x['operation'] == 'pr_merge']
    if previous:
        retained = record.get('pr_merge_intent') or {}
        _require(len(previous) == 1 and retained.get('id') == previous[0]['id']
                 and retained.get('repository_id') == rid, 'Original merge provider identity differs')
    result = {'schema': 'devtool.delivery-pr-merge.v1', **binding, 'release_qualified': False,
              'device_qualified': False, 'remote_mutation_requested': False}
    if live.get('merged') is True:
        with obs.boundary('merge-readback') as complete:
            proof = _merged(client, binding, rid, live)
            _require(_binding(sid, root, state_root)[0] == binding, 'Merge readback source binding changed')
            if previous and retained.get('state') == 'confirmed':
                _require(retained.get('evidence') == proof, 'Merge readback conflicts with confirmed native receipt')
            complete(metadata={'session_id': sid, 'commit': proof['merge_commit'],
                               'provider_state': 'MERGED_OBSERVED'})
        if operation == 'merge' and previous:
            with obs.boundary('merge-confirm') as complete:
                _require(obs.plan.permissions['merge'] and expected_plan == retained.get('plan_sha256'),
                         'Reconcile the original exact merge intent with separate approval')
                obs.plan.authorize('merge-confirm')
                journal.confirm_intent(sid,'pr_merge',key,proof,state_root=state_root,
                                       expected_intent_id=previous[0]['id'])
                complete(metadata={'session_id': sid, 'commit': proof['merge_commit'],
                                   'merge_intent_id': previous[0]['id'], 'merge_plan_sha256': expected_plan})
        result.update(state='MERGED_VERIFIED', merge=proof)
        if operation == 'postmerge':
            with obs.boundary('postmerge') as complete:
                first_policy = None
                prior_runs = {}
                for check in range(postmerge_checks):
                    observed = _postmerge(client, binding, proof, root)
                    if check == 0:
                        first_policy = observed['postmerge_policy']
                    _require(observed['postmerge_policy'] == first_policy,
                             'Postmerge policy changed during observation')
                    current_runs = observed['postmerge_run_bindings']
                    _require(all(current_runs.get(name) == identity for name, identity in prior_runs.items()),
                             'Postmerge run identity changed during observation')
                    prior_runs.update(current_runs)
                    _require(_binding(sid, root, state_root)[0] == binding and
                             _merged(client, binding, rid, _pr(client, binding, rid)) == proof,
                             'Postmerge identity changed during observation')
                    result.update(observed, postmerge_checks_observed=check + 1)
                    if result['postmerge_policy_qualified'] or not result['postmerge_retryable']:
                        break
                    if check + 1 < postmerge_checks:
                        if progress:
                            progress({'state': 'POSTMERGE_PUSH_PENDING', 'repository': binding['repository'],
                                      'source_sha': proof['merge_commit'], 'branch': binding['base'], 'runs': []})
                        _postmerge_sleep(postmerge_interval)
                qualified = result['postmerge_policy_qualified'] is True
                complete(status='succeeded' if qualified else 'blocked', rc=0 if qualified else 2,
                         metadata={'session_id': sid, 'commit': proof['merge_commit'],
                                   'provider_state': result['state']})
        return result
    if operation in ('merge-status', 'postmerge') or previous:
        return {**result, 'state': 'MERGE_RECONCILIATION_REQUIRED' if previous else 'MERGE_NOT_OBSERVED'}
    with obs.boundary('merge-plan') as complete:
        plan, policy = _open_plan(client, binding, root)
        digest = journal._digest(plan)
        complete(metadata={'session_id': sid, 'head_sha': binding['head_sha']})
    result.update(plan_sha256=digest, plan=plan, state='MERGE_PLAN_REQUIRES_FRESH_QUALIFICATION')
    if operation == 'merge-plan':
        return result
    with obs.boundary('merge-approval') as complete:
        _require(obs.plan.permissions['merge'] and expected_plan == digest,
                 'Separate merge approval, exact plan SHA256 and base-race acknowledgement required')
        _require(record.get('resumable') is True, 'Existing session mutations require reconciliation')
        complete(metadata={'session_id': sid})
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
    from .native_lifecycle_events import required_ci_metadata
    with obs.boundary('required-ci') as complete:
        guard()
        ci = required_ci()
        complete(metadata=required_ci_metadata({'head_sha': binding['head_sha'], 'ci': ci}, sid))
    if progress:
        progress({'state':'MERGE_CI24_VERIFYING', 'repository':binding['repository'],
                  'source_sha':binding['head_sha'], 'branch':binding['head'], 'runs':[]})
    with obs.boundary('ci24') as complete:
        from .qualification_workflows import ci24_track
        from .lifecycle_live import ci24_display
        view = ci24_display(repository=binding['repository'], source_sha=binding['head_sha'],
                            pr_number=binding['number'], session_id=sid) if obs.presentation is not None else nullcontext()
        with view:
            ci24 = ci24_track(root, approved=False, pr_number=binding['number'], checks=1, interval=1, auth=auth)
        verification = ci24.get('verification') or {}
        latest = ci24.get('last_observation') or {}
        run_id = _positive(ci24.get('run_id'))
        workflow_id = _positive(ci24.get('workflow_id'))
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
        complete(metadata={'session_id': sid, 'run_id': run_id, 'run_attempt': attempt, 'head_sha': binding['head_sha']})
    with obs.boundary('final-ci') as complete:
        guard()
        final_ci = required_ci()
        complete(metadata=required_ci_metadata({'head_sha': binding['head_sha'], 'ci': final_ci}, sid))

    def attempt_matches(row, *, identity, attempt, wid, head, branch):
        return (type(row.get('id')) is int and row['id'] == identity and
                type(row.get('run_attempt')) is int and row['run_attempt'] == attempt and
                type(row.get('workflow_id')) is int and row['workflow_id'] == wid and
                row.get('event') == 'pull_request' and row.get('head_sha') == head and
                row.get('head_branch') == branch and
                all(type((row.get(k) or {}).get('id')) is int and
                    row[k]['id'] == rid and row[k].get('full_name') == binding['repository']
                    for k in ('repository', 'head_repository')) and
                row.get('status') == 'completed' and row.get('conclusion') == 'success')

    def required_attempt_guard():
        # Same registered runs verified by the final native observer; no new
        # poll/dispatch or cached-green fallback. Refuse reruns or new IDs.
        from .delivery_github import _ci_candidate
        for row in final_ci['runs']:
            remote = client.get_run(binding['repository'], row['id'])
            branch = remote.get('head_branch')
            match = _ci_candidate(remote, binding, {'number': binding['number']},
                                  plan['synthetic_merge_sha'])
            identity = dict(identity=row['id'], attempt=row['attempt'], wid=row['workflow_id'],
                            head=row['head_sha'], branch=branch)
            _require(branch in (binding['head'], str(binding['number'])) and match is not None
                     and match['name'] == row['name'] and _pr_association(remote, binding, rid, pr_id=plan['pr_id'], strict=False)
                     and (remote['head_sha'] == plan['synthetic_merge_sha'] or branch == binding['head'])
                     and attempt_matches(remote, **identity), 'Required CI run or attempt changed before merge')
            runs = client.exact_workflow_runs(binding['repository'], row['workflow_id'], row['head_sha'],
                                             branch, event='pull_request')
            _require(len(runs) == 1 and attempt_matches(runs[0], **identity)
                     and runs[0].get('name') == row['name'] and _pr_association(runs[0], binding, rid, pr_id=plan['pr_id'], strict=False)
                     and _ci_candidate(runs[0], binding, {'number': binding['number']}, plan['synthetic_merge_sha']) is not None,
                     'Required CI exact run inventory changed before merge')

    def ci24_guard():
        identity = dict(identity=run_id, attempt=attempt, wid=workflow_id,
                        head=binding['head_sha'], branch=binding['head'])
        rows = client.exact_workflow_runs(binding['repository'], workflow_id,
                                          binding['head_sha'], binding['head'], event='pull_request')
        _require(len(rows) == 1 and attempt_matches(rows[0], **identity)
                 and _pr_association(rows[0], binding, rid, pr_id=plan['pr_id'], strict=True),
                 'CI24 exact run inventory changed before merge')
        remote = client.get_run(binding['repository'], run_id)
        _require(attempt_matches(remote, **identity) and _pr_association(remote, binding, rid, pr_id=plan['pr_id'], strict=True),
                 'Verified CI24 run or attempt changed before merge')
    guard()
    required_attempt_guard()
    ci24_guard()
    if progress:
        progress({'state':'MERGE_WRITE_INTENT', 'repository':binding['repository'],
                  'source_sha':binding['head_sha'], 'branch':binding['head'], 'runs':[]})
    with obs.boundary('merge-intent') as complete:
        obs.plan.authorize('merge-intent')
        intent = journal.record_intent(sid, 'pr_merge', key, approved=True, state_root=state_root,
                                       request_sha256=digest, merge_repository_id=rid)
        complete(status='succeeded' if intent['new'] else 'blocked', rc=0 if intent['new'] else 2,
                 metadata={'session_id': sid, 'merge_intent_id': intent['intent_id'], 'merge_plan_sha256': digest})
    if not intent['new']:
        return {**result, 'state':'MERGE_RECONCILIATION_REQUIRED'}
    # A refusal after intent creation cannot authorize replay.
    with obs.boundary('merge-write') as complete:
        obs.plan.authorize('merge-write')
        guard()
        required_attempt_guard()
        ci24_guard()
        from .delivery_provider import merge_pr_once
        response = merge_pr_once(client, binding['repository'], binding['number'], binding['head_sha'])
        _require(isinstance(response, dict) and response.get('merged') is True,
                 'Merge response unconfirmed; reconcile original intent')
        complete(metadata={'session_id': sid, 'merge_intent_id': intent['intent_id'],
                           'provider_state': 'MERGE_RESPONSE_RECEIVED'})
    with obs.boundary('merge-readback') as complete:
        proof = _merged(client, binding, rid, _pr(client, binding, rid))
        _require(response.get('sha') == proof['merge_commit'], 'Merge response differs from independent readback')
        complete(metadata={'session_id': sid, 'commit': proof['merge_commit'],
                           'merge_intent_id': intent['intent_id']})
    with obs.boundary('merge-confirm') as complete:
        obs.plan.authorize('merge-confirm')
        journal.confirm_intent(sid,'pr_merge',key,proof,state_root=state_root,expected_intent_id=intent['intent_id'])
        complete(metadata={'session_id': sid, 'commit': proof['merge_commit'],
                           'merge_intent_id': intent['intent_id']})
    return {**result, 'state':'MERGED_VERIFIED', 'merge':proof, 'remote_mutation_requested':True}
