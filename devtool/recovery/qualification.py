"""Source-bound, opt-in post-recreation workflow and pull-request CI qualification.

All GitHub mutations require an exact repository/PR acknowledgement.  GitHub
Actions PR runs may have a synthetic merge SHA: prove association through the
run's pull_requests metadata rather than incorrectly comparing run.head_sha to
PR head SHA.  Legacy workflow IDs are never reused as replacement IDs.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
from pathlib import Path
import re
import time
import urllib.parse


def _core():
    from . import engine as cli
    return cli


def _utc(value):
    return dt.datetime.fromisoformat(value.replace('Z', '+00:00'))


def _ensure_restored(session, state):
    rr = _core()
    rr.require(state['stage'] in ('done', 'done-with-action-required', 'done-manual-attested'),
               'repository restoration must finish before CI qualification')
    rr.verify_pair(session, state)
    rr.require_independent_backup(session, state)
    live = rr.get_new_repo(state)
    rr.require(live['id'] == state['created_new_id'], 'replacement repository ID drifted')
    return live


def _branch_sources(repo, refs):
    """Read workflow source across restored branch SHAs, not historical registrations.

    The contents API must return a complete directory listing. A refused branch
    is an audit error, never silently reported as an empty directory.
    """
    rr = _core()
    names = [r for r in refs if r.startswith('refs/heads/')]
    rr.require(len(names) <= 200, 'over 200 branches; explicit audit partition required')
    found = {}
    gaps = []
    for ref in sorted(names):
        sha = refs[ref]
        rr.require(re.fullmatch(r'[0-9a-f]{40}', sha or '') is not None,
                   'non-SHA source ref: ' + ref)
        endpoint = 'repos/' + repo + '/contents/.github/workflows?ref=' + sha
        data = rr.api(endpoint, missing_ok=True)
        if data is None:
            continue
        rr.require(isinstance(data, list), 'unexpected workflow source directory response')
        for obj in data:
            path = obj.get('path', '')
            if obj.get('type') != 'file' or not path.endswith(('.yml', '.yaml')):
                continue
            rr.require(path.startswith('.github/workflows/') and
                       '/' not in path[len('.github/workflows/'):],
                       'workflow source path is not a direct workflow file')
            found.setdefault(path, []).append({'ref': ref, 'sha': sha,
                                                 'blob': obj.get('sha')})
    return found, gaps


def workflow_inventory(session):
    """Read-only discovery. Audit registrations separately from branch source."""
    rr = _core()
    state = rr.load_state(session)
    repo_info = _ensure_restored(session, state)
    repo = state['repo']
    refs = rr.live_refs(repo)
    # After recovery, ordinary merges/pushes may legitimately advance branch
    # tips (MMRL's N05F merge advanced `next`). This is a read-only *current*
    # workflow inventory, not another immutable restoration attestation. Preserve
    # immutable restoration expectations separately and report all differences.
    expected, _ = rr.expected_ref_mapping(state, session/'primary', refs)
    changes = []
    for ref in sorted(expected):
        wanted, actual = expected[ref], refs.get(ref)
        if actual != wanted:
            changes.append({'ref': ref, 'expected_sha': wanted, 'current_sha': actual,
                            'change': 'removed' if actual is None else 'advanced-or-replaced'})
    unexpected = sorted(set(refs) - set(expected) - set(state.get('fork_seed_refs', {})))
    for ref in unexpected:
        changes.append({'ref': ref, 'expected_sha': None,
                        'current_sha': refs[ref], 'change': 'added-after-restoration'})
    branch_files, gaps = _branch_sources(repo, refs)
    live = rr.collect(f'repos/{repo}/actions/workflows', key='workflows')
    original = rr.read_json(session/'primary'/'actions'/'workflows.json')
    registered = {w['path']: w for w in live if isinstance(w.get('path'), str)}
    original_paths = {w['path'] for w in original if w.get('state') != 'deleted'}
    default_ref = 'refs/heads/' + repo_info['default_branch']
    rows = []
    for path in sorted(set(branch_files) | original_paths | set(registered)):
        sources = branch_files.get(path, [])
        registration = registered.get(path)
        if registration and registration.get('state') == 'active':
            status = 'registered-active'
        elif registration:
            status = 'registered-inactive'
        elif not sources:
            status = 'source-missing'
        elif not any(s['ref'] == default_ref for s in sources):
            status = 'branch-only-unregistered'
        else:
            status = 'default-source-unregistered'
        rows.append({'path': path, 'status': status,
                     'source_branches': [s['ref'][len('refs/heads/'):] for s in sources],
                     'default_source_present': any(s['ref'] == default_ref for s in sources),
                     'registered_id': registration.get('id') if registration else None,
                     'registered_name': registration.get('name') if registration else None,
                     'original_registration': path in original_paths})
    return {'schema': 1, 'repository': repo, 'replacement_id': state['created_new_id'],
            'default_branch': repo_info['default_branch'],
            'actions_enabled': rr.api(f'repos/{repo}/actions/permissions').get('enabled'),
            'branches_checked': sum(1 for p in refs if p.startswith('refs/heads/')),
            'workflows': rows, 'scan_gaps': gaps,
            'restoration_snapshot_matches_current_refs': not bool(changes),
            'post_restoration_ref_changes': changes,
            'snapshot_note': ('Current sources are audited at observed branch SHAs. '
                              'Differences from the immutable recovery snapshot are not '
                              'accepted as restoration evidence.'),
            'note': 'Branch-only source is preserved but dispatch/registration and hosted success are separate.'}


def audit_workflows(session, *, record=False):
    rr = _core()
    if record:
        with rr.locked(session):
            result = workflow_inventory(session)
            rr.write_json(session/'workflow-registration-audit.json', result)
            report_path = session/'report.json'
            if report_path.is_file():
                report = rr.read_json(report_path)
                report['workflow_registration_audit'] = 'workflow-registration-audit.json'
                report['workflow_registration_audit_at'] = rr.now()
                rr.write_json(report_path, report)
    else:
        result = workflow_inventory(session)
    rr.log(f'WORKFLOW SOURCE AND REGISTRATION: {result["repository"]}', style='bold')
    for item in result['post_restoration_ref_changes']:
        rr.log(f'POST-RECOVERY REF {item["change"]}: {item["ref"]} '
               f'expected={item["expected_sha"]} current={item["current_sha"]}',
               style='yellow')
    for item in result['workflows']:
        rr.log(f'{item["status"]:31} {item["path"]}  '
               f'[{", ".join(item["source_branches"])}]',
               style='green' if item['status']=='registered-active' else 'yellow')
    return result


def _current_pr(repo, number):
    rr = _core()
    rr.require(isinstance(number, int) and number > 0, 'invalid pull request number')
    pr = rr.api(f'repos/{repo}/pulls/{number}')
    head = pr.get('head') or {}
    base = pr.get('base') or {}
    rr.require(pr.get('number') == number and
               re.fullmatch('[0-9a-f]{40}', head.get('sha') or '') and
               re.fullmatch('[0-9a-f]{40}', base.get('sha') or '') and
               isinstance(head.get('ref'), str) and isinstance(base.get('ref'), str),
               'PR identity or immutable head/base refs unavailable')
    # Historical, *read-only* CI evidence for a merged PR is meaningful, but
    # never qualifies a currently open PR or authorizes a retrigger. GitHub
    # preserves the merged PR's immutable source/base identity separately from
    # the later branch tip, so inspect that PR object rather than the live base.
    if pr.get('merged_at') is not None:
        rr.require(pr.get('state') == 'closed' and
                   isinstance(pr.get('merged_at'), str) and
                   bool(pr['merged_at']),
                   'merged PR has inconsistent closed/merge identity')
    return pr


def _same_pr_identity(pr, identity):
    return (pr.get('number') == identity['number'] and
            (pr.get('head') or {}).get('sha') == identity['head_sha'] and
            (pr.get('base') or {}).get('sha') == identity['base_sha'] and
            (pr.get('head') or {}).get('ref') == identity['head_ref'] and
            (pr.get('base') or {}).get('ref') == identity['base_ref'] and
            (pr.get('head', {}).get('repo') or {}).get('id') == identity['head_repo_id'])


def _identity(pr):
    return {'number':pr['number'], 'head_sha':pr['head']['sha'],
            'base_sha':pr['base']['sha'], 'head_ref':pr['head']['ref'],
            'base_ref':pr['base']['ref'],
            'head_repo_id':(pr['head'].get('repo') or {}).get('id')}


def _policy_from_base(repo, base_sha, path):
    rr = _core()
    rr.require(path == 'config/delivery-required-ci.json',
               'only the reviewed config/delivery-required-ci.json path is supported')
    endpoint = ('repos/' + repo + '/contents/' + path + '?ref=' +
                urllib.parse.quote(base_sha, safe=''))
    obj = rr.api(endpoint, missing_ok=True)
    if obj is None:
        return None, None
    rr.require(obj.get('type') == 'file' and obj.get('encoding') == 'base64' and
               isinstance(obj.get('content'), str),
               'required-CI policy must be a regular base64 GitHub file')
    try:
        raw = base64.b64decode(''.join(obj['content'].split()), validate=True)
    except (ValueError, base64.binascii.Error) as e:
        raise rr.Refused('required-CI policy returned malformed base64') from e
    rr.require(len(raw) <= 128*1024, 'required-CI policy file too large')
    try:
        policy = json.loads(raw)
    except (UnicodeError, json.JSONDecodeError) as e:
        raise rr.Refused('required-CI policy is not valid JSON') from e
    rr.require(isinstance(policy, dict) and policy.get('schema_version') == 1 and
               str(policy.get('repository', '')).lower() == repo.lower() and
               policy.get('event') == 'pull_request' and
               isinstance(policy.get('required_workflows'), list) and
               bool(policy.get('required_workflows')),
               'required-CI policy must be schema 1 for this repository and pull_request')
    return policy, hashlib.sha256(raw).hexdigest()


def _required_workflows(state, pr, explicit):
    rr = _core()
    policy, policy_sha = _policy_from_base(state['repo'], pr['base']['sha'],
                                           'config/delivery-required-ci.json')
    if policy:
        rr.require(policy.get('base_branch') == pr['base']['ref'],
                   'required-CI policy targets a different base branch')
        from ..delivery_ci_policy import _validate, DeliveryCIPolicyError
        try:
            verified_policy = _validate(policy, expected_repository=state['repo'],
                                        expected_base=pr['base']['ref'], digest=policy_sha)
        except DeliveryCIPolicyError as exc:
            raise rr.Refused(str(exc)) from exc
        require_names = list(verified_policy.names)
        policy_ids = verified_policy.workflow_ids
        # Explicit caller scope cannot silently weaken or replace a repository policy.
        if explicit:
            rr.require(set(require_names) <= set(explicit),
                       'explicit required workflows cannot weaken the on-branch Devtool policy')
            names = list(dict.fromkeys([*require_names, *explicit]))
        else:
            names = require_names
        origin = 'verified-base-policy'
    else:
        rr.require(bool(explicit),
                   'no config/delivery-required-ci.json at PR base; provide --required-workflow '
                   'for each reviewed CI workflow (no automatic guessing)')
        names = list(dict.fromkeys(explicit))
        origin = 'explicit-operator-selection'
        policy_ids = {}
    rr.require(0 < len(names) <= 30 and all(isinstance(n, str) and 0 < len(n) <= 200 for n in names),
               'expected 1–30 nonempty workflow identifiers')
    return names, origin, policy_sha, policy_ids


def _prove_recreated_workflow(session, state, workflow, original_id, base_blob, base_branch):
    """A historical ID is not interchangeable with a same-name registration.

    Bind the new registration to the original archived ID/path/name and an
    unchanged workflow blob from the verified original source.  This is an
    observation-only migration proof, never a policy edit or run-ID rewrite.
    """
    rr = _core()
    backup = session / 'primary'
    original = rr.read_json(backup / 'actions' / 'workflows.json')
    rr.require(isinstance(original, list) and all(isinstance(w, dict) for w in original),
               'original workflow inventory unavailable')
    rows = [w for w in original if w.get('id') == original_id]
    rr.require(len(rows) == 1 and rows[0].get('state') != 'deleted' and
               rows[0].get('name') == workflow['name'] and rows[0].get('path') == workflow['path'],
               'required workflow ID differs without exact original registration identity')
    refs = rr.read_json(backup / 'source-refs.json')
    source_sha = refs.get('refs/heads/' + base_branch)
    rr.require(isinstance(source_sha, str) and re.fullmatch(r'[0-9a-f]{40}', source_sha),
               'recreated workflow requires verified original base source')
    mirror = rr.restored_source(session)
    tree = rr.run(['git', '--git-dir', mirror, 'ls-tree', source_sha, '--', workflow['path']]).stdout.splitlines()
    rr.require(len(tree) == 1, 'recreated workflow missing from verified original base')
    fields, sep, path = tree[0].partition('\t')
    parts = fields.split()
    rr.require(sep and path == workflow['path'] and len(parts) == 3 and
               parts[0] in ('100644', '100755') and parts[1] == 'blob' and parts[2] == base_blob,
               'recreated workflow source differs from verified original base')
    # If a prior registry audit bound this path at the original default, it
    # must agree with the registration identity. The original base may be a
    # non-default branch with a different workflow blob; that branch has its
    # own independently verified source proof above.
    mapping = state.get('workflow_id_mapping', {})
    rr.require(isinstance(mapping, dict), 'invalid recorded workflow ID mapping')
    if workflow['path'] in mapping:
        row = mapping[workflow['path']]
        rr.require(isinstance(row, dict) and row.get('original_id') == original_id and
                   row.get('registered_id') == workflow['id'] and row.get('name') == workflow['name'] and
                   row.get('repository_id') == state['created_new_id'],
                   'recreated workflow differs from recorded registration identity')
    return {'original_id': original_id, 'registered_id': workflow['id'],
            'original_base_sha': source_sha, 'source_blob': base_blob,
            'repository_id': state['created_new_id'], 'path': workflow['path']}


def _resolve_workflows(session, state, specifiers, base_sha, base_branch, policy_ids):
    rr = _core()
    repo = state['repo']
    all_live = rr.collect(f'repos/{repo}/actions/workflows', key='workflows', strict_count=True)
    rr.require(isinstance(all_live, list) and all(isinstance(w, dict) and
               type(w.get('id')) is int and w['id'] > 0 and isinstance(w.get('path'), str)
               for w in all_live), 'invalid live workflow registry')
    rr.require(len({w['id'] for w in all_live}) == len(all_live) and
               len({w['path'] for w in all_live}) == len(all_live),
               'duplicate live workflow registry identity')
    matched = []
    for identifier in specifiers:
        matches = [w for w in all_live if w.get('path') == identifier or
                   w.get('name') == identifier]
        rr.require(len(matches) == 1, f'required workflow absent or ambiguous: {identifier}')
        wf = matches[0]
        rr.require(wf.get('state') == 'active' and isinstance(wf.get('id'), int),
                   f'required workflow not enabled or missing ID: {identifier}')
        rr.require(re.fullmatch(r'\.github/workflows/[^/\\]+\.ya?ml', wf['path']) and
                   wf['path'].split('/')[-1] not in ('.yml', '.yaml'),
                   f'workflow has unexpected source path: {identifier}')
        source_endpoint = (f'repos/{repo}/contents/' +
                           urllib.parse.quote(wf['path'],safe='/') + '?ref=' + base_sha)
        source = rr.api(source_endpoint,missing_ok=True)
        rr.require(isinstance(source,dict) and source.get('type')=='file' and
                   source.get('path')==wf['path'] and
                   re.fullmatch(r'[0-9a-f]{40}', source.get('sha') or ''),
                   f'required workflow not source-proven at exact PR base {base_sha}: {identifier}')
        entry = {'name':wf['name'], 'path':wf['path'], 'id':wf['id'],
                 'base_source_blob':source['sha']}
        if identifier in policy_ids:
            policy_id = policy_ids[identifier]
            rr.require(wf.get('name') == identifier, 'required workflow name differs from committed policy')
            entry['policy_workflow_id'] = policy_id
            if wf['id'] != policy_id:
                rr.require(not any(w['id'] == policy_id for w in all_live),
                           'original policy workflow ID belongs to another live registration')
                entry['recreated_workflow_proof'] = _prove_recreated_workflow(
                    session, state, wf, policy_id, source['sha'], base_branch)
        matched.append(entry)
    rr.require(len({w['id'] for w in matched}) == len(matched),
               'multiple policy entries point to one workflow; remove duplicate selections')
    return matched


def _runs(repo, workflow_id):
    rr = _core()
    endpoint = f'repos/{repo}/actions/workflows/{workflow_id}/runs?event=pull_request'
    # A restored repository may have many historical PR runs. Never silently
    # decide from a truncated response; ask for narrower evidence instead.
    return rr.collect(endpoint, key='workflow_runs', limit_pages=10, strict_count=True)


def _associated_with_pr(run, pr, workflow, replacement_id, *, not_before=None, require_exact_base=False):
    if (type(run.get('id')) is not int or run['id'] <= 0 or
        type(run.get('run_attempt')) is not int or run['run_attempt'] <= 0 or
        run.get('workflow_id') != workflow['id'] or
        run.get('event') != 'pull_request' or
        run.get('status') not in ('queued','in_progress','completed','requested','waiting','pending')):
        return False
    if (run.get('path') or '').split('@',1)[0] != workflow['path']:
        return False
    repository = run.get('repository') or {}
    if repository.get('id') != replacement_id:
        return False
    if not_before and (not run.get('created_at') or
                       _utc(run['created_at']) < _utc(not_before) - dt.timedelta(seconds=5)):
        return False
    for linked in run.get('pull_requests') or []:
        if linked.get('number') != pr['number']:
            continue
        head = linked.get('head') or {}
        base = linked.get('base') or {}
        if head.get('sha') != pr['head']['sha']:
            continue
        if base.get('ref') != pr['base']['ref'] or (
                base.get('sha') is not None and base['sha'] != pr['base']['sha']):
            continue
        if require_exact_base and (base.get('sha') != pr['base']['sha'] or
                head.get('ref') != pr['head']['ref'] or
                (base.get('repo') or {}).get('id') != replacement_id or
                (head.get('repo') or {}).get('id') != replacement_id or
                not re.fullmatch(r'[0-9a-f]{40}', run.get('head_sha') or '')):
            continue
        # run.head_sha may be the synthetic refs/pull/N/merge SHA; do not
        # require it to equal the PR source branch SHA.
        return True
    return False


def _run_jobs(repo, run_id, attempt):
    rr = _core()
    jobs = rr.collect(f'repos/{repo}/actions/runs/{run_id}/attempts/{attempt}/jobs',
                      key='jobs', strict_count=True)
    rr.require(isinstance(jobs, list) and all(isinstance(j, dict) and
               type(j.get('id')) is int and j['id'] > 0 and
               j.get('run_id', run_id) == run_id and j.get('run_attempt', attempt) == attempt
               for j in jobs), 'Actions jobs lack exact run/attempt identity')
    rr.require(len({j['id'] for j in jobs}) == len(jobs), 'duplicate Actions job identity')
    return [{'id':j.get('id'), 'name':j.get('name'), 'status':j.get('status'),
             'conclusion':j.get('conclusion')} for j in jobs]


def _matching_runs(state, pr, workflow, *, not_before, require_exact_base):
    rows = _runs(state['repo'], workflow['id'])
    if require_exact_base:
        _core().require(all(isinstance(r, dict) for r in rows), 'malformed Actions run inventory')
    matches = [r for r in rows
               if _associated_with_pr(r, pr, workflow, state['created_new_id'],
                                      not_before=not_before, require_exact_base=require_exact_base)]
    matches.sort(key=lambda x: (x.get('created_at') or '', int(x.get('id') or 0)), reverse=True)
    if require_exact_base:
        _core().require(len({r['id'] for r in matches}) == len(matches),
                        'duplicate matching Actions run identity')
    return matches


def _same_exact_run(observed, selected, state, pr, workflow, *, not_before):
    """Bind each authoritative run readback to the selected exact PR attempt."""
    if not isinstance(observed, dict) or not _associated_with_pr(
            observed, pr, workflow, state['created_new_id'], not_before=not_before,
            require_exact_base=True):
        return False
    return all(observed.get(key) == selected.get(key) for key in
               ('id', 'workflow_id', 'run_attempt', 'head_sha', 'status', 'conclusion', 'created_at'))


def _exact_run_source(state, run, pr):
    """A distinct run SHA must be the exact base/head synthetic merge commit."""
    if run['head_sha'] == pr['head']['sha']:
        return True
    obj = _core().api(f"repos/{state['repo']}/git/commits/{run['head_sha']}")
    parents = obj.get('parents') if isinstance(obj, dict) else None
    return bool(isinstance(obj, dict) and obj.get('sha') == run['head_sha'] and
                isinstance(parents, list) and all(isinstance(p, dict) for p in parents) and
                [p.get('sha') for p in parents] == [pr['base']['sha'], pr['head']['sha']])


def _exact_job_scope(jobs, policy):
    """Corroborate all declared static jobs and allow only source-bound skips."""
    if policy is None:
        return bool(jobs) and all(j['status'] == 'completed' and j['conclusion'] == 'success'
                                  for j in jobs), []
    rr = _core()
    rr.require(isinstance(policy, dict) and set(policy) == {'required', 'conditional'} and
               all(isinstance(policy[k], list) and all(isinstance(name, str) and name for name in policy[k])
                   for k in ('required', 'conditional')), 'invalid reviewed static job policy')
    required, conditional = set(policy['required']), set(policy['conditional'])
    rr.require(bool(required) and not required & conditional and
               len(required) == len(policy['required']) and len(conditional) == len(policy['conditional']),
               'ambiguous reviewed static job roster')
    names = [j['name'] for j in jobs]
    if (not all(isinstance(name, str) for name in names) or len(names) != len(set(names)) or
            set(names) != required | conditional):
        return False, []
    skipped = []
    for job in jobs:
        if job['status'] != 'completed':
            return False, []
        if job['conclusion'] == 'success':
            continue
        if job['name'] in conditional and job['conclusion'] == 'skipped':
            skipped.append(job['name'])
        else:
            return False, []
    return True, sorted(skipped)


def _evaluate(state, pr, expected, *, not_before=None, require_exact_base=False, progress=None):
    result = []
    for index, workflow in enumerate(expected, 1):
        if progress is not None:
            progress(index, len(expected))
        matches = _matching_runs(state, pr, workflow, not_before=not_before,
                                 require_exact_base=require_exact_base)
        current = matches[0] if matches else None
        successful = bool(current and current.get('status') == 'completed' and
                          current.get('conclusion') == 'success')
        exact = None
        jobs = []
        terminal = bool(current and current.get('status') == 'completed' and
                        current.get('conclusion') in ('success', 'failure', 'cancelled', 'timed_out',
                                                      'action_required', 'neutral', 'skipped', 'stale', 'startup_failure'))
        if terminal and require_exact_base:
            # The list is a discovery surface, not proof that the selected run
            # remains the current exact attempt while we collect its jobs.
            endpoint = f"repos/{state['repo']}/actions/runs/{current['id']}"
            def readback():
                return _same_exact_run(_core().api(endpoint), current, state, pr, workflow,
                                       not_before=not_before)
            exact = readback() and _exact_run_source(state, current, pr)
            if exact:
                if successful:
                    jobs = _run_jobs(state['repo'], current['id'], current['run_attempt'])
                latest = _matching_runs(state, pr, workflow, not_before=not_before,
                                        require_exact_base=True)
                exact = bool(latest and _same_exact_run(latest[0], current, state, pr, workflow,
                                                       not_before=not_before) and readback())
        elif successful:
            jobs = _run_jobs(state['repo'], current['id'], current['run_attempt'])
        all_jobs_pass = bool(jobs) and all(j['status'] == 'completed' and
                                           j['conclusion'] == 'success' for j in jobs)
        scope_pass, skipped = (_exact_job_scope(jobs, workflow.get('job_policy'))
                               if require_exact_base else (all_jobs_pass, []))
        entry = {'workflow': workflow, 'status': current.get('status') if current else 'missing',
                 'conclusion': current.get('conclusion') if current else None,
                 'run_id': current.get('id') if current else None,
                 'run_attempt': current.get('run_attempt') if current else None,
                 'run_head_sha': current.get('head_sha') if current else None,
                 'url': current.get('html_url') if current else None,
                 'jobs': jobs, 'jobs_verified_success': all_jobs_pass,
                 'verified_success': bool(successful and scope_pass and
                                          (not require_exact_base or exact is True))}
        if require_exact_base:
            entry['job_scope_verified'] = scope_pass
            entry['source_declared_skipped_jobs'] = skipped
            entry['all_jobs_executed_successfully'] = all_jobs_pass
            entry['terminal_nonpassing_verified'] = bool(terminal and exact is True and not entry['verified_success'])
            entry['exact_run_verified'] = exact is True
            entry['exact_run_verification'] = ('verified' if exact is True else
                                               'drift-or-inconsistent-provider-evidence' if exact is False else
                                               'not-terminal-or-not-registered')
        result.append(entry)
    return result


def _events_since(repo, number, actor, started):
    rr = _core()
    events = rr.collect(f'repos/{repo}/issues/{number}/events')
    return [e.get('event') for e in events if e.get('event') in ('closed','reopened') and
            (e.get('actor') or {}).get('login', '').lower() == actor.lower() and
            e.get('created_at') and
            _utc(e['created_at']) >= _utc(started) - dt.timedelta(seconds=5)]


def _retrigger(session, state, pr, expected, acknowledgement):
    rr = _core()
    repo = state['repo']
    number = pr['number']
    rr.require(acknowledgement == f'{repo}#{number}',
               f'PR close/reopen requires --ack-retrigger {repo}#{number}')
    rr.require(pr['state'] in ('open','closed') and pr.get('merged_at') is None,
               'PR cannot be retriggered after merge')
    key = str(number)
    record = state.setdefault('pr_ci_retriggers', {}).get(key)
    identity = _identity(pr)
    desired = sorted(w['path'] for w in expected)
    workflow_bindings = sorted((w['path'], w['id'], w['base_source_blob']) for w in expected)
    workflow_bindings = [list(row) for row in workflow_bindings]
    if record is None:
        rr.require(pr['state'] == 'open', 'initial PR retrigger requires an open PR')
        actor = rr.api('user').get('login')
        rr.require(isinstance(actor,str) and actor, 'authenticated GitHub actor missing')
        record = {'schema':1, 'phase':'intent', 'identity':identity,
                  'required_paths': desired, 'workflow_bindings':workflow_bindings,
                  'actor':actor, 'started_at':rr.now(),
                  'approver': acknowledgement}
        state['pr_ci_retriggers'][key] = record
        rr.save_state(session,state)
    else:
        rr.require(record.get('identity') == identity and record.get('required_paths') == desired and
                   record.get('approver') == acknowledgement and
                   ('workflow_bindings' not in record or record['workflow_bindings'] == workflow_bindings),
                   'PR head/base or approved required-CI policy changed during retrigger')
        rr.require(rr.api('user').get('login', '').lower() == record.get('actor', '').lower(),
                   'authenticated GitHub account differs from original retrigger actor')
    if record['phase'] == 'reopened':
        rr.require(pr['state'] == 'open', 'journaled reopened PR is no longer open')
        return record
    events = _events_since(repo, number, record['actor'], record['started_at'])
    if pr['state'] == 'open' and 'reopened' in events:
        rr.require('closed' in events,
                   'reopened event found without the matching close event')
        record['phase'] = 'reopened'
        record['completed_at'] = rr.now()
        rr.save_state(session,state)
        return record
    if pr['state'] == 'open':
        rr.require(record['phase'] == 'intent' and 'closed' not in events,
                   'PR is open but a previous close/reopen cannot be safely reconciled')
        rr.api(f'repos/{repo}/pulls/{number}',method='PATCH',payload={'state':'closed'})
        record['phase'] = 'closed'
        rr.save_state(session,state)
    else:
        rr.require('closed' in events or record['phase'] == 'closed',
                   'closed PR lacks this transaction close provenance')
        record['phase'] = 'closed'
        rr.save_state(session,state)
    updated = _current_pr(repo,number)
    rr.require(_same_pr_identity(updated, identity) and updated['state'] == 'closed',
               'PR is not closed at the approved immutable source; do not reopen blindly')
    rr.api(f'repos/{repo}/pulls/{number}',method='PATCH',payload={'state':'open'})
    updated = _current_pr(repo,number)
    rr.require(updated['state'] == 'open' and _same_pr_identity(updated,identity),
               'reopening PR failed or changed its head/base; journal preserved')
    record['phase'] = 'reopened'
    record['completed_at'] = rr.now()
    rr.save_state(session,state)
    return record


def _persist_result(session, state, identity, entries, source, policy_sha, *,
                    retrigger=None, merged_at=None):
    rr = _core()
    verified = all(e['verified_success'] for e in entries)
    historical = merged_at is not None
    scope = {'pr':identity['number'], 'head_sha':identity['head_sha'],
             'base_sha':identity['base_sha'], 'base_branch':identity['base_ref'],
             'event':'pull_request', 'source':source, 'policy_sha256':policy_sha,
             'retrigger':bool(retrigger), 'retrigger_at':retrigger.get('started_at') if retrigger else None,
             'workflows':entries, 'verified_success':verified, 'checked_at':rr.now(),
             'historical_merged_pr':historical, 'merged_at':merged_at,
             'live_pr_qualification':bool(verified and not historical),
             'release_qualification':False}
    key = 'historical_merged_pr_ci_evidence' if historical else 'pr_ci_qualifications'
    state.setdefault(key,{})[str(identity['number'])] = scope
    rr.save_state(session,state)
    report = rr.read_json(session/'report.json')
    report.setdefault(key,{})[str(identity['number'])] = scope
    # A merged PR may have passed the same CI before merge, but cannot be
    # retroactively classified as an *open* PR ready to merge.
    merged_numbers = set(state.get('historical_merged_pr_ci_evidence', {}))
    report['required_ci_qualified_for'] = sorted(int(k) for k,v in
                                                 state.get('pr_ci_qualifications',{}).items()
                                                 if k not in merged_numbers and
                                                 v.get('verified_success') and
                                                 not v.get('historical_merged_pr'))
    report['ci_execution'] = (
        'Verified historical PR runs at their recorded head/base; not live merge eligibility'
        if historical and verified else
        'Merged PR historical CI evidence incomplete; not live merge eligibility'
        if historical else
        'Verified explicitly scoped PR workflows at their restored PR HEAD and base'
        if verified else
        'PR hosted checks not yet qualified; see pr_ci_qualifications')
    report['fully_operationally_verified'] = False
    if verified and not historical:
        from . import external_dependencies
        credential_unverified=(external_dependencies.applies(state['repo']) and
                               state.get('credential_recovery_status')!='verified') or (
                               state.get('credential_recovery_status') not in (None,'verified'))
        report['recovery_classification'] = ('RESTORED_WITH_ACTION_REQUIRED' if credential_unverified else
            'RESTORED_SCOPED_PR_CI_QUALIFIED_HISTORICAL_LIMITATIONS_REMAIN')
    rr.write_json(session/'report.json',report)
    return scope


def qualify_pr(session, *, number, required=(), ack_retrigger=None, watch=False,
               timeout_seconds=1800, poll_seconds=15):
    """Read-only by default; explicitly approved, journaled PR close/reopen when requested."""
    rr = _core()
    rr.require(60 <= timeout_seconds <= 7200, 'CI watch timeout must be 60–7200 seconds')
    rr.require(5 <= poll_seconds <= 120, 'CI watch polling must be 5–120 seconds')
    with rr.locked(session):
        state = rr.load_state(session)
        _ensure_restored(session,state)
        rr.require(rr.api(f'repos/{state["repo"]}/actions/permissions').get('enabled') is True,
                   'Actions are disabled; finish safe activation first')
        pr = _current_pr(state['repo'], number)
        merged_at = pr.get('merged_at')
        if merged_at is not None:
            rr.require(ack_retrigger is None and not watch,
                       'merged PR supports read-only historical CI evidence only; '
                       'retrigger/watch is forbidden')
        else:
            rr.require(pr['state'] == 'open' or bool(ack_retrigger),
                       'qualification requires an open PR')
        identity = _identity(pr)
        names,origin,policy_sha,policy_ids = _required_workflows(state,pr,tuple(required))
        expected = _resolve_workflows(session,state,names,pr['base']['sha'],pr['base']['ref'],policy_ids)
        existing = state.get('pr_ci_retriggers',{}).get(str(number))
        if ack_retrigger is not None:
            before = _evaluate(state,pr,expected)
            rr.require(not all(x['verified_success'] for x in before) or existing,
                       'all required checks already passed; no need to close/reopen this PR')
            record = _retrigger(session,state,pr,expected,ack_retrigger)
            pr = _current_pr(state['repo'],number)
            rr.require(_same_pr_identity(pr,identity) and pr['state']=='open',
                       'PR changed after retrigger')
        else:
            record = existing if existing and existing.get('phase')=='reopened' else None
            if record:
                rr.require(record.get('identity') == identity and
                           record.get('required_paths') == sorted(w['path'] for w in expected) and
                           ('workflow_bindings' not in record or record['workflow_bindings'] ==
                            [list(row) for row in sorted((w['path'],w['id'],w['base_source_blob']) for w in expected)]),
                           'PR head/base or workflow identity changed since prior retrigger; refuse stale evidence')
        deadline=time.monotonic()+timeout_seconds
        while True:
            entries=_evaluate(state,pr,expected,
                              not_before=record['started_at'] if record else None)
            live_pr=_current_pr(state['repo'],number)
            live_registry=rr.collect(f'repos/{state["repo"]}/actions/workflows',key='workflows',strict_count=True)
            rr.require(all(sum(1 for row in live_registry if row.get('id')==wf['id'] and
                               row.get('name')==wf['name'] and row.get('path')==wf['path'] and
                               row.get('state')=='active')==1 and
                           sum(1 for row in live_registry if row.get('id')==wf['id'] or
                               row.get('path')==wf['path'] or row.get('name')==wf['name'])==1
                           for wf in expected), 'workflow registration drifted while qualifying CI')
            rr.get_new_repo(state)
            rr.require(_same_pr_identity(live_pr,identity) and
                       live_pr.get('merged_at') == merged_at and
                       live_pr['state'] == ('closed' if merged_at is not None else 'open'),
                       'PR head/base/state drifted while qualifying CI')
            scope=_persist_result(session,state,identity,entries,origin,policy_sha,
                                  retrigger=record,merged_at=merged_at)
            for item in entries:
                rr.log(f'{item["workflow"]["name"]}: '
                       f'{item["status"]}/{item["conclusion"] or "pending"} '
                       f'run={item["run_id"]}',
                       style='green' if item['verified_success'] else 'yellow')
            if scope['verified_success']:
                if merged_at is not None:
                    rr.log(f'MERGED PR #{number}: HISTORICAL HOSTED CI EVIDENCE VERIFIED '
                           f'@ {identity["head_sha"]} (NOT live/release acceptance)',
                           style='bold green')
                else:
                    rr.log(f'PR #{number}: ALL SCOPED REQUIRED HOSTED CHECKS VERIFIED '
                           f'@ {identity["head_sha"]}',style='bold green')
                return scope
            if not watch or time.monotonic() >= deadline:
                return scope
            time.sleep(poll_seconds)
