"""Reviewed historical native readers and versioned advisory migration."""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from devtool import qualification_policy_evolution as evolution
from devtool import source_reuse as s
from devtool import qualification_registry as registry_module
from devtool import qualification_trust as trust
from test_eor13_source_reuse import fixture, git, commit, SLUG, BRANCH  # noqa: F401
from test_qre13_qualification_registry import fixture_value, stub  # noqa: F401


@pytest.fixture
def history(fixture, monkeypatch):
    f=fixture
    real=s.producer_sha256
    # Produce authentic native proof archives while the exact prior producer
    # identity is selected. No mocked verification verdict or proof decoder.
    prior='1'*64
    # The fixture's existing historical checkout is recreated with the prior
    # producer pin using a real Git history; the native hosted route emits it.
    raw=s.blob(f.root,f.base,s.POLICY)
    old=s.strict_json(raw); old['gates'][0]['producer_sha256']=prior
    git(f.root,'checkout','--detach',f.base)
    (f.root/s.POLICY).write_text(json.dumps(old))
    f.base=commit(f.root,'historical policy with old producer')
    git(f.root,'checkout','--detach',f.base)
    (f.root/'source').write_text('feature');f.head=commit(f.root,'old feature')
    f.tree=git(f.root,'rev-parse','HEAD^{tree}')
    f.tested=git(f.root,'commit-tree',f.tree,'-p',f.base,'-p',f.head,'-m','old tested')
    f.target=git(f.root,'commit-tree',f.tree,'-p',f.base,'-p',f.head,'-m','old merged')
    f.gate=old['gates'][0]
    f.api=type(f.api)(f)
    old_get=f.api._get
    def get(path):
        if '/git/commits/' in path:
            sha=path.rsplit('/',1)[1]
            return {'sha':sha,'tree':{'sha':git(f.root,'rev-parse',sha+'^{tree}')},'parents':[{'sha':x} for x in git(f.root,'show','-s','--format=%P',sha).split()]}
        return old_get(path)
    f.api._get=get
    # fixture.host uses the original closure's client, so explicitly call the
    # native producer against the recovered old checkout and provider.
    monkeypatch.setattr(s,'producer_sha256',lambda:prior)
    old_env=dict(f.env,GITHUB_SHA=f.tested)
    event=Path(old_env['GITHUB_EVENT_PATH'])
    event.write_text(json.dumps({'number':7,'pull_request':{'base':{'sha':f.base,'ref':BRANCH,'repo':{'id':99,'full_name':SLUG}},'head':{'sha':f.head,'ref':'feature','repo':{'id':99,'full_name':SLUG}}}}))
    git(f.root,'checkout','--detach',f.tested)
    p=f.tmp/'old-pr';p.mkdir();f.first=s.hosted(f.root,'source',p/'source-reuse.json',old_env,f.api);f.api.put(101,f.first)
    git(f.root,'checkout','--detach',f.target)
    p=f.tmp/'old-push';p.mkdir();push=dict(old_env,GITHUB_SHA=f.target,GITHUB_EVENT_NAME='push',GITHUB_RUN_ID='102',GITHUB_WORKFLOW_REF=SLUG+'/'+f.gate['workflow_path']+'@refs/heads/main',GITHUB_REF='refs/heads/main')
    f.second=s.hosted(f.root,'source',p/'source-reuse.json',push,f.api);f.api.put(102,f.second)
    assert f.first['mode']=='executed' and f.second['mode']=='reused'
    monkeypatch.setattr(s,'producer_sha256',real)
    f.old_raw=s.blob(f.root,f.base,s.POLICY)
    current=deepcopy(old);current['gates'][0]['producer_sha256']=real()
    f.current_raw=json.dumps(current).encode()
    f.rule={**evolution._binding(f.old_raw,f.gate,'historical'),**evolution._binding(f.current_raw,current['gates'][0],'current'),'decision':'EQUIVALENT_CONTRACT'}
    f.review={'schema':evolution.SCHEMA,'repository':SLUG,'repository_id':99,'base_branch':BRANCH,'reader':evolution.READER,'reader_sha256':evolution.reader_sha256(),'rules':[f.rule]}
    def publish(*,current_raw=None,review=None,one_commit=False):
        git(f.root,'checkout','--detach',f.target)
        (f.root/s.POLICY).write_bytes(current_raw if current_raw is not None else f.current_raw)
        if not one_commit:
            (f.root/evolution.POLICY).write_text(json.dumps(review if review is not None else f.review))
        f.review_base=commit(f.root,'reviewed current policy')
        if one_commit:
            (f.root/evolution.POLICY).write_text(json.dumps(review if review is not None else f.review))
        (f.root/'reviewed-current').write_text('review head')
        f.review_head=commit(f.root,'separate reviewed head')
        f.api.branch=f.review_head
        f.selection={'repository':SLUG,'repository_id':99,'branch':BRANCH,'review_base':f.review_base,'review_head':f.review_head,
          'historical_base':f.base,'historical_source':f.tested,'gate_id':'source','run_id':101,'run_attempt':1,'event':'pull_request','head':f.head,'head_branch':'feature','pr_number':7}
    f.publish=publish;publish()
    return f


