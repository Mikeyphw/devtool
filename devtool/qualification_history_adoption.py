"""QRE34: discover and reverify direct historical source evidence in the registry.

A read-only reuse plan, not permission to omit a required hosted check. No
execution, new registry, copied PASS, or historical executable is needed.
"""
from pathlib import Path

from . import qualification_policy_evolution as evolution
from . import qualification_impact as impact
from . import qualification_registry as registry
from . import source_reuse as s

SCHEMA = 'devtool.qualification-history-adoption.v1'
MAX_RECORDS = 32


def anchor(root, client, common, origin):
    """A PR synthetic commit needs its independently observed merged anchor."""
    source = origin['historical_source']
    tree, parents = impact._commit(root, client, common, source)
    s.need(parents and parents[0] == origin['historical_base'], 'Historical base differs', invalidation='IDENTITY_CHANGED')
    if origin['event'] == 'push':
        return source, tree
    policy = {**common, 'base_branch':common['branch']}
    pr = client._get(f"/repos/{common['repository']}/pulls/{origin['pr_number']}")
    target = pr.get('merge_commit_sha')
    s.need(s.match(s.SHA, target), 'Historical PR has no merged anchor', invalidation='IDENTITY_CHANGED')
    merge = s.merge_binding(client, policy, origin['pr_number'], target, historical=True)
    s.need(parents == [merge['base'], merge['head']] and origin['head'] == merge['head']
           and origin['head_branch'] == merge['head_branch'] and tree == merge['tree'],
           'Historical PR and integrated source differ', invalidation='IDENTITY_CHANGED')
    return target, tree


def _origins(item, gid):
    """Only known native record shapes; never search arbitrary nested PASS fields."""
    obs = item['observation']; native = obs['native_receipt']; kind = obs['kind']
    if kind == 'source-history':
        origin = native['selection']; receipt = native['native_receipt']
        if origin['gate_id'] == gid and receipt.get('mode') == 'executed':
            yield native['native_evidence'], origin['historical_source'], origin['event'], native['native_receipt_sha256']
        return
    if kind == 'composition':
        rows = native.get('source_evidence', [])
    elif kind == 'postmerge':
        rows = native.get('source_reuse', {}).get('gates', [])
    else:
        return
    for row in rows:
        if row.get('gate') != gid or row.get('state') not in ('EXACT_COMMIT_QUALIFIED','INPUT_EQUIVALENT_REUSED','TREE_EQUIVALENT_REUSED'):
            continue
        if row.get('original'):
            old = row['original']
            # Historical roots from a different merge require their own record.
            yield old, old.get('tested_source_sha'), old.get('event','pull_request'), old.get('native_proof_sha256')
        else:
            yield row, row.get('tested_source_sha',obs['source_sha']), row.get('event','push'), row.get('native_proof_sha256')


def _discover(store, common, gid, lineage):
    if store is None or not store.path.is_file() or store.path.is_symlink() or store.path.stat().st_size==0:
        return None, 'EVIDENCE_MISSING'
    page = store.search(common['repository_id'], {'gate':gid}, limit=MAX_RECORDS, bounded=True)
    if page['next_after'] is not None:
        return None, 'EVIDENCE_AMBIGUOUS'
    candidates = []
    for item in page['records']:
        obs = item['observation']
        if obs['repository'].casefold() != common['repository'].casefold() or obs['source_sha'] not in lineage:
            continue
        for evidence, source, event, proof_pin in _origins(item, gid):
            if not (s.match(s.SHA,source) and event in ('push','pull_request') and
                    all(s.positive(evidence.get(k)) for k in ('run_id','run_attempt','job_id','artifact_id')) and
                    s.match(s.HEX,evidence.get('artifact_sha256'))):
                continue
            rank = (lineage.index(obs['source_sha']), event != 'push')
            locator = (source,event,evidence['run_id'],evidence['run_attempt'])
            binding = (evidence['job_id'],evidence['artifact_id'],evidence['artifact_sha256'])
            candidates.append((rank,locator,binding,proof_pin,item))
    if not candidates:
        return None,'NO_ELIGIBLE_ORIGINAL'
    best = min(c[0] for c in candidates)
    selected = [c for c in candidates if c[0]==best]
    if len({(c[1],c[2]) for c in selected}) != 1 or len({c[3] for c in selected if c[3] is not None}) > 1:
        return None,'EVIDENCE_AMBIGUOUS'
    # Don't silently select another copy of a revoked or expired direct root.
    if any(c[4]['status']=='REVOKED' for c in selected):
        return None,'EVIDENCE_REVOKED'
    if any(c[4]['status']=='EXPIRED' for c in selected):
        return None,'EVIDENCE_EXPIRED'
    row = min(selected,key=lambda c:c[4]['id'])
    return {'anchor':row[4]['observation']['source_sha'],'locator':row[1],'binding':row[2],
            'proof_pin':next((c[3] for c in selected if c[3] is not None),None),
            'observations':sorted({c[4]['id'] for c in selected})}, 'DISCOVERED'


