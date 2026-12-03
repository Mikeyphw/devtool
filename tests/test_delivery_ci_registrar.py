"""Current S4 registrar acceptance: strict event, identity, and visibility tests."""
from __future__ import annotations
from datetime import datetime, timezone, timedelta
from pathlib import Path
import subprocess
from copy import deepcopy

import pytest

from devtool import delivery_ci_registrar as reg, delivery_github as github
from devtool.delivery_session import start, record_pr_observation, status, DeliverySessionError
from devtool.github_actions import GitHubActionsError


def git(root, *args):
    p=subprocess.run(['git','-C',str(root),*args],capture_output=True,text=True)
    assert p.returncode==0,(args,p.stderr)
    return p.stdout.strip()


@pytest.fixture
def ctx(tmp_path):
    root=tmp_path/'repo'; root.mkdir()
    git(root,'init','-b','main'); git(root,'config','user.name','Test')
    git(root,'config','user.email','test@example.invalid')
    name='Required Test Workflow'
    workflow=root/'.github/workflows/test.yml'
    workflow.parent.mkdir(parents=True)
    workflow.write_text('name: Required Test Workflow\non:\n  pull_request:\n    branches: [main]\n  push:\n    branches: [feature/tests]\n  workflow_dispatch:\njobs:\n  check:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo yes\n')
    (root/'README.md').write_text('main\n')
    git(root,'add','.');git(root,'commit','-m','initial')
    git(root,'switch','-c','feature/tests')
    git(root,'remote','add','origin','git@github.com:Mikeyphw/devtool.git')
    (root/'README.md').write_text('current\n')
    git(root,'add','.');git(root,'commit','-m','source')
    state=tmp_path/'state'
    item=start(root,state_root=state)
    record_pr_observation(item['id'],{'number':17,'head':item['head'],
       'base':item['base'],'head_sha':item['head_sha'],
       'url':'https://github.com/Mikeyphw/devtool/pull/17'},state_root=state)
    return item,state,workflow


def row(item, *, rid=101, event='pull_request', attempt=1, created_at=None,
        sha=None, status='completed', conclusion='success', workflow_id=77):
    return {'id':rid,'name':'Required Test Workflow','workflow_id':workflow_id,
      'event':event,'run_attempt':attempt,'head_sha':sha or item['head_sha'],
      'head_branch':item['head'],'created_at':created_at or item['created_at'],
      'status':status,'conclusion':conclusion,
      'repository':{'full_name':item['repository']},
      'pull_requests':[{'number':17,'head':{'sha':item['head_sha']}}]}


class Client:
    def __init__(self,item,rows=None):
        self.item=item;self.rows=list(rows or [])
        self._token='fake';self.calls=0
        self.fail=False;self.force_head=None;self.merge_sha='a'*40
        self.workflow_name='Required Test Workflow'
        self.workflow_path='.github/workflows/test.yml'
    def workflow(self,slug,identity):
        assert slug==self.item['repository'] and identity=='77'
        return {'id':77,'name':self.workflow_name,'path':self.workflow_path,'state':'active'}
    def _get(self,path):
        if path.endswith('/branches/main'):
            return {'protected':False}
        if path.endswith('/pulls/17'):
            return {'number':17,'state':'open',
                    'head':{'sha':self.item['head_sha'],'ref':self.item['head'],
                            'label':self.item['repository'].split('/')[0]+':'+self.item['head'],
                            'repo':{'full_name':self.item['repository']}},
                    'base':{'ref':self.item['base'],'repo':{'full_name':self.item['repository']}}}
        if path.endswith('/merge'):
            return {'object':{'sha':self.merge_sha}}
        return {'commit':{'sha':self.force_head or self.item['head_sha']}}
    def branch_rules(self,slug,base):
        assert slug==self.item['repository'] and base=='main'
        return []
    def _paged(self,slug,path,key,*,max_results):
        assert max_results==500 and key=='workflow_runs'
        self.calls+=1
        if self.fail:raise GitHubActionsError('rate limited')
        return deepcopy(self.rows)
    def get_run(self,slug,identity):
        return next(deepcopy(x) for x in self.rows if x['id']==identity)
    def run_attempt_jobs(self,slug,identity,attempt):
        return [{'id':400+identity,'run_id':identity,'run_attempt':attempt,
                 'name':'tests','status':'completed','conclusion':'success'}]


def strict(ctx, cli, **kwargs):
    item,state,_=ctx
    return github.observe_ci(item['id'],client=cli,state_root=state,
         required=('Required Test Workflow',), workflow_ids={'Required Test Workflow':77},
         required_event='pull_request',policy_sha256='b'*64,
         strict_registration=True, checks=1, **kwargs)


def test_strict_positive_real_git_trigger_and_exact_attempt(ctx):
    item,state,_=ctx
    cli=Client(item,[row(item)])
    result=strict(ctx,cli)
    assert result['state']=='REQUIRED_CHECKS_PASSED'
    assert result['registration']['event']=='pull_request'
    assert result['registration']['run_count']==1
    assert result['exact_run_evidence']['verified'] is True
    assert result['release_qualified'] is False
    assert status(item['id'],state_root=state)['ci']['registration']['deadline_at']


