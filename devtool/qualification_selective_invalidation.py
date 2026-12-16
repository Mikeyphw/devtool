"""QRE41 selective local/hosted gate planning and current evidence projection.

The native planner remains advisory. Only the actual deterministic guest
executor can retain local cross-tree evidence; hosted evidence is acquired
through the existing independent provider verifier, not accepted from JSON.
"""
from __future__ import annotations

from pathlib import Path
from contextlib import ExitStack
from copy import deepcopy

from . import qualification_effective_inputs as e
from . import qualification_impact as hosted
from . import qualification_guest_gate as guest
from . import qualification_native_gate as native
from . import qualification_native_cgroup as native_cgroup
from . import qualification_published_source as publication

SCHEMA = 'devtool.selective-invalidation.v1'


def plan(root, base, target, previous_gates, gates, *, lanes=(), provider=None, hosted_binding=None,
         publication_binding=None):
    """Analyze added/removed/changed obligations, propagating prerequisite impact."""
    e.need(type(previous_gates) is list, 'INVALID_PREVIOUS_GATE_ROSTER')
    previous = {g['id']: g for g in e._ordered(previous_gates)} if previous_gates else {}
    ordered = e._ordered(gates)
    current = {g['id']: g for g in ordered}
    local = e.plan(root, base, target, ordered, lanes=lanes)
    by_id = {row['id']: row for row in local['gates']}
    rows = []
    states = {}
    for gate in ordered:
        gid = gate['id']; row = dict(by_id[gid]); reasons = []
        if gid not in previous:
            reasons.append('GATE_ADDED')
        elif previous[gid] != gate:
            reasons.append('GATE_CONTRACT_CHANGED')
        if row['changed_inputs']:
            reasons.append('INPUTS_CHANGED')
        if row['resource_lanes']:
            reasons.append('SHARED_RESOURCE_REVIEW_REQUIRED')
        if any(states.get(dep) != 'UNCHANGED' for dep in gate['requires']):
            reasons.append('PREREQUISITE_INVALIDATED')
        if row['impact'] == 'CHANGED' and not reasons:
            reasons.append('INTEGRATED_SOURCE_CHANGED')
        if reasons:
            row['impact'] = 'CHANGED'
        states[gid] = row['impact']
        row.update(reasons=reasons or ['RUNTIME_PROOF_REQUIRED'], decision='EXECUTE',
                   evidence_state='UNVERIFIED', qualification_credit=False)
        rows.append(row)
    removed = [{'id': gid, 'impact': 'REMOVED', 'decision': 'RECONCILE_OBLIGATION',
                'reasons': ['GATE_REMOVED'], 'qualification_credit': False}
               for gid in sorted(set(previous) - set(current))]
    provider_report = None; publication_report = None
    if hosted_binding is not None:
        e.need(provider is not None and hosted_binding['source'] == target, 'HOSTED_SOURCE_MISMATCH')
        provider_report = hosted.plan(Path(root), provider, **hosted_binding)
        if provider_report['state'] == 'PLANNED':
            e.need(provider_report['source_tree'] == local['target_tree'] and provider_report['base'] == base and
                   provider_report['base_tree'] == local['base_tree'], 'HOSTED_LOCAL_SOURCE_MISMATCH')
        # Keep the two scopes separate: same named gate is not proof of the
        # same obligation, and historical hosted candidates are not local credit.
    if publication_binding is not None:
        e.need(provider is not None, 'PUBLICATION_PROVIDER_REQUIRED')
        publication_report = publication.reconcile(root, provider, **publication_binding)
        e.need(publication_report.get('preimage') == {'commit': target, 'tree': local['target_tree']},
               'PUBLISHED_PREIMAGE_MISMATCH')
    report = {'schema': SCHEMA, 'base': base, 'base_tree': local['base_tree'], 'target': target,
              'target_tree': local['target_tree'], 'input_plan': local, 'local_gates': rows,
              'removed_obligations': removed, 'hosted_plan': provider_report, 'publication': publication_report,
              'qualified': False, 'skip_authorized': False, 'dispatch_authorized': False}
    return {**report, 'plan_sha256': e.digest(report)}


def execute_local_guest(root, store, plan_value, base, target, previous_gates, gates, gate_id,
                        guest_review, guest_pin, *, node, external=None, lanes=(), fresh=False, provider=None,
                        hosted_binding=None, publication_binding=None):
    """Recompute the exact plan, then execute/retain one actual local obligation."""
    current = plan(root, base, target, previous_gates, gates, lanes=lanes, provider=provider,
                   hosted_binding=hosted_binding, publication_binding=publication_binding)
    e.need(current == plan_value, 'INVALIDATION_PLAN_CHANGED')
    chosen = [g for g in gates if g['id'] == gate_id]
    e.need(len(chosen) == 1 and chosen[0]['profile'] == 'deterministic-guest' and not chosen[0]['requires'] and
           guest_review['gate'] == gate_id and guest_review['paths'] == chosen[0]['paths'], 'GUEST_SCOPE_MISMATCH')
    guest.review_model(guest_review, guest_pin)
    e.need(not guest_review['requires'], 'GUEST_SCOPE_MISMATCH')
    root, store = guest._store(root, store)
    row = next(r for r in current['local_gates'] if r['id'] == gate_id)
    with guest.q.lock(store), guest.q.lock(guest._scope(store, guest_review)):
        result = guest._run_locked(root, target, store, guest_review, guest_pin, node=node,
                                   external={} if external is None else external,
                                   fresh=fresh or _requires_fresh(row), prerequisites={}, contract=chosen[0])
    e.need(result['source'] == target and result['source_tree'] == current['target_tree'], 'GUEST_SOURCE_MISMATCH')
    if provider is not None:
        e.need(plan(root, base, target, previous_gates, gates, lanes=lanes, provider=provider,
                    hosted_binding=hosted_binding, publication_binding=publication_binding) == current,
               'PROVIDER_OBSERVATION_CHANGED')
    return {'schema': SCHEMA, 'gate': gate_id, 'plan_sha256': current['plan_sha256'], 'local_result': result,
            'qualification_credit': result['qualification_passed'], 'aggregate_qualified': False,
            'hosted_qualified': False, 'skip_authorized': False}


