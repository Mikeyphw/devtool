"""Provider error structure is diagnostic metadata, never credential output."""
import io
import json
from urllib.error import HTTPError
import pytest
from devtool.recovery import provider


def error(status,body,headers=None):
    return HTTPError('https://api.github.com/secret',status,'secret',(headers or {}),io.BytesIO(json.dumps(body).encode()))


@pytest.mark.parametrize('body,shape,token',[
    ({'message':'secret'},'absent',None),
    ({'errors':'secret'},'unstructured',None),
    ({'errors':[{'message':'secret'}]},'structured-unclassified',None),
    ({'details':{'checks':{'code':'invalid','message':'secret'}}},'structured','checks:invalid'),
    ({'errors':[{'details':[{'field':'app_id','code':'invalid','message':'secret'}]}]},'structured','app_id:invalid'),
])
def test_safe_shape_without_echo(body,shape,token):
    diagnostic=provider._http_diagnostic(error(422,body),'PUT','/repos/o/r/branches/private/protection',
        {'required_status_checks':{'strict':True,'contexts':['secret']},'private-key':'secret'})
    assert 'validation_shape='+shape in diagnostic
    assert 'required_status_checks.contexts:array' in diagnostic
    if token:assert 'validation='+token in diagnostic
    assert 'secret' not in diagnostic and 'private-key' not in diagnostic


@pytest.mark.parametrize('status,headers,expected',[
    (401,{},'UNAUTHORIZED_401'),(403,{},'FORBIDDEN_OR_UNVERIFIED_403'),
    (403,{'X-RateLimit-Remaining':'0'},'cause=provider-rate-limit'),
    (429,{},'uncertain-reconcile-before-retry'),(502,{},'uncertain-reconcile-before-retry'),
])
def test_status_boundary(status,headers,expected):
    diagnostic=provider._http_diagnostic(error(status,{'message':'secret'},headers),'POST','/repos/o/r/branches/main/protection/required_signatures')
    assert expected in diagnostic and 'protection/required_signatures' in diagnostic and 'secret' not in diagnostic