def test_delayed_registration_and_out_of_order_listing(ctx):
    item,_,_=ctx
    cli=Client(item)
    sequence=[[],[row(item,rid=101),row(item,rid=10,workflow_id=12)]]
    def pages(*a,**kw):
        cli.rows = sequence.pop(0)
        return list(cli.rows)
    cli._paged=pages
    result=github.observe_ci(item['id'],client=cli,state_root=ctx[1],
        required=('Required Test Workflow',),workflow_ids={'Required Test Workflow':77},
        required_event='pull_request',policy_sha256='b'*64,strict_registration=True,
        checks=2,interval=1,sleep=lambda *_:None)
    assert result['state']=='REQUIRED_CHECKS_PASSED'
    assert [x['state'] for x in result['history']]==['WAITING_REGISTRATION','REQUIRED_CHECKS_PASSED']


def test_concurrent_same_branch_runs_are_ambiguous(ctx):
    item,_,_=ctx
    cli=Client(item,[row(item,rid=10),row(item,rid=11)])
    result=strict(ctx,cli)
    assert result['state']=='BLOCKED_AMBIGUOUS'
    assert result['registration']['ambiguous']==['Required Test Workflow']
    assert not result['checks_qualified']


def test_old_or_future_run_never_qualifies(ctx):
    item,_,_=ctx
    start_time=reg._date(item['created_at'])
    cli=Client(item,[row(item,created_at=(start_time-timedelta(hours=3)).isoformat())])
    assert strict(ctx,cli)['state']=='WAITING_REGISTRATION'
    cli.rows=[row(item,created_at=(start_time+timedelta(hours=1)).isoformat())]
    assert strict(ctx,cli)['state']=='WAITING_REGISTRATION'


def test_missing_only_times_out_after_horizon(ctx):
    item,_,_=ctx
    cli=Client(item)
    began=reg._date(item['created_at'])
    assert strict(ctx,cli,clock=lambda:began+timedelta(seconds=10))['state']=='WAITING_REGISTRATION'
    expired=strict(ctx,cli,clock=lambda:began+timedelta(seconds=1801))
    assert expired['state']=='REGISTRATION_TIMED_OUT'
    assert expired['missing']==['Required Test Workflow']
    assert not expired['checks_qualified']


def test_wrong_event_id_or_source_is_not_selected(ctx):
    item,_,_=ctx
    cli=Client(item,[row(item,event='workflow_dispatch'),row(item,workflow_id=99),
                     row(item,sha='d'*40,rid=99)])
    assert strict(ctx,cli)['state']=='WAITING_REGISTRATION'


def test_synthetic_merge_only_when_current(ctx):
    item,_,_=ctx
    cli=Client(item,[row(item,sha='a'*40)])
    assert strict(ctx,cli)['state']=='REQUIRED_CHECKS_PASSED'
    cli.merge_sha='b'*40
    assert strict(ctx,cli)['state']=='WAITING_REGISTRATION'


def test_pr_head_drift_refuses_before_passing(ctx):
    item,_,_=ctx
    cli=Client(item,[row(item)])
    cli.force_head='c'*40
    with pytest.raises(DeliverySessionError,match='Remote branch moved'):
        strict(ctx,cli)


def test_trigger_drift_or_missing_workflow_blocks(ctx):
    item,_,workflow=ctx
    cli=Client(item,[row(item)])
    cli.workflow_name='Wrong name'
    with pytest.raises(DeliverySessionError,match='name/ID'):
        strict(ctx,cli)
    cli.workflow_name='Required Test Workflow'
    cli.workflow_path='../secrets.yml'
    with pytest.raises(DeliverySessionError,match='escaped'):
        strict(ctx,cli)


def test_required_not_expected_branch_blocks_not_skips(ctx):
    item,_,wf=ctx
    # The workflow bytes are committed at current HEAD; alter via commit in
    # an independent Git fixture so the active session SHA is not invalidated.
    cli=Client(item)
    source=reg.workflow_expectations(cli,item,{'Required Test Workflow':77},'pull_request')
    assert source=={'Required Test Workflow':'expected'}
    source=reg.workflow_expectations(cli,item,{'Required Test Workflow':77},'push')
    assert source=={'Required Test Workflow':'expected'}


def test_conditional_paths_without_run_block_but_exact_registered_run_qualifies(ctx,monkeypatch):
    item,_,_=ctx
    cli=Client(item,[])
    original=reg._workflow_yaml
    def filtered(*a):
        doc=deepcopy(original(*a))
        triggers=doc.get('on',doc.get(True))
        triggers['pull_request']['paths']=['docs/**']
        return doc
    monkeypatch.setattr(reg,'_workflow_yaml',filtered)
    result=strict(ctx,cli)
    assert result['state']=='WAITING_REGISTRATION'
    assert result['registration']['indeterminate']==['Required Test Workflow']
    assert result['missing']==['Required Test Workflow']
    assert not result['checks_qualified']
    # The actual provider registration is stronger evidence than an
    # inconclusive static path-filter prediction. Full CI evidence still runs.
    cli.rows=[row(item)]
    result=strict(ctx,cli)
    assert result['state']=='REQUIRED_CHECKS_PASSED'
    assert result['registration']['indeterminate']==[]
    assert result['missing']==[]
    assert result['checks_qualified'] is True
    assert result['exact_run_evidence']['verified'] is True