GRAPH_REVIEW = 'devtool.local-gate-graph-review.v1'
GRAPH_RESULT = 'devtool.local-gate-graph-result.v1'


def _requires_fresh(row):
    return bool({'GATE_ADDED', 'GATE_CONTRACT_CHANGED', 'SHARED_RESOURCE_REVIEW_REQUIRED'} & set(row['reasons']))


def _graph_review(policy, pin, previous_gates, gates, reviews, lanes):
    """Require independent review of the full local graph, not self-issued credit."""
    fields = {'schema', 'repository', 'repository_id', 'previous_gates', 'gates',
              'reviews', 'retired_gates', 'integration_gates', 'plan_sha256'}
    e.need(type(policy) is dict and fields <= set(policy) <= fields | {'resource_boundary'} and policy['schema'] == GRAPH_REVIEW and
           e.digest(policy) == pin and policy['previous_gates'] == previous_gates and policy['gates'] == gates,
           'GRAPH_REVIEW_PIN_REQUIRED')
    ordered = e._ordered(gates)
    current = {g['id']: g for g in ordered}
    if 'resource_boundary' in policy:
        e.need(policy['resource_boundary'] in ('closed-virtual-only-v1', guest.vm.resource_fence_module.POLICY, guest.vm.READ_FENCE_POLICY) and
               all(g['profile'] == 'deterministic-guest' for g in ordered),
               'CLOSED_RESOURCE_BOUNDARY_REQUIRED')
    old = {g['id'] for g in e._ordered(previous_gates)} if previous_gates else set()
    e.need(type(policy['retired_gates']) is dict and set(policy['retired_gates']) == old-set(current),
           'REMOVED_GATE_REVIEW_REQUIRED')
    for gid, retirement in policy['retired_gates'].items():
        e.need(type(retirement) is dict and set(retirement) == {'reason', 'replacement'} and
               type(retirement['reason']) is str and 0 < len(retirement['reason'].strip()) <= 1024 and
               (retirement['replacement'] is None or retirement['replacement'] in current),
               'INVALID_GATE_RETIREMENT')
    integration = policy['integration_gates']
    e.need(type(integration) is list and all(type(g) is str and g in current for g in integration) and
           len(set(integration)) == len(integration) and (len(lanes) < 2 or integration),
           'INTEGRATION_GATE_REVIEW_REQUIRED')
    e.need(type(reviews) is dict and type(policy['reviews']) is dict and
           set(reviews) == set(current) == set(policy['reviews']), 'GRAPH_GATE_ROSTER_MISMATCH')
    for gid, contract in current.items():
        adapter = guest if contract['profile'] == 'deterministic-guest' else native
        review = adapter.review_model(reviews[gid], policy['reviews'][gid])
        e.need(review['gate'] == gid and review['repository'] == policy['repository'] and
               review['repository_id'] == policy['repository_id'] and review['paths'] == contract['paths'] and
               review['requires'] == contract['requires'], 'GRAPH_GATE_REVIEW_MISMATCH:' + gid)
        if policy.get('resource_boundary') in (guest.vm.resource_fence_module.POLICY, guest.vm.READ_FENCE_POLICY):
            options = guest._runtime_options(review['runtime'])
            e.need(options.get('resource_fence') is True, 'KERNEL_RESOURCE_FENCE_REQUIRED')
            if policy['resource_boundary'] == guest.vm.READ_FENCE_POLICY:
                e.need('read_fence' in options, 'KERNEL_READ_FENCE_REQUIRED')
    # A reproducible bootstrap comparison requires two disjoint, closed
    # compiler lineages. Shared source bytes are permitted, shared execution
    # origins are not. This proves agreement of reviewed builds, not the
    # semantic correctness or trustworthiness of an arbitrary compiler.
    def closure(gid):
        pending = [gid]; seen = set()
        while pending:
            item = pending.pop()
            if item not in seen:
                seen.add(item); pending.extend(current[item]['requires'])
        return seen
    for gid, review in reviews.items():
        if review.get('adapter') == native.build.ADAPTER:
            for spec in native.build.generated_specs(review['execution']):
                producers = [spec['producer'], *native.build.reproduction_producers(spec)]
                e.need(set(producers) <= set(current[gid]['requires']), 'NATIVE_GENERATED_PRODUCER_REQUIRED')
                for producer in producers:
                    upstream = reviews[producer]
                    e.need(upstream.get('adapter') == native.build.ADAPTER and
                           upstream['execution'].get('artifact_output') == native.artifacts.CAS_FORMAT,
                           'NATIVE_GENERATED_ENTRY_REQUIRES_CAS')
                    selected = review.get('artifact_projection', {}).get(producer)
                    e.need(selected is None or spec['path'] in selected, 'NATIVE_GENERATED_ARTIFACT_NOT_PROJECTED')
                if len(producers) > 1:
                    seen = set()
                    source = set(current[producers[0]]['paths'])
                    for producer in producers:
                        branch = closure(producer)
                        e.need(not seen & branch and source and source == set(current[producer]['paths']),
                               'NATIVE_GENERATED_LINEAGE_NOT_INDEPENDENT')
                        seen.update(branch)
                        e.need(all(reviews[k].get('adapter') == native.build.ADAPTER for k in branch),
                               'NATIVE_GENERATED_LINEAGE_NOT_NATIVE')
        module = review.get('module')
        if type(module) is not dict or 'reproduced_by' not in module:
            continue
        primary, reference = module['prerequisite'], module['reproduced_by']
        left, right = closure(primary), closure(reference)
        e.need(not left & right and all(current[k]['profile'] == 'deterministic-guest' for k in left | right),
               'BOOTSTRAP_COMPILER_LINEAGE_NOT_INDEPENDENT')
        e.need(current[primary]['paths'] and set(current[primary]['paths']) == set(current[reference]['paths']),
               'BOOTSTRAP_SOURCE_SCOPE_MISMATCH')
        # At least the primary compiler must itself be generated by an actual
        # reviewed execution, not merely loaded from a committed binary.
        source_compiler = reviews[primary].get('module')
        e.need(type(source_compiler) is dict and 'prerequisite' in source_compiler,
               'BOOTSTRAP_COMPILER_DERIVATION_REQUIRED')
        e.need(reviews[primary]['module'] != reviews[reference]['module'],
               'BOOTSTRAP_COMPILER_IDENTITY_NOT_DISTINCT')
    return ordered


