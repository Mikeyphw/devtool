"""QRE17/QRE33: read-only qualification policy evolution and transition planning.

Historical proof verification is not current qualification. Native execution,
merge, CI24, signing and publication continue to require their current pins.
No historical executable is imported or run by this reader.
"""
from __future__ import annotations

import argparse
from importlib.resources import files
import json
from pathlib import Path
import sys
from urllib.parse import quote

from . import source_reuse as s
from . import qualification_trust as trust
from .launcher_v4_package import pinned_read

POLICY = 'config/qualification-policy-compatibility.json'
SCHEMA = 'devtool.qualification-policy-compatibility.v1'
DECISION = 'devtool.qualification-policy-evolution-decision.v1'
PLAN = 'devtool.qualification-policy-transition-plan.v1'
VERSIONS = (1, 2, 3, 4)
READER = 'source-history-v1'
MAX_RULES = 100


def reader_sha256():
    package = files('devtool')
    names = ('qualification_policy_evolution.py', 'actions_artifacts.py', 'actions_runs.py',
             'ci_tree_evidence.py', 'github_actions.py', 'native_source_identity.py',
             'native_runtime_preflight.py', 'delivery_postmerge_policy.py',
             'delivery_ci_policy.py','delivery_ci_evidence.py','delivery_provider.py','delivery_session.py',
             'qualification_impact.py')
    return s.graph_hash({'schema':'devtool.qualification-history-reader-inventory.v1',
        'source_producer': s.producer_sha256(), **{name: s.digest(package.joinpath(name).read_bytes()) for name in names}})


def policy_version(raw):
    value = s.strict_json(raw)
    s.need(isinstance(value, dict) and type(value.get('schema_version')) is int
           and value['schema_version'] in VERSIONS, 'Unsupported historical policy schema')
    return value['schema_version']


def proof_format(gate):
    schema = s.SCHEMA
    for predicate, version in ((s.recursive_gate, s.RECURSIVE_SCHEMA),
        (s.fingerprint_gate, s.FINGERPRINT_SCHEMA), (s.graph_gate, s.GRAPH_SCHEMA),
        (s.partial_gate, s.PARTIAL_SCHEMA), (s.network_gate, s.NETWORK_SCHEMA),
        (s.artifact_gate, s.ARTIFACT_SCHEMA)):
        if predicate(gate):
            schema = version
    return {'receipt_schema': schema, 'fingerprint_algorithm':
            s.fingerprint_algorithm(gate) if s.fingerprint_gate(gate) else None}


def parse_review(raw, repository, repository_id, branch):
    s.need(isinstance(raw, bytes) and 0 < len(raw) <= 65536, 'Missing policy compatibility review')
    row = s.strict_json(raw)
    s.need(isinstance(row, dict) and set(row) == {'schema','repository','repository_id','base_branch','reader','reader_sha256','rules'}
           and row['schema'] == SCHEMA and row['repository'] == repository
           and type(row['repository_id']) is int and row['repository_id'] == repository_id
           and row['base_branch'] == branch and row['reader'] == READER
           and row['reader_sha256'] == reader_sha256(), 'Unreviewed compatibility reader or repository identity')
    rules = row['rules']; s.need(isinstance(rules,list) and 0 < len(rules) <= MAX_RULES, 'Invalid compatibility rule inventory')
    keys = []
    for rule in rules:
        s.need(isinstance(rule,dict) and set(rule) == {'historical_policy_sha256','historical_producer_sha256','historical_policy_version','historical_gate','historical_format','current_policy_sha256','current_producer_sha256','current_policy_version','current_gate','current_format','decision'}, 'Invalid compatibility rule')
        for side in ('historical','current'):
            s.need(all(s.match(s.HEX,rule[side+'_'+key]) for key in ('policy_sha256','producer_sha256'))
                   and type(rule[side+'_policy_version']) is int and rule[side+'_policy_version'] in VERSIONS
                   and s.match(s.GATE,rule[side+'_gate']), 'Invalid versioned policy binding')
            fmt = rule[side+'_format']
            s.need(isinstance(fmt,dict) and set(fmt)=={'receipt_schema','fingerprint_algorithm'}
                   and fmt['receipt_schema'] in (s.SCHEMA,s.RECURSIVE_SCHEMA,s.FINGERPRINT_SCHEMA,s.GRAPH_SCHEMA,s.PARTIAL_SCHEMA,s.NETWORK_SCHEMA,s.ARTIFACT_SCHEMA)
                   and fmt['fingerprint_algorithm'] in (None,s.FINGERPRINT_ALGORITHM,s.NETWORK_ALGORITHM), 'Unsupported receipt or fingerprint format')
        s.need(rule['decision'] in ('EQUIVALENT_CONTRACT','FRESH_REQUIRED'), 'Unsupported compatibility decision')
        keys.append((rule['historical_policy_sha256'],rule['historical_gate']))
    s.need(keys == sorted(set(keys)), 'Duplicate or noncanonical compatibility rules')
    return row