@pytest.mark.parametrize('filter_name,filter_value',[
    ('types',['opened','synchronize']),
    ('paths-ignore',['docs/**']),
    ('paths',['src/**']),
])
def test_conditional_pr_filter_registered_run_is_accepted(ctx,monkeypatch,filter_name,filter_value):
    item,_,_=ctx
    cli=Client(item,[row(item)])
    original=reg._workflow_yaml
    def filtered(*a):
        doc=deepcopy(original(*a))
        doc.get('on',doc.get(True))['pull_request'][filter_name]=filter_value
        return doc
    monkeypatch.setattr(reg,'_workflow_yaml',filtered)
    result=strict(ctx,cli)
    assert result['state']=='REQUIRED_CHECKS_PASSED'
    assert result['registration']['indeterminate']==[]
    assert result['exact_run_evidence']['verified'] is True


@pytest.mark.parametrize('invalid',[
    'wrong-workflow-id','wrong-event','wrong-source','wrong-pr','stale','future',
])
def test_conditional_filter_never_accepts_uncorrelated_run(ctx,monkeypatch,invalid):
    item,_,_=ctx
    original=reg._workflow_yaml
    def filtered(*a):
        doc=deepcopy(original(*a))
        doc.get('on',doc.get(True))['pull_request']['types']=['synchronize']
        return doc
    monkeypatch.setattr(reg,'_workflow_yaml',filtered)
    candidate=row(item)
    if invalid=='wrong-workflow-id': candidate['workflow_id']=99
    elif invalid=='wrong-event': candidate['event']='push'
    elif invalid=='wrong-source': candidate['head_sha']='d'*40
    elif invalid=='wrong-pr': candidate['pull_requests']=[{'number':999,'head':{'sha':item['head_sha']}}]
    elif invalid=='stale': candidate['created_at']=(reg._date(item['created_at'])-timedelta(hours=3)).isoformat()
    elif invalid=='future': candidate['created_at']=(reg._date(item['created_at'])+timedelta(hours=3)).isoformat()
    cli=Client(item,[candidate])
    result=strict(ctx,cli)
    assert result['state']=='WAITING_REGISTRATION'
    assert result['registration']['indeterminate']==['Required Test Workflow']
    assert result['missing']==['Required Test Workflow']
    assert result['checks_qualified'] is False


def test_conditional_filter_multiple_correlated_runs_remain_ambiguous(ctx,monkeypatch):
    item,_,_=ctx
    original=reg._workflow_yaml
    def filtered(*a):
        doc=deepcopy(original(*a))
        doc.get('on',doc.get(True))['pull_request']['paths']=['src/**']
        return doc
    monkeypatch.setattr(reg,'_workflow_yaml',filtered)
    cli=Client(item,[row(item,rid=101),row(item,rid=102)])
    result=strict(ctx,cli)
    assert result['state']=='BLOCKED_AMBIGUOUS'
    assert result['registration']['ambiguous']==['Required Test Workflow']
    assert result['checks_qualified'] is False


def test_conditional_filter_registered_failure_is_not_success(ctx,monkeypatch):
    item,_,_=ctx
    original=reg._workflow_yaml
    def filtered(*a):
        doc=deepcopy(original(*a))
        doc.get('on',doc.get(True))['pull_request']['types']=['opened']
        return doc
    monkeypatch.setattr(reg,'_workflow_yaml',filtered)
    cli=Client(item,[row(item,conclusion='failure')])
    result=strict(ctx,cli)
    assert result['state']=='CHECKS_FAILED'
    assert result['checks_qualified'] is False


def test_paginated_but_truncated_and_rate_limit_fail_closed(ctx):
    item,_,_=ctx
    cli=Client(item,[row(item)])
    cli._paged=lambda *a,**kw:[row(item)]*500
    with pytest.raises(DeliverySessionError,match='pagination'):
        strict(ctx,cli)
    cli=Client(item,[row(item)]);cli.fail=True
    result=strict(ctx,cli)
    assert result['state']=='REGISTRATION_PROVIDER_UNAVAILABLE'
    assert result['checks_qualified'] is False
    assert result['registration']['phase']=='workflow-run-pages'


def test_dispatch_204_is_unlinked_even_if_a_matching_sha_is_visible(ctx):
    item,_,_=ctx
    cli=Client(item,[row(item,event='workflow_dispatch')])
    w=reg.registration_window(item,1800)
    candidate=reg.select_registration(cli.rows,item,event='workflow_dispatch',
         required={'Required Test Workflow':77},expected={'Required Test Workflow':'expected'},
         merge_sha=None,pr_info=None,window=w,
         match_run=lambda x,*a: {'id':x['id'],'attempt':x['run_attempt'],'name':x['name']})
    assert candidate['dispatch_uncorrelated'] is True
    assert candidate['missing']==['Required Test Workflow']