def execute_local_graph(root, store, plan_value, base, target, previous_gates, gates,
                        graph_review, graph_pin, reviews, *, node, external=None, lanes=(), fresh=False,
                        provider=None, hosted_binding=None, publication_binding=None, resume_id=None):
    """Execute the reviewed mixed local graph in dependency order.

    Each prerequisite is read from the actual direct execution history under
    the same locks as execution/revocation. Its receipt identity and emitted
    bytes become actual downstream guest inputs. This is local coverage only;
    the QRE43 composite/hosted admission boundaries remain untouched.
    """
    # Snapshot caller data; only the immutable Git objects and exact reviewed
    # inputs are allowed to change the equivalence computation.
    previous_gates, gates, graph_review, reviews, lanes = deepcopy((previous_gates, gates, graph_review, reviews, lanes))
    external = {} if external is None else deepcopy(external)
    ordered = _graph_review(graph_review, graph_pin, previous_gates, gates, reviews, lanes)
    e.need(type(external) is dict and set(external) <= set(reviews), 'GRAPH_EXTERNAL_ROSTER_MISMATCH')
    current = plan(root, base, target, previous_gates, gates, lanes=lanes, provider=provider,
                   hosted_binding=hosted_binding, publication_binding=publication_binding)
    e.need(current == plan_value and graph_review['plan_sha256'] == current['plan_sha256'], 'INVALIDATION_PLAN_CHANGED')
    root, store = guest._store(root, store)
    for review in reviews.values():
        guest._repository(root, review)
    by_id = {r['id']: r for r in current['local_gates']}
    evidence = {}; rows = []
    with ExitStack() as locks:
        locks.enter_context(guest.q.lock(store))
        # Retain the scope locks too, to exclude an older standalone executor
        # that already acquired its gate lock before this transaction began.
        for gid in sorted(reviews):
            locks.enter_context(guest.q.lock(guest._scope(store, reviews[gid])))
        # Persist the full graph intent before any child can execute.
        graph_scope = guest._scope(store, {**graph_review, 'gate': '$graph'})
        history, prior = guest._history(graph_scope)
        e.need(resume_id is None or isinstance(resume_id, str) and 0 < len(resume_id) <= 128 and
               all(c.isascii() and (c.isalnum() or c in '-_') for c in resume_id), 'INVALID_GRAPH_RESUME_ID')
        graph_effective = {'plan_sha256': current['plan_sha256'], 'graph_review_sha256': graph_pin, 'fresh': fresh,
                           'resume_id': resume_id, 'controller': guest._controller_identity(),
                           'native_controller': {name: guest.sha((Path(native.__file__).parent / name).read_bytes())
                               for name in ('qualification_native_gate.py', 'qualification_campaign_recovery.py',
                                            'qualification_dependency_preflight.py', 'qualification_runtime_envelope.py',
                                            'qualification_graph_session.py', 'qualification_native_build.py',
                                            'qualification_native_build_launcher.py', 'qualification_native_cgroup.py',
                                            'qualification_toolchain_attestation.py')},
                           'external': {g: {k: guest.sha(v) for k, v in values.items()} for g, values in external.items()},
                           'node': str(Path(node).resolve())}
        old = [(i, r) for i, r in history if resume_id is not None and i['effective'].get('resume_id') == resume_id]
        terminal_graph = None
        if not old:
            # An unresolved OCI journal must remain resumable by its exact
            # owner. Do not supersede that graph merely by selecting a new ID.
            for scope in store.iterdir():
                if not scope.is_dir() or scope.is_symlink() or not guest.HEX.fullmatch(scope.name):
                    continue
                for attempt in scope.glob('attempt-*'):
                    if (attempt / 'oci-journal').exists() and not (attempt / 'result.json').exists():
                        raise guest.q.Refusal('OCI_RECOVERY_PENDING:RESUME_ORIGINAL_GRAPH')
                    if (not (attempt / 'result.json').exists() and
                            any(native_cgroup.journal_present(r) for r in (attempt/'namespace-journal').glob('run-*'))):
                        raise guest.q.Refusal('NATIVE_BUILD_CGROUP_RECOVERY_PENDING:RESUME_ORIGINAL_GRAPH')
        if old:
            e.need(len(old) == 1 and old[0] == history[-1], 'GRAPH_RESUME_SUPERSEDED')
            intent, terminal_graph = old[0]
            e.need(intent['commit'] == target and intent['tree'] == current['target_tree'] and
                   intent['effective'] == graph_effective, 'GRAPH_RESUME_BINDING_CHANGED')
            directory = graph_scope / f"attempt-{intent['sequence']:06d}"
        else:
            directory, intent = guest._attempt(graph_scope, history, prior, {
                'commit': target, 'tree': current['target_tree'], 'effective': graph_effective,
                'effective_sha256': e.digest(graph_effective), 'projection': []})
        for index, contract in enumerate(ordered):
            gid = contract['id']; review = reviews[gid]; pin = graph_review['reviews'][gid]
            is_guest = contract['profile'] == 'deterministic-guest'
            missing = [dep for dep in contract['requires'] if dep not in evidence]
            deps = {dep: evidence[dep] for dep in contract['requires'] if dep in evidence}
            child_scope = guest._scope(store, review)
            child_history, child_prior = guest._history(child_scope)
            marker_path = directory / f'gate-{index:06d}.json'
            resumed = None; sequence = None
            marker_binding = {'graph_intent': intent['sha256'], 'gate': gid, 'review': pin,
                              'prerequisites': e.digest(deps), 'missing': missing}
            if marker_path.exists():
                marker = guest.check_seal(guest.q.load(marker_path))
                e.need(all(marker[k] == v for k, v in marker_binding.items()), 'GRAPH_GATE_JOURNAL_CHANGED')
                seq = marker['sequence']
                e.need(type(seq) is int and seq > 0 and len(child_history) in (seq-1, seq), 'GRAPH_GATE_SUPERSEDED')
                if len(child_history) == seq:
                    child_intent, child_result = child_history[-1]
                    e.need(child_intent.get('graph_owner') == intent['sha256'] and
                           child_intent['previous'] == marker['previous'] and child_intent['commit'] == target and
                           child_intent['tree'] == current['target_tree'], 'GRAPH_GATE_JOURNAL_CHANGED')
                    if child_result is not None:
                        resumed = {**child_result, 'source': target, 'source_tree': current['target_tree'],
                                   'effective_sha256': child_intent['effective_sha256'], 'sequence': seq}
                    else:
                        sequence = seq
                else:
                    e.need(child_prior == marker['previous'], 'GRAPH_GATE_JOURNAL_CHANGED')
            else:
                e.need(terminal_graph is None, 'GRAPH_GATE_JOURNAL_MISSING')
                guest._write(marker_path, guest.seal({**marker_binding, 'sequence': len(child_history)+1,
                                                       'previous': child_prior}))
            if resumed is not None:
                result = resumed
                if result['qualification_passed']:
                    e.need(not missing, 'GRAPH_PREREQUISITE_CHANGED')
                    if is_guest:
                        binding = guest._prepare(root, target, review, pin, external.get(gid, {}), deps, contract, store=store)[0]
                        e.need(guest.vm.measure_backend(node=Path(node), expected_node_sha256=review['runtime']['backend']['node_sha256'], **guest._runtime_options(review['runtime'])) ==
                               review['runtime'], 'RUNTIME_CHANGED')
                    else:
                        binding = native.binding(root, base, target, review, pin, external.get(gid, {}), deps, contract, store=store)
                    e.need(binding['effective_sha256'] == result['effective_sha256'], 'GRAPH_RESUME_GATE_BINDING_CHANGED')
                    if not is_guest:
                        native.verify_resumed(root, store, review, result, deps)
            elif terminal_graph is not None:
                raise e.InputRefusal('GRAPH_TERMINAL_GATE_MISSING')
            elif missing:
                e.need(sequence is None, 'GRAPH_BLOCKED_GATE_INTERRUPTED')
                result = guest._refused(store, review, pin, target, current['target_tree'],
                                        'PREREQUISITE_NOT_PASSED:' + ','.join(missing), state='BLOCKED', graph_owner=intent['sha256'])
            elif is_guest:
                result = guest._run_locked(root, target, store, review, pin, node=node,
                                           external=external.get(gid, {}),
                                           fresh=fresh or gid in graph_review['integration_gates'] or _requires_fresh(by_id[gid]),
                                           prerequisites={dep: evidence[dep] for dep in contract['requires']},
                                           contract=contract, capture_preparation_refusal=True, resume_sequence=sequence, graph_owner=intent['sha256'])
            else:
                result = native._run_locked(root, base, target, store, review, pin,
                                            external=external.get(gid, {}),
                                            prerequisites={dep: evidence[dep] for dep in contract['requires']},
                                            contract=contract, resume_sequence=sequence, graph_owner=intent['sha256'])
            e.need(result['source'] == target and result['source_tree'] == current['target_tree'], 'GUEST_SOURCE_MISMATCH')
            if result['qualification_passed']:
                evidence[gid] = (guest._dependency_evidence if is_guest else native.evidence)(store, review, result)
            rows.append({'id': gid, 'result': result, 'prerequisites': list(contract['requires']),
                         'direct_evidence': evidence.get(gid), 'qualification_credit': gid in evidence})
        # Re-observe the provider/local source and the actual material of every
        # successful gate before reporting coverage. A stale graph has no credit.
        e.need(plan(root, base, target, previous_gates, gates, lanes=lanes, provider=provider,
                    hosted_binding=hosted_binding, publication_binding=publication_binding) == current,
               'INVALIDATION_PLAN_CHANGED')
        runtimes = {}
        for row, contract in zip(rows, ordered):
            gid = row['id']
            if gid in evidence:
                review = reviews[gid]
                deps = {dep: evidence[dep] for dep in contract['requires']}
                if contract['profile'] == 'deterministic-guest':
                    binding = guest._prepare(root, target, review, graph_review['reviews'][gid], external.get(gid, {}), deps, contract, store=store)[0]
                    runtimes[e.digest(review['runtime'])] = review['runtime']
                    proof = guest._dependency_evidence(store, review, row['result'])
                else:
                    binding = native.binding(root, base, target, review, graph_review['reviews'][gid], external.get(gid, {}), deps, contract, store=store)
                    proof = native.evidence(store, review, row['result'])
                e.need(binding['effective_sha256'] == row['result']['effective_sha256'] and
                       proof == evidence[gid], 'GRAPH_EVIDENCE_CHANGED')
        # Reobserve each distinct runtime only after all successful material
        # and provenance checks; never substitute the earlier measurement.
        for runtime in runtimes.values():
            e.need(guest.vm.measure_backend(node=Path(node), expected_node_sha256=runtime['backend']['node_sha256'], **guest._runtime_options(runtime)) ==
                   runtime, 'RUNTIME_CHANGED')
        counts = {state: sum(r['result']['state'] == state for r in rows)
                  for state in ('EXECUTED_PASS', 'EXECUTED_FAIL', 'RETAINED_PASS', 'REFUSED', 'BLOCKED')}
        report = {'schema': GRAPH_RESULT, 'plan_sha256': current['plan_sha256'], 'graph_review_sha256': graph_pin,
                  'source': target, 'source_tree': current['target_tree'], 'gates': rows, 'counts': counts,
                  'retired_gates': graph_review['retired_gates'], 'local_coverage_complete': set(evidence) == set(reviews),
                  'aggregate_qualified': False, 'hosted_qualified': False, 'skip_authorized': False}
        if 'resource_boundary' in graph_review:
            report['resource_boundary'] = graph_review['resource_boundary']
        derivations = _bootstrap_derivations(store, ordered, reviews, evidence, target, current['target_tree'])
        if derivations:
            report['bootstrap_derivations'] = derivations
        native_derivations = _native_derivations(ordered, reviews, rows)
        if native_derivations:
            report['native_bootstrap_derivations'] = native_derivations
        report = guest.seal(report)
        if terminal_graph is not None:
            e.need(terminal_graph['receipt'] == report, 'GRAPH_TERMINAL_RESULT_CHANGED')
            return report
        guest._finish(directory, intent, {**guest._result(intent),
                      'state': 'EXECUTED_PASS' if report['local_coverage_complete'] else 'EXECUTED_FAIL',
                      'qualification_passed': report['local_coverage_complete'], 'receipt': report})
        return report


