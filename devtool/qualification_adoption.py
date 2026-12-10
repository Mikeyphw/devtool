"""QRE10: read-only consumer migration and fresh-only shadow qualification.

No workflow, branch protection, policy, remote ref or qualification receipt is
mutated. The existing committed policy and exact provider evidence remain the
sole admission authorities. Candidate JSON is intentionally non-authoritative.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
import json
import os
from pathlib import Path
import stat
from urllib.parse import quote

from . import source_reuse as s, ci24_profiles
from .delivery_ci_policy import POLICY_PATH as PR_POLICY, _validate
from .delivery_postmerge_policy import POLICY_PATH as PUSH_POLICY, load_push_policy
from .delivery_pr_merge import _postmerge
from .delivery_provider import request_json
from .github_actions import GitHubActionsClient, resolve_token

SCHEMA = 'devtool.qualification-adoption.v1'
MAX_WORKFLOWS = 128
REVIEW_FIELDS = {'id', 'workflow_path', 'job', 'step', 'image', 'image_id', 'argv',
                 'input_contract', 'submodules', 'build_inputs', 'qualification_needs'}


def encode(value):
    return (json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False,
                       separators=(',', ':')) + '\n').encode('ascii')


def checked_head(root, source):
    s.need(s.match(s.SHA, source) and s.git(root, 'rev-parse', 'HEAD') == source
           and not s.git_bytes(root, 'status', '--porcelain', offline=True),
           'Adoption requires exact clean source checkout')


def repository_identity(client, repository, repository_id, branch, source, root):
    s.need(s.match(s.SLUG, repository) and s.positive(repository_id)
           and s.match(s.BRANCH, branch) and '..' not in branch,
           'Invalid adoption identity')
    policy = {'repository': repository, 'repository_id': repository_id}
    s.need(s.repository_matches(client._get('/repos/' + repository), policy),
           'Adoption repository identity differs')
    identity, _ = s.commit_identity(client, policy, source)
    s.need(identity == s.tree(root, source), 'Adoption tree differs')
    return identity


def protection(client, repository, branch, source):
    """Compare exact provider protection snapshots, never infer absent rules."""
    path = f'/repos/{repository}/branches/{quote(branch, safe="")}'
    row = client._get(path)
    s.need(row.get('name') == branch and (row.get('commit') or {}).get('sha') == source
           and type(row.get('protected')) is bool, 'Adoption branch identity or protection unavailable')
    rules = request_json(client, 'GET', f'/repos/{repository}/rules/branches/{quote(branch, safe="")}')
    s.need(isinstance(rules, list) and len(rules) < 100 and all(isinstance(r, dict) for r in rules),
           'Incomplete effective rules inventory')
    classic = row.get('protection')
    s.need(isinstance(classic, dict) and type(classic.get('enabled')) is bool,
           'Classic protection state unavailable')
    if classic['enabled']:
        classic = client._get(path + '/protection')
        s.need(isinstance(classic, dict) and 'required_status_checks' in classic
               and 'required_pull_request_reviews' in classic, 'Incomplete classic protection')
    else:
        checks = classic.get('required_status_checks')
        s.need(isinstance(checks, dict) and checks.get('enforcement_level') == 'off'
               and checks.get('contexts') == [] and checks.get('checks') == [],
               'Unverified disabled classic protection')
    s.need(row['protected'] == bool(rules or row['protection']['enabled']),
           'Inconsistent effective branch protection')
    ids = {rule.get('ruleset_id') for rule in rules}
    s.need(all(s.positive(i) for i in ids), 'Invalid effective ruleset identity')
    reviewed = []
    for i in sorted(ids):
        detail = client._get(f'/repos/{repository}/rulesets/{i}')
        s.need(detail.get('id') == i and detail.get('enforcement') == 'active'
               and isinstance(detail.get('rules'), list) and isinstance(detail.get('bypass_actors'), list),
               'Incomplete ruleset review')
        for rule in rules:
            if rule['ruleset_id'] == i:
                s.need(any(isinstance(r, dict) and r.get('type') == rule.get('type')
                           and r.get('parameters') == rule.get('parameters') for r in detail['rules']),
                       'Effective ruleset changed')
        reviewed.append({k: detail.get(k) for k in ('id', 'enforcement', 'rules', 'bypass_actors', 'conditions')})
    return s.digest(encode({'protected': row['protected'], 'classic': classic,
                            'rules': sorted(rules, key=encode), 'rulesets': reviewed}))


def required_policies(root, client, repository, branch, source):
    raw = s.blob(root, source, PR_POLICY)
    if raw is None:
        return None, None
    pr = _validate(s.strict_json(raw), expected_repository=repository,
                   expected_base=branch, digest=s.digest(raw))
    push = load_push_policy(root, {'head_sha': source, 'repository': repository, 'base': branch}, pr, client)
    return pr, push


def inventory(root, source, client, repository, branch, push):
    raw = s.git_bytes(root, 'ls-tree', '-rz', source, '--', '.github/workflows', offline=True)
    entries = raw.split(b'\0')[:-1]
    s.need(len(entries) <= MAX_WORKFLOWS, 'Oversized workflow inventory')
    registered = client.workflows(repository)
    s.need(isinstance(registered, list) and len(registered) <= 512
           and all(isinstance(w, dict) and s.positive(w.get('id')) for w in registered)
           and len({w['id'] for w in registered}) == len(registered), 'Ambiguous workflow registrations')
    result = []
    for entry in entries:
        _, sep, path = entry.partition(b'\t')
        s.need(sep, 'Invalid workflow inventory')
        path = path.decode('utf-8')
        if not s.match(s.WORKFLOW, path):
            continue
        item = {'path': path, 'state': 'MANUAL_REVIEW_REQUIRED', 'jobs': []}
        try:
            content = s.blob(root, source, path, limit=512*1024)
            doc = s.graph_document(content)
            name = doc.get('name')
            matches = [w for w in registered if w.get('path') == path]
            item['sha256'] = s.digest(content)
            if len(matches) == 1 and matches[0].get('name') == name and matches[0].get('state') == 'active':
                item['workflow_id'] = matches[0]['id']
                if s.text(name):
                    item['workflow_name'] = name
            jobs = doc.get('jobs')
            s.need(isinstance(jobs, dict) and len(jobs) <= 64
                   and all(s.match(s.JOB_KEY, k) and isinstance(v, dict) for k, v in jobs.items()),
                   'Unreviewed job inventory')
            shape = (doc.get('on') == {'push': {'branches': [branch]}, 'pull_request': {'branches': [branch]}}
                     and 'workflow_id' in item and doc.get('permissions') == s.READ_PERMISSIONS)
            exact = bool(shape and push and push['required'].get(name) == item.get('workflow_id'))
            for key, job in sorted(jobs.items()):
                steps = job.get('steps', [])
                native = isinstance(steps, list) and any(isinstance(step, dict) and isinstance(step.get('run'), str)
                         and step['run'].startswith('python3 -I -B -m devtool.source_reuse --gate ') for step in steps)
                sensitive = (bool(set(job) & {'environment', 'secrets', 'permissions', 'container', 'services', 'continue-on-error'})
                             or ('uses' in job and not str(job['uses']).startswith('./.github/workflows/'))
                             or (isinstance(steps, list) and any(isinstance(step, dict) and
                                 ('continue-on-error' in step or ('uses' in step and not s.match(s.PINNED_ACTION, step['uses'])))
                                 for step in steps)))
                state = ('INDEPENDENT_FRESH_REQUIRED' if sensitive or not shape else
                         'POLICY_REVIEW_REQUIRED' if not exact else
                         'NATIVE_CAPSULE_REVIEW_REQUIRED' if native or 'uses' in job else 'INSTRUMENTATION_REVIEW_REQUIRED')
                item['jobs'].append({'key': key, 'state': state})
            if exact:
                item['state'] = 'CANDIDATE_REVIEW_REQUIRED'
            elif shape:
                item['state'] = 'POLICY_REVIEW_REQUIRED'
            elif doc.get('on') == 'workflow_call' or (isinstance(doc.get('on'), dict) and 'workflow_call' in doc['on']):
                item['state'] = 'REUSABLE_WORKFLOW_REVIEW_REQUIRED'
            else:
                item['state'] = 'INDEPENDENT_FRESH_REQUIRED'
        except s.ERRORS:
            item['state'] = 'UNSUPPORTED_WORKFLOW'
        result.append(item)
    return sorted(result, key=lambda item: item['path'])


def audit(root, client, repository, repository_id, branch, source):
    checked_head(root, source)
    identity = repository_identity(client, repository, repository_id, branch, source, root)
    rules = protection(client, repository, branch, source)
    pr, push = required_policies(root, client, repository, branch, source)
    rows = inventory(root, source, client, repository, branch, push)
    existing = s.blob(root, source, s.POLICY)
    ci24 = ci24_profiles.discover(root, source, repository)
    checked_head(root, source)
    s.need(protection(client, repository, branch, source) == rules,
           'Branch protection changed during adoption audit')
    return {'schema': SCHEMA, 'mode': 'audit', 'repository': repository, 'repository_id': repository_id,
            'branch': branch, 'source': source, 'tree': identity, 'protection_sha256': rules,
            'required_pr': pr.workflow_ids if pr else None, 'required_push': push['required'] if push else None,
            'pr_policy_sha256': pr.sha256 if pr else None, 'push_policy_sha256': push['sha256'] if push else None,
            'policy_inventory_ready': pr is not None and push is not None,
            'workflow_inventory': rows, 'existing_policy_sha256': s.digest(existing) if existing else None,
            'ci24_status': ci24['status'], 'release_qualification': 'separate',
            'mutation_authorized': False, 'qualification_granted': False}


def candidate(root, client, repository, repository_id, branch, source, review):
    """Generate a fresh-only policy from explicit reviewed build declarations."""
    observed = audit(root, client, repository, repository_id, branch, source)
    s.need(observed['policy_inventory_ready'], 'Required PR and push policies must be separately reviewed')
    s.need(isinstance(review, dict) and set(review) == {'gates', 'reusable_workflows'}
           and isinstance(review['gates'], list) and 1 <= len(review['gates']) <= 25
           and isinstance(review['reusable_workflows'], list) and len(review['reusable_workflows']) <= 32,
           'Invalid adoption review declarations')
    gates = []
    catalog = {row['path']: row for row in observed['workflow_inventory']}
    required = observed['required_push']
    additions = {}
    for declaration in review['gates']:
        s.need(isinstance(declaration, dict) and set(declaration) in (REVIEW_FIELDS, REVIEW_FIELDS | {'artifact_outputs'}),
               'Incomplete reviewed gate inputs')
        row = catalog.get(declaration['workflow_path'], {})
        s.need(row.get('state') in ('CANDIDATE_REVIEW_REQUIRED', 'POLICY_REVIEW_REQUIRED')
               and s.text(row.get('workflow_name')), 'Workflow cannot be enrolled')
        name, wid = row['workflow_name'], row['workflow_id']
        if required.get(name) != wid:
            # A separately registered additive shadow workflow can be reviewed
            # before it becomes mandatory. Never replace any existing context.
            s.need(name not in observed['required_pr'] and wid not in observed['required_pr'].values()
                   and (name not in additions or additions[name] == wid)
                   and all(n == name or i != wid for n, i in additions.items()), 'Workflow roster collision')
            additions[name] = wid
        gates.append({**deepcopy(declaration), 'workflow_id': wid, 'workflow_name': name,
                      'workflow_sha256': row['sha256'], 'scope': 'linux/amd64',
                      'producer_sha256': s.producer_sha256(), 'reuse_mode': 'fresh-only', 'allow_failed_original': False})
    pins = {}
    for path in review['reusable_workflows']:
        s.need(s.match(s.WORKFLOW, path) and path not in pins, 'Invalid reusable workflow inventory')
        raw = s.blob(root, source, path, limit=512*1024)
        s.need(raw is not None, 'Missing reviewed reusable workflow')
        pins[path] = s.digest(raw)
    proposed = {'schema_version': 3, 'repository': repository, 'repository_id': repository_id,
                'base_branch': branch, 'gates': gates, 'reusable_workflows': pins}
    raw = encode(proposed)
    validated = s.validate_policy(root, source, source, repository, repository_id, branch, raw)
    for gate in validated['gates']:
        entries, _ = s.provider_recursive_inventory(root, client, validated, gate, observed['tree'])
        build = s.reviewed_build_inputs(gate)
        paths = build['source_paths']
        s.need(paths == ['*'] or all(path in entries for path in paths), 'Selected migration input is absent')
        s.need(all(path in entries and entries[path][0] in ('100644', '100755')
                   for path in build['file_roles']), 'Migration input role is not a regular file')
    previous = s.blob(root, source, s.POLICY)
    if previous:
        old = s.strict_json(previous)
        s.need(isinstance(old, dict) and old.get('schema_version') in (1, 2, 3)
               and old.get('repository') == repository and old.get('repository_id') == repository_id
               and old.get('base_branch') == branch and isinstance(old.get('gates'), list),
               'Previous reuse policy identity differs')
        retained = {g['id']: g for g in gates}
        for g in old['gates']:
            other = retained.get(g['id'])
            s.need(other is not None and all(other[k] == g[k] for k in ('workflow_path', 'workflow_id', 'job', 'step', 'argv'))
                   and set(g.get('qualification_needs', [])) <= set(other['qualification_needs'])
                   and ('artifact_outputs' not in g or other.get('artifact_outputs') == g['artifact_outputs']),
                   'Migration removes or weakens an existing gate identity or dependency')
    additions = [{'name': n, 'workflow_id': i} for n, i in sorted(additions.items())]
    roster_candidates = {}
    if additions:
        for path in (PR_POLICY, PUSH_POLICY):
            raw_policy = s.blob(root, source, path)
            roster = s.strict_json(raw_policy)
            roster['required_workflows'].extend(deepcopy(additions))
            check = {k: v for k, v in roster.items() if k != 'excluded_pr_workflows'}
            check['event'] = 'pull_request'
            _validate(check, expected_repository=repository, expected_base=branch, digest=s.digest(encode(roster)))
            roster_candidates[path] = {'policy': roster, 'sha256': s.digest(encode(roster))}
    s.need(audit(root, client, repository, repository_id, branch, source) == observed,
           'Adoption audit changed during candidate generation')
    return {**observed, 'mode': 'candidate', 'policy': proposed, 'policy_sha256': s.digest(raw),
            'policy_encoding': 'canonical-json-with-newline', 'policy_path': s.POLICY,
            'required_roster_additions': additions, 'required_policy_candidates': roster_candidates,
            'next_action': 'REVIEW_FRESH_ONLY_POLICY_AND_WORKFLOW_ROLLOUT',
            'activation_requires_prior_base_review': True}


def shadow(root, client, repository, repository_id, branch, target, pr_number):
    """Compare fresh target evidence with independently verified original evidence.

    The current exact PR head must be checked out, as required by the existing
    native postmerge authority. No copied or self-declared verdict is accepted.
    """
    policy_id = {'repository': repository, 'repository_id': repository_id, 'base_branch': branch}
    s.need(s.match(s.SLUG, repository) and s.positive(repository_id) and s.match(s.BRANCH, branch)
           and '..' not in branch and s.match(s.SHA, target), 'Invalid shadow identity')
    merge = s.merge_binding(client, policy_id, pr_number, target)
    checked_head(root, merge['head'])
    s.need(repository_identity(client, repository, repository_id, branch, merge['head'], root) == merge['tree'],
           'Shadow source differs from target tree')
    rules = protection(client, repository, branch, target)
    for path in (PR_POLICY, PUSH_POLICY):
        before = s.blob(root, merge['base'], path)
        s.need(before is not None and before == s.blob(root, merge['head'], path),
               'Qualification policy changed in candidate PR')
    policy = s.load_policy(root, merge['base'], merge['head'], repository, repository_id, branch)
    s.need(policy is not None and all(s.partial_gate(g) and g['reuse_mode'] == 'fresh-only' for g in policy['gates']),
           'Shadow requires prior-base fresh-only policy')
    binding = {'repository': repository, 'base': branch, 'base_sha': merge['base'], 'head_sha': merge['head'],
               'head': merge['head_branch'], 'source_tree': merge['tree'], 'number': pr_number}
    proof = {'repository_id': repository_id, 'merge_commit': target}
    observed = _postmerge(client, binding, proof, root)
    s.need(observed.get('postmerge_policy_qualified') is True and observed.get('push_workflows_verified') is True,
           'Fresh independent target qualification required')
    source = observed['source_reuse']
    s.need(source['qualified'] is True and source['policy_sha256'] == policy['sha256'], 'Fresh shadow qualification differs')
    results = {g['gate']: g for g in source['gates']}
    decisions = []
    original_inventory = {}
    for gate in policy['gates']:
        row = results[gate['id']]
        s.need(row['state'] == 'EXACT_COMMIT_QUALIFIED', 'Shadow target must execute freshly')
        decision = {'gate': gate['id'], 'state': 'FRESH_REQUIRED', 'target_run': row['run_id'],
                    'target_attempt': row['run_attempt'],
                    'target_evidence_sha256': s.digest(encode(row))}
        try:
            original = s._verify_original_evidence(client, policy, gate, merge, gate['image_id'],
                       row.get('recursive_source_sha256'), root=root, fingerprint=row.get('build_input_sha256'))
            if s.artifact_gate(gate):
                s.need(original['artifact_outputs'] == row['artifact_outputs'], 'Shadow artifact outputs differ', invalidation='INPUTS_CHANGED')
            original_inventory.setdefault(gate['workflow_id'], set()).add((original['run_id'], original['run_attempt'],
                                                                        original['workflow_job_inventory_sha256']))
            decision.update(state='SHADOW_MATCH', original_run=original['run_id'], original_attempt=original['run_attempt'],
                            original_evidence_sha256=s.digest(encode(original)))
        except s.ERRORS as exc:
            decision['reason'] = s.invalidation_reason(exc)
        decisions.append(decision)
    s.need(all(len(group) == 1 for group in original_inventory.values()),
           'Shadow original workflow inventory changed between gates')
    s.need(_postmerge(client, binding, proof, root) == observed and s.merge_binding(client, policy_id, pr_number, target) == merge
           and protection(client, repository, branch, target) == rules, 'Shadow evidence or protection changed during observation')
    checked_head(root, merge['head'])
    return {'schema': SCHEMA, 'mode': 'shadow', 'repository': repository, 'repository_id': repository_id,
            'branch': branch, 'target': target, 'pr_number': pr_number, 'source': merge['head'], 'tree': merge['tree'],
            'policy_sha256': policy['sha256'], 'protection_sha256': rules, 'gates': decisions,
            'fresh_qualification_verified': True, 'reuse_activated': False, 'mutation_authorized': False,
            'qualification_granted': False}


def activation_candidate(root, client, repository, repository_id, branch, target, pr_number, reviewed_gates, *, expected_shadow):
    """Reobserve exact shadow evidence and generate policy bytes for separate review."""
    report = shadow(root, client, repository, repository_id, branch, target, pr_number)
    s.need(s.match(s.HEX, expected_shadow) and s.digest(encode(report)) == expected_shadow,
           'Shadow review identity differs')
    eligible = {row['gate'] for row in report['gates'] if row['state'] == 'SHADOW_MATCH'}
    s.need(isinstance(reviewed_gates, list) and reviewed_gates and all(s.match(s.GATE, g) for g in reviewed_gates)
           and len(set(reviewed_gates)) == len(reviewed_gates) and set(reviewed_gates) <= eligible,
           'Activation candidate contains unverified shadow gates')
    raw = s.blob(root, report['source'], s.POLICY)
    rollback = s.strict_json(raw)
    proposed = deepcopy(rollback)
    for gate in proposed['gates']:
        if gate['id'] in reviewed_gates:
            gate['reuse_mode'] = 'equivalent'
    s.validate_policy(root, report['source'], report['source'], repository, repository_id, branch, encode(proposed))
    s.need(protection(client, repository, branch, target) == report['protection_sha256'],
           'Protection changed before activation candidate generation')
    checked_head(root, report['source'])
    return {**report, 'mode': 'activation-candidate', 'reviewed_shadow_sha256': expected_shadow,
            'policy': proposed, 'candidate_sha256': s.digest(encode(proposed)),
            'rollback_policy': rollback, 'rollback_policy_json': raw.decode('utf-8'), 'rollback_sha256': s.digest(raw),
            'policy_encoding': 'canonical-json-with-newline', 'policy_path': s.POLICY,
            'activation_requires_prior_base_review': True, 'next_action': 'REVIEW_POLICY_CHANGE_AND_REQUALIFY_NEW_POLICY'}


def rollback_candidate(root, client, repository, repository_id, branch, source):
    """Prepare a fresh-only policy even when original reuse evidence is absent.

    Retain every gate, workflow, input declaration and dependency. The owner
    must separately review and commit these exact bytes via native delivery.
    """
    observed = audit(root, client, repository, repository_id, branch, source)
    s.need(observed['policy_inventory_ready'], 'Required PR and push policies must be separately reviewed')
    raw = s.blob(root, source, s.POLICY)
    s.need(raw is not None, 'No committed reuse policy to roll back')
    policy = s.load_policy(root, source, source, repository, repository_id, branch)
    s.need(all(s.partial_gate(g) and observed['required_push'].get(g['workflow_name']) == g['workflow_id']
               for g in policy['gates']), 'Rollback requires reviewed partial qualification policy and unchanged roster')
    proposed = s.strict_json(raw)
    for gate in proposed['gates']:
        gate.update(reuse_mode='fresh-only', allow_failed_original=False)
    new = encode(proposed)
    s.validate_policy(root, source, source, repository, repository_id, branch, new)
    s.need(audit(root, client, repository, repository_id, branch, source) == observed,
           'Adoption audit changed during rollback candidate generation')
    return {**observed, 'mode': 'rollback-candidate', 'policy': proposed,
            'policy_sha256': s.digest(new), 'policy_encoding': 'canonical-json-with-newline',
            'policy_path': s.POLICY, 'already_fresh_only': all(g['reuse_mode'] == 'fresh-only' for g in policy['gates']),
            'activation_requires_prior_base_review': True, 'next_action': 'REVIEW_FRESH_ONLY_ROLLBACK_AND_REQUALIFY'}


def review_file(path):
    path = Path(path)
    flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, 'O_NOFOLLOW', 0)
    with os.fdopen(os.open(path, flags), 'rb') as stream:
        st = os.fstat(stream.fileno())
        s.need(stat.S_ISREG(st.st_mode) and st.st_size <= 65536, 'Invalid review file')
        raw = stream.read(65537)
        end = os.fstat(stream.fileno())
        s.need(len(raw) == st.st_size and (st.st_size, st.st_mtime_ns, st.st_ctime_ns) ==
               (end.st_size, end.st_mtime_ns, end.st_ctime_ns), 'Review file changed')
    return s.strict_json(raw)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=('audit', 'candidate', 'shadow', 'activation-candidate', 'rollback-candidate'))
    parser.add_argument('--repo', required=True)
    parser.add_argument('--repository-id', required=True, type=int)
    parser.add_argument('--branch', required=True)
    parser.add_argument('--source', required=True, help='Exact base tip for audit/candidate; merged target for shadow')
    parser.add_argument('--review', type=Path)
    parser.add_argument('--pr', type=int)
    parser.add_argument('--shadow-sha256')
    args = parser.parse_args(argv)
    try:
        client = GitHubActionsClient(resolve_token())
        params = (Path.cwd(), client, args.repo, args.repository_id, args.branch, args.source)
        if args.operation == 'audit':
            s.need(args.review is None and args.pr is None and args.shadow_sha256 is None, 'Unexpected adoption options')
            result = audit(*params)
        elif args.operation == 'rollback-candidate':
            s.need(args.review is None and args.pr is None and args.shadow_sha256 is None, 'Unexpected rollback options')
            result = rollback_candidate(*params)
        elif args.operation == 'candidate':
            s.need(args.review is not None and args.pr is None and args.shadow_sha256 is None, 'Candidate review required')
            result = candidate(*params, review_file(args.review))
        elif args.operation == 'shadow':
            s.need(args.review is None and s.positive(args.pr) and args.shadow_sha256 is None, 'Exact merged PR required')
            result = shadow(*params, args.pr)
        else:
            s.need(args.review is not None and s.positive(args.pr) and s.match(s.HEX, args.shadow_sha256), 'Exact shadow review required')
            result = activation_candidate(*params, args.pr, review_file(args.review), expected_shadow=args.shadow_sha256)
        print(encode(result).decode('ascii'), end='')
        return 0
    except s.ERRORS:
        print(json.dumps({'schema': SCHEMA, 'state': 'REFUSED', 'mutation_authorized': False,
                          'qualification_granted': False}, sort_keys=True))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
