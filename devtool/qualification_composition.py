"""QRE12: compose independently reverified native qualifications.

This is a new, separately reviewed obligation roster, not a substitute for a
required workflow, merge, CI24, signing or release gate. Never consume a caller
supplied PASS report. The source and CI24 producers remain byte-identical.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys

from . import source_reuse as s
from . import qualification_efficiency as output
from . import qualification_workflows as q
from . import ci24_profiles, ci24_receiver
from . import delivery_pr_merge as merge_api
from .launcher_v4_package import pinned_read

POLICY = 'config/qualification-composition.json'
POLICY_SCHEMA = 'devtool.qualification-composition-policy.v1'
SELECTION_SCHEMA = 'devtool.qualification-composition-selection.v1'
RECEIPT_SCHEMA = 'devtool.qualification-composition.v1'
EVENTS = ('pull_request', 'push')


def require(ok, reason='EVIDENCE_UNVERIFIABLE'):
    s.need(ok, 'Qualification composition refused', invalidation=reason)


def load_policy(root, binding, proof):
    """Exact prior-base review. A feature cannot enroll or remove obligations."""
    base, head = binding['base_sha'], binding['head_sha']
    native = s.load_policy(root, base, head, binding['repository'],
                           proof['repository_id'], binding['base'])
    require(native is not None and all(s.partial_gate(g) for g in native['gates']), 'POLICY_CHANGED')
    raw = s.blob(root, base, POLICY)
    require(raw is not None and s.blob(root, head, POLICY) == raw, 'POLICY_CHANGED')
    policy = s.strict_json(raw)
    require(isinstance(policy, dict) and set(policy) == {
        'schema', 'repository', 'repository_id', 'base_branch', 'source_policy_sha256',
        'ci24_policy_sha256', 'gate_events'}, 'POLICY_CHANGED')
    require(policy['schema'] == POLICY_SCHEMA and policy['repository'] == native['repository']
            and type(policy['repository_id']) is int and policy['repository_id'] == native['repository_id']
            and policy['base_branch'] == native['base_branch']
            and policy['source_policy_sha256'] == native['sha256']
            and s.match(s.HEX, policy['ci24_policy_sha256']), 'POLICY_CHANGED')
    events = policy['gate_events']
    require(isinstance(events, dict) and 'ci24' not in events and set(events) == {g['id'] for g in native['gates']}, 'ROSTER_CHANGED')
    for gate in native['gates']:
        allowed = events[gate['id']]
        require(isinstance(allowed, list) and allowed and allowed == [e for e in EVENTS if e in allowed]
                and (gate['reuse_mode'] == 'equivalent' or allowed == ['push'])
                and all(e in gate['_workflow_graph']['nodes'][gate['_workflow_node']]['events'] for e in allowed),
                'POLICY_CHANGED')
    return {**policy, 'sha256': s.digest(raw)}, native


def selection(raw, binding, proof, policy):
    """Selectors choose evidence, not obligations or expected outcomes."""
    require(isinstance(raw, dict) and set(raw) == {
        'schema', 'repository', 'repository_id', 'pr_number', 'head_sha', 'base_sha',
        'target_sha', 'policy_sha256', 'gates', 'ci24'}, 'IDENTITY_CHANGED')
    require(raw['schema'] == SELECTION_SCHEMA and raw['repository'] == binding['repository']
            and type(raw['repository_id']) is int and raw['repository_id'] == proof['repository_id']
            and type(raw['pr_number']) is int and raw['pr_number'] == binding['number']
            and raw['head_sha'] == binding['head_sha'] and raw['base_sha'] == binding['base_sha']
            and raw['target_sha'] == proof['merge_commit'] and raw['policy_sha256'] == policy['sha256'], 'IDENTITY_CHANGED')
    require(isinstance(raw['gates'], dict) and set(raw['gates']) <= set(policy['gate_events']), 'ROSTER_CHANGED')
    for gid, row in raw['gates'].items():
        require(isinstance(row, dict) and set(row) == {'event', 'run_id', 'run_attempt'}
                and row['event'] in policy['gate_events'][gid]
                and s.positive(row['run_id']) and s.positive(row['run_attempt']), 'POLICY_CHANGED')
    ci = raw['ci24']
    require(ci is None or (isinstance(ci, dict) and set(ci) == {'run_id', 'run_attempt'}
                          and all(s.positive(x) for x in ci.values())), 'IDENTITY_CHANGED')
    return raw


def native_merge(root, client, sid):
    require(re.fullmatch(r'[a-f0-9]{32}', sid) is not None, 'IDENTITY_CHANGED')
    value = merge_api.run('merge-status', sid, root, client=client, approved=False, durable=False, display=False)
    require(value.get('state') == 'MERGED_VERIFIED' and value.get('remote_mutation_requested') is False,
            'IDENTITY_CHANGED')
    # Execution observation IDs are per invocation, not source authority.
    binding = {k:value[k] for k in ('session_id','repository','number','head_sha','base_sha','source_tree','head','base','merge_method')}
    return binding, value['merge']


def _inputs(root, client, policy, gate, commit, tree):
    if s.fingerprint_gate(gate):
        return s.provider_build_inputs(root, client, policy, gate, commit, tree)
    if s.recursive_gate(gate):
        return s.provider_recursive_digest(root, client, policy, gate, tree), None
    return None, None


def _run_identity(run):
    result = {k:run.get(k) for k in ('id','run_attempt','workflow_id','name','path','event','head_sha','head_branch',
                                    'status','conclusion')}
    for key in ('repository', 'head_repository'):
        repo = run.get(key) or {}
        result[key] = {'id':repo.get('id'), 'full_name':str(repo.get('full_name','')).casefold()}
    result['pull_requests'] = [{'number':a.get('number'),
        'head':{k:(a.get('head') or {}).get(k) for k in ('sha','ref')},
        'base':{k:(a.get('base') or {}).get(k) for k in ('sha','ref')}} for a in (run.get('pull_requests') or [])]
    return result


def _pr_association(run, merge, policy):
    associations = run.get('pull_requests')
    require(isinstance(associations, list) and len(associations) == 1, 'EVIDENCE_AMBIGUOUS')
    assoc = associations[0]
    require(assoc.get('number') == merge['number'] and (assoc.get('head') or {}).get('sha') == merge['head']
            and (assoc.get('base') or {}).get('sha') == merge['base']
            and (assoc.get('base') or {}).get('ref') == policy['base_branch'], 'IDENTITY_CHANGED')


def _source_evidence(root, client, policy, gate, merge, selector):
    """Use native job/closure/step/artifact verification for this exact attempt.

    A PR receipt is executed evidence or a reviewed direct historical root.
    Equivalence to the target is independently established.
    A push reuse receipt must still satisfy the existing original verifier.
    """
    event, rid, attempt = (selector[k] for k in ('event', 'run_id', 'run_attempt'))
    target = merge['target']; tree = merge['tree']
    s.workflow_identity(client, policy, gate)
    target_inputs = _inputs(root, client, policy, gate, target, tree)
    head, branch = ((merge['head'], merge['head_branch']) if event == 'pull_request'
                    else (target, policy['base_branch']))
    run, row, evidence = s.verify_run(client, policy, gate, rid, attempt, event, head, branch)
    tested = row['source_sha']
    tested_tree, parents = s.commit_identity(client, policy, tested)
    require(parents == [merge['base'], merge['head']], 'IDENTITY_CHANGED')
    inputs = _inputs(root, client, policy, gate, tested, tested_tree)
    # Graph policies require input fingerprints, not just matching commit IDs.
    require(inputs[1] is not None and inputs[1] == target_inputs[1], 'INPUTS_CHANGED')
    expected = s.record_binding(policy, gate, tested, tested_tree, gate['image_id'], rid, attempt,
                                event, *inputs)
    if s.artifact_gate(gate):
        expected['artifact_outputs'] = evidence['artifact_outputs']
    origin = None
    if event == 'pull_request':
        require(gate['reuse_mode'] == 'equivalent', 'FRESH_ONLY')
        _pr_association(run, merge, policy)
        expected.update(mode='executed', pr_number=merge['number'], pr_base=merge['base'], pr_head=merge['head'])
        if row.get('mode') == 'reused':
            require(attempt == 1, 'FRESH_RETRY')
            origin = s.verify_history(root, client, policy, gate, merge['base'], tested, tested_tree,
                                      gate['image_id'], inputs[1])
            require(s.history_review(root, client, policy, gate, merge['base'], target, tree)[0]
                    == origin['historical_review_sha256'], 'POLICY_CHANGED')
            require(not s.artifact_gate(gate) or origin['artifact_outputs'] == evidence['artifact_outputs'], 'EVIDENCE_CORRUPT')
            expected.update(mode='reused', original=origin)
        state = 'INPUT_EQUIVALENT_REUSED'
    else:
        require(tested == target and tested_tree == tree and inputs == target_inputs, 'IDENTITY_CHANGED')
        if row.get('mode') == 'executed':
            expected['mode'] = 'executed'
            state = 'EXACT_COMMIT_QUALIFIED'
        else:
            require(attempt == 1, 'FRESH_RETRY')
            origin = s.verify_original(client, policy, gate, merge, gate['image_id'], *target_inputs[:1],
                                       root=root, fingerprint=target_inputs[1])
            require(not s.artifact_gate(gate) or origin['artifact_outputs'] == evidence['artifact_outputs'], 'EVIDENCE_CORRUPT')
            expected.update(mode='reused', original=origin)
            state = 'INPUT_EQUIVALENT_REUSED'
    require(row == expected, 'EVIDENCE_CORRUPT')
    require(_inputs(root, client, policy, gate, tested, tested_tree) == inputs
            and _inputs(root, client, policy, gate, target, tree) == target_inputs, 'EVIDENCE_CHANGED')
    s.workflow_identity(client, policy, gate)
    # Only the native verified evidence and bounded identity fields enter the receipt.
    result = {'gate': gate['id'], 'workflow_id': gate['workflow_id'], 'state': state,
              'event': event, 'workflow_conclusion': run['conclusion'], 'tested_source_sha': tested,
              'source_tree': tested_tree, 'build_input_sha256': inputs[1], 'recursive_source_sha256': inputs[0],
              'target_build_input_sha256': target_inputs[1], 'native_proof_sha256': s.graph_hash(row),
              'workflow_run_identity_sha256': s.graph_hash(_run_identity(run)), **evidence}
    if origin is not None:
        result['original'] = origin
    s.check_trust(policy, gate, result, row, target, tree)
    return result


def _stamp_source(root, client, policy, gate, evidence, merge):
    """Reobserve current identities/digests after the native proof download."""
    slug = policy['repository']; rid = evidence['run_id']; attempt = evidence['run_attempt']
    event = evidence.get('event', 'pull_request')
    head, branch = ((merge['head'], merge['head_branch']) if event == 'pull_request'
                    else (merge['target'], policy['base_branch']))
    s.workflow_identity(client, policy, gate)
    run = client.get_run(slug, rid)
    require(run.get('name') == gate['workflow_name'] and run.get('path') == gate['workflow_path']
            and run.get('id') == rid and run.get('run_attempt') == attempt and run.get('event') == event
            and run.get('head_sha') == head and run.get('head_branch') == branch
            and run.get('workflow_id') == gate['workflow_id'] and run.get('status') == 'completed'
            and run.get('conclusion') == evidence['workflow_conclusion']
            and s.repository_matches(run.get('repository'), policy)
            and s.repository_matches(run.get('head_repository'), policy), 'EVIDENCE_CHANGED')
    roster = client.exact_workflow_runs(slug, gate['workflow_id'], head, branch, event=event)
    require(len(roster) == 1 and _run_identity(roster[0]) == _run_identity(run), 'EVIDENCE_CHANGED')
    if event == 'pull_request':
        _pr_association(run, merge, policy)
    if 'workflow_run_identity_sha256' in evidence:
        require(s.graph_hash(_run_identity(run)) == evidence['workflow_run_identity_sha256'], 'EVIDENCE_CHANGED')
    tested = evidence['tested_source_sha']
    tree, parents = s.commit_identity(client, policy, tested)
    require(tree == evidence['source_tree'] and parents == [merge['base'], merge['head']]
            and _inputs(root, client, policy, gate, tested, tree) == (evidence['recursive_source_sha256'], evidence['build_input_sha256'])
            and _inputs(root, client, policy, gate, merge['target'], merge['tree'])[1] == evidence['build_input_sha256'], 'EVIDENCE_CHANGED')
    jobs = client.run_attempt_jobs(slug, rid, attempt)
    selected = s.graph_provider_job(jobs, gate, rid, attempt, event, workflow_conclusion=run['conclusion'])
    require(selected['id'] == evidence['job_id'] and s.graph_hash(sorted(jobs, key=lambda j:j['id'])) == evidence['workflow_job_inventory_sha256'], 'EVIDENCE_CHANGED')
    name = s.artifact_name(gate, rid, attempt)
    catalog = [a for a in client.run_artifacts(slug, rid) if a.get('name') == name]
    require(len(catalog) == 1 and catalog[0]['id'] == evidence['artifact_id'], 'EVIDENCE_CHANGED')
    artifact = client.get_artifact(slug, evidence['artifact_id'])
    s.check_artifact_deadline(artifact)
    meta = s._metadata(artifact, slug, run, exact_id=evidence['artifact_id'])
    require(meta['name'] == name and artifact.get('expired') is False
            and s._digest(meta['digest']) == evidence['artifact_sha256'], 'EVIDENCE_CHANGED')
    return s.graph_hash({'run': run, 'jobs': sorted(jobs, key=lambda j:j['id']), 'artifact': meta})


def _source_stamp(root, client, policy, gate, row, merge):
    values = [_stamp_source(root, client, policy, gate, row, merge)]
    if 'original' in row:
        original = row['original']
        if 'historical_review_sha256' in original:
            checked = s.verify_history(root, client, policy, gate, merge['base'], row['tested_source_sha'],
                                       row['source_tree'], gate['image_id'], row['build_input_sha256'])
            require(checked == original, 'EVIDENCE_CHANGED')
            values.append(s.graph_hash(checked))
        else:
            values.append(_stamp_source(root, client, policy, gate, original, merge))
            if 'historical_original' in original:
                checked = s.verify_history(root, client, policy, gate, merge['base'], original['tested_source_sha'],
                                           original['source_tree'], gate['image_id'], original['build_input_sha256'])
                require(checked == original['historical_original'], 'EVIDENCE_CHANGED')
                values.append(s.graph_hash(checked))
    return values


def _ci_profile(root, binding, proof, policy):
    target = proof['merge_commit']; slug = binding['repository']
    require(q._identity(root) == (target, binding['base']) and q.resolve_repository('', root) == slug and q.tree_evidence.tree(root, target) == binding['source_tree'],
            'IDENTITY_CHANGED')
    profile = ci24_profiles.select(root, target, slug)
    require(ci24_receiver.is_protocol(profile) and profile.binding()['repository_id'] == proof['repository_id']
            and profile.binding()['policy_sha256'] == policy['ci24_policy_sha256'], 'POLICY_CHANGED')
    ci24_profiles.bind(root, target, profile)
    return profile


def _ci_receipt(root, binding, proof, profile, rid, attempt):
    target = proof['merge_commit']; slug = binding['repository']
    workflow = profile.route('workflow_dispatch')['workflow']
    selected = q._ci24_lookup(root, target, slug=slug, branch=binding['base'],
                             event='workflow_dispatch', workflow=workflow, run_id=rid)
    require(selected is not None and selected.canonical and selected.slot == {
        'repository':slug.casefold(), 'source_sha':target, 'source_tree':binding['source_tree'],
        'branch':binding['base'], 'workflow':workflow, 'event':'workflow_dispatch', 'pr_number':None},
        'TARGET_EVIDENCE_MISSING')
    row = selected.row
    require(row.get('state') == 'PASS_CI24_VERIFIED' and row.get('run_id') == rid
            and row.get('run_attempt') == attempt and row.get('repository_id') == proof['repository_id']
            and row.get('last_observation', {}).get('status') == 'VERIFIED'
            and row['last_observation'].get('run_id') == rid, 'TARGET_EVIDENCE_MISSING')
    return row


def _ci24(root, client, binding, proof, policy, selector):
    """The native receiver independently verifies the complete v2 campaign.

    Mixed shard provenance remains owned by QRE08; no reconstruction of a
    passing aggregate from missing summary/failed campaign is permitted.
    """
    profile = _ci_profile(root, binding, proof, policy)
    slug = binding['repository']; rid = selector['run_id']; attempt = selector['run_attempt']
    raw = client.get_run(slug, rid)
    require(raw.get('run_attempt') == attempt and raw.get('event') == 'workflow_dispatch', 'IDENTITY_CHANGED')
    q.ci24_adopt_run(root, run_id=rid, client=client, slug=slug)
    native = q.ci24_resume(root, explicit_run_id=rid, client=client, slug=slug)
    evidence = native.get('verification') or {}
    retained = _ci_receipt(root, binding, proof, profile, rid, attempt)
    require(retained.get('verification') == evidence and retained.get('last_observation') == native.get('last_observation'), 'EVIDENCE_CHANGED')
    require(native.get('state') == 'PASS_CI24_VERIFIED' and native.get('ci_verified') is True
            and native.get('qualification_complete') is True and native.get('qualification_scope') == 'exact-source'
            and native.get('source_sha') == proof['merge_commit'] == native.get('tested_source_sha')
            and native.get('source_tree') in (None, binding['source_tree']) and native.get('repository') == slug
            and native.get('run_id') == rid and native.get('run_attempt') == attempt
            and native.get('workflow_id') == profile.route('workflow_dispatch')['workflow_id']
            and evidence.get('complete') is True and evidence.get('run_id') == rid and evidence.get('run_attempt') == attempt
            and evidence.get('shards_verified') == evidence.get('shard_archives_verified') == 24
            and evidence.get('summary_archives_verified') == 1
            and all(evidence.get(k) == v for k,v in profile.binding().items()), 'TARGET_EVIDENCE_MISSING')
    archives = evidence['artifact_archive_sha256']
    require(isinstance(archives, dict) and set(archives) == profile.artifacts(rid, attempt)
            and all(s.match(s.HEX, d) for d in archives.values()), 'ROSTER_CHANGED')
    row = {'decision': 'FRESH_QUALIFIED', 'satisfied': True, 'event': 'workflow_dispatch',
           'run_id': rid, 'run_attempt': attempt, 'workflow_id': native['workflow_id'],
           'workflow_conclusion': 'success', 'native_evidence_sha256': s.graph_hash(evidence),
           'artifact_archive_sha256': archives, **profile.binding()}
    if 'shard_provenance' in evidence:
        report = output.ci24_report({**native, 'source_tree':binding['source_tree']})
        require(report['inventory_complete'] and report['counts']['satisfied'] == 24, 'ROSTER_CHANGED')
        row['shard_provenance'] = evidence['shard_provenance']
    return row


def _ci_stamp(root, client, binding, proof, policy, row):
    profile = _ci_profile(root, binding, proof, policy)
    rid, attempt, slug = row['run_id'], row['run_attempt'], binding['repository']
    retained = _ci_receipt(root, binding, proof, profile, rid, attempt)
    require(s.graph_hash(retained['verification']) == row['native_evidence_sha256'], 'EVIDENCE_CHANGED')
    run = client.get_run(slug, rid)
    require(run.get('id') == rid and run.get('run_attempt') == attempt and run.get('event') == 'workflow_dispatch'
            and run.get('head_sha') == proof['merge_commit'] and run.get('head_branch') == binding['base']
            and run.get('workflow_id') == row['workflow_id'] and run.get('status') == 'completed'
            and run.get('conclusion') == 'success' and s.repository_matches(run.get('repository'), policy)
            and s.repository_matches(run.get('head_repository'), policy), 'EVIDENCE_CHANGED')
    require(all(row.get(k) == v for k,v in profile.binding().items()), 'POLICY_CHANGED')
    ci24_receiver.remote_binding(client, profile, root, retained, run)
    catalog = q.artifact_list(client, slug, rid)['artifacts']
    for artifact in catalog:
        s.check_artifact_deadline(artifact)
    require(len(catalog) == len(row['artifact_archive_sha256'])
            and {a['name']: s._digest(a['digest']) for a in catalog} == row['artifact_archive_sha256'], 'EVIDENCE_CHANGED')
    from .native_ci_observation import validate_jobs
    from .ci24_shard_reuse import verify_campaign_jobs
    jobs = validate_jobs(client.run_attempt_jobs(slug, rid, attempt), rid, attempt, require_ids=True)
    require(len(jobs) == len(profile.jobs('workflow_dispatch'))
            and {j['name'] for j in jobs} == profile.jobs('workflow_dispatch')
            and all(j['status'] == 'completed' and j['conclusion'] == ('skipped' if j['name'] in profile.skipped_jobs('workflow_dispatch') else 'success') for j in jobs), 'ROSTER_CHANGED')
    verify_campaign_jobs(root, proof['merge_commit'], profile, jobs, 'workflow_dispatch')
    # Preserve original workflow outcomes (including failure), and reobserve
    # each selected origin's run, job roster and exact artifact metadata.
    from . import ci24_shard_reuse as shard_reuse
    origins = []; original_outcomes = {}; observed = {}
    for n, item in sorted(row.get('shard_provenance', {}).items()):
        origin = item['origin']
        if origin is None:
            continue
        key = (origin['run_id'], origin['run_attempt'])
        if key not in observed:
            old = client.get_run(slug, origin['run_id']); source = old.get('head_sha')
            require(old.get('id') == origin['run_id'] and old.get('run_attempt') == origin['run_attempt']
                    and old.get('event') == 'workflow_dispatch' and old.get('status') == 'completed'
                    and old.get('conclusion') in ('success', 'failure', 'cancelled', 'timed_out') and s.match(s.SHA, source)
                    and s.repository_matches(old.get('repository'), policy) and s.repository_matches(old.get('head_repository'), policy)
                    and s.recursive_git(root, 'merge-base', source, proof['merge_commit']).decode().strip() == source
                    and q._ci24_timestamp(old.get('updated_at')) <= q._ci24_timestamp(run.get('created_at')), 'EVIDENCE_CHANGED')
            old_profile = ci24_profiles.select(root, source, slug)
            require(old_profile.binding() == profile.binding(), 'POLICY_CHANGED')
            route = old_profile.route('workflow_dispatch')
            record = {'repository':slug, 'source_sha':source, 'branch':old['head_branch'], 'event':'workflow_dispatch',
                      'workflow':route['workflow'], 'workflow_id':route['workflow_id'], 'run_id':key[0],
                      'run_attempt':key[1], **old_profile.binding()}
            old_identity = ci24_receiver.remote_binding(client, old_profile, root, record, old)
            ci24_receiver.verify_identity(root, source, old_profile, old_identity)
            old_jobs = validate_jobs(client.run_attempt_jobs(slug, *key), *key, require_ids=True)
            shard_reuse.original_jobs(old_profile, old_jobs, old['conclusion'])
            old_catalog = client.run_artifacts(slug, key[0])
            observed[key] = (old, old_profile, old_jobs, old_catalog)
            original_outcomes[str(key[0])] = {'run_attempt':key[1], 'workflow_conclusion':old['conclusion']}
        old, old_profile, old_jobs, old_catalog = observed[key]
        old_fp, old_group, _, config = shard_reuse.inputs(root, old['head_sha'], old_profile, origin['shard'])
        current_fp, current_group, _, _ = shard_reuse.inputs(root, proof['merge_commit'], profile, int(n))
        require(old_group == current_group and old_fp == current_fp == item['fingerprint'], 'INPUTS_CHANGED')
        selected = [j for j in old_jobs if j.get('name') == f"CI24 shard {origin['shard']}/24"]
        require(len(selected) == 1, 'ROSTER_CHANGED')
        shard_reuse.verify_shard_job(selected[0], config)
        name = old_profile.shard_name(origin['shard'], *key)
        matches = [a for a in old_catalog if a.get('name') == name]
        require(len(matches) == 1 and matches[0]['id'] == origin['artifact_id'], 'EVIDENCE_CHANGED')
        artifact = client.get_artifact(slug, origin['artifact_id'])
        s.check_artifact_deadline(artifact); s.check_artifact_deadline(matches[0])
        meta = s._metadata(artifact, slug, old, exact_id=origin['artifact_id'])
        require(meta == s._metadata(matches[0], slug, old) and s._digest(meta['digest']) == origin['sha256'], 'EVIDENCE_CHANGED')
        origins.append({'run': old, 'jobs': sorted(old_jobs,key=lambda j:j['id']), 'artifact': meta})
    return s.graph_hash({'run':run, 'jobs':sorted(jobs,key=lambda j:j['id']), 'catalog':sorted(catalog,key=lambda a:a['id']), 'origins':origins}), original_outcomes


def compose(root, ci_root, client, sid, raw_selection):
    """Read-only composition; durable publication belongs to main()."""
    binding, proof = native_merge(root, client, sid)
    policy, native = load_policy(root, binding, proof)
    chosen = selection(raw_selection, binding, proof, policy)
    merge = s.merge_binding(client, native, binding['number'], proof['merge_commit'])
    require(merge['base'] == binding['base_sha'] and merge['head'] == binding['head_sha']
            and merge['tree'] == binding['source_tree'], 'IDENTITY_CHANGED')
    rows, stamps = [], {}
    ci = {'decision':'FRESH_REQUIRED','satisfied':False,'reason':'EVIDENCE_MISSING'}
    if chosen['ci24'] is not None:
        try:
            ci = _ci24(ci_root, client, binding, proof, policy, chosen['ci24'])
            ci_stamp, original_outcomes = _ci_stamp(ci_root, client, binding, proof, policy, ci)
            ci['original_workflow_outcomes'] = original_outcomes
        except s.ERRORS as exc:
            ci = {'decision':'FRESH_REQUIRED','satisfied':False,'reason':s.invalidation_reason(exc), **chosen['ci24']}
    gates = {g['id']:g for g in native['gates']}
    for gid, gate in gates.items():
        selector = chosen['gates'].get(gid)
        entry = {'gate':gid,'workflow_id':gate['workflow_id'],'state':'FRESH_VALIDATION_REQUIRED','reason':'EVIDENCE_MISSING'}
        if selector is not None:
            try:
                entry = _source_evidence(root, client, native, gate, merge, selector)
                stamps[gid] = _source_stamp(root, client, native, gate, entry, merge)
            except s.ERRORS as exc:
                entry = {'gate':gid,'workflow_id':gate['workflow_id'],'state':'FRESH_VALIDATION_REQUIRED',
                         'reason':s.invalidation_reason(exc),'selected':selector}
        rows.append(entry)
    # Late drift cannot yield an aggregate of inconsistent observations.
    for entry in rows:
        gid = entry['gate']
        if gid in stamps:
            try:
                require(_source_stamp(root, client, native, gates[gid], entry, merge) == stamps[gid], 'EVIDENCE_CHANGED')
                s.check_trust(native, gates[gid], entry, proof['merge_commit'], binding['source_tree'], policy['sha256'])
            except s.ERRORS as exc:
                entry.clear(); entry.update(gate=gid,workflow_id=gates[gid]['workflow_id'],state='FRESH_VALIDATION_REQUIRED',reason=s.invalidation_reason(exc))
    if ci['satisfied']:
        try:
            require(_ci_stamp(ci_root, client, binding, proof, policy, ci) == (ci_stamp, ci['original_workflow_outcomes']), 'EVIDENCE_CHANGED')
            from .qualification_trust import guard
            guard(proof['repository_id'], ci, policy['sha256'], native.get('_trust_policy_sha256'), proof['merge_commit'], reviewed=native.get('_trust_denials', ()))
        except s.ERRORS as exc:
            ci = {'decision':'FRESH_REQUIRED','satisfied':False,'reason':s.invalidation_reason(exc), **chosen['ci24']}
    require(native_merge(root, client, sid) == (binding, proof) and load_policy(root, binding, proof) == (policy, native)
            and s.merge_binding(client, native, binding['number'], proof['merge_commit']) == merge, 'EVIDENCE_CHANGED')
    # Duplicate selected jobs/artifacts cannot satisfy different obligations.
    keys = [(e['run_id'],e['run_attempt'],e['job_id']) for e in rows if 'job_id' in e]
    require(len(keys) == len(set(keys)), 'EVIDENCE_AMBIGUOUS')
    decisions = s.partial_decisions(native, rows)
    qualified = decisions['qualified'] and ci['satisfied']
    result = {'schema':RECEIPT_SCHEMA,'repository':binding['repository'],'repository_id':proof['repository_id'],
            'pr_number':binding['number'],'head_sha':binding['head_sha'],'base_sha':binding['base_sha'],
            'target_sha':proof['merge_commit'],'source_tree':binding['source_tree'], 'policy_sha256':policy['sha256'],
            'source_policy_sha256':native['sha256'],'selection_sha256':s.graph_hash(chosen),
            'status':'COMPOSITE_QUALIFIED' if qualified else 'FRESH_VALIDATION_REQUIRED',
            'composition_qualified':qualified,'source_obligations':decisions,'source_evidence':rows,'ci24':ci,
            'fresh_required':decisions['fresh_required'] + ([] if ci['satisfied'] else ['ci24']),
            'required_workflows_replaced':False,'dispatch_authorized':False,'merge_authorized':False,
            'release_qualified':False,'device_qualified':False}
    if qualified:
        from .qualification_trust import guard
        guard(proof['repository_id'], s.graph_hash(result), reviewed=native.get('_trust_denials', ()))
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--ci24-repo', type=Path, required=True, help='Separate clean exact merged-base worktree')
    parser.add_argument('--id', required=True, help='Existing native delivery session')
    parser.add_argument('--selection', type=Path, required=True)
    parser.add_argument('--selection-sha256', required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        root = args.repo.resolve(strict=True); ci_root = args.ci24_repo.resolve(strict=True)
        output._output_path(root, args.output); output._output_path(ci_root, args.output)
        require(root != ci_root and s.match(s.HEX, args.selection_sha256), 'IDENTITY_CHANGED')
        raw = s.strict_json(pinned_read(args.selection, args.selection_sha256, limit=65536))
        result = compose(root, ci_root, merge_api._client('auto'), args.id, raw)
        if result['composition_qualified']:
            output.retain(root, args.output, result)
        print(json.dumps(result, sort_keys=True, indent=2))
        return 0 if result['composition_qualified'] else 3
    except s.ERRORS + (RuntimeError, OverflowError):
        print('QUALIFICATION_COMPOSITION_REFUSED', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
