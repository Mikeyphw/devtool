"""Exact publisher binding remains independent from the provider PUT encoding."""
from copy import deepcopy
from unittest.mock import patch
import pytest
from devtool.recovery import engine as rr


def protection(rows=None, contexts=None):
    return {'required_status_checks': {'strict': True,
        'contexts': contexts or ['source-contracts'],
        'checks': rows if rows is not None else [{'context':'source-contracts','app_id':None}]},
        'enforce_admins': {'enabled': True},
        'required_pull_request_reviews': {'dismiss_stale_reviews': True,
            'required_approving_review_count': 0, 'require_code_owner_reviews': False,
            'require_last_push_approval': False},
        'required_conversation_resolution': {'enabled': True},
        'allow_force_pushes': {'enabled': False}, 'allow_deletions': {'enabled': False},
        'restrictions': None}


def test_obtainx_unbound_context_only_and_semantic_round_trip():
    original = protection()
    payload = rr.normalized_protection_payload(original)
    assert payload['required_status_checks'] == {'strict':True,'contexts':['source-contracts']}
    explicit = protection([{'context':'source-contracts','app_id':-1}])
    rr.verify_protection(original, explicit)
    legacy = deepcopy(original)
    del legacy['required_status_checks']['checks']
    rr.verify_protection(original, legacy)
    with pytest.raises(rr.Refused, match='protection differs'):
        rr.verify_protection(original, protection([{'context':'source-contracts','app_id':42}]))


def test_mixed_and_specific_app_constraints_are_not_downgraded():
    original = protection([{'context':'source-contracts','app_id':12},
        {'context':'unbound','app_id':None}], ['source-contracts','unbound'])
    expected = {'strict':True,'contexts':[], 'checks':[
        {'context':'source-contracts','app_id':12}, {'context':'unbound','app_id':-1}]}
    assert rr.normalized_protection_payload(original)['required_status_checks'] == expected
    drift = deepcopy(original)
    drift['required_status_checks']['checks'][0]['app_id'] = None
    with pytest.raises(rr.Refused, match='protection differs'):
        rr.verify_protection(original, drift)
    conflicting = deepcopy(original)
    conflicting['required_status_checks']['checks'].append({'context':'source-contracts','app_id':13})
    with pytest.raises(rr.Refused, match='ambiguous'):
        rr.normalized_protection_payload(conflicting)


def test_native_restore_observes_exact_policy_and_no_duplicate_write(tmp_path):
    original = protection()
    config = {'branch_protections': {'main': original}}
    calls = []
    current = None
    def api(endpoint, *, method='GET', payload=None, **kwargs):
        nonlocal current
        if endpoint.endswith('/required_signatures'):
            assert method == 'GET'
            return None
        assert endpoint == 'repos/owner/repo/branches/main/protection'
        calls.append(method)
        if method == 'PUT':
            assert payload['required_status_checks'] == {'strict':True,'contexts':['source-contracts']}
            current = deepcopy(original)
            return current
        return current
    with patch.object(rr,'api',api):
        rr.restore_repository_rules_and_keys('owner/repo',config,{},tmp_path)
        rr.restore_repository_rules_and_keys('owner/repo',config,{},tmp_path)
    assert calls == ['GET','PUT','GET','GET','GET','GET']


def test_native_restore_refuses_auto_selected_specific_app_without_retry(tmp_path):
    original = protection()
    current = None
    methods = []
    def api(endpoint, *, method='GET', payload=None, **kwargs):
        nonlocal current
        if endpoint.endswith('/required_signatures'):
            assert method == 'GET'
            return None
        methods.append(method)
        if method == 'PUT':
            current = protection([{'context':'source-contracts','app_id':42}])
        return current
    with patch.object(rr,'api',api), pytest.raises(rr.Refused, match='protection differs'):
        rr.restore_repository_rules_and_keys('owner/repo',{'branch_protections':{'main':original}}, {},tmp_path)
    assert methods == ['GET','PUT','GET']


@pytest.mark.parametrize('initial,enabled,expected_writes', [
    (None,True,['PUT','POST']), (False,True,['POST']),
    (True,True,[]), (False,False,[])])
def test_signature_restore_readback_and_no_replay(initial,enabled,expected_writes):
    uri='repos/owner/repo/branches/main/protection'
    original=protection(); original['required_signatures']={'enabled':enabled}
    current=None if initial is None else protection()
    signed=bool(initial); writes=[]
    def api(endpoint, *, method='GET',payload=None,**kw):
        nonlocal current,signed
        if endpoint==uri:
            if method=='PUT':
                assert 'required_signatures' not in payload
                writes.append(method);current=protection()
            else: assert method=='GET'
            return current
        assert endpoint==uri+'/required_signatures'
        if method=='POST':
            writes.append(method);signed=True
        else: assert method=='GET'
        return {'enabled':True} if signed else None
    with patch.object(rr,'api',api):
        rr.restore_branch_protection(uri,original)
        rr.restore_branch_protection(uri,original)
    assert writes==expected_writes


@pytest.mark.parametrize('bad',[{}, {'enabled':'true'}, {'enabled':1}, []])
def test_signature_malformed_refused(bad):
    with patch.object(rr,'api',side_effect=[protection(),bad]), pytest.raises(rr.Refused,match='signature policy'):
        rr.read_branch_protection('repos/owner/repo/branches/main/protection')


def test_signature_drift_never_weakened():
    old=protection();new=deepcopy(old);new['required_signatures']={'enabled':True}
    with pytest.raises(rr.Refused,match='protection differs'):
        rr.verify_protection(old,new)
    with patch.object(rr,'api',side_effect=[protection(),{'enabled':True}]) as api, pytest.raises(rr.Refused,match='refusing to weaken'):
        rr.restore_branch_protection('repos/owner/repo/branches/main/protection',old)
    assert all(c.kwargs.get('method','GET')=='GET' for c in api.call_args_list)


def test_signature_enable_lost_response_reconciled_without_replay():
    uri='repos/owner/repo/branches/main/protection';old=protection();old['required_signatures']={'enabled':True}
    signed=False; writes=[]
    def api(path, *, method='GET', **kw):
        nonlocal signed
        if path==uri: return protection()
        if method=='POST':
            signed=True;writes.append(method);raise rr.Refused('uncertain outcome')
        return {'enabled':True} if signed else None
    with patch.object(rr,'api',api):
        with pytest.raises(rr.Refused,match='uncertain'):
            rr.restore_branch_protection(uri,old)
        rr.restore_branch_protection(uri,old)
    assert writes==['POST']


def test_legacy_protection_refuses_classic_drift_without_write():
    old=protection();drift=deepcopy(old);drift['enforce_admins']['enabled']=False
    with patch.object(rr,'api',side_effect=[drift,None]) as api, pytest.raises(rr.Refused,match='protection differs'):
        rr.restore_branch_protection('repos/owner/repo/branches/main/protection',old,allow_existing_classic_update=False)
    assert api.call_count==2


def test_unsupported_deployment_protection_refused_before_write():
    old=protection();old['required_deployments']={'enabled':True}
    with patch.object(rr,'api') as api, pytest.raises(rr.Refused,match='deployment protection'):
        rr.restore_branch_protection('repos/owner/repo/branches/main/protection',old)
    api.assert_not_called()