def _selection(root, client, common, candidate, gid):
    source,event,rid,attempt = candidate['locator']
    _, parents = impact._commit(root,client,common,source)
    s.need(bool(parents),'Missing historical parent',invalidation='IDENTITY_CHANGED')
    run = client.get_run(common['repository'],rid)
    assocs = run.get('pull_requests') or []
    s.need(event=='push' or len(assocs)==1,'Ambiguous historical PR',invalidation='EVIDENCE_AMBIGUOUS')
    origin = {'historical_base':parents[0],'historical_source':source,'gate_id':gid,'run_id':rid,
              'run_attempt':attempt,'event':event,'head':run['head_sha'],'head_branch':run['head_branch'],
              'pr_number':assocs[0]['number'] if event=='pull_request' else None}
    actual, _ = anchor(root,client,common,origin)
    s.need(actual==candidate['anchor'],'Registry anchor differs',invalidation='IDENTITY_CHANGED')
    return origin


def _intervening(root,client,common,policy,gate,context,origin,candidate):
    # This intentionally examines all intervening executions of the same
    # workflow, even if their inputs may have differed. Unknown/failed/retried
    # work is fresh-only. Empty complete inventories are not successful runs.
    lineage = s.history_lineage(root,client,policy,context['base'],candidate['anchor'])
    result = []
    for commit,tree,parents in lineage:
        is_anchor = commit==candidate['anchor']
        checks = [] if is_anchor and origin['event']=='push' else [('push',commit,common['branch'],{})]
        if len(parents)>1 and not is_anchor:
            prs=client.commit_pull_requests(common['repository'],commit)
            s.need(len(prs)==1,'Ambiguous intervening merge',invalidation='EVIDENCE_AMBIGUOUS')
            merge=s.merge_binding(client,policy,prs[0]['number'],commit,historical=True)
            checks.append(('pull_request',merge['head'],merge['head_branch'],
                           {'pr_number':merge['number'],'pr_base':merge['base'],'pr_head':merge['head']}))
        for event,head,branch,fields in checks:
            ctx={'source':commit,'identity':tree,'event':event,'head':head,'head_branch':branch,'pr_fields':fields}
            run=impact._inventory(client,policy,gate,ctx)
            s.need(run is None or (run['status']=='completed' and run['conclusion']=='success' and run['run_attempt']==1),
                   'Intervening execution failed, pending or retried',invalidation='EXECUTION_NOT_SUCCESSFUL')
            result.append({'source_sha':commit,'event':event,'run':run})
    return result


