"""Real Git and native proof archives; provider transport is a fixture."""
from copy import deepcopy
import json

import pytest

from devtool import qualification_policy_evolution as evolution
from devtool import qualification_trust as trust
from devtool import source_reuse as s
from test_eor13_source_reuse import git, commit, SLUG, BRANCH
from test_qre04_partial_qualification import make  # noqa: F401
from test_qre28_dynamic_graph import dynamic, version4


@pytest.fixture
def transition(make, monkeypatch):
    # The v4 producer and evaluated workflow graph already exist; the former
    # historical reader could not read this policy version at all.
    real = s.producer_sha256
    monkeypatch.setattr(s, 'producer_sha256', lambda: '1'*64)
    def configure(policy):
        version4(policy)
        next(g for g in policy['gates'] if g['id']=='unit')['qualification_needs'] = ['lint']
        next(g for g in policy['gates'] if g['id']=='lint')['build_inputs']['toolchain_probes'][0]['stdout_sha256'] = '6'*64
    f = make(configure=configure, change=dynamic)
    old_get = f.api._get
    def get(path):
        if '/git/commits/' in path:
            sha = path.rsplit('/',1)[1]
            return {'sha':sha,'tree':{'sha':git(f.root,'rev-parse',sha+'^{tree}')},
                    'parents':[{'sha':v} for v in git(f.root,'show','-s','--format=%P',sha).split()]}
        return old_get(path)
    f.api._get = get
    f.prior = {gid:f.host(gid,'pull_request') for gid in f.gates}
    f.receipts = {gid:f.host(gid,'push') for gid in f.gates}
    monkeypatch.setattr(s, 'producer_sha256', real)
    old_raw = s.blob(f.root,f.base,s.POLICY)
    current = s.strict_json(old_raw)
    for gate in current['gates']:
        gate['producer_sha256'] = real()
        if gate['id']=='integration':
            gate['argv'] += ['--stricter']
    f.current_raw = json.dumps(current).encode()
    old_inventory = f.api.exact_workflow_runs
    f.current_runs = {}
    def inventory(slug,wid,sha,branch,*,event):
        if sha==f.review_head and event=='push':
            return deepcopy(f.current_runs.get(wid,[]))
        return old_inventory(slug,wid,sha,branch,event=event)
    f.api.exact_workflow_runs = inventory
    def publish(*, changed=False, alter_review=None, add_gate=False):
        git(f.root,'checkout','--detach',f.target)
        if add_gate:
            import yaml
            from test_qre03_workflow_graph import capsule, doc, job
            path = '.github/workflows/extra.yml'
            raw = yaml.safe_dump(doc('Extra CI',{'extra':job('Extra',capsule('extra'))}),sort_keys=False).encode()
            (f.root/path).write_bytes(raw)
            new_policy = json.loads(f.current_raw)
            extra = deepcopy(next(g for g in new_policy['gates'] if g['id']=='lint'))
            extra.update(id='extra',workflow_id=44,workflow_name='Extra CI',workflow_path=path,
                         workflow_sha256=s.digest(raw),job='Extra',argv=['test','extra'])
            new_policy['gates'].append(extra)
            f.current_raw = json.dumps(new_policy).encode()
            f.api.workflows[44]={'id':44,'name':'Extra CI','path':path,'state':'active'}
        (f.root/s.POLICY).write_bytes(f.current_raw)
        predecessor = commit(f.root,'current policy')
        policy = s.validate_policy(f.root,predecessor,predecessor,SLUG,99,BRANCH,f.current_raw)
        rules = [{**evolution._binding(old_raw,g,'historical'),
                  **evolution._binding(f.current_raw,evolution._gate(policy,g['id']),'current'),
                  'decision':'FRESH_REQUIRED' if g['id']=='integration' else 'EQUIVALENT_CONTRACT'}
                 for g in f.policy['gates']]
        review = {'schema':evolution.SCHEMA,'repository':SLUG,'repository_id':99,'base_branch':BRANCH,
                  'reader':evolution.READER,'reader_sha256':evolution.reader_sha256(),
                  'rules':sorted(rules,key=lambda r:(r['historical_policy_sha256'],r['historical_gate']))}
        if alter_review:
            alter_review(review)
        (f.root/evolution.POLICY).write_text(json.dumps(review))
        f.review_base = commit(f.root,'independent transition review')
        (f.root/'unrelated.txt').write_text('unrelated policy envelope\n')
        if changed:
            (f.root/'src/main.py').write_text('x=99\n')
        f.review_head = commit(f.root,'transition target')
        f.api.branch = f.review_head
        f.api.register(f.review_base); f.api.register(f.review_head)
        f.selection = {'repository':SLUG,'repository_id':99,'branch':BRANCH,
                       'review_base':f.review_base,'review_head':f.review_head,
                       'historical':{gid:{'historical_base':f.base,'historical_source':f.target,
                                           'gate_id':gid,'run_id':r['run_id'],'run_attempt':1,
                                           'event':'push','head':f.target,'head_branch':BRANCH,'pr_number':None}
                                     for gid,r in f.receipts.items()}}
    f.publish = publish
    publish()
    return f


