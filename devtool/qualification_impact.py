"""QRE27 native, read-only impact planning over reviewed source gates.

A plan is not a qualification receipt, a scheduling permission, or a skip
instruction. The hosted producer and native observer must still authenticate
actual execution and artifacts. Unsupported or changing inputs fail closed.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from urllib.parse import quote

from . import source_reuse as s

SCHEMA = 'devtool.qualification-impact-plan.v1'


def _require(ok, reason='IDENTITY_CHANGED'):
    s.need(ok, 'Native impact planning refused', invalidation=reason)


def _commit(root, client, repo, sha):
    identity, parents = s.commit_identity(client, repo, sha)
    raw = s.git_bytes(root, 'cat-file', 'commit', sha, offline=True)
    headers = raw.split(b'\n\n', 1)[0].splitlines()
    _require(s.git_object_digest('commit', raw) == sha and headers[0] == b'tree ' + identity.encode('ascii')
             and parents == [line[7:].decode('ascii') for line in headers if line.startswith(b'parent ')])
    return identity, parents


def _context(root, client, repository, repository_id, branch, source, pr_number):
    _require(s.match(s.SLUG, repository) and s.positive(repository_id) and s.match(s.BRANCH, branch)
             and '..' not in branch and s.match(s.SHA, source))
    repo = {'repository': repository, 'repository_id': repository_id}
    _require(s.repository_matches(client._get('/repos/' + repository), repo))
    identity, parents = _commit(root, client, repo, source)
    _require(bool(parents))
    base = parents[0]
    base_tree, _ = _commit(root, client, repo, base)
    branch_head = client._get(f'/repos/{repository}/branches/{quote(branch, safe="")}')['commit']['sha']
    if pr_number is None:
        _require(branch_head == source)
        event, head, head_branch, fields = 'push', source, branch, {}
    else:
        _require(s.positive(pr_number) and len(parents) == 2 and branch_head == base)
        pr = client._get(f'/repos/{repository}/pulls/{pr_number}')
        head_row, base_row = pr.get('head') or {}, pr.get('base') or {}
        head, head_branch = head_row.get('sha'), head_row.get('ref')
        _require(pr.get('number') == pr_number and pr.get('state') == 'open'
                 and pr.get('merged') is False and pr.get('merge_commit_sha') == source
                 and head == parents[1] and s.match(s.BRANCH, head_branch)
                 and base_row.get('sha') == base and base_row.get('ref') == branch
                 and s.repository_matches(head_row.get('repo'), repo)
                 and s.repository_matches(base_row.get('repo'), repo))
        _commit(root, client, repo, head)
        event = 'pull_request'
        fields = {'pr_number': pr_number, 'pr_base': base, 'pr_head': head}
    return {'source': source, 'identity': identity, 'parents': parents, 'base': base,
            'base_tree': base_tree, 'event': event, 'head': head, 'head_branch': head_branch,
            'pr_fields': fields}


def _inputs(root, client, policy, gate, commit, identity):
    if s.fingerprint_gate(gate):
        recursive, fingerprint = s.provider_build_inputs(root, client, policy, gate, commit, identity)
        return recursive, fingerprint, fingerprint
    if s.recursive_gate(gate):
        recursive = s.provider_recursive_digest(root, client, policy, gate, identity)
        s.check_trust(policy, gate, commit, identity, recursive)
        return recursive, None, recursive
    s.source_entries(root, commit)
    s.check_trust(policy, gate, commit, identity)
    return None, None, identity


def _inventory(client, policy, gate, context):
    """An exact provider inventory, not a caller supplied run or verdict."""
    slug = policy['repository']; event = context['event']
    rows = client.exact_workflow_runs(slug, gate['workflow_id'], context['head'], context['head_branch'], event=event)
    _require(isinstance(rows, list) and len(rows) <= 1, 'EVIDENCE_AMBIGUOUS')
    if not rows:
        return None
    row = rows[0]

    def binding(value):
        _require(isinstance(value, dict) and s.positive(value.get('id')) and s.positive(value.get('run_attempt'))
                 and value.get('workflow_id') == gate['workflow_id'] and value.get('name') == gate['workflow_name']
                 and value.get('path') == gate['workflow_path'] and value.get('event') == event
                 and value.get('head_sha') == context['head'] and value.get('head_branch') == context['head_branch']
                 and s.repository_matches(value.get('repository'), policy)
                 and s.repository_matches(value.get('head_repository'), policy))
        status, conclusion = value.get('status'), value.get('conclusion')
        _require((status in ('queued', 'in_progress', 'waiting', 'pending', 'requested') and conclusion is None)
                 or (status == 'completed' and isinstance(conclusion, str) and bool(conclusion)), 'EVIDENCE_UNVERIFIABLE')
        if event == 'pull_request':
            assoc = value.get('pull_requests'); fields = context['pr_fields']
            _require(isinstance(assoc, list) and len(assoc) == 1, 'EVIDENCE_AMBIGUOUS')
            a = assoc[0]
            _require(a.get('number') == fields['pr_number'] and (a.get('head') or {}).get('sha') == fields['pr_head']
                     and (a.get('base') or {}).get('sha') == fields['pr_base']
                     and (a.get('base') or {}).get('ref') == policy['base_branch'])
        return {k: value[k] for k in ('id', 'run_attempt', 'status', 'conclusion')}
    current = binding(row)
    _require(binding(client.get_run(slug, current['id'])) == current, 'EVIDENCE_CHANGED')
    s.check_trust(policy, gate, context['source'], context['identity'], {'run_id': current['id'], 'run_attempt': current['run_attempt']})
    return current


def _completed_evidence(root, client, policy, gate, context, inputs, current):
    """Verify current receipt via native job, archive and original admission guards."""
    run, receipt, evidence = s.verify_run(client, policy, gate, current['id'], current['run_attempt'],
                                         context['event'], context['head'], context['head_branch'])
    _require(run.get('conclusion') == 'success', 'EXECUTION_NOT_SUCCESSFUL')
    expected = s.record_binding(policy, gate, context['source'], context['identity'], gate['image_id'],
                                current['id'], current['run_attempt'], context['event'], *inputs[:2])
    expected.update(mode='executed', **context['pr_fields'])
    if s.artifact_gate(gate):
        expected['artifact_outputs'] = evidence['artifact_outputs']
    if receipt.get('mode') == 'reused':
        original, reason, _ = s.reuse_candidate(root, client, policy, gate,
            **{k: context[k] for k in ('base', 'source', 'identity', 'parents', 'event', 'head', 'head_branch', 'pr_fields')},
            run=current['id'], attempt=current['run_attempt'], image_id=gate['image_id'],
            recursive_digest=inputs[0], fingerprint=inputs[1])
        _require(original is not None, reason or 'EVIDENCE_UNVERIFIABLE')
        _require(not s.artifact_gate(gate) or original['artifact_outputs'] == evidence['artifact_outputs'], 'EVIDENCE_CORRUPT')
        expected.update(mode='reused', original=original)
    _require(receipt == expected, 'EVIDENCE_CORRUPT')
    # Expose exact provenance, not a consumer-authored qualification status.
    checked = {**evidence, 'source_sha': context['source'], 'source_tree': context['identity'],
               'mode': receipt['mode'], 'proof_sha256': s.graph_hash(receipt)}
    if 'original' in expected:
        checked['original'] = expected['original']
    s.check_trust(policy, gate, checked, receipt, context['source'], context['identity'])
    return checked


def _row(root, client, policy, gate, context):
    result = {'gate': gate['id'], 'workflow_id': gate['workflow_id'], 'impact': 'UNKNOWN',
              'decision': 'EXECUTE', 'reason': 'EVIDENCE_UNVERIFIABLE', 'base_input': None,
              'target_input': None, 'current_run': None, 'current_evidence': None, 'origin': None}
    try:
        s.workflow_identity(client, policy, gate)
        # Compare authenticated complete projections, not heuristic path globs.
        base_inputs = _inputs(root, client, policy, gate, context['base'], context['base_tree'])
        target_inputs = _inputs(root, client, policy, gate, context['source'], context['identity'])
        result.update(base_input=base_inputs[2], target_input=target_inputs[2],
                      impact='UNCHANGED' if base_inputs[2] == target_inputs[2] else 'CHANGED')
        current = _inventory(client, policy, gate, context)
        result['current_run'] = current
        if current is not None:
            if current['status'] == 'completed' and current['conclusion'] != 'success':
                result['reason'] = 'EXECUTION_NOT_SUCCESSFUL'
            elif current['status'] == 'completed':
                checked = _completed_evidence(root, client, policy, gate, context, target_inputs, current)
                result.update(decision='OBSERVE', reason='CURRENT_EVIDENCE_VERIFIED', current_evidence=checked)
            else:
                result.update(decision='OBSERVE', reason='CURRENT_RUN_REQUIRES_RECONCILIATION')
        else:
            original, reason, _ = s.reuse_candidate(root, client, policy, gate,
                **{k: context[k] for k in ('base', 'source', 'identity', 'parents', 'event', 'head', 'head_branch', 'pr_fields')},
                run=None, attempt=1, image_id=gate['image_id'], recursive_digest=target_inputs[0],
                fingerprint=target_inputs[1], prospective=True)
            if original is None:
                result['reason'] = reason
            else:
                result.update(decision='REUSE', reason='VERIFIED_HISTORICAL_ORIGIN', origin=original)
        _require(_inventory(client, policy, gate, context) == current, 'EVIDENCE_CHANGED')
        _require(_inputs(root, client, policy, gate, context['base'], context['base_tree']) == base_inputs
                 and _inputs(root, client, policy, gate, context['source'], context['identity']) == target_inputs,
                 'EVIDENCE_CHANGED')
        s.workflow_identity(client, policy, gate)
    except s.ERRORS as exc:
        result.update(decision='EXECUTE', reason=s.invalidation_reason(exc), origin=None, current_evidence=None)
        if result['reason'] in ('EVIDENCE_CHANGED', 'IDENTITY_CHANGED', 'POLICY_CHANGED', 'WORKFLOW_CHANGED', 'PROVIDER_UNAVAILABLE'):
            result.update(impact='UNKNOWN', base_input=None, target_input=None, current_run=None)
    return result


def dependency_projection(policy, rows, *, event="push"):
    """Qualification edges block satisfaction, not independent capsule inputs.

    Graph execution prerequisites remain mandatory in the current workflow;
    expose them separately rather than treating an input match as a job skip.
    """
    gates = {gate['id']: gate for gate in policy['gates']}
    result = {row['gate']: row for row in rows}
    _require(len(gates) == len(policy['gates']) == len(result) == len(rows) and gates.keys() == result.keys(), 'ROSTER_CHANGED')
    roots = {}; pending = set(gates)
    while pending:
        ready = sorted(g for g in pending if set(gates[g].get('qualification_needs', [])) <= roots.keys())
        _require(bool(ready), 'ROSTER_CHANGED')
        for gid in ready:
            gate, row = gates[gid], result[gid]
            deps = gate.get('qualification_needs', [])
            blocked = {x for dep in deps for x in roots[dep]}
            row['qualification_needs'] = list(deps)
            row['pending_prerequisites'] = sorted(blocked)
            # A verified current receipt discharges its own evidence need,
            # but cannot discharge unresolved transitive prerequisites or
            # any obligation outside this source-policy roster.
            row['fresh_prerequisites'] = sorted(x for x in blocked if result[x]['decision'] == 'EXECUTE')
            row['execution_prerequisites'] = (sorted(s.execution_closure(s.graph_for_event(gate['_workflow_graph'], event), gate['_workflow_node']) - {gate['_workflow_node']})
                                               if s.graph_gate(gate) else [])
            roots[gid] = blocked | ({gid} if row.get('current_evidence') is None else set())
            pending.remove(gid)
    return rows


def plan(root, client, repository, repository_id, branch, source, *, pr_number=None):
    """Plan the exact reviewed source roster; no write or execution authority."""
    report = {'schema': SCHEMA, 'repository': repository, 'repository_id': repository_id,
              'branch': branch, 'source': source, 'pr_number': pr_number, 'state': 'REFUSED',
              'qualified': False, 'dispatch_authorized': False, 'skip_authorized': False,
              'scope': 'reviewed-source-gates-only', 'gates': [], 'reason': None}
    try:
        _require(not Path(__file__).resolve().is_relative_to(root.resolve())
                 and not Path(s.__file__).resolve().is_relative_to(root.resolve()), 'POLICY_CHANGED')
        args = (root, client, repository, repository_id, branch, source, pr_number)
        context = _context(*args)
        policy = s.load_policy(root, context['base'], source, repository, repository_id, branch)
        _require(policy is not None, 'POLICY_CHANGED')
        rows = [_row(root, client, policy, gate, context) for gate in policy['gates']]
        # Reconcile positive plans across the complete roster. A later gate's
        # provider reads may have invalidated an earlier run or historical root.
        # Never turn a first-pass fresh/refused row into a positive decision.
        for gate, row in zip(policy['gates'], rows, strict=True):
            if row['decision'] != 'EXECUTE' and _row(root, client, policy, gate, context) != row:
                row.update(impact='UNKNOWN', decision='EXECUTE', reason='EVIDENCE_CHANGED',
                           base_input=None, target_input=None, current_run=None,
                           current_evidence=None, origin=None)
        dependency_projection(policy, rows, event=context['event'])
        _require(_context(*args) == context and s.load_policy(root, context['base'], source, repository, repository_id, branch) == policy,
                 'EVIDENCE_CHANGED')
        report.update(state='PLANNED', reason=None, base=context['base'], source_tree=context['identity'],
                      base_tree=context['base_tree'], event=context['event'], policy_sha256=policy['sha256'],
                      producer_sha256=s.producer_sha256(), planner_sha256=s.digest(Path(__file__).read_bytes()), gates=rows,
                      source_impact=('UNKNOWN' if any(r['impact'] == 'UNKNOWN' for r in rows) else
                                     'GATE_INPUTS_CHANGED' if any(r['impact'] == 'CHANGED' for r in rows) else
                                     'OUTSIDE_REVIEWED_GATE_INPUTS' if context['base_tree'] != context['identity'] else 'IDENTICAL_TREE'),
                      fresh_required=[r['gate'] for r in rows if r['decision'] == 'EXECUTE'],
                      observe=[r['gate'] for r in rows if r['decision'] == 'OBSERVE'],
                      reuse_candidates=[r['gate'] for r in rows if r['decision'] == 'REUSE'])
    except s.ERRORS as exc:
        report['reason'] = s.invalidation_reason(exc)
    report['plan_sha256'] = s.graph_hash(report)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--repository', required=True)
    parser.add_argument('--repository-id', type=int, required=True)
    parser.add_argument('--branch', required=True)
    parser.add_argument('--source', required=True)
    parser.add_argument('--pr-number', type=int)
    args = parser.parse_args(argv)
    try:
        client = s.GitHubActionsClient(os.environ['GH_TOKEN'])
        report = plan(args.repo, client, args.repository, args.repository_id, args.branch, args.source, pr_number=args.pr_number)
    except s.ERRORS as exc:
        print(json.dumps({'schema': SCHEMA, 'state': 'REFUSED', 'reason': s.invalidation_reason(exc),
                          'qualified': False, 'dispatch_authorized': False, 'skip_authorized': False}, sort_keys=True))
        return 1
    print(json.dumps(report, sort_keys=True))
    return 0 if report['state'] == 'PLANNED' else 1


if __name__ == '__main__':
    raise SystemExit(main())