def _bootstrap_derivations(store, ordered, reviews, evidence, target, tree):
    """Expose the exact source/compiler/artifact chain already verified under lease."""
    contracts = {g['id']: g for g in ordered}
    def lineage(gid):
        seen = set()
        def visit(item):
            if item not in seen:
                seen.add(item)
                for dep in contracts[item]['requires']:
                    visit(dep)
        visit(gid)
        chain = []
        for contract in ordered:
            item = contract['id']
            if item not in seen:
                continue
            history, _ = guest._history(guest._scope(store, reviews[item]))
            intent, terminal = history[-1]
            proof = evidence[item]
            e.need(terminal is not None and intent['commit'] == target and intent['tree'] == tree and
                   intent['effective_sha256'] == proof['effective_sha256'], 'BOOTSTRAP_DERIVATION_CHANGED')
            effective = intent['effective']
            chain.append({'gate':item, 'review_sha256':effective['review_sha256'], 'module':effective['module'],
                          'source_projection_sha256':effective['projection_sha256'],
                          'material_sha256':proof['material_sha256'], 'receipt_sha256':proof['receipt_sha256'],
                          'origin_sha256':proof['origin_sha256'], 'output_sha256':guest.sha(bytes.fromhex(proof['output']))})
        return chain
    records = []
    for contract in ordered:
        gid = contract['id']; spec = reviews[gid].get('module')
        if gid not in evidence or type(spec) is not dict or 'reproduced_by' not in spec:
            continue
        left, right = lineage(spec['prerequisite']), lineage(spec['reproduced_by'])
        e.need(left[-1]['source_projection_sha256'] == right[-1]['source_projection_sha256'] and
               left[-1]['output_sha256'] == right[-1]['output_sha256'], 'BOOTSTRAP_DERIVATION_CHANGED')
        records.append({'consumer':gid, 'source':target, 'source_tree':tree,
                        'artifact_sha256':left[-1]['output_sha256'], 'primary':left, 'reference':right})
    return records