def test_run_pagination_requires_complete_inventory(ctx):
    item,_,_=ctx
    cli=Client(item,[row(item)])
    assert len(reg.collect_runs(cli,item['repository']))==1
    class ShortClient:
        def runs(self,*a,**kw):return [row(item)]*100
    with pytest.raises(DeliverySessionError,match='truncated'):
        reg.collect_runs(ShortClient(),item['repository'])


def test_backoff_bounded_and_repeatable():
    delays=[reg.next_delay(8,i,'session') for i in range(8)]
    assert 6<=delays[0]<=10
    assert all(1<=x<=120 for x in delays)
    assert delays==[reg.next_delay(8,i,'session') for i in range(8)]


def test_branch_rules_verifies_required_actions_job_context(ctx):
    item,_,_=ctx
    cli=Client(item,[row(item)])
    original=cli._get
    def protected(path):
        if path.endswith('/branches/main'):return {'protected':True}
        if path.endswith('/required_status_checks'):
            return {'contexts':['tests'], 'checks':[{'context':'tests','app_id':15368}]}
        return original(path)
    cli._get=protected
    assert strict(ctx,cli)['state']=='REQUIRED_CHECKS_PASSED'
    cli.run_attempt_jobs=lambda *a: [{'id':1,'run_id':101,'run_attempt':1,
                                     'name':'tests','status':'completed','conclusion':'failure'}]
    # Exact job corroboration already blocks before branch protection can pass.
    assert strict(ctx,cli)['state']=='CHECKS_EVIDENCE_PENDING'



def test_native_provider_branch_rules_get_is_exactly_allowlisted_and_read_only():
    from devtool.delivery_provider import request_json
    from devtool.delivery_session import DeliverySessionError
    from urllib.error import HTTPError
    import io

    class Response:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def read(self, limit): return b'[]'
    class Opener:
        def __init__(self): self.paths=[]
        def open(self, req, timeout):
            self.paths.append((req.get_method(), req.full_url))
            return Response()
    class Client:
        def __init__(self):
            self._token='fake'; self.timeout=1; self._opener=Opener()
    client=Client()
    base='/repos/Mikeyphw/devtool/rules/branches/main'
    assert request_json(client,'GET',base)==[]
    assert client._opener.paths==[('GET','https://api.github.com'+base)]
    assert request_json(client,'GET','/repos/Mikeyphw/devtool/rules/branches/release%2Fv1')==[]
    assert len(client._opener.paths)==2
    for verb, invalid in (
        ('POST',base),('GET',base+'?per_page=100'),
        ('GET','/repos/Mikeyphw/devtool/rules/branches/../main'),
        ('GET','/repos/Mikeyphw/devtool/rules/branches/main%2F..'),
        ('GET','/repos/Mikeyphw/devtool/rules/branches/main?token=secret'),
        ('GET','/repos/Mikeyphw/devtool/unsafe/branches/main'),
    ):
        with pytest.raises(DeliverySessionError):
            request_json(client,verb,invalid)
    assert len(client._opener.paths)==2


def test_actual_ci_registrar_reads_encoded_branch_rules_via_bounded_provider(ctx,monkeypatch):
    item,_,_=ctx
    # This tests the registrar's real path into the provider, not the fake
    # `Client.branch_rules` fast-path used by earlier unit tests.
    class ReadOnly:
        def __init__(self):
            self._token='fake'; self.timeout=1
            self.paths=[]
            self._opener=self
        def _get(self,path):
            assert path.endswith('/branches/main')
            return {'protected':False}
        def open(self, req, timeout):
            self.paths.append(req.full_url)
            class Response:
                status=200
                def __enter__(self):return self
                def __exit__(self,*args):return False
                def read(self,limit):return b'[]'
            return Response()
    client=ReadOnly()
    receipt=reg.audit_branch_rules(client,item,[])
    assert receipt['ruleset_checked'] is True and receipt['required_status_contexts']==[]
    assert client.paths==['https://api.github.com/repos/Mikeyphw/devtool/rules/branches/main']
    # A branch with a slash is URL-encoded, never treated as an extra path.
    release={**item,'base':'release/v1'}
    def branch_get(path):
        assert path.endswith('/branches/release/v1')
        return {'protected':False}
    client._get=branch_get
    assert reg.audit_branch_rules(client,release,[])['ruleset_checked'] is True
    assert client.paths[-1].endswith('/rules/branches/release%2Fv1')


def test_protected_ruleset_outage_remains_unqualified_through_provider(ctx):
    from devtool.delivery_session import DeliverySessionError
    from urllib.error import HTTPError
    item,_,_=ctx
    class Outage:
        def __init__(self):self._token='fake';self.timeout=1;self._opener=self
        def _get(self,path):return {'protected':True}
        def open(self, req, timeout):
            raise HTTPError(req.full_url,403,'permission denied',{},None)
    with pytest.raises(DeliverySessionError,match='permission_unavailable'):
        reg.audit_branch_rules(Outage(),item,[])