def _git(root,*args):
    return s.git_bytes(root,*args,offline=True).decode('utf-8').strip()


def _commit(root, client, policy, source):
    identity, parents = s.commit_identity(client,policy,source)
    s.need(_git(root,'rev-parse','--verify',source+'^{tree}')==identity and _git(root,'show','-s','--format=%P',source).split()==parents,
           'Historical Git and provider identity differ')
    return identity, parents


def _gate(policy, gid):
    gate = next((g for g in policy['gates'] if g['id']==gid),None)
    s.need(gate is not None, 'Unknown compatibility gate')
    return gate


def _semantic(gate):
    # No normalization of obligations, graph, image, scope, inputs or privilege.
    return {k:v for k,v in gate.items() if k!='producer_sha256'}


def _closure(policy, gate):
    result={}
    def walk(item):
        if item['id'] in result:
            return
        result[item['id']]=_semantic(item)
        for gid in item.get('qualification_needs',[]):
            walk(_gate(policy,gid))
    walk(gate)
    return result


def _binding(raw, gate, prefix):
    return {prefix+'_policy_sha256':s.digest(raw),prefix+'_producer_sha256':gate['producer_sha256'],
            prefix+'_policy_version':policy_version(raw),prefix+'_gate':gate['id'],prefix+'_format':proof_format(gate)}