def _native_derivations(ordered,reviews,rows):
    """Report measured agreement, distinct origins and shared material; not DDC."""
    direct={r['id']:r for r in rows if r['qualification_credit']}
    contracts={g['id']:g for g in ordered}
    def lineage(gid):
        pending=[gid]; seen=set()
        while pending:
            item=pending.pop()
            if item not in seen:
                seen.add(item); pending.extend(contracts[item]['requires'])
        result=[]; files=set()
        for g in ordered:
            name=g['id']
            if name not in seen: continue
            review=reviews[name]['execution']
            actual=direct[name]['result']['receipt']['actual']
            files.update(x['sha256'] for x in review['toolchain'].values())
            result.append({'gate':name,'receipt_sha256':actual['receipt_sha256'],
                           'review_sha256':actual['review_sha256'],'projection_sha256':actual['projection_sha256'],
                           'runtime_sha256':actual['runtime_sha256'],'output_sha256':actual['output_sha256'],
                           'toolchain_trust':actual.get('toolchain_trust'),'generated_entry':actual.get('generated_entry'),
                           **({'generated_tools':actual['generated_tools']} if 'generated_tools' in actual else {})})
        return result,files
    result=[]
    for g in ordered:
        name=g['id']
        if name not in direct or reviews[name].get('adapter') != native.build.ADAPTER: continue
        actual=direct[name]['result']['receipt']['actual']
        entries = ([actual['generated_entry']] if 'generated_entry' in actual else []) + actual.get('generated_tools', [])
        for entry in entries:
            peers = [entry['reproduction']] if 'reproduction' in entry else entry.get('reproductions', [])
            if not peers: continue
            primary,a = lineage(entry['producer'])
            references = [lineage(peer['producer']) for peer in peers]
            e.need(all(primary[-1]['projection_sha256']==ref[-1]['projection_sha256'] for ref,_ in references),
                   'NATIVE_GENERATED_SOURCE_SCOPE_CHANGED')
            sets = [a, *[files for _,files in references]]
            shared = set().union(*(left & right for i,left in enumerate(sets) for right in sets[i+1:]))
            row = {'consumer':name,'artifact_sha256':entry['sha256'],'artifact_size':entry['size'],
                   'primary':primary,'shared_toolchain_sha256':sorted(shared),
                   'shared_host_trust':True,'diverse_double_compilation_verified':False,
                   'independent_external_provenance_verified':False}
            if 'reproduction' in entry:
                row['reference'] = references[0][0]
            else:
                row['references'] = [ref for ref,_ in references]
            if 'generated_tools' in actual:
                row['artifact_path'] = entry['path']
            result.append(row)
    return result