def plan(root, client, store, selection):
    """Discover, verify and report an exact mixed historical/fresh source roster."""
    root=Path(root).resolve(strict=True)
    s.need(set(selection)=={'repository','repository_id','branch','review_base','review_head'} and
           (store is None or not store.directory.is_relative_to(root)) and not Path(__file__).resolve().is_relative_to(root),
           'Invalid historical adoption selection')
    common,context,policy=evolution._transition_context(root,client,selection)
    lineage=s.git_bytes(root,'rev-list','--first-parent',f'--max-count={s.MAX_HISTORY_DEPTH}',context['base'],offline=True).decode().splitlines()
    selected={}; origins={}; reasons={}
    for gate in policy['gates']:
        gid=gate['id']
        try:
            candidate,reason=_discover(store,common,gid,lineage)
            reasons[gid]=reason
            if candidate:
                origins[gid]=_selection(root,client,common,candidate,gid)
                selected[gid]=candidate
        except s.ERRORS as exc:
            reasons[gid]=s.invalidation_reason(exc)
    transition=evolution.plan_transition(root,client,{**common,'historical':origins})
    rows=transition['gates']
    for gate,row in zip(policy['gates'],rows,strict=True):
        gid=gate['id']; row['adoption']=None
        if row['decision']=='FRESH_REQUIRED' and row['reason']=='NO_HISTORICAL_SELECTION':
            row['reason']=reasons[gid]
        if row['decision']!='COMPATIBLE_HISTORY_CANDIDATE':
            continue
        try:
            candidate=selected[gid]; origin=origins[gid]; proof=row['historical_evidence']
            evidence=proof['native_evidence']
            s.need(proof['native_receipt']['mode']=='executed' and
                   tuple(evidence[k] for k in ('job_id','artifact_id','artifact_sha256'))==candidate['binding'] and
                   (candidate['proof_pin'] is None or candidate['proof_pin']==proof['native_receipt_sha256']),
                   'Registry receipt is not the direct original',invalidation='EVIDENCE_CORRUPT')
            intervening=_intervening(root,client,common,policy,gate,context,origin,candidate)
            row['adoption']={'origin':origin,'anchor':candidate['anchor'],'observation_ids':candidate['observations'],
                             'native_receipt_sha256':proof['native_receipt_sha256'],'intervening':intervening}
        except s.ERRORS as exc:
            row.update(decision='FRESH_REQUIRED',reason=s.invalidation_reason(exc),historical_evidence=None)
    # Recheck every positive after the full traversal. Revocation or a new
    # current/intervening run cannot be hidden by an earlier discovery.
    for gate,row in zip(policy['gates'],rows,strict=True):
        gid=gate['id']
        if row['adoption'] is None:
            continue
        try:
            candidate=selected[gid]; current=_discover(store,common,gid,lineage)[0]
            fresh=evolution._transition_row(root,client,common,context,policy,gate,origins[gid])
            s.need(current==candidate and fresh['decision']=='COMPATIBLE_HISTORY_CANDIDATE' and
                   fresh['historical_evidence']==row['historical_evidence'] and
                   _intervening(root,client,common,policy,gate,context,origins[gid],candidate)==row['adoption']['intervening'],
                   'Historical adoption changed',invalidation='EVIDENCE_CHANGED')
            row.update(decision='VERIFIED_HISTORY',reason='DIRECT_ORIGIN_REVERIFIED')
        except s.ERRORS as exc:
            row.update(decision='FRESH_REQUIRED',reason=s.invalidation_reason(exc),historical_evidence=None,adoption=None)
    # Check the current run again, including newly started executions and
    # changes to current evidence that a dependent gate was relying on.
    for gate,row in zip(policy['gates'],rows,strict=True):
        if row['decision'] not in ('VERIFIED_HISTORY','CURRENT_VERIFIED'):
            continue
        try:
            s.need(impact._inventory(client,policy,gate,context)==row['current_run'],
                   'Current execution changed',invalidation='EVIDENCE_CHANGED')
            if row['decision']=='CURRENT_VERIFIED':
                check=evolution._transition_row(root,client,common,context,policy,gate,None)
                s.need(check['decision']=='CURRENT_VERIFIED' and check['current_evidence']==row['current_evidence'],
                       'Current evidence changed',invalidation='EVIDENCE_CHANGED')
        except s.ERRORS as exc:
            row.update(decision='FRESH_REQUIRED',reason=s.invalidation_reason(exc),current_evidence=None,historical_evidence=None,adoption=None)
    s.need(evolution._transition_context(root,client,selection)==(common,context,policy),
           'Current adoption context changed',invalidation='EVIDENCE_CHANGED')
    # Recheck the local registry after all remote receipt reads, including
    # revocations arriving while a different lane was checked.
    for row in rows:
        if row['decision']=='VERIFIED_HISTORY':
            try:
                candidate,reason=_discover(store,common,row['gate'],lineage)
                s.need(candidate==selected[row['gate']], 'Historical registry changed',
                       invalidation=reason if reason in s.INVALIDATION_REASONS else 'EVIDENCE_CHANGED')
            except s.ERRORS as exc:
                row.update(decision='FRESH_REQUIRED',reason=s.invalidation_reason(exc),historical_evidence=None,adoption=None)
    # Use the current gate DAG; don't satisfy a dependent by historical proof
    # when one of its prerequisites needs fresh work.
    pending={r['gate']:r for r in rows}; satisfied=set()
    while pending:
        ready=[g for g in policy['gates'] if g['id'] in pending and not set(g.get('qualification_needs',[])) & pending.keys()]
        s.need(bool(ready),'Invalid qualification dependency graph',invalidation='ROSTER_CHANGED')
        for gate in ready:
            row=pending.pop(gate['id']); blocked=sorted(set(gate.get('qualification_needs',[]))-satisfied)
            row['pending_prerequisites']=blocked
            row['fresh_prerequisites']=[g for g in blocked if next(r for r in rows if r['gate']==g)['decision']!='OBSERVE_CURRENT']
            if row['decision'] in ('VERIFIED_HISTORY','CURRENT_VERIFIED') and not blocked:
                satisfied.add(gate['id'])
            elif row['decision']=='VERIFIED_HISTORY':
                row.update(decision='FRESH_REQUIRED',reason='PREREQUISITE_FAILED')
    report={'schema':SCHEMA,**common,'source_tree':context['identity'],'policy_sha256':policy['sha256'],
            'transition_plan_sha256':transition['plan_sha256'],
            'adoption_reader_sha256':s.digest(Path(__file__).read_bytes()),'gates':rows,
            'historical_reused':sorted(r['gate'] for r in rows if r['decision']=='VERIFIED_HISTORY'),
            'fresh_required':sorted(r['gate'] for r in rows if r['decision']=='FRESH_REQUIRED'),
            'qualification_conferred':False,'skip_authorized':False,'dispatch_authorized':False}
    return {**report,'plan_sha256':s.graph_hash(report)}