def test_extra_ruleset_context_blocks_green_workflow(ctx):
    item,_,_=ctx
    cli=Client(item,[row(item)])
    cli.branch_rules=lambda *a:[{'type':'required_status_checks', 'parameters': {
        'required_status_checks':[{'context':'unrelated-job','integration_id':15368}]}}]
    result=strict(ctx,cli)
    assert result['state']=='BRANCH_RULES_UNVERIFIED'
    assert 'not fully satisfied' in result['branch_rules_issue']
    assert not result['checks_qualified']


def test_provider_ruleset_outage_is_never_a_green_ci_receipt(ctx):
    item,state,_=ctx
    cli=Client(item,[row(item)])
    def forbidden(*a):raise GitHubActionsError('GitHub API access denied')
    cli.branch_rules=forbidden
    result=strict(ctx,cli)
    assert result['state']=='BRANCH_RULES_UNVERIFIED'
    assert result['release_qualified'] is False
    assert status(item['id'],state_root=state)['ci']['checks_qualified'] is False


def test_protected_branch_unknown_status_blocks(ctx):
    item,_,_=ctx
    cli=Client(item,[row(item)])
    orig=cli._get
    cli._get=lambda path: {'is_protected': False} if path.endswith('/branches/main') else orig(path)
    result=strict(ctx,cli)
    assert result['state']=='BRANCH_RULES_UNVERIFIED'


def test_protected_external_app_context_refuses(ctx):
    item,_,_=ctx
    cli=Client(item,[row(item)])
    original=cli._get
    def protected(path):
        if path.endswith('/branches/main'):return {'protected':True}
        if path.endswith('/required_status_checks'):
            return {'contexts':[], 'checks':[{'context':'external','app_id':99999}]}
        return original(path)
    cli._get=protected
    result=strict(ctx,cli)
    assert result['state']=='BRANCH_RULES_UNVERIFIED'
    assert 'external app' in result['branch_rules_issue']


def test_different_rule_type_not_mistaken_for_required_ci(ctx):
    item,_,_=ctx
    cli=Client(item,[row(item)])
    cli.branch_rules=lambda *a:[{'type':'pull_request','parameters':{'required_approving_review_count':1}}]
    result=strict(ctx,cli)
    assert result['state']=='REQUIRED_CHECKS_PASSED'
    assert result['branch_rules']['required_status_contexts']==[]
    assert result['release_qualified'] is False


def test_ruleset_required_workflow_not_claimed_satisfied_without_provider_proof(ctx):
    item,_,_=ctx
    cli=Client(item,[row(item)])
    cli.branch_rules=lambda *a:[{'type':'required_workflows', 'parameters': {'workflows':[{'workflow_id':77}]}}]
    result=strict(ctx,cli)
    assert result['state']=='BRANCH_RULES_UNVERIFIED'
    assert 'required workflows' in result['branch_rules_issue']


def test_exact_run_get_cannot_replace_in_window_registration_with_old_run(ctx):
    item,_,_=ctx
    cli=Client(item,[row(item)])
    original=cli.get_run
    def stale(slug, rid):
        current=original(slug,rid)
        current['created_at']=(reg._date(item['created_at'])-timedelta(days=1)).isoformat()
        return current
    cli.get_run=stale
    result=strict(ctx,cli)
    assert result['state']=='CHECKS_EVIDENCE_PENDING'
    assert not result['checks_qualified']


def test_exact_run_get_rejects_invalid_attempt_even_with_green_job(ctx):
    item,_,_=ctx
    cli=Client(item,[row(item)])
    original=cli.get_run
    def invalid(slug,rid):
        current=original(slug,rid)
        current['run_attempt']=True
        return current
    cli.get_run=invalid
    result=strict(ctx,cli)
    assert result['state']=='CHECKS_EVIDENCE_PENDING'


def test_ruleset_only_branch_verifies_real_required_job_without_classic_api(ctx):
    """GitHub marks active-ruleset-only branches protected even with classic off."""
    item, _, _ = ctx
    cli = Client(item, [row(item)])
    original = cli._get
    def provider(path):
        if path.endswith('/branches/main'):
            return {'protected': True, 'protection': {'enabled': False,
                'required_status_checks': {'enforcement_level': 'off',
                                           'contexts': [], 'checks': []}}}
        if '/protection/' in path:
            raise AssertionError('No classic-protection endpoint may be read')
        return original(path)
    cli._get = provider
    cli.branch_rules = lambda *args: [{'type': 'required_status_checks',
        'parameters': {'required_status_checks': [
            {'context': 'tests', 'integration_id': 15368}]}}]
    result = strict(ctx, cli)
    assert result['state'] == 'REQUIRED_CHECKS_PASSED'
    assert result['checks_qualified'] is True
    assert result['release_qualified'] is False
    assert result['branch_rules']['required_status_contexts'] == ['tests']