COMPARISON = 'devtool.independent-combined-graph-comparison.v1'


def _comparison_report(optimized, independent, ordered, intent):
    e.need(all(optimized[k] == independent[k] for k in ('source', 'source_tree', 'plan_sha256', 'graph_review_sha256')),
           'INDEPENDENT_COMPARISON_SOURCE_CHANGED')
    left = {r['id']: r for r in optimized['gates']}; right = {r['id']: r for r in independent['gates']}
    e.need(len(optimized['gates']) == len(independent['gates']) == len(ordered) and
           set(left) == set(right) == {g['id'] for g in ordered}, 'INDEPENDENT_COMPARISON_ROSTER_CHANGED')
    closed = {}; rows = []; revoked_left = []; revoked_right = []
    for gate in ordered:
        gid = gate['id']; a, b = left[gid], right[gid]
        closed[gid] = gate['profile'] == 'deterministic-guest' and all(closed[d] for d in gate['requires'])
        e.need(b['result']['state'] != 'RETAINED_PASS', 'INDEPENDENT_COMPARISON_RETAINED_EVIDENCE')
        same_pass = a['qualification_credit'] == b['qualification_credit']
        observation = None
        if a['qualification_credit'] and b['qualification_credit']:
            ap, bp = a['direct_evidence'], b['direct_evidence']
            # Compare the actual exposed bytes, not the native execution
            # receipt hashes (which include physical attempt identities).
            # CAS output is its complete canonical manifest; verification of
            # each underlying object remains the responsibility of evidence().
            # Matching observations do NOT establish native input closure.
            output_match = ap['output'] == bp['output'] and ap.get('artifact_tree') == bp.get('artifact_tree')
            observation = {'optimized_output_sha256': guest.sha(bytes.fromhex(ap['output'])),
                           'independent_output_sha256': guest.sha(bytes.fromhex(bp['output'])),
                           'output_match': output_match,
                           'material_match': ap['material_sha256'] == bp['material_sha256']}
        if not closed[gid]:
            # Native-dependent gates still receive exact producer evidence and
            # must execute fresh. Equal pass counts are not enough: observable
            # output disagreement must block the comparison, without revoking
            # valid individual executions of an unclosed input space.
            e.need(a['result']['state'] != 'RETAINED_PASS', 'NATIVE_COMPARISON_RETAINED_EVIDENCE')
            if observation is not None:
                state = 'NATIVE_EQUIVALENCE_UNPROVEN' if observation['output_match'] else 'MISMATCH'
            elif same_pass:
                aa, bb = a['result'], b['result']
                state = 'BOTH_NONPASS' if (aa['state'], aa['reason']) == (bb['state'], bb['reason']) else 'MISMATCH'
            else:
                state = 'MISMATCH'
        elif a['qualification_credit'] and b['qualification_credit']:
            # Physical attempt lineage is not logical runtime input material.
            fields = ('material_sha256', 'receipt_sha256', 'output')
            state = 'MATCH' if all(a['direct_evidence'][k] == b['direct_evidence'][k] for k in fields) else 'MISMATCH'
        elif same_pass:
            aa, bb = a['result'], b['result']
            same_failure = (aa['state'] == bb['state'] and aa['reason'] == bb['reason'] and aa['receipt'] == bb['receipt'])
            state = 'BOTH_NONPASS' if same_failure else 'MISMATCH'
        else:
            state = 'MISMATCH'
        if state == 'MISMATCH' and closed[gid]:
            # Neither disagreeing direct origin may authorize subsequent reuse.
            for row, revoked in ((a, revoked_left), (b, revoked_right)):
                if row['qualification_credit']:
                    revoked.append({'gate':gid, 'origin_sha256':row['direct_evidence']['origin_sha256']})
        rows.append({'id':gid, 'state':state, 'closed_dependency_closure':closed[gid],
                     'optimized_state':a['result']['state'], 'independent_state':b['result']['state'],
                     'observed_output':observation})
    complete = optimized['local_coverage_complete'] and independent['local_coverage_complete'] and all(r['state'] != 'MISMATCH' for r in rows)
    return guest.seal({'schema':COMPARISON, 'comparison_intent_sha256':intent['sha256'],
                       'source':optimized['source'], 'source_tree':optimized['source_tree'],
                       'plan_sha256':optimized['plan_sha256'], 'graph_review_sha256':optimized['graph_review_sha256'],
                       'optimized':optimized, 'independent':independent, 'comparison':rows,
                       'revoked_optimized_origins':revoked_left, 'revoked_independent_origins':revoked_right,
                       'closed_equivalence_verified':bool(complete and all(closed.values())),
                       'observed_outputs_agree': bool(complete and all(
                           row['observed_output'] is not None and row['observed_output']['output_match'] for row in rows)),
                       'local_coverage_complete':bool(complete), 'hosted_qualified':False,
                       'aggregate_qualified':False, 'skip_authorized':False})