def test_legacy_native_proof_after_producer_upgrade(history):
    f=history
    with pytest.raises(s.GitHubActionsError):s.load_policy(f.root,f.base,f.tested,SLUG,99,BRANCH)
    result=evolution.read_source(f.root,f.api,f.selection)
    assert result['native_receipt']==f.first
    assert result['historical_verified'] and result['rule']['decision']=='EQUIVALENT_CONTRACT'
    assert not result['qualification_conferred'] and result['current_validation_required']
    assert result['rule']['historical_producer_sha256']=='1'*64
    assert f.calls==[f.tested]  # reader never executes a capsule


def test_reused_postmerge_history_remains_verifiable(history):
    f=history
    selected=dict(f.selection,historical_source=f.target,run_id=102,event='push',head=f.target,head_branch=BRANCH,pr_number=None)
    result=evolution.read_source(f.root,f.api,selected)
    assert result['native_receipt']==f.second and result['historical_verified']
    assert f.api.branch!=f.target and not result['qualification_conferred']
    assert f.calls==[f.tested]


@pytest.mark.parametrize('fault',['expired','digest','attempt','wrong-parent','branch-drift','foreign','pr-association','mutated-record'])
def test_history_refuses_invalid_native_proof(history,fault):
    f=history; select=deepcopy(f.selection)
    if fault=='expired':f.api.expired=True
    elif fault=='digest':f.api.bad_digest=True
    elif fault=='attempt':select['run_attempt']=2
    elif fault=='wrong-parent':select['historical_base']=f.target
    elif fault=='branch-drift':f.api.branch=f.target
    elif fault=='foreign':select['repository_id']=123
    elif fault=='pr-association':f.api.rows[101]['pull_requests'][0]['number']=12
    else:f.api.put(101,{**f.first,'producer_sha256':s.producer_sha256()})
    with pytest.raises(s.GitHubActionsError):evolution.read_source(f.root,f.api,select)
    assert f.calls==[f.tested]


@pytest.mark.parametrize('field,value',[('reader_sha256','0'*64),('reader','other'),('schema','future')])
def test_unsupported_reader_or_schema(history,field,value):
    f=history;review={**f.review,field:value};f.publish(review=review)
    with pytest.raises(s.GitHubActionsError):evolution.read_source(f.root,f.api,f.selection)


def test_candidate_cannot_review_own_migration(history):
    f=history;f.publish(one_commit=True)
    with pytest.raises(s.GitHubActionsError):evolution.read_source(f.root,f.api,f.selection)


def test_materially_changed_gate_needs_fresh_decision(history):
    f=history;new=s.strict_json(f.current_raw);new['gates'][0]['argv']=['pytest','-q','-x'];raw=json.dumps(new).encode()
    review=deepcopy(f.review);review['rules'][0].update(evolution._binding(raw,new['gates'][0],'current'))
    f.publish(current_raw=raw,review=review)
    with pytest.raises(s.GitHubActionsError):evolution.read_source(f.root,f.api,f.selection)
    review['rules'][0]['decision']='FRESH_REQUIRED';f.publish(current_raw=raw,review=review)
    decision=evolution.read_source(f.root,f.api,f.selection)
    assert decision['historical_verified'] and decision['current_validation_required'] and not decision['qualification_conferred']
    migrate=evolution.inspect_migration(f.root,f.api,{k:f.selection[k] for k in ('repository','repository_id','branch','review_base','review_head','historical_base','historical_source','gate_id')})
    assert migrate['rule']['decision']=='FRESH_REQUIRED' and not migrate['historical_verified']


def test_revocation_prevents_history_verification(history,monkeypatch):
    f=history
    monkeypatch.setattr(trust,'local_rules',lambda _: [{'kind':'digest','value':'1'*64,'reason':'PRODUCER_COMPROMISED'}])
    with pytest.raises(s.GitHubActionsError):evolution.read_source(f.root,f.api,f.selection)