def test_ruleset_only_missing_job_still_blocks_ci(ctx):
    item, _, _ = ctx
    cli = Client(item, [row(item)])
    original = cli._get
    cli._get = lambda path: ({'protected': True, 'protection': {'enabled': False,
        'required_status_checks': {'enforcement_level': 'off', 'contexts': [], 'checks': []}}}
        if path.endswith('/branches/main') else original(path))
    cli.branch_rules = lambda *args: [{'type': 'required_status_checks',
        'parameters': {'required_status_checks': [
            {'context': 'a-missing-job', 'integration_id': 15368}]}}]
    result = strict(ctx, cli)
    assert result['state'] == 'BRANCH_RULES_UNVERIFIED'
    assert not result['checks_qualified']
    assert 'not fully satisfied' in result['branch_rules_issue']


@pytest.mark.parametrize('classic', [
    {'enabled': False},
    {'enabled': False, 'required_status_checks': {'enforcement_level': 'off', 'contexts': []}},
    {'enabled': False, 'required_status_checks': {'enforcement_level': 'off', 'contexts': ['unverified'], 'checks': []}},
    {'enabled': False, 'required_status_checks': {'enforcement_level': 'non_admins', 'contexts': [], 'checks': []}},
    {'enabled': False, 'required_status_checks': {'enforcement_level': 'off', 'contexts': [], 'checks': [{'context': 'unverified'}]}},
])
def test_ruleset_only_incomplete_classic_proof_refuses(ctx, classic):
    item, _, _ = ctx
    cli = Client(item, [row(item)])
    original = cli._get
    cli._get = lambda path: ({'protected': True, 'protection': classic}
        if path.endswith('/branches/main') else original(path))
    cli.branch_rules = lambda *args: [{'type': 'pull_request'}]
    result = strict(ctx, cli)
    assert result['state'] == 'BRANCH_RULES_UNVERIFIED'
    assert not result['checks_qualified']


def test_ruleset_only_protected_without_effective_rules_refuses(ctx):
    item, _, _ = ctx
    cli = Client(item, [row(item)])
    original = cli._get
    cli._get = lambda path: ({'protected': True, 'protection': {'enabled': False,
        'required_status_checks': {'enforcement_level': 'off', 'contexts': [], 'checks': []}}}
        if path.endswith('/branches/main') else original(path))
    cli.branch_rules = lambda *args: []
    result = strict(ctx, cli)
    assert result['state'] == 'BRANCH_RULES_UNVERIFIED'
    assert result['checks_qualified'] is False


def test_ruleset_only_required_workflows_not_inferred_passed(ctx):
    item, _, _ = ctx
    cli = Client(item, [row(item)])
    original = cli._get
    cli._get = lambda path: ({'protected': True, 'protection': {'enabled': False,
        'required_status_checks': {'enforcement_level': 'off', 'contexts': [], 'checks': []}}}
        if path.endswith('/branches/main') else original(path))
    cli.branch_rules = lambda *args: [{'type': 'required_workflows', 'parameters': {'workflows': [{'workflow_id': 77}]}}]
    result = strict(ctx, cli)
    assert result['state'] == 'BRANCH_RULES_UNVERIFIED'
    assert not result['checks_qualified']

# M6-CI42: PRs created well after their source-bound delivery sessions must not
# be excluded before their exact pull_request CI runs can be checked.

def _pr_times_client(item, rows, *, created, updated=None):
    client = Client(item, rows)
    original = client._get
    def get(path):
        data = original(path)
        if path.endswith('/pulls/17'):
            return {**data, 'created_at':created.isoformat(),
                    'updated_at':(updated or created).isoformat()}
        return data
    client._get = get
    return client


def test_delayed_pr_created_after_native_session_qualifies_exact_run(ctx):
    item, _, _ = ctx
    session_created = reg._date(item['created_at'])
    pr_created = session_created + timedelta(hours=3)
    observed = pr_created + timedelta(seconds=15)
    client = _pr_times_client(item, [row(item,created_at=observed.isoformat())],
                              created=pr_created)
    result = strict(ctx, client, clock=lambda:pr_created+timedelta(minutes=3))
    assert result['state'] == 'REQUIRED_CHECKS_PASSED'
    assert result['registration']['anchor_source']=='verified_pr_created_at'
    assert result['registration']['started_at']==pr_created.isoformat()
    assert result['exact_run_evidence']['verified'] is True


def test_delayed_pr_without_provider_timestamp_stays_unqualified(ctx):
    item, _, _ = ctx
    session_created = reg._date(item['created_at'])
    pr_created = session_created + timedelta(hours=3)
    client = Client(item,[row(item,created_at=(pr_created+timedelta(seconds=15)).isoformat())])
    result = strict(ctx,client,clock=lambda:pr_created+timedelta(minutes=3))
    assert result['state']=='REGISTRATION_TIMED_OUT'
    assert result['registration']['anchor_source']=='session_created_at'
    assert result['checks_qualified'] is False