def _comparison_store_identity(path):
    info = guest.q.private(path).stat()
    return {'path':str(path), 'device':info.st_dev, 'inode':info.st_ino}


def compare_local_graph(root, store, independent_store, plan_value, base, target, previous_gates, gates,
                        graph_review, graph_pin, reviews, *, node, external=None, lanes=(), resume_id=None,
                        fresh=False):
    """Compare two actual graph executions on the same exact combined tree.

    The independent lane always executes fresh in a separate store. Its
    exact in-flight session may resume, never retain earlier qualification.
    For native-dependent gates this compares observed output and outcomes,
    not runtime-input equivalence. Native-dependent evidence is fresh-only.
    This audit has no hosted, release or skip authority.
    """
    root, store = guest._store(root, store)
    _, independent_store = guest._store(root, independent_store)
    e.need(not store.is_relative_to(independent_store) and not independent_store.is_relative_to(store) and
           not store.samefile(independent_store), 'INDEPENDENT_COMPARISON_STORE_OVERLAP')
    plan_value, previous_gates, gates, graph_review, reviews, external, lanes = deepcopy(
        (plan_value, previous_gates, gates, graph_review, reviews, external, lanes))
    external = {} if external is None else external
    ordered = _graph_review(graph_review, graph_pin, previous_gates, gates, reviews, lanes)
    e.need(type(external) is dict and set(external) <= set(reviews), 'GRAPH_EXTERNAL_ROSTER_MISMATCH')
    e.need(resume_id is None or isinstance(resume_id, str) and 0 < len(resume_id) <= 128 and
           all(c.isascii() and (c.isalnum() or c in '-_') for c in resume_id), 'INVALID_GRAPH_RESUME_ID')
    e.need(plan(root, base, target, previous_gates, gates, lanes=lanes) == plan_value and
           graph_review['plan_sha256'] == plan_value['plan_sha256'], 'INVALIDATION_PLAN_CHANGED')
    binding = {'plan_sha256':plan_value['plan_sha256'], 'graph_review_sha256':graph_pin,
               'stores':[_comparison_store_identity(s) for s in (store, independent_store)],
               'resume_id':resume_id, 'fresh':fresh, 'node':str(Path(node).resolve()),
               'controller':guest._controller_identity(),
               'external':{g:{k:guest.sha(v) for k,v in values.items()} for g,values in external.items()}}
    with ExitStack() as audit_lease:
        with guest.q.lock(store):
            scope = guest._scope(store, {**graph_review, 'gate':'$comparison'})
            audit_lease.enter_context(guest.q.lock(scope))
            history, prior = guest._history(scope)
            previous = [(i,r) for i,r in history if resume_id is not None and i['effective'].get('resume_id') == resume_id]
            terminal = None
            if previous:
                e.need(len(previous) == 1 and previous[0] == history[-1], 'COMPARISON_RESUME_SUPERSEDED')
                intent, terminal = previous[0]
                e.need(intent['commit'] == target and intent['tree'] == plan_value['target_tree'] and
                       intent['effective'] == binding, 'COMPARISON_RESUME_BINDING_CHANGED')
                directory = scope / f"attempt-{intent['sequence']:06d}"
            else:
                directory, intent = guest._attempt(scope, history, prior, {'commit':target, 'tree':plan_value['target_tree'],
                      'effective':binding, 'effective_sha256':e.digest(binding), 'projection':[]})
        child_id = 'comparison-' + intent['sha256']
        # A mismatch verdict is published before any origin is revoked. If
        # killed during revocation, resume completes the exact recorded nonpass
        # rather than asking a revoked graph to authorize itself again.
        verdict_path = directory / 'mismatch.json'
        if verdict_path.exists() or verdict_path.is_symlink():
            report = guest.check_seal(guest.q.load(verdict_path))
            e.need(report['comparison_intent_sha256'] == intent['sha256'] and
                   report['local_coverage_complete'] is False and
                   (report['revoked_optimized_origins'] or report['revoked_independent_origins']),
                   'COMPARISON_MISMATCH_JOURNAL_CHANGED')
            recovered_mismatch = True
            optimized, independent = report['optimized'], report['independent']
        else:
            recovered_mismatch = False
            args = (plan_value, base, target, previous_gates, gates, graph_review, graph_pin, reviews)
            kwargs = dict(node=node, external=external, lanes=lanes, resume_id=child_id)
            optimized = execute_local_graph(root, store, *args, fresh=fresh, **kwargs)
            independent = execute_local_graph(root, independent_store, *args, fresh=True, **kwargs)
            report = _comparison_report(optimized, independent, ordered, intent)
        e.need(report == _comparison_report(optimized, independent, ordered, intent), 'COMPARISON_REPORT_CHANGED')
        e.need(optimized['source'] == target and optimized['source_tree'] == plan_value['target_tree'] and
               optimized['plan_sha256'] == plan_value['plan_sha256'] and optimized['graph_review_sha256'] == graph_pin,
               'INDEPENDENT_COMPARISON_SOURCE_CHANGED')
        # Re-open both exact terminal graphs and successful direct origins
        # under both stores' leases; no concurrent replacement or adoption.
        with ExitStack() as leases:
            for path in sorted((store, independent_store)):
                leases.enter_context(guest.q.lock(path))
                for gid in sorted(reviews):
                    leases.enter_context(guest.q.lock(guest._scope(path, reviews[gid])))
            e.need(binding['stores'] == [_comparison_store_identity(s) for s in (store, independent_store)] and
                   binding['controller'] == guest._controller_identity(), 'COMPARISON_RUNTIME_OR_STORE_CHANGED')
            e.need(plan(root, base, target, previous_gates, gates, lanes=lanes) == plan_value, 'INVALIDATION_PLAN_CHANGED')
            for path, graph_report, revoked in ((store, optimized, report['revoked_optimized_origins']),
                                               (independent_store, independent, report['revoked_independent_origins'])):
                graph_history, _ = guest._history(guest._scope(path, {**graph_review, 'gate':'$graph'}))
                e.need(bool(graph_history) and graph_history[-1][1] is not None and
                       graph_history[-1][0]['effective']['resume_id'] == child_id and
                       graph_history[-1][1]['receipt'] == graph_report, 'INDEPENDENT_COMPARISON_GRAPH_SUPERSEDED')
                for row in graph_report['gates']:
                    if not row['qualification_credit']:
                        continue
                    gid = row['id']
                    # On recovery only, the exact mismatched origin may have
                    # been revoked already. Never re-credit that result.
                    if recovered_mismatch and {'gate':gid, 'origin_sha256':row['direct_evidence']['origin_sha256']} in revoked:
                        continue
                    adapter = guest if next(g for g in ordered if g['id'] == gid)['profile'] == 'deterministic-guest' else native
                    proof = adapter._dependency_evidence(path, reviews[gid], row['result']) if adapter is guest else adapter.evidence(path, reviews[gid], row['result'])
                    e.need(proof == row['direct_evidence'], 'INDEPENDENT_COMPARISON_EVIDENCE_CHANGED')
            if report['revoked_optimized_origins'] or report['revoked_independent_origins']:
                if not recovered_mismatch:
                    guest._write(verdict_path, report)
                for path, revoked in ((store, report['revoked_optimized_origins']),
                                      (independent_store, report['revoked_independent_origins'])):
                    for item in revoked:
                        guest._revoke_locked(guest._scope(path, reviews[item['gate']]), item['origin_sha256'])
            if terminal is not None:
                e.need(terminal['receipt'] == report, 'COMPARISON_TERMINAL_RESULT_CHANGED')
            else:
                guest._finish(directory, intent, {**guest._result(intent),
                    'state':'EXECUTED_PASS' if report['local_coverage_complete'] else 'EXECUTED_FAIL',
                    'qualification_passed':report['local_coverage_complete'], 'receipt':report})
        return report