def rows(plan):
    return {r['gate']:r for r in plan['gates']}


def test_v4_transition_preserves_only_equivalent_candidates(transition):
    f = transition
    report = evolution.plan_transition(f.root,f.api,f.selection)
    gates = rows(report)
    assert gates['unit']['decision']=='COMPATIBLE_HISTORY_CANDIDATE', gates['unit']['reason']
    assert gates['lint']['decision']=='COMPATIBLE_HISTORY_CANDIDATE', gates['lint']['reason']
    assert gates['integration']['decision']=='FRESH_REQUIRED'
    assert gates['integration']['reason']=='REVIEWED_FRESH_REQUIRED'
    unit = gates['unit']
    assert unit['historical_input']==unit['comparison_input']!=unit['current_input']
    assert unit['historical_evidence']['native_receipt']==f.receipts['unit']
    assert unit['pending_prerequisites']==['lint'] and unit['fresh_prerequisites']==['lint']
    assert unit['historical_evidence']['rule']['historical_policy_version']==4
    assert unit['historical_evidence']['rule']['current_policy_version']==4
    assert not report['qualification_conferred'] and not report['skip_authorized']
    assert report['history_guard_required'] and report['current_validation_required']
    assert report['plan_sha256']==s.graph_hash({k:v for k,v in report.items() if k!='plan_sha256'})
    # The provider is a fixture, and the historical reader never executes a capsule.
    assert len(f.calls)==3


def test_transition_detects_actual_changed_source(transition):
    f = transition; f.publish(changed=True)
    gates = rows(evolution.plan_transition(f.root,f.api,f.selection))
    assert gates['unit']['decision']=='FRESH_REQUIRED'
    assert gates['unit']['reason']=='INPUTS_CHANGED'
    assert gates['unit']['historical_input']!=gates['unit']['comparison_input']


def test_current_failure_and_pending_run_override_old_proofs(transition):
    f = transition
    for wid,status,conclusion in [(42,'completed','failure'),(43,'in_progress',None)]:
        old = f.api.rows[f.api.ids[wid,'push']]
        run = {**old,'id':wid+900,'head_sha':f.review_head,'status':status,'conclusion':conclusion}
        f.api.rows[run['id']] = run; f.current_runs[wid] = [run]
    gates = rows(evolution.plan_transition(f.root,f.api,f.selection))
    assert gates['unit']['reason']=='EXECUTION_NOT_SUCCESSFUL'
    assert gates['integration']['decision']=='FRESH_REQUIRED'
    assert gates['lint']['decision']=='OBSERVE_CURRENT'
    assert all(r['historical_evidence'] is None for r in gates.values())