def reviewed(root, client, *, repository, repository_id, branch, review_base, review_head, historical_base, historical_source, gate_id):
    """Authenticate current independent policy and the immutable original policy.

    Historical producer pins are permitted only for this evidence reader and
    only after an exact separately reviewed compatibility rule is established.
    """
    s.need(s.match(s.SLUG,repository) and s.positive(repository_id) and s.match(s.BRANCH,branch) and '..' not in branch
           and all(s.match(s.SHA,v) for v in (review_base,review_head,historical_base,historical_source))
           and s.match(s.GATE,gate_id) and review_base!=review_head, 'Invalid review identity')
    binding={'repository':repository,'repository_id':repository_id}
    s.need(s.repository_matches(client._get('/repos/'+repository),binding), 'Compatibility repository differs')
    ref=f'/repos/{repository}/branches/{quote(branch,safe="")}'
    s.need(client._get(ref)['commit']['sha']==review_head, 'Reviewed branch moved')
    _commit(root,client,binding,review_base); _commit(root,client,binding,review_head)
    for name in ('info/grafts','shallow'):
        path=Path(_git(root,'rev-parse','--path-format=absolute','--git-path',name))
        s.need(not path.is_symlink() and (not path.exists() or (path.is_file() and path.stat().st_size==0)), 'Historical ancestry is rewritten or incomplete')
    s.need(_git(root,'merge-base',review_base,review_head)==review_base
           and _git(root,'merge-base',historical_base,review_base)==historical_base, 'Historical policy lacks reviewed ancestry')
    _commit(root,client,binding,historical_base)
    tree, parents=_commit(root,client,binding,historical_source)
    s.need(parents and parents[0]==historical_base,'Historical source lacks exact prior base')
    raw=s.blob(root,review_base,POLICY)
    s.need(raw is not None and s.blob(root,review_head,POLICY)==raw,'Compatibility requires separate prior-base review')
    rules=parse_review(raw,repository,repository_id,branch)['rules']
    current=s.load_policy(root,review_base,review_head,repository,repository_id,branch)
    s.need(current is not None, 'Current policy not independently reviewed')
    current_raw=s.blob(root,review_head,s.POLICY)
    historical_raw=s.blob(root,historical_base,s.POLICY)
    s.need(historical_raw is not None and s.blob(root,historical_source,s.POLICY)==historical_raw,'Historical policy was not prior-base reviewed')
    selected=[r for r in rules if r['historical_policy_sha256']==s.digest(historical_raw)]
    rule=next((r for r in selected if r['historical_gate']==gate_id),None)
    s.need(rule is not None,'No reviewed compatibility rule for historical gate')
    historical=s.validate_policy(root,historical_base,historical_source,repository,repository_id,branch,historical_raw,
        historical_pins={r['historical_gate']:r['historical_producer_sha256'] for r in selected})
    old_gate=_gate(historical,gate_id); new_gate=_gate(current,rule['current_gate'])
    s.need(all(rule[k]==v for k,v in {**_binding(historical_raw,old_gate,'historical'),**_binding(current_raw,new_gate,'current')}.items()), 'Compatibility rule does not bind actual policies and formats')
    # An independently reviewed compatible producer may preserve the original
    # semantic contract. A changed algorithm, schema or any gate field other
    # than the producer requires a fresh decision, never a permissive cast.
    equivalent=(_closure(historical,old_gate)==_closure(current,new_gate) and proof_format(old_gate)==proof_format(new_gate)
                and policy_version(historical_raw)==policy_version(current_raw))
    if rule['decision']=='EQUIVALENT_CONTRACT':
        s.need(equivalent,'Material policy changes require fresh qualification')
        # A reviewed fresh-only prerequisite cannot be smuggled through a
        # declaration about an otherwise unchanged dependent gate.
        for gid in _closure(historical,old_gate):
            predecessor=_gate(historical,gid); successor=_gate(current,gid)
            dependency=next((r for r in selected if r['historical_gate']==gid),None)
            s.need(dependency is not None and dependency['decision']=='EQUIVALENT_CONTRACT'
                   and all(dependency[k]==v for k,v in {**_binding(historical_raw,predecessor,'historical'),**_binding(current_raw,successor,'current')}.items()), 'Prerequisite requires fresh qualification')
    historical_trust=trust.reviewed_source(root,historical_base,historical_source,repository_id)
    historical['_trust_denials']=list(historical_trust.denials)+current.get('_trust_denials',[])
    historical['_trust_policy_sha256']=historical_trust.sha256
    historical['_current_trust_policy_sha256']=current.get('_trust_policy_sha256')
    historical['_compatibility_reader_sha256']=reader_sha256()
    # Compatibility covers the entire prerequisite contract, including
    # producer pins omitted from the semantic comparison. A denial of a
    # prerequisite must not be hidden by an unchanged dependent contract.
    bindings = [rule]
    if rule['decision'] == 'EQUIVALENT_CONTRACT':
        for gid in _closure(historical, old_gate):
            bindings.extend((_gate(historical, gid), _gate(current, gid)))
    historical['_compatibility_bindings']=bindings
    trust.guard(repository_id,bindings,s.digest(raw),current['sha256'],current.get('_trust_policy_sha256'),historical_source,tree,
                reviewed=historical['_trust_denials'])
    return historical,old_gate,rule,s.digest(raw),tree,parents


def _inputs(root,client,policy,gate,source,tree):
    if s.fingerprint_gate(gate):
        return s.provider_build_inputs(root,client,policy,gate,source,tree)
    if s.recursive_gate(gate):
        return s.provider_recursive_digest(root,client,policy,gate,tree),None
    s.source_entries(root,source)
    return None,None


