"""Ledger DT-20261124-28 / TLO-18: exact public credential evidence."""
from datetime import datetime, timezone
import json
import pytest
from devtool.m6_credential_evidence import capture, bound, freshness
from devtool.m6_operation_view import session_pages

REPO='Owner/project'
SHA='a'*40
SID='b'*32


def health(**changes):
    return {'repository':REPO,'status':'VALID','reason':'READ_ACCESS_VERIFIED_WRITE_METADATA_ONLY',
            'installation_id':123,'repository_selection':'selected','identity_verified':True,
            'effective_read_verified':True,'token_expiry_verified':True,
            'probe_token_capability':'repository_read','observed_at':'2026-12-04T00:00:00Z',
            'probe_token_expires_at':'2026-12-04T01:00:00Z',**changes}


def snapshot(**changes):
    return capture(health(**changes),repository=REPO,source_sha=SHA,session_id=SID)


def test_exact_read_evidence_omits_secrets_and_authorization():
    item=snapshot(token='ghp_'+'a'*40,authorized_for_operation=True,permissions={'contents':'write'})
    assert item['effective_read_verified'] is True
    assert bound(item,repository=REPO,source_sha=SHA,session_id=SID)==item
    assert 'ghp_' not in json.dumps(item)
    assert 'authorized_for_operation' not in item and 'permissions' not in item
    assert bound({**item,'token':'secret'},repository=REPO,source_sha=SHA,session_id=SID) is None


@pytest.mark.parametrize('key,value',[('source_sha','c'*40),('session_id','d'*32),('repository','Other/project')])
def test_wrong_context_refused(key,value):
    args={'repository':REPO,'source_sha':SHA,'session_id':SID,key:value}
    assert bound(snapshot(),**args) is None


@pytest.mark.parametrize('change',[{'token_expiry_verified':False},{'identity_verified':False},
                                  {'probe_token_capability':'contents_write'},
                                  {'observed_at':'2026-12-04T00:00:00'},
                                  {'probe_token_expires_at':'2026-12-03T00:00:00Z'}])
def test_incomplete_read_evidence_never_valid(change):
    item=snapshot(**change)
    assert item['status']=='UNVERIFIED' and item['effective_read_verified'] is False
    assert item['probe_expires_at'] is None


def test_freshness_is_observed_not_current_authority():
    item=snapshot()
    before=datetime(2026,12,4,0,30,tzinfo=timezone.utc)
    after=datetime(2026,12,4,1,0,tzinfo=timezone.utc)
    assert freshness(item,now=before).startswith('OBSERVED;')
    assert freshness(item,historical=True,now=before).startswith('HISTORICAL;')
    assert freshness(item,now=after).startswith('EXPIRED;')
    assert freshness(item,now=datetime(2026,12,3,tzinfo=timezone.utc)).startswith('UNVERIFIED;')


def test_saved_view_is_historical_and_exact_source_bound():
    item=snapshot()
    payload={'repository':REPO,'head_sha':SHA,'id':SID,'ci':{'source_sha':SHA,'credential_health':item}}
    evidence=repr(session_pages(payload)[5])
    assert 'effective read verified' in evidence and 'prior read evidence only' in evidence
    assert 'Current credential authorization' not in evidence
    assert 'No bound read evidence recorded' not in evidence
    assert 'Current credential authorization' in repr(session_pages({**payload,'ci':{**payload['ci'],'source_sha':'d'*40}})[5])
    assert 'Current credential authorization' in repr(session_pages({**payload,'head_sha':'c'*40})[5])