def test_revoked_or_missing_history_not_compatible(transition,monkeypatch):
    f = transition
    monkeypatch.setattr(trust,'local_rules',lambda _: [{'kind':'digest','value':'1'*64,'reason':'PRODUCER_COMPROMISED'}])
    selection = deepcopy(f.selection); selection['historical'].pop('lint')
    gates = rows(evolution.plan_transition(f.root,f.api,selection))
    assert gates['unit']['decision']=='FRESH_REQUIRED'
    assert gates['unit']['reason']=='EVIDENCE_REVOKED'
    assert gates['lint']['reason']=='NO_HISTORICAL_SELECTION'
    assert gates['unit']['historical_evidence'] is None


def test_transition_rejects_wrong_current_parent_or_unknown_gate(transition):
    f = transition
    with pytest.raises(s.GitHubActionsError,match='exact current prior base'):
        evolution.plan_transition(f.root,f.api,{**f.selection,'review_base':f.target})
    bad = deepcopy(f.selection); bad['historical']['invented']=bad['historical']['unit']
    with pytest.raises(s.GitHubActionsError,match='Unknown current transition gate'):
        evolution.plan_transition(f.root,f.api,bad)


def test_fresh_prerequisite_blocks_equivalent_dependent(transition):
    f = transition
    def fresh(review):
        next(r for r in review['rules'] if r['current_gate']=='lint')['decision']='FRESH_REQUIRED'
    f.publish(alter_review=fresh)
    gates = rows(evolution.plan_transition(f.root,f.api,f.selection))
    assert gates['unit']['decision']=='FRESH_REQUIRED'
    assert gates['unit']['historical_evidence'] is None
    assert gates['unit']['pending_prerequisites']==['lint']
    assert gates['lint']['reason']=='REVIEWED_FRESH_REQUIRED'


def test_changed_toolchain_cannot_be_declared_equivalent(transition):
    f = transition
    policy = json.loads(f.current_raw)
    unit = next(g for g in policy['gates'] if g['id']=='unit')
    unit['build_inputs']['toolchain_probes'][0]['stdout_sha256']='a'*64
    f.current_raw = json.dumps(policy).encode(); f.publish()
    gates = rows(evolution.plan_transition(f.root,f.api,f.selection))
    assert gates['unit']['decision']=='FRESH_REQUIRED'
    assert gates['unit']['historical_evidence'] is None
    assert gates['lint']['decision']=='COMPATIBLE_HISTORY_CANDIDATE'


def test_unrecognized_reader_and_version_refused(transition):
    f = transition
    f.publish(alter_review=lambda r:r.update(reader_sha256='0'*64))
    gates = rows(evolution.plan_transition(f.root,f.api,f.selection))
    assert all(g['decision']=='FRESH_REQUIRED' for g in gates.values())
    with pytest.raises(s.GitHubActionsError,match='Unsupported historical policy schema'):
        evolution.policy_version(b'{"schema_version":5}')