def _native_proof(root,client,policy,gate,source,rid,attempt,event,head,branch,pr_fields, *, allow_reused=False):
    s.workflow_identity(client,policy,gate)
    run,row,evidence=s.verify_run(client,policy,gate,rid,attempt,event,head,branch)
    source=row.get('source_sha') if source is None else source
    tree,parents=_commit(root,client,policy,source)
    if event=='pull_request':
        assocs=run.get('pull_requests')
        s.need(isinstance(assocs,list) and len(assocs)==1 and parents==[pr_fields['pr_base'],head]
               and assocs[0].get('number')==pr_fields['pr_number']
               and (assocs[0].get('base') or {}).get('sha')==parents[0]
               and (assocs[0].get('base') or {}).get('ref')==policy['base_branch']
               and (assocs[0].get('head') or {}).get('sha')==head, 'Historical PR association differs')
    rd,fp=_inputs(root,client,policy,gate,source,tree)
    expected=s.record_binding(policy,gate,source,tree,gate['image_id'],rid,attempt,event,rd,fp)
    expected.update(mode='executed',**pr_fields)
    if row.get('mode')=='reused':
        s.need(allow_reused and event=='push' and attempt==1 and len(parents)==2
               and (not s.partial_gate(gate) or gate['reuse_mode']=='equivalent'), 'Historical receipt requires fresh execution')
        origin=_original(root,client,policy,gate,source,parents,tree,rd,fp)
        expected.update(mode='reused',original=origin)
        if s.artifact_gate(gate):
            s.need(origin['artifact_outputs']==evidence['artifact_outputs'], 'Historical reused artifact bytes differ')
    if s.artifact_gate(gate):
        expected['artifact_outputs']=evidence['artifact_outputs']
    s.need(row==expected,'Historical executed proof differs from exact native binding')
    s.need(_inputs(root,client,policy,gate,source,tree)==(rd,fp) and _commit(root,client,policy,source)==(tree,parents), 'Historical input identity drift')
    s.workflow_identity(client,policy,gate)
    s.check_trust(policy,gate,row,evidence,s.graph_hash(row))
    return row,evidence


def _original(root,client,policy,gate,target,parents,tree,rd,fp):
    slug=policy['repository']; candidates=client.commit_pull_requests(slug,target)
    s.need(isinstance(candidates,list) and len(candidates)==1 and s.positive(candidates[0].get('number')), 'Ambiguous historical merge association')
    number=candidates[0]['number']; path=f'/repos/{slug}/pulls/{number}'; pr=client._get(path)
    head=pr.get('head') or {}; base=pr.get('base') or {}
    s.need(pr.get('number')==number and pr.get('state')=='closed' and pr.get('merged') is True
           and pr.get('merge_commit_sha')==target and base.get('ref')==policy['base_branch']
           and s.repository_matches(head.get('repo'),policy) and s.repository_matches(base.get('repo'),policy)
           and head.get('sha')==parents[1] and s.match(s.BRANCH,head.get('ref')) and '..' not in head['ref'], 'Historical merged PR identity differs')
    runs=client.exact_workflow_runs(slug,gate['workflow_id'],parents[1],head['ref'],event='pull_request')
    s.need(isinstance(runs,list) and len(runs)==1 and runs[0].get('run_attempt')==1, 'Historical origin attempt differs')
    record,evidence=_native_proof(root,client,policy,gate,None,runs[0]['id'],1,'pull_request',parents[1],head['ref'],
        {'pr_number':number,'pr_base':parents[0],'pr_head':parents[1]})
    tested=record['source_sha']; tested_tree=record['source_tree']
    s.need(s.blob(root,tested,s.POLICY)==s.blob(root,target,s.POLICY), 'Historical origin policy differs')
    result={**evidence,'tested_source_sha':tested,'source_tree':tested_tree,'pr_number':number}
    if s.fingerprint_gate(gate):
        s.need(record['build_input_sha256']==fp,'Historical origin fingerprint differs')
        result.update(build_input_sha256=fp,fingerprint_algorithm=s.fingerprint_algorithm(gate))
    else:
        s.need(tested_tree==tree,'Historical origin tree differs')
    if s.recursive_gate(gate):
        result['recursive_source_sha256']=record['recursive_source_sha256']
        if not s.fingerprint_gate(gate):
            s.need(result['recursive_source_sha256']==rd,'Historical origin recursive identity differs')
    if s.network_gate(gate):
        result['dependency_profile']=s.dependency_binding(gate)
    s.need(client._get(path)==pr and client.commit_pull_requests(slug,target)==candidates,'Historical merge changed during verification')
    s.check_trust(policy,gate,result,record,s.graph_hash(record))
    return result