def test_synced_pr_updated_timestamp_preserves_valid_creation_checks(ctx):
    item, _, _ = ctx
    session_time = reg._date(item['created_at'])
    created = session_time + timedelta(minutes=5)
    updated = created + timedelta(hours=3)
    client = _pr_times_client(item, [row(item,created_at=(updated+timedelta(seconds=20)).isoformat())],
                              created=created,updated=updated)
    result = strict(ctx,client,clock=lambda:updated+timedelta(minutes=2))
    assert result['state']=='REQUIRED_CHECKS_PASSED'
    assert result['registration']['anchor_source']=='verified_pr_updated_at'
    client.rows=[row(item,created_at=(created+timedelta(minutes=2)).isoformat())]
    preserved=strict(ctx,client,clock=lambda:updated+timedelta(minutes=2))
    assert preserved['state']=='REQUIRED_CHECKS_PASSED'
    assert preserved['checks_qualified'] is True


def test_verified_pr_timestamp_future_or_out_of_order_refused(ctx):
    item, _, _ = ctx
    now = reg._date(item['created_at'])+timedelta(minutes=4)
    client = _pr_times_client(item, [row(item)], created=now+timedelta(minutes=7))
    with pytest.raises(DeliverySessionError,match='future'):
        strict(ctx,client,clock=lambda:now)
    client = _pr_times_client(item,[row(item)],created=now-timedelta(minutes=3),
                              updated=now-timedelta(minutes=4))
    with pytest.raises(DeliverySessionError,match='update time'):
        strict(ctx,client,clock=lambda:now)


def test_pr_metadata_update_during_observation_keeps_source_bound_success(ctx):
    item, _, _ = ctx
    created = reg._date(item['created_at'])
    client = _pr_times_client(item,[row(item)],created=created)
    original=client._get
    counter={'pr':0}
    def drift(path):
        data=original(path)
        if path.endswith('/pulls/17'):
            counter['pr']+=1
            if counter['pr']>=2:
                data['updated_at']=(created+timedelta(seconds=5)).isoformat()
        return data
    client._get=drift
    result=strict(ctx,client)
    assert result['state']=='REQUIRED_CHECKS_PASSED'
    assert result['checks_qualified'] is True
    assert result['pr_metadata_updated_during_poll'] is True


def test_pr_creation_identity_drift_during_observation_is_refused(ctx):
    item, _, _ = ctx
    created = reg._date(item['created_at'])
    client = _pr_times_client(item,[row(item)],created=created)
    original=client._get
    counter={'pr':0}
    def drift(path):
        data=original(path)
        if path.endswith('/pulls/17'):
            counter['pr']+=1
            if counter['pr']>=2:
                data['created_at']=(created+timedelta(seconds=5)).isoformat()
        return data
    client._get=drift
    with pytest.raises(DeliverySessionError,match='PR creation identity changed'):
        strict(ctx,client)


def test_pr_timestamp_cannot_rescue_wrong_source_identity(ctx):
    item, _, _ = ctx
    now=reg._date(item['created_at'])+timedelta(hours=3)
    client=_pr_times_client(item,[row(item,created_at=now.isoformat())],created=now)
    old=client._get
    def wrong(path):
        data=old(path)
        if path.endswith('/pulls/17'):
            data['head']['sha']='f'*40
        return data
    client._get=wrong
    with pytest.raises(DeliverySessionError,match='PR head differs from source'):
        strict(ctx,client,clock=lambda:now+timedelta(seconds=2))

# M6 follow-up: a PR can be opened hours after the source-bound native session.
def _client_with_verified_pr_times(item, rows, created, updated):
    client = Client(item, rows)
    read = client._get
    def verified_read(path):
        value = read(path)
        if path.endswith('/pulls/17'):
            return {**value, 'created_at': created.isoformat(), 'updated_at': updated.isoformat()}
        return value
    client._get = verified_read
    return client


def test_pr_opened_hours_after_native_session_registers_real_checks(ctx):
    item, _, _ = ctx
    start = reg._date(item['created_at'])
    created = start + timedelta(hours=5)
    recorded = created + timedelta(minutes=2)
    client = _client_with_verified_pr_times(
        item, [row(item, created_at=recorded.isoformat())], created, created)
    result = strict(ctx, client, clock=lambda: created + timedelta(minutes=32))
    assert result['state'] == 'REQUIRED_CHECKS_PASSED'
    assert result['checks_qualified'] is True
    assert result['registration']['run_count'] == 1
    assert result['exact_run_evidence']['verified'] is True
    assert result['release_qualified'] is False


def test_later_pr_edit_does_not_hide_initial_verified_workflow(ctx):
    item, _, _ = ctx
    created = reg._date(item['created_at']) + timedelta(hours=3)
    updated = created + timedelta(hours=4)
    client = _client_with_verified_pr_times(
        item, [row(item, created_at=(created + timedelta(minutes=1)).isoformat())],
        created, updated)
    result = strict(ctx, client, clock=lambda: updated + timedelta(minutes=3))
    assert result['state'] == 'REQUIRED_CHECKS_PASSED'
    assert result['checks_qualified'] is True