def test_versioned_registry_history_preserves_bytes(tmp_path,monkeypatch):
    root=tmp_path/'checkout';root.mkdir();folder=tmp_path/'private';folder.mkdir(mode=0o700)
    original=fixture_value();original['verifier_code_sha256']='a'*64
    stub(monkeypatch,original);store=registry_module.Registry(folder)
    record=store.record('composition',root,None,{})
    read=evolution.registry_history(folder,99,record['id'])
    assert read['schema'].endswith('.v2') and read['original_observation']==original
    assert read['original_sha256']==registry_module.digest(registry_module.canonical(original))
    assert read['current_status']=='REVERIFY_REQUIRED' and not read['qualification_conferred']
    assert read['original_verifier_sha256']=='a'*64 and len(store.search(99)['records'])==1
    store.revoke(99,'observation_id',record['id'],'POLICY_CHANGED')
    after=evolution.registry_history(folder,99,record['id'])
    assert after['current_status']=='REVOKED' and after['original_observation']==original
    with pytest.raises(s.GitHubActionsError):evolution.registry_history(folder,100,record['id'])


def test_v2_to_v3_policy_migration_preserves_v4_graph_fingerprint(tmp_path,monkeypatch):
    from test_qre03_workflow_graph import build_repo
    real=s.producer_sha256; prior='2'*64
    monkeypatch.setattr(s,'producer_sha256',lambda:prior)
    f=build_repo(tmp_path,monkeypatch)
    old_get=f.api._get
    def get(path):
        if '/git/commits/' in path:
            sha=path.rsplit('/',1)[1]
            return {'sha':sha,'tree':{'sha':git(f.root,'rev-parse',sha+'^{tree}')},'parents':[{'sha':x} for x in git(f.root,'show','-s','--format=%P',sha).split()]}
        return old_get(path)
    f.api._get=get
    first=f.host('unit','pull_request'); second=f.host('unit','push')
    assert first['schema']==s.GRAPH_SCHEMA and second['mode']=='reused'
    monkeypatch.setattr(s,'producer_sha256',real)
    old_raw=s.blob(f.root,f.base,s.POLICY)
    new=s.strict_json(old_raw); new['schema_version']=3
    for gate in new['gates']:
        gate.update(producer_sha256=real(),reuse_mode='equivalent',allow_failed_original=False,qualification_needs=[])
    new_raw=json.dumps(new).encode()
    git(f.root,'checkout','--detach',f.target)
    (f.root/s.POLICY).write_bytes(new_raw); candidate=commit(f.root,'new schema candidate')
    current=s.validate_policy(f.root,candidate,candidate,SLUG,99,BRANCH,new_raw)
    rules=[]
    for gate in f.policy['gates']:
        successor=evolution._gate(current,gate['id'])
        rules.append({**evolution._binding(old_raw,gate,'historical'),**evolution._binding(new_raw,successor,'current'),'decision':'FRESH_REQUIRED'})
    rules.sort(key=lambda r:(r['historical_policy_sha256'],r['historical_gate']))
    review={'schema':evolution.SCHEMA,'repository':SLUG,'repository_id':99,'base_branch':BRANCH,'reader':evolution.READER,'reader_sha256':evolution.reader_sha256(),'rules':rules}
    (f.root/evolution.POLICY).write_text(json.dumps(review));base=commit(f.root,'independent policy review')
    (f.root/'reviewed').write_text('after review');head=commit(f.root,'current head');f.api.branch=head
    selected={'repository':SLUG,'repository_id':99,'branch':BRANCH,'review_base':base,'review_head':head,'historical_base':f.base,'historical_source':f.target,'gate_id':'unit','run_id':second['run_id'],'run_attempt':1,'event':'push','head':f.target,'head_branch':BRANCH,'pr_number':None}
    result=evolution.read_source(f.root,f.api,selected)
    assert result['native_receipt']==second and result['native_receipt']['original']['build_input_sha256']==first['build_input_sha256']
    assert result['rule']['historical_policy_version']==2 and result['rule']['current_policy_version']==3
    assert result['rule']['historical_format']=={'receipt_schema':s.GRAPH_SCHEMA,'fingerprint_algorithm':s.FINGERPRINT_ALGORITHM}
    assert result['rule']['current_format']['receipt_schema']==s.PARTIAL_SCHEMA
    assert result['current_validation_required'] and not result['qualification_conferred']
    assert f.calls==[(f.tested,'unit')]


def test_compatibility_rule_does_not_cast_receipt_schema(history):
    f=history;review=deepcopy(f.review)
    review['rules'][0]['historical_format']['receipt_schema']=s.RECURSIVE_SCHEMA
    f.publish(review=review)
    with pytest.raises(s.GitHubActionsError,match='actual policies and formats'):
        evolution.read_source(f.root,f.api,f.selection)


def test_reader_reconciles_late_artifact_drift(history,monkeypatch):
    f=history; real=evolution.reviewed; calls=[]
    def drift(*args,**kwargs):
        result=real(*args,**kwargs); calls.append(1)
        if len(calls)==2:f.api.bad_digest=True
        return result
    monkeypatch.setattr(evolution,'reviewed',drift)
    with pytest.raises(s.GitHubActionsError,match='artifact digest mismatch'):
        evolution.read_source(f.root,f.api,f.selection)
    assert calls==[1,1]