def read_source(root,client,selection):
    """Verify a native receipt using its original, not successor, semantics."""
    fields={'repository','repository_id','branch','review_base','review_head','historical_base','historical_source','gate_id','run_id','run_attempt','event','head','head_branch','pr_number'}
    s.need(isinstance(selection,dict) and set(selection)==fields,'Invalid historical receipt selection')
    root=Path(root).resolve(strict=True)
    historical,gate,rule,pin,tree,parents=reviewed(root,client,**{k:selection[k] for k in ('repository','repository_id','branch','review_base','review_head','historical_base','historical_source','gate_id')})
    event=selection['event']; head=selection['head']; branch=selection['head_branch']; pr=selection['pr_number']
    s.need(s.match(s.SHA,head) and s.match(s.BRANCH,branch) and '..' not in branch and s.positive(selection['run_id']) and s.positive(selection['run_attempt']), 'Invalid historical execution selector')
    if event=='pull_request':
        s.need(s.positive(pr) and parents==[selection['historical_base'],head],'Invalid historical PR identity')
        pr_fields={'pr_number':pr,'pr_base':parents[0],'pr_head':head}
    else:
        s.need(event=='push' and pr is None and branch==selection['branch'] and head==selection['historical_source'],'Invalid historical push identity')
        pr_fields={}
    row,evidence=_native_proof(root,client,historical,gate,selection['historical_source'],selection['run_id'],selection['run_attempt'],event,head,branch,pr_fields,allow_reused=True)
    # Recheck independent review and current trust after provider evidence reads.
    again=reviewed(root,client,**{k:selection[k] for k in ('repository','repository_id','branch','review_base','review_head','historical_base','historical_source','gate_id')})
    s.need(again==(historical,gate,rule,pin,tree,parents),'Compatibility review changed during historical verification')
    final=_native_proof(root,client,historical,gate,selection['historical_source'],selection['run_id'],selection['run_attempt'],event,head,branch,pr_fields,allow_reused=True)
    s.need(final==(row,evidence),'Historical receipt changed during final readback')
    s.need(client._get(f"/repos/{selection['repository']}/branches/{quote(selection['branch'],safe='')}")['commit']['sha']==selection['review_head'], 'Reviewed branch moved during final readback')
    s.need(reader_sha256()==historical['_compatibility_reader_sha256'],'Compatibility reader bytes changed')
    s.check_trust(historical,gate,row,evidence,pin,historical['_compatibility_bindings'],s.graph_hash(row),
                  historical['_current_trust_policy_sha256'])
    return {'schema':DECISION,'reader':READER,'reader_sha256':historical['_compatibility_reader_sha256'],'review_sha256':pin,
            'historical_trust_policy_sha256':historical['_trust_policy_sha256'],'current_trust_policy_sha256':historical['_current_trust_policy_sha256'],
            'selection':selection,'rule':rule,'historical_source_tree':tree,'native_receipt':row,
            'native_receipt_sha256':s.graph_hash(row),'native_evidence':evidence,
            'historical_verified':True,'current_validation_required':True,
            'qualification_conferred':False,'dispatch_authorized':False,'release_qualified':False}


def inspect_migration(root,client,selection):
    """Versioned review-only policy migration. No file is rewritten or enrolled."""
    fields={'repository','repository_id','branch','review_base','review_head','historical_base','historical_source','gate_id'}
    s.need(isinstance(selection,dict) and set(selection)==fields,'Invalid policy migration selection')
    old,gate,rule,pin,tree,_=reviewed(Path(root).resolve(strict=True),client,**selection)
    s.check_trust(old,gate,old['_compatibility_bindings'],pin,tree)
    return {'schema':DECISION,'reader':READER,'reader_sha256':reader_sha256(),'review_sha256':pin,
            'selection':selection,'rule':rule,'historical_source_tree':tree,
            'historical_verified':False,'current_validation_required':True,
            'qualification_conferred':False,'dispatch_authorized':False,'release_qualified':False}


def _transition_context(root, client, selection):
    from . import qualification_impact as impact
    common = {k:selection[k] for k in ('repository','repository_id','branch','review_base','review_head')}
    context = impact._context(root,client,common['repository'],common['repository_id'],
                              common['branch'],common['review_head'],None)
    s.need(context['base']==common['review_base'], 'Transition requires exact current prior base')
    policy = s.load_policy(root,context['base'],context['source'],common['repository'],
                           common['repository_id'],common['branch'])
    s.need(policy is not None, 'Current policy not independently reviewed')
    return common, context, policy