def test_current_native_proof_has_priority(transition):
    f = transition
    policy = s.load_policy(f.root,f.review_base,f.review_head,SLUG,99,BRANCH)
    gate = evolution._gate(policy,'lint'); wid = gate['workflow_id']
    old_id = f.api.ids[wid,'push']; rid = old_id+1000
    run = {**f.api.rows[old_id],'id':rid,'head_sha':f.review_head}
    f.api.rows[rid]=run; f.current_runs[wid]=[run]
    f.api.jobs[rid]=[{**j,'id':rid*100+i,'run_id':rid} for i,j in enumerate(f.api.jobs[old_id])]
    output=f.tmp/'current-lint'/'source-reuse.json'; output.parent.mkdir()
    env={'GITHUB_REPOSITORY':SLUG,'GITHUB_REPOSITORY_ID':'99','GITHUB_SHA':f.review_head,
         'GITHUB_EVENT_NAME':'push','RUNNER_OS':'Linux','RUNNER_ARCH':'X64','GITHUB_RUN_ID':str(rid),
         'GITHUB_RUN_ATTEMPT':'1','GITHUB_WORKFLOW_REF':SLUG+'/'+gate['workflow_path']+'@refs/heads/main',
         'GITHUB_REF':'refs/heads/main','GITHUB_EVENT_PATH':str(f.tmp/'event.json'),'GITHUB_JOB':gate['_workflow_graph']['nodes'][gate['_workflow_node']]['job_key']}
    native=s.hosted(f.root,'lint',output,env,f.api)
    assert native['mode']=='executed'
    f.api.put_gate(gate,native)
    gates=rows(evolution.plan_transition(f.root,f.api,f.selection))
    assert gates['lint']['decision']=='CURRENT_VERIFIED',gates['lint']
    assert gates['lint']['current_evidence']['proof_sha256']==s.graph_hash(native)
    assert gates['lint']['historical_evidence'] is None
    assert gates['unit']['pending_prerequisites']==[]
    assert gates['unit']['decision']=='COMPATIBLE_HISTORY_CANDIDATE'


def test_late_current_failure_cannot_be_overridden(transition,monkeypatch):
    f=transition; original=evolution.read_source
    def read(root,client,selection):
        proof=original(root,client,selection)
        if selection['gate_id']=='unit':
            wid=42; rid=1042; old=f.api.rows[f.api.ids[wid,'push']]
            run={**old,'id':rid,'head_sha':f.review_head,'conclusion':'failure'}
            f.api.rows[rid]=run; f.current_runs[wid]=[run]
        return proof
    monkeypatch.setattr(evolution,'read_source',read)
    gates=rows(evolution.plan_transition(f.root,f.api,f.selection))
    assert gates['unit']['decision']=='FRESH_REQUIRED'
    assert gates['unit']['historical_evidence'] is None
    assert gates['integration']['reason']=='EXECUTION_NOT_SUCCESSFUL'


def test_transition_cli_selection_is_pinned(transition,monkeypatch,capsys):
    from devtool import delivery_pr_merge
    f=transition; monkeypatch.setattr(delivery_pr_merge,'_client',lambda _:f.api)
    selection=f.tmp/'transition.json'; selection.write_text(json.dumps(f.selection))
    argv=['plan-transition','--repo',str(f.root),'--selection',str(selection),'--selection-sha256']
    assert evolution.main(argv+['0'*64])==2
    assert evolution.main(argv+[s.digest(selection.read_bytes())])==0
    assert json.loads(capsys.readouterr().out)['schema']==evolution.PLAN


def test_added_gate_is_fresh_without_invalidating_unrelated_inputs(transition):
    f=transition; f.publish(add_gate=True)
    gates=rows(evolution.plan_transition(f.root,f.api,f.selection))
    assert gates['extra']['decision']=='FRESH_REQUIRED'
    assert gates['extra']['reason']=='NO_HISTORICAL_SELECTION'
    assert gates['unit']['decision']=='COMPATIBLE_HISTORY_CANDIDATE'
    assert gates['lint']['decision']=='COMPATIBLE_HISTORY_CANDIDATE'


def test_prerequisite_specific_revocation_propagates(transition,monkeypatch):
    f=transition
    monkeypatch.setattr(trust,'local_rules',lambda _: [{'kind':'digest','value':'6'*64,'reason':'DEPENDENCY_COMPROMISED'}])
    gates=rows(evolution.plan_transition(f.root,f.api,f.selection))
    assert gates['lint']['decision']=='FRESH_REQUIRED'
    assert gates['lint']['reason']=='EVIDENCE_REVOKED'
    assert gates['unit']['decision']=='FRESH_REQUIRED'
    assert gates['unit']['reason']=='EVIDENCE_REVOKED'
    assert gates['unit']['pending_prerequisites']==['lint']
    assert gates['integration']['historical_evidence']['historical_verified']