def test_missing_registry_read_does_not_initialize(tmp_path):
    folder=tmp_path/'private';folder.mkdir(mode=0o700)
    with pytest.raises(s.GitHubActionsError,match='does not exist'):
        evolution.registry_history(folder,99,'a'*64)
    assert not list(folder.iterdir())


def test_historical_policy_pin_requires_complete_exact_inventory(history):
    f=history
    for pins in ({}, {'source':'1'*64,'extra':'2'*64}, {'source':None}):
        with pytest.raises(s.GitHubActionsError):
            s.validate_policy(f.root,f.base,f.tested,SLUG,99,BRANCH,f.old_raw,historical_pins=pins)
    assert s.validate_policy(f.root,f.base,f.tested,SLUG,99,BRANCH,f.old_raw,historical_pins={'source':'1'*64})['sha256']==s.digest(f.old_raw)


def test_cli_requires_exact_selection_pin(history,monkeypatch,capsys):
    f=history; from devtool import delivery_pr_merge
    monkeypatch.setattr(delivery_pr_merge,'_client',lambda _:f.api)
    selection=f.tmp/'selection.json'; selection.write_text(json.dumps(f.selection))
    args=['verify-source','--repo',str(f.root),'--selection',str(selection),'--selection-sha256']
    assert evolution.main(args+['0'*64])==2
    assert evolution.main(args+[s.digest(selection.read_bytes())])==0
    result=json.loads(capsys.readouterr().out)
    assert result['historical_verified'] and not result['dispatch_authorized'] and result['native_receipt']==f.first


def test_equivalent_contract_requires_compatible_prerequisites(tmp_path,monkeypatch):
    import test_qre03_workflow_graph as graph_tests
    real=s.producer_sha256; prior='3'*64
    monkeypatch.setattr(s,'producer_sha256',lambda:prior)
    def reviewed_commit(root,message):
        if message=='reviewed':
            path=root/s.POLICY; p=s.strict_json(path.read_bytes()); p['schema_version']=3
            for gate in p['gates']:
                gate.update(reuse_mode='equivalent',allow_failed_original=False,qualification_needs=['lint'] if gate['id']=='unit' else [])
            path.write_text(json.dumps(p))
        return commit(root,message)
    monkeypatch.setattr(graph_tests,'commit',reviewed_commit)
    f=graph_tests.build_repo(tmp_path,monkeypatch)
    old_get=f.api._get
    def get(path):
        if '/git/commits/' in path:
            sha=path.rsplit('/',1)[1]
            return {'sha':sha,'tree':{'sha':git(f.root,'rev-parse',sha+'^{tree}')},'parents':[{'sha':x} for x in git(f.root,'show','-s','--format=%P',sha).split()]}
        return old_get(path)
    f.api._get=get
    monkeypatch.setattr(s,'producer_sha256',real)
    old_raw=s.blob(f.root,f.base,s.POLICY);new=s.strict_json(old_raw)
    for gate in new['gates']:gate['producer_sha256']=real()
    raw=json.dumps(new).encode();git(f.root,'checkout','--detach',f.target)
    (f.root/s.POLICY).write_bytes(raw);candidate=commit(f.root,'reviewed successor candidate')
    current=s.validate_policy(f.root,candidate,candidate,SLUG,99,BRANCH,raw)
    rules=[]
    for gate in f.policy['gates']:
        rules.append({**evolution._binding(old_raw,gate,'historical'),**evolution._binding(raw,evolution._gate(current,gate['id']),'current'),'decision':'FRESH_REQUIRED' if gate['id']=='lint' else 'EQUIVALENT_CONTRACT'})
    rules.sort(key=lambda r:(r['historical_policy_sha256'],r['historical_gate']))
    review={'schema':evolution.SCHEMA,'repository':SLUG,'repository_id':99,'base_branch':BRANCH,'reader':evolution.READER,'reader_sha256':evolution.reader_sha256(),'rules':rules}
    (f.root/evolution.POLICY).write_text(json.dumps(review));base=commit(f.root,'review with fresh prerequisite');(f.root/'reviewed').write_text('later');head=commit(f.root,'head');f.api.branch=head
    selection={'repository':SLUG,'repository_id':99,'branch':BRANCH,'review_base':base,'review_head':head,'historical_base':f.base,'historical_source':f.target,'gate_id':'unit'}
    with pytest.raises(s.GitHubActionsError,match='Prerequisite requires fresh qualification'):
        evolution.inspect_migration(f.root,f.api,selection)
    assert evolution.inspect_migration(f.root,f.api,{**selection,'gate_id':'integration'})['rule']['decision']=='EQUIVALENT_CONTRACT'