def _transition_row(root, client, common, context, policy, gate, origin):
    from . import qualification_impact as impact
    row = {'gate':gate['id'], 'decision':'FRESH_REQUIRED', 'reason':'NO_HISTORICAL_SELECTION',
           'current_input':None, 'historical_input':None, 'comparison_input':None,
           'current_run':None, 'current_evidence':None, 'historical_evidence':None}
    try:
        s.workflow_identity(client,policy,gate)
        current = impact._inputs(root,client,policy,gate,context['source'],context['identity'])
        row['current_input'] = current[2]
        observed = impact._inventory(client,policy,gate,context)
        row['current_run'] = observed
        if observed is not None:
            # Current executions always take precedence over older proof.
            if observed['status'] != 'completed':
                row.update(decision='OBSERVE_CURRENT',reason='CURRENT_RUN_PENDING')
            elif observed['conclusion'] != 'success':
                row['reason'] = 'EXECUTION_NOT_SUCCESSFUL'
            else:
                checked = impact._completed_evidence(root,client,policy,gate,context,current,observed)
                row.update(decision='CURRENT_VERIFIED',reason='CURRENT_EVIDENCE_VERIFIED',current_evidence=checked)
        elif gate.get('reuse_mode') == 'fresh-only':
            row['reason'] = 'REVIEWED_FRESH_ONLY'
        elif origin is not None:
            proof = read_source(root,client,{**common,**origin})
            rule = proof['rule']
            s.need(rule['current_gate']==gate['id'] and rule['current_policy_sha256']==policy['sha256'],
                   'Historical selection does not bind current gate')
            row['historical_evidence'] = proof
            receipt = proof['native_receipt']
            row['historical_input'] = (receipt['build_input_sha256'] if s.fingerprint_gate(gate) and
                                        'build_input_sha256' in receipt else
                                        receipt.get('recursive_source_sha256',receipt['source_tree']))
            if rule['decision'] != 'EQUIVALENT_CONTRACT':
                row['reason'] = 'REVIEWED_FRESH_REQUIRED'
            else:
                # Compare the current authenticated projection using the old
                # producer pin ONLY after the native reader has validated the
                # explicit equivalent-contract rule. No other semantic field
                # is normalized and the original receipt is never rewritten.
                comparison_gate = {**gate,'producer_sha256':rule['historical_producer_sha256']}
                comparison = impact._inputs(root,client,policy,comparison_gate,context['source'],context['identity'])
                row['comparison_input'] = comparison[2]
                if row['historical_input'] == row['comparison_input']:
                    row.update(decision='COMPATIBLE_HISTORY_CANDIDATE',reason='REVIEWED_EQUIVALENT_INPUTS')
                else:
                    row['reason'] = 'INPUTS_CHANGED'
        s.need(impact._inventory(client,policy,gate,context)==observed and
               impact._inputs(root,client,policy,gate,context['source'],context['identity'])==current,
               'Current transition evidence changed',invalidation='EVIDENCE_CHANGED')
        s.workflow_identity(client,policy,gate)
    except s.ERRORS as exc:
        row.update(decision='FRESH_REQUIRED',reason=s.invalidation_reason(exc),
                   current_evidence=None,historical_evidence=None,comparison_input=None)
    return row


def plan_transition(root, client, selection):
    """Classify the actual current roster against explicitly selected old proofs.

    A compatible history candidate is NOT current credit. QRE34 must still
    authenticate historical lineage and intervening executions; the native
    current required checks cannot be skipped by this inspection.
    """
    root = Path(root).resolve(strict=True)
    s.need(not Path(__file__).resolve().is_relative_to(root) and
           not Path(s.__file__).resolve().is_relative_to(root), 'Transition reader must be external to checkout')
    fields = {'repository','repository_id','branch','review_base','review_head','historical'}
    origin_fields = {'historical_base','historical_source','gate_id','run_id','run_attempt','event','head','head_branch','pr_number'}
    s.need(type(selection) is dict and set(selection)==fields and type(selection['historical']) is dict and
           len(selection['historical'])<=25 and all(type(v) is dict and set(v)==origin_fields for v in selection['historical'].values()),
           'Invalid transition selection')
    reader_pin = reader_sha256()
    common, context, policy = _transition_context(root,client,selection)
    gates = policy['gates']; origins = selection['historical']
    s.need(set(origins)<={g['id'] for g in gates}, 'Unknown current transition gate')
    rows = [_transition_row(root,client,common,context,policy,g,origins.get(g['id'])) for g in gates]
    # Positive historical and current observations are rechecked after the
    # roster traversal, rather than retaining stale evidence from an earlier lane.
    for g,row in zip(gates,rows,strict=True):
        if row['decision'] in ('COMPATIBLE_HISTORY_CANDIDATE','CURRENT_VERIFIED') and _transition_row(
                root,client,common,context,policy,g,origins.get(g['id']))!=row:
            row.update(decision='FRESH_REQUIRED',reason='EVIDENCE_CHANGED',current_evidence=None,
                       historical_evidence=None,comparison_input=None)
    # Use the existing prerequisite projection to expose all unresolved native
    # obligations. Even compatible historical candidates remain unresolved.
    from . import qualification_impact as impact
    for row in rows:
        row['transition_decision'] = row['decision']
        row['decision'] = 'OBSERVE' if row['decision'] in ('OBSERVE_CURRENT','CURRENT_VERIFIED') else 'EXECUTE'
    impact.dependency_projection(policy,rows,event='push')
    for row in rows:
        row['decision'] = row.pop('transition_decision')
    s.need(_transition_context(root,client,selection)==(common,context,policy) and reader_sha256()==reader_pin,
           'Transition context changed',invalidation='EVIDENCE_CHANGED')
    report = {'schema':PLAN,**common,'source_tree':context['identity'],'policy_sha256':policy['sha256'],
              'reader_sha256':reader_pin,'gates':rows,'current_validation_required':True,
              'history_guard_required':True,'qualification_conferred':False,'skip_authorized':False,
              'dispatch_authorized':False,'release_qualified':False}
    return {**report,'plan_sha256':s.graph_hash(report)}


