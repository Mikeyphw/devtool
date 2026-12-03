"""Endpoint-specific App authority, redaction and no-replay controls."""
from types import SimpleNamespace
from unittest.mock import patch
import pytest
from devtool.recovery import credentials as c
from devtool.recovery import engine as rr

REPO='Mikeyphw/ObtainX'
APP={'name':'DEVTOOL_GITHUB_APP','kind':'github_app','repositories':[REPO],
     'installation_id':184133864,'app_id':12,'app_user_token_env':'TEST_APP_USER',
     'admin_token_env':'TEST_APP_GRANT','auto_repair':True,
     'required_permissions':{'actions':'write','checks':'read'}}

@pytest.fixture
def credentials(monkeypatch):
    monkeypatch.setenv('TEST_APP_USER','app-user-secret')
    monkeypatch.setenv('TEST_APP_GRANT','grant-secret')
    monkeypatch.setenv('GH_DEBUG','api')
    monkeypatch.setattr(rr,'repo_info',lambda _: {'id':1477853679,'permissions':{'admin':True}})

@pytest.mark.parametrize('stderr,expected',[
    ('gh: You must authenticate with an access token authorized to a GitHub App in order to list installations (HTTP 403)', 'APP_USER_TOKEN_REQUIRED'),
    ('gh: Resource not accessible by integration (HTTP 403)','FORBIDDEN_OR_RATE_LIMITED'),
    ('gh: authentication failed (HTTP 401)','AUTHENTICATION_REFUSED'),
    ('gh: throttled (HTTP 429)','RATE_LIMITED'),
    ('Authorization: Bearer app-user-secret','API_UNAVAILABLE_OR_REFUSED'),
])
def test_app_token_diagnostic(credentials,stderr,expected):
    with patch.object(c.subprocess,'run',return_value=SimpleNamespace(returncode=1,stdout='grant-secret',stderr=stderr)) as call:
        result=c._app_verify(APP,REPO)
    assert result['status']=='unverified' and result['diagnostic']==expected
    assert 'app-user-secret' not in repr(result) and 'grant-secret' not in repr(result)
    assert call.call_args.kwargs['env']['GH_TOKEN']=='app-user-secret'
    assert 'GH_DEBUG' not in call.call_args.kwargs['env']
    assert '2022-11-28' in ' '.join(call.call_args.args[0])

@pytest.mark.parametrize('selection',['all','selected'])
def test_exact_installation_and_effective_repository(credentials,selection):
    install={'id':APP['installation_id'],'app_id':12,'account':{'login':'Mikeyphw'},
             'repository_selection':selection,'permissions':{'actions':'write','checks':'read'},'suspended_at':None}
    with patch.object(c,'_pages',side_effect=[[install],[{'id':1477853679,'full_name':REPO}]]) as pages:
        assert c._app_verify(APP,REPO)['status']=='verified'
    assert [x.args[1] for x in pages.call_args_list]==['TEST_APP_USER','TEST_APP_USER']
    with patch.object(c,'_pages',side_effect=[[install],[]]):
        assert c._app_verify(APP,REPO)['status']=='unverified'
    with patch.object(c,'_pages',side_effect=[[install],[{'id':1477853679,'full_name':'wrong/repo'}]]):
        assert c._app_verify(APP,REPO)['diagnostic']=='REPOSITORY_MISMATCH'

@pytest.mark.parametrize('fields,code',[
    ({'app_id':13},'APP_MISMATCH'),({'account':{'login':'wrong'}},'ACCOUNT_MISMATCH'),
    ({'suspended_at':'date'},'SUSPENDED_OR_UNKNOWN'),({'permissions':{'actions':'read'}},'MISSING_PERMISSION'),
])
def test_installation_refuses_identity_and_permission_drift(credentials,fields,code):
    install={'id':APP['installation_id'],'app_id':12,'account':{'login':'Mikeyphw'},
             'repository_selection':'selected','permissions':{'actions':'write','checks':'read'},'suspended_at':None,**fields}
    with patch.object(c,'_pages',return_value=[install]):
        assert c._app_verify(APP,REPO)['diagnostic']==code

@pytest.mark.parametrize('rows,code',[
    ({'total_count':2,'repositories':[{'id':1}]},'INCOMPLETE_INVENTORY'),
    ({'total_count':2,'repositories':[{'id':1},{'id':1}]},'INVALID_INVENTORY'),
    ({'repositories':[{'id':1}]},'INVALID_INVENTORY'),
    ({'total_count':1,'repositories':[{'id':True}]},'INVALID_INVENTORY'),
])
def test_malformed_inventory_never_proves_access(rows,code):
    with patch.object(c,'_token_api',return_value=rows):
        with pytest.raises(c.CredentialRefused) as exc:c._pages('user/installations/1/repositories','TEST_APP_USER',key='repositories')
    assert exc.value.code==code

@pytest.mark.parametrize('mode',['legacy','missing','same'])
def test_read_authority_cannot_implicitly_grant(credentials,monkeypatch,mode):
    app=dict(APP)
    if mode=='legacy':app.pop('app_user_token_env')
    elif mode=='missing':monkeypatch.delenv('TEST_APP_GRANT')
    else:monkeypatch.setenv('TEST_APP_GRANT','app-user-secret')
    with patch.object(c,'_app_inventory',return_value={'selection':'selected','current_repo_selected':False}),patch.object(c,'_token_api') as api:
        out=c._app_verify(app,REPO,apply=True)
    assert out['diagnostic']=='GRANT_CREDENTIAL_REQUIRED';api.assert_not_called()

def test_wrong_grant_identity_and_unresolved_intent_never_write(credentials,tmp_path):
    state={'created_new_id':1477853679}
    with patch.object(c,'_app_inventory',return_value={'selection':'selected','current_repo_selected':False}),patch.object(c,'_token_api',return_value={'id':999,'permissions':{'admin':True}}) as api:
        out=c._app_verify(APP,REPO,apply=True,journal=state,session=tmp_path)
    assert out['diagnostic']=='GRANT_ADMIN_UNVERIFIED'
    api.assert_called_once_with('repos/'+REPO,'TEST_APP_GRANT')
    state['app_intents']={APP['name']:{'repository':REPO,'repository_id':1477853679,'installation_id':APP['installation_id'],'state':'intent'}}
    with patch.object(c,'_app_inventory',return_value={'selection':'selected','current_repo_selected':False}),patch.object(c,'_token_api') as api:
        with pytest.raises(rr.Refused,match='intent unresolved'):
            c._app_verify(APP,REPO,apply=True,journal=state,session=tmp_path)
        api.assert_not_called()