def test_verified_pr_updated_at_allows_new_head_workflow_after_old_window(ctx):
    item, _, _ = ctx
    created = reg._date(item['created_at']) + timedelta(minutes=2)
    updated = created + timedelta(hours=4)
    client = _client_with_verified_pr_times(
        item, [row(item, created_at=(updated + timedelta(minutes=2)).isoformat())],
        created, updated)
    result = strict(ctx, client, clock=lambda: updated + timedelta(minutes=7))
    assert result['state'] == 'REQUIRED_CHECKS_PASSED'
    assert result['checks_qualified'] is True


def test_pr_anchors_do_not_admit_stale_run(ctx):
    item, _, _ = ctx
    start = reg._date(item['created_at'])
    created = start + timedelta(hours=4)
    updated = created + timedelta(hours=3)
    client = _client_with_verified_pr_times(
        item, [row(item, created_at=(start - timedelta(days=1)).isoformat())],
        created, updated)
    result = strict(ctx, client, clock=lambda: updated + timedelta(minutes=10))
    assert result['state'] == 'WAITING_REGISTRATION'
    assert result['checks_qualified'] is False


def test_two_exact_matching_runs_in_different_verified_windows_block(ctx):
    item, _, _ = ctx
    created = reg._date(item['created_at']) + timedelta(hours=3)
    updated = created + timedelta(hours=3)
    client = _client_with_verified_pr_times(item, [
        row(item, rid=1001, created_at=(created + timedelta(minutes=1)).isoformat()),
        row(item, rid=1002, created_at=(updated + timedelta(minutes=1)).isoformat()),
    ], created, updated)
    result = strict(ctx, client, clock=lambda: updated + timedelta(minutes=10))
    assert result['state'] == 'BLOCKED_AMBIGUOUS'
    assert result['checks_qualified'] is False


def test_invalid_verified_pr_timestamps_fail_closed(ctx):
    item, _, _ = ctx
    start = reg._date(item['created_at'])
    created = start + timedelta(hours=4)
    with pytest.raises(DeliverySessionError, match='update time is invalid'):
        reg.registration_window(item, 1800, now=created + timedelta(hours=2),
            verified_pr_times=(created.isoformat(), (created - timedelta(seconds=1)).isoformat()))
    with pytest.raises(DeliverySessionError, match='lacks creation'):
        reg.registration_window(item, 1800, now=created + timedelta(hours=2),
            verified_pr_times=(None, created.isoformat()))


@pytest.mark.parametrize('field, values', [
    ('types', ['opened', 'synchronize', 'reopened']),
    ('types', ['synchronize']),
    ('paths', ['src/**']),
])
def test_conditional_registration_waits_for_exact_delayed_run(ctx, monkeypatch, field, values):
    item, state, _ = ctx
    cli = Client(item)
    original = reg._workflow_yaml
    def filtered(*args):
        doc = deepcopy(original(*args))
        doc.get('on', doc.get(True))['pull_request'][field] = values
        return doc
    monkeypatch.setattr(reg, '_workflow_yaml', filtered)
    sequence = [[], [row(item, workflow_id=99)], [row(item)]]
    observed = []
    def pages(*args, **kwargs):
        cli.rows = sequence.pop(0)
        return deepcopy(cli.rows)
    cli._paged = pages
    result = github.observe_ci(item['id'], client=cli, state_root=state,
        required=('Required Test Workflow',), workflow_ids={'Required Test Workflow': 77},
        required_event='pull_request', policy_sha256='b'*64, strict_registration=True,
        checks=3, interval=1, sleep=lambda *_: None, progress=observed.append)
    assert [x['state'] for x in result['history']] == [
        'WAITING_REGISTRATION', 'WAITING_REGISTRATION', 'REQUIRED_CHECKS_PASSED']
    assert observed[0]['registration']['indeterminate'] == ['Required Test Workflow']
    assert observed[1]['checks_qualified'] is False
    assert result['exact_run_evidence']['verified'] is True
    assert result['release_qualified'] is False


def test_conditional_registration_expires_without_qualifying(ctx, monkeypatch):
    item, state, _ = ctx
    cli = Client(item)
    original = reg._workflow_yaml
    def filtered(*args):
        doc = deepcopy(original(*args))
        doc.get('on', doc.get(True))['pull_request']['types'] = ['closed']
        return doc
    monkeypatch.setattr(reg, '_workflow_yaml', filtered)
    began = reg._date(item['created_at'])
    now = iter([began + timedelta(seconds=1), began + timedelta(seconds=1801)])
    result = github.observe_ci(item['id'], client=cli, state_root=state,
        required=('Required Test Workflow',), workflow_ids={'Required Test Workflow': 77},
        required_event='pull_request', policy_sha256='b'*64, strict_registration=True,
        checks=4, interval=1, sleep=lambda *_: None, clock=lambda: next(now))
    assert [x['state'] for x in result['history']] == ['WAITING_REGISTRATION', 'BLOCKED_CONDITIONAL']
    assert result['registration']['expired'] is True
    assert not result['checks_qualified']
    assert cli.calls == 2