def registry_history(directory,repository_id,observation_id):
    """Explicit v1 to v2 read projection; retain exact v1 native bytes and pins.

    This is not an import or a trust upgrade. CI24, release and composite
    observations retain their original verifier identity and advisory status.
    """
    from . import qualification_registry as registry
    s.need(s.positive(repository_id) and s.match(s.HEX,observation_id),'Invalid history identity')
    store=registry.Registry(directory)
    s.need(store.path.is_file() and not store.path.is_symlink() and store.path.stat().st_size>0, 'Historical registry does not exist')
    result=store.search(repository_id,{'observation_id':observation_id},limit=1)
    s.need(len(result['records'])==1 and result['next_after'] is None,'Historical observation unavailable')
    item=result['records'][0]; original=item['observation']
    s.need(original['schema']==registry.SCHEMA and item['id']==observation_id
           and registry.digest(registry.canonical(original))==observation_id
           and s.match(s.HEX,original.get('verifier_code_sha256')), 'Historical reader or observation binding missing')
    return {'schema':'devtool.qualification-registry-history.v2','original_schema':original['schema'],
            'original_sha256':observation_id,'original_verifier_sha256':original['verifier_code_sha256'],
            'original_observation':original,'original_native_receipt_sha256':original['native_receipt_sha256'],
            'first_observed_at':item['first_observed_at'],'current_status':item['status'],
            'revocations':item['revocations'],'trust_revoked':item.get('trust_revoked',False),
            'current_validation_required':True,'qualification_conferred':False,'dispatch_authorized':False}


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    sub=parser.add_subparsers(dest='action',required=True)
    for action in ('verify-source','inspect-migration','plan-transition'):
        command=sub.add_parser(action)
        command.add_argument('--repo',type=Path,required=True)
        command.add_argument('--selection',type=Path,required=True)
        command.add_argument('--selection-sha256',required=True)
    history=sub.add_parser('registry-history')
    history.add_argument('--registry',type=Path,required=True)
    history.add_argument('--repository-id',type=int,required=True)
    history.add_argument('--observation-id',required=True)
    args=parser.parse_args(argv)
    from .delivery_pr_merge import _client
    import sqlite3
    try:
        if args.action=='registry-history':
            result=registry_history(args.registry,args.repository_id,args.observation_id)
        else:
            selection=s.strict_json(pinned_read(args.selection,args.selection_sha256,limit=65536))
            reader={'verify-source':read_source,'inspect-migration':inspect_migration,'plan-transition':plan_transition}[args.action]
            result=reader(args.repo,_client('auto'),selection)
        print(json.dumps(result,sort_keys=True));return 0
    except s.ERRORS+(RuntimeError,OverflowError,sqlite3.Error):
        print('QUALIFICATION_POLICY_EVOLUTION_REFUSED',file=sys.stderr);return 2


if __name__=='__main__':
    raise SystemExit(main())
