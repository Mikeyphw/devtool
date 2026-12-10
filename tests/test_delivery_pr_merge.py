"""Native merge lane tests use a real Git checkout/journal, no live remote writes."""
from copy import deepcopy
import io
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from devtool import delivery_pr_merge as lane, delivery_session as journal, delivery_provider as provider
from devtool import ci24_profiles, qualification_workflows
from devtool.delivery_ci_policy import DeliveryCIPolicy, RequiredWorkflow
from devtool.github_actions import GitHubActionsClient

REPO = 'Mikeyphw/devtool'
MERGED = 'f' * 40
SYNTHETIC = 'e' * 40
POLICY = DeliveryCIPolicy(REPO,'main',(RequiredWorkflow('CI',42),),'a'*64)


def git(root, *args):
    return subprocess.check_output(['git','-C',str(root),*args], text=True).strip()


class Fake:
    def __init__(self, binding):
        self.b = binding
        self.calls = []
        self.info = {'id': 99, 'full_name': REPO, 'allow_merge_commit': True,
                     'archived':False, 'disabled':False, 'permissions':{'push':True}}
        repo = {'id':99,'full_name':REPO}
        self.pr = {'id':740,'number':74,'state':'open','merged':False,'draft':False,
                   'mergeable':True,'mergeable_state':'clean','auto_merge':None,
                   'head':{'ref':binding['head'],'sha':binding['head_sha'],'repo':dict(repo)},
                   'base':{'ref':'main','sha':binding['base_sha'],'repo':dict(repo)},
                   'merge_commit_sha':SYNTHETIC}
        self.branch = {'commit':{'sha':binding['base_sha']},'protected':False}
        self.head = binding['head_sha']
        self.rules = []
        self.ruleset = {'id':5,'enforcement':'active','bypass_actors':[],'rules':[]}
        self.commits = {sha:{'sha':sha,'tree':{'sha':binding['source_tree']},
                              'parents':[{'sha':binding['base_sha']},{'sha':binding['head_sha']}]}
                        for sha in (SYNTHETIC,MERGED)}
        self._token = 'fixture'
        self.writes = 0
        self.push_runs = []
        self.required_run = {'id':10,'workflow_id':42,'run_attempt':1,'event':'pull_request',
                             'head_sha':binding['head_sha'],'head_branch':binding['head'],'name':'CI',
                             'repository':dict(repo),'head_repository':dict(repo),
                             'status':'completed','conclusion':'success',
                             'pull_requests':[{'number':74,'head':{'sha':binding['head_sha']}}]}
        self.ci24_run = {'id':11,'workflow_id':43,'run_attempt':1,'event':'pull_request','head_sha':binding['head_sha'],
                         'head_branch':binding['head'],'repository':dict(repo),'head_repository':dict(repo),
                         'status':'completed','conclusion':'success',
                         'pull_requests':[{'number':74,'head':{'sha':binding['head_sha'],'ref':binding['head']},
                                           'base':{'ref':binding['base'],'sha':binding['base_sha']}}]}
    def _get(self, path):
        self.calls.append(path)
        if path == '/repos/'+REPO: return deepcopy(self.info)
        if path.endswith('/pulls/74'): return deepcopy(self.pr)
        if path.endswith('/branches/main'): return deepcopy(self.branch)
        if path.endswith('/branches/feature%2Fmerge'): return {'commit':{'sha':self.head}}
        if '/git/commits/' in path: return deepcopy(self.commits[path.rsplit('/',1)[-1]])
        if path.endswith('/rulesets/5'): return deepcopy(self.ruleset)
        raise AssertionError(path)
    def finish(self):
        self.pr.update(state='closed',merged=True,merge_commit_sha=MERGED)
        self.branch['commit']['sha'] = MERGED
    def exact_workflow_runs(self, slug, wid, source, branch, *, event):
        if (slug,wid,source,branch,event)==(REPO,43,self.b['head_sha'],self.b['head'],'pull_request'):
            return deepcopy([self.ci24_run])
        if (slug,wid,source,branch,event)==(REPO,42,self.b['head_sha'],self.b['head'],'pull_request'):
            return deepcopy([self.required_run])
        assert (slug,wid,source,branch,event) == (REPO,42,MERGED,'main','push')
        return deepcopy(self.push_runs)
    def get_run(self, slug, rid):
        if (slug,rid) == (REPO,11): return deepcopy(self.ci24_run)
        assert (slug,rid) == (REPO,10)
        return deepcopy(self.push_runs[0] if self.pr['merged'] and self.push_runs else self.required_run)
    def run_attempt_jobs(self, slug, rid, attempt):
        assert (slug,rid,attempt) == (REPO,10,1)
        return [{'id':21,'run_id':rid,'run_attempt':attempt,'status':'completed','conclusion':'success'}]


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    root=tmp_path/'repo'; root.mkdir(); state=tmp_path/'state'
    git(root,'init','-b','main'); git(root,'config','user.name','Fixture'); git(root,'config','user.email','fixture@example.invalid')
    (root/'source').write_text('one')
    (root/'config').mkdir()
    (root/'config/delivery-required-ci.json').write_text(json.dumps({
        'schema_version':1,'repository':REPO,'base_branch':'main','event':'pull_request',
        'release_qualification':'separate','required_workflows':[{'name':'CI','workflow_id':42}]}))
    git(root,'add','.'); git(root,'commit','-m','base')
    base=git(root,'rev-parse','HEAD'); git(root,'switch','-c','feature/merge'); git(root,'remote','add','origin','https://github.com/'+REPO+'.git')
    (root/'source').write_text('two'); git(root,'commit','-am','feature')
    row=journal.start(root,base_sha=base,state_root=state); sid=row['id']; head=row['head_sha']
    key=f"{REPO}:refs/heads/feature/merge:{head}"
    journal.record_intent(sid,'push',key,approved=True,state_root=state)
    journal.confirm_intent(sid,'push',key,{'head_sha':head},state_root=state)
    pr={'number':74,'head':row['head'],'base':'main','head_sha':head,'base_sha':base,
        'head_repository':REPO,'base_repository':REPO,'url':f'https://github.com/{REPO}/pull/74'}
    journal.record_pr_observation(sid,pr,state_root=state)
    binding,_=lane._binding(sid,root,state)
    fake=Fake(binding)
    monkeypatch.setattr(lane,'request_json',lambda c,m,p: deepcopy(c.rules))
    monkeypatch.setattr(lane,'load_policy',lambda *a,**k:POLICY)
    monkeypatch.setattr(ci24_profiles,'select',lambda *a:SimpleNamespace(id='reviewed-fixture'))
    monkeypatch.setattr(ci24_profiles,'bind',lambda *a:None)
    # Native CI and CI24 verifiers are exercised separately by their own
    # suites. This seam verifies the merge lane's exact receipt requirements.
    def ci(sid,**kw):
        assert kw['required_event']=='pull_request' and kw['strict_registration'] is True
        assert kw['workflow_ids']==POLICY.workflow_ids and kw['policy_sha256']==POLICY.sha256
        kw['policy_guard']()
        return {'state':'REQUIRED_CHECKS_PASSED','checks_qualified':True,'source_sha':head,
                'policy_sha256':POLICY.sha256,'required':['CI'],'release_qualified':False,
                'registration':{'event':'pull_request','run_count':1,'started_at':'start','deadline_at':'end'},
                'branch_rules':{'protection_checked':True,'ruleset_checked':True,'required_status_contexts_verified':True,'release_qualified':False},
                'runs':[{'name':'CI','workflow_id':42,'id':10,'attempt':1,'status':'completed','conclusion':'success','head_sha':head,'event':'pull_request'}],
                'exact_run_evidence':{'verified':True,'release_qualified':False,'evidence_scope':'per-run-GET-and-exact-attempt-jobs',
                    'runs':[{'name':'CI','run_id':10,'attempt':1,'workflow_id':42,'source_bound':True,'source_sha':head,'jobs_scope':'exact-run-attempt','jobs_success':1}]}}
    def ci24(r,**kw):
        assert r==root and kw=={'approved':False,'pr_number':74,'checks':1,'interval':1,'auth':'auto'}
        return {'state':'PASS_CI24_VERIFIED','ci_verified':True,'qualification_scope':'exact-source',
                'qualification_complete':True,'tested_source_sha':head,'source_sha':head,'source_tree':binding['source_tree'],
                'repository':REPO,'event':'pull_request','pr_number':74,'run_id':11,'workflow_id':43,
                'verification':{'status':'PASS_CI24_VERIFIED','complete':True,'run_id':11,'run_attempt':1},
                'last_observation':{'status':'VERIFIED','run_id':11}}
    monkeypatch.setattr(lane,'observe_ci',ci); monkeypatch.setattr(qualification_workflows,'ci24_track',ci24)
    def write(c,slug,number,expected):
        assert (slug,number,expected)==(REPO,74,head)
        c.writes+=1
        assert journal.status(sid,state_root=state)['pr_merge_intent']['state']=='unresolved'
        c.finish()
        return {'merged':True,'sha':MERGED}
    monkeypatch.setattr(provider,'merge_pr_once',write)
    def run(op, **kwargs): return lane.run(op,sid,root,state_root=state,client=fake,**kwargs)
    return SimpleNamespace(root=root,sid=sid,state=state,client=fake,run=run,pr=pr)


def plan(f): return f.run('merge-plan')['plan_sha256']

def approved(f, digest): return f.run('merge',approved=True,expected_plan=digest,acknowledge_base_race=True)


def test_plan_and_exact_one_shot_merge(fixture):
    f=fixture; path=f.state/(f.sid+'.json'); before=path.read_bytes()
    digest=plan(f)
    assert path.read_bytes()==before and f.client.writes==0
    result=approved(f,digest)
    assert result['state']=='MERGED_VERIFIED' and result['remote_mutation_requested'] is True
    assert journal.status(f.sid,state_root=f.state)['pr_merge_intent']['state']=='confirmed'
    assert f.run('merge-status')['state']=='MERGED_VERIFIED'
    assert approved(f,digest)['remote_mutation_requested'] is False and f.client.writes==1
    assert f.run('postmerge')['state']=='POSTMERGE_PUSH_PENDING'


@pytest.mark.parametrize('approval,ack,exact',[(False,True,True),(True,False,True),(True,True,False)])
def test_separate_approval_and_exact_plan(fixture,approval,ack,exact):
    f=fixture; digest=plan(f)
    with pytest.raises(journal.DeliverySessionError,match='Separate merge approval'):
        f.run('merge',approved=approval,acknowledge_base_race=ack,expected_plan=digest if exact else '0'*64)
    assert f.client.writes==0 and 'pr_merge_intent' not in journal.status(f.sid,state_root=f.state)


@pytest.mark.parametrize('kind',['draft','closed','mergeability','base','head','repo','tree','parents','queue','permission','classic','bypass'])
def test_guard_refuses_unsafe_or_unknown_provider(fixture,kind):
    f=fixture; c=f.client
    if kind=='draft': c.pr['draft']=True
    if kind=='closed': c.pr['state']='closed'
    if kind=='mergeability': c.pr['mergeable_state']='blocked'
    if kind=='base': c.branch['commit']['sha']='0'*40
    if kind=='head': c.head='0'*40
    if kind=='repo': c.pr['head']['repo']['id']=100
    if kind=='tree': c.commits[SYNTHETIC]['tree']['sha']='0'*40
    if kind=='parents': c.commits[SYNTHETIC]['parents'].reverse()
    if kind=='permission': c.info['permissions']['push']=False
    if kind in ('classic','queue','bypass'):
        c.branch['protected']=True
        c.branch['protection']={'enabled':kind=='classic','required_status_checks':{'enforcement_level':'off','contexts':[],'checks':[]}}
        c.rules=[{'type':'merge_queue' if kind=='queue' else 'required_status_checks','ruleset_id':5,'parameters':{}}]
        c.ruleset['rules']=deepcopy(c.rules)
        if kind=='bypass':c.ruleset['bypass_actors']=[{'actor_id':1}]
    with pytest.raises(journal.DeliverySessionError): plan(f)
    assert c.writes==0


@pytest.mark.parametrize('gate',['required','ci24','tree-reuse','source','base-race','attempt-drift','tree-mismatch','verification'])
def test_unqualified_or_drifted_never_journals_write(fixture,monkeypatch,gate):
    f=fixture; digest=plan(f)
    if gate=='required': monkeypatch.setattr(lane,'observe_ci',lambda *a,**k:{'state':'CHECKS_RUNNING'})
    elif gate == 'attempt-drift': f.client.ci24_run['run_attempt']=2
    elif gate in ('ci24','tree-reuse','source','tree-mismatch','verification'):
        orig=qualification_workflows.ci24_track
        def invalid(*a,**k):
            row=orig(*a,**k)
            if gate=='ci24':row['qualification_complete']=False
            elif gate=='tree-reuse':row['qualification_scope']='tree-equivalent'
            elif gate=='tree-mismatch':row['source_tree']='0'*40
            elif gate=='verification':row['verification']['complete']=False
            else:row['tested_source_sha']='0'*40
            return row
        monkeypatch.setattr(qualification_workflows,'ci24_track',invalid)
    else:
        orig=qualification_workflows.ci24_track
        def drift(*a,**k):
            row=orig(*a,**k);f.client.branch['commit']['sha']='0'*40;return row
        monkeypatch.setattr(qualification_workflows,'ci24_track',drift)
    with pytest.raises((journal.DeliverySessionError,ValueError)): approved(f,digest)
    assert f.client.writes==0 and 'pr_merge_intent' not in journal.status(f.sid,state_root=f.state)


def test_lost_response_reconciliation_not_replay(fixture,monkeypatch):
    f=fixture; digest=plan(f)
    def uncertain(c,*args):
        c.writes+=1
        raise journal.DeliverySessionError('outcome uncertain')
    monkeypatch.setattr(provider,'merge_pr_once',uncertain)
    with pytest.raises(journal.DeliverySessionError,match='uncertain'): approved(f,digest)
    assert not journal.status(f.sid,state_root=f.state)['resumable']
    assert approved(f,digest)['state']=='MERGE_RECONCILIATION_REQUIRED'
    assert f.client.writes==1
    f.client.finish()
    assert f.run('merge-status')['state']=='MERGED_VERIFIED'
    assert not journal.status(f.sid,state_root=f.state)['resumable']
    assert approved(f,digest)['state']=='MERGED_VERIFIED'
    assert journal.status(f.sid,state_root=f.state)['resumable'] and f.client.writes==1


def test_postmerge_push_exact_attempt_and_separate_policy(fixture):
    f=fixture; approved(f,plan(f))
    f.client.push_runs=[{'id':10,'run_attempt':1,'name':'CI','workflow_id':42,'event':'push',
                        'head_sha':MERGED,'head_branch':'main','status':'completed','conclusion':'success',
                        'repository':{'full_name':REPO},'head_repository':{'full_name':REPO}}]
    result=f.run('postmerge')
    assert result['state']=='POSTMERGE_PUSH_OBSERVED' and result['push_workflows_verified'] is True
    assert result['postmerge_policy_qualified'] is False and result['release_qualified'] is False
    f.client.push_runs[0]['head_sha']='0'*40
    assert f.run('postmerge')['state']=='POSTMERGE_PUSH_PENDING'


def test_transport_put_once_no_retry_and_general_put_refused():
    class Opener:
        def __init__(self): self.requests=[]
        def open(self, req, timeout):
            self.requests.append((req.get_method(),req.full_url,req.data))
            raise HTTPError(req.full_url,503,'fixture-private',{},io.BytesIO(b'fixture-private'))
    opener=Opener(); client=GitHubActionsClient('fixture',opener=opener)
    with pytest.raises(journal.DeliverySessionError,match='outcome uncertain') as exc:
        provider.merge_pr_once(client,REPO,74,'a'*40)
    assert 'fixture-private' not in str(exc.value) and len(opener.requests)==1
    method,url,raw=opener.requests[0]
    assert method=='PUT' and url==f'https://api.github.com/repos/{REPO}/pulls/74/merge'
    assert json.loads(raw)=={'sha':'a'*40,'merge_method':'merge'}
    with pytest.raises(journal.DeliverySessionError): provider.request_json(client,'PUT',f'/repos/{REPO}/pulls/74/merge',{})
    assert len(opener.requests)==1


def test_parser_registry_separate_permission():
    from devtool.cli import build_parser
    from devtool.core_registry import _assert_schema_identity_binding
    _assert_schema_identity_binding()
    parser=build_parser()
    for op in ('merge-plan','merge-status','postmerge'):
        assert parser.parse_args(['delivery','session',op,'--id','a'*32]).delivery_session_command==op
    args=parser.parse_args(['delivery','session','merge','--id','a'*32,'--expected-plan','b'*64])
    assert args.approve_merge is False and args.acknowledge_base_race is False
    global_yes = parser.parse_args(['delivery','session','merge','--id','a'*32,'--expected-plan','b'*64,'--yes'])
    assert global_yes.approve_merge is False and global_yes.acknowledge_base_race is False


def test_legacy_ci24_receipt_without_tree_is_exact_commit_bound(fixture, monkeypatch):
    orig = qualification_workflows.ci24_track
    def legacy(*args, **kwargs):
        row = orig(*args, **kwargs)
        row['source_tree'] = None
        return row
    monkeypatch.setattr(qualification_workflows, 'ci24_track', legacy)
    assert approved(fixture, plan(fixture))['state'] == 'MERGED_VERIFIED'


def test_hosted_refusal_uses_fresh_real_delivery_journal(fixture, monkeypatch):
    from devtool import launcher_v4_native as native
    f = fixture
    monkeypatch.setattr(native, 'bound_session', lambda *a: journal.status(f.sid,state_root=f.state))
    policy = {'policy_sha256': POLICY.sha256, 'required_workflows':[{'name':'CI','workflow_id':42}]}
    def refused(*args, **kwargs):
        journal.record_ci_observation(f.sid, {'state':'CHECKS_RUNNING','checks_qualified':False,
            'source_sha':f.pr['head_sha'],'policy_sha256':POLICY.sha256,'required':['CI'],'runs':[]},
            state_root=f.state)
        raise native.v3.NativeCommandRefused('fixture private transport message',2)
    monkeypatch.setattr(native.v3, 'observe_delivery_ci', refused)
    with pytest.raises(native.v3.NativeCommandRefused) as caught:
        native._observe_required_ci(f.root,f.root,f.sid,policy,SimpleNamespace(checks=1,interval=1,ci24=True))
    assert caught.value.returncode == 2
    receipt = caught.value.hosted_observation
    assert receipt['session']['id'] == f.sid
    assert receipt['observation']['ci']['state'] == 'CHECKS_RUNNING'
    assert receipt['observation']['checks_qualified'] is False
    assert 'private transport' not in json.dumps(receipt)


def _nodes(result):
    ref = result['execution_ref']
    assert ref['status'] == 'OBSERVED', ref
    return {x['name']: x for x in ref['view']['nodes']}


def test_native_merge_continuation_graph_exact_intent_and_no_replay(fixture, monkeypatch, tmp_path):
    f = fixture
    projection = tmp_path/'projections'
    monkeypatch.setenv('DEVTOOL_EXECUTION_PROJECTION_DIR', str(projection))
    monkeypatch.setenv('DEVTOOL_EXECUTION_HISTORY_DIR', str(tmp_path/'history'))
    monkeypatch.setenv('DEVTOOL_XDG_DIR', str(tmp_path/'devtool-state'))
    before = (f.state/(f.sid+'.json')).read_bytes()
    p = f.run('merge-plan', durable=True)
    nodes = _nodes(p)
    assert nodes['merge-plan']['status'] == 'succeeded' and nodes['merge-write']['status'] == 'not-selected'
    assert not projection.exists() and (f.state/(f.sid+'.json')).read_bytes() == before
    assert p['lifecycle_plan']['permissions']['merge'] is False
    assert all(not row['metadata']['scheduler_eligible'] for row in p['lifecycle_plan']['graph']['nodes'])
    result = f.run('merge', approved=True, expected_plan=p['plan_sha256'], acknowledge_base_race=True, durable=True)
    nodes = _nodes(result)
    receipt = journal.status(f.sid, state_root=f.state)['pr_merge_intent']
    for name in ('session','provider','merge-plan','merge-approval','required-ci','ci24','final-ci',
                 'merge-intent','merge-write','merge-readback','merge-confirm','reconcile'):
        assert nodes[name]['status'] == 'succeeded', (name,nodes[name])
    assert nodes['merge-intent']['receipt']['merge_intent_id'] == receipt['id']
    assert nodes['merge-confirm']['receipt']['merge_intent_id'] == receipt['id']
    assert nodes['merge-confirm']['receipt']['commit'] == MERGED
    assert nodes['ci24']['receipt']['run_attempt'] == 1
    assert nodes['final-ci']['receipt']['provider_runs'][0]['run_id'] == 10
    assert result['lifecycle_plan']['permissions']['remote_delivery'] is False
    assert result['execution_ref']['journal']['sha256']
    from devtool.core.execution_recovery import recover_event_bus
    from devtool.native_lifecycle_events import presentation_snapshot
    ref = result['execution_ref']
    replay, report = recover_event_bus(Path(ref['journal']['directory']), run_id=ref['run_id'])
    assert not report.skipped_lines and not report.unknown_events
    assert presentation_snapshot(replay.execution_store.snapshot(ref['run_id'])) == ref['view']
    again = approved(f, p['plan_sha256'])
    n = _nodes(again)
    assert f.client.writes == 1 and again['remote_mutation_requested'] is False
    assert n['merge-write']['status'] != 'succeeded' and n['merge-confirm']['status'] == 'succeeded'
    assert again['execution_ref']['run_id'] != result['execution_ref']['run_id']
    assert again['lifecycle_plan']['graph']['nodes'][0]['key'] == p['lifecycle_plan']['graph']['nodes'][0]['key']


def test_native_merge_graph_refusal_and_uncertain_readback(fixture, monkeypatch):
    f = fixture
    digest = plan(f)
    with pytest.raises(journal.DeliverySessionError) as denied:
        f.run('merge', expected_plan=digest)
    nodes = {x['name']:x for x in denied.value.execution_ref['view']['nodes']}
    assert nodes['merge-approval']['status'] == 'blocked' and nodes['merge-intent']['status'] != 'succeeded'
    def uncertain(client, *args):
        client.writes += 1
        raise journal.DeliverySessionError('outcome uncertain')
    monkeypatch.setattr(provider, 'merge_pr_once', uncertain)
    with pytest.raises(journal.DeliverySessionError) as failed:
        approved(f, digest)
    nodes = {x['name']:x for x in failed.value.execution_ref['view']['nodes']}
    assert nodes['merge-intent']['status'] == 'succeeded' and nodes['merge-write']['status'] == 'blocked'
    assert nodes['merge-confirm']['status'] != 'succeeded'
    waiting = approved(f, digest)
    assert waiting['state'] == 'MERGE_RECONCILIATION_REQUIRED' and waiting['execution_ref']['view']['status'] == 'blocked'
    f.client.finish()
    before = (f.state/(f.sid+'.json')).read_bytes()
    status = f.run('merge-status')
    assert _nodes(status)['merge-readback']['status'] == 'succeeded'
    assert (f.state/(f.sid+'.json')).read_bytes() == before
    recovered = approved(f, digest)
    assert _nodes(recovered)['merge-confirm']['status'] == 'succeeded'
    assert recovered['remote_mutation_requested'] is False and f.client.writes == 1


@pytest.mark.parametrize('target,mutation',[('required','attempt'),('required','duplicate'),('ci24','attempt'),('ci24','duplicate')])
def test_final_attempt_inventory_drift_refuses_before_intent(fixture, monkeypatch, target, mutation):
    f = fixture; digest = plan(f)
    original = f.client.exact_workflow_runs
    def drift(*args, **kw):
        rows = original(*args, **kw)
        if kw.get('event') == 'pull_request' and args[1] == (42 if target=='required' else 43):
            if mutation == 'duplicate': rows += [{**rows[0], 'id':88}]
            else: rows[0]['run_attempt'] = 2
        return rows
    monkeypatch.setattr(f.client,'exact_workflow_runs',drift)
    with pytest.raises(journal.DeliverySessionError, match='inventory changed'): approved(f,digest)
    assert f.client.writes == 0 and 'pr_merge_intent' not in journal.status(f.sid,state_root=f.state)


def test_external_merge_does_not_invent_native_write(fixture):
    f=fixture; f.client.finish(); result=f.run('merge-status')
    assert result['state']=='MERGED_VERIFIED' and not result['remote_mutation_requested']
    assert _nodes(result)['merge-readback']['status']=='succeeded'
    assert _nodes(result)['merge-write']['status']=='not-selected'
    assert 'pr_merge_intent' not in journal.status(f.sid,state_root=f.state)


@pytest.mark.parametrize('fault',[None,'missing','skipped','repo','rerun','trigger','duplicate-key','excluded'])
def test_separate_committed_push_policy(fixture,monkeypatch,tmp_path,fault):
    # The production policy parser reads committed Git objects. Here use a
    # second real feature source with a push workflow and an excluded PR workflow.
    from devtool.delivery_postmerge_policy import POLICY_PATH
    f=fixture
    approved(f,plan(f))
    # Use a fresh local policy fixture without changing the existing session.
    root=tmp_path/'push-policy';root.mkdir();git(root,'init','-b','main')
    git(root,'config','user.name','Fixture');git(root,'config','user.email','fixture@example.invalid')
    wf=root/'.github/workflows';wf.mkdir(parents=True)
    (wf/'ci.yml').write_text('name: CI\non:\n  push:\n    branches: [main]\n  pull_request:\n    branches: [main]\njobs: {}\n')
    (wf/'other.yml').write_text('name: Other\non:\n  pull_request:\n    branches: [main]\njobs: {}\n')
    if fault=='trigger': (wf/'ci.yml').write_text('name: CI\non:\n  push:\n    paths: [src/**]\njobs: {}\n')
    if fault=='duplicate-key': (wf/'ci.yml').write_text('name: CI\non:\n  push:\n    branches: [main]\n    branches: [main]\njobs: {}\n')
    if fault=='excluded': (wf/'other.yml').write_text('name: Other\non:\n  push:\n    branches: [main]\njobs: {}\n')
    policy={'schema_version':1,'repository':REPO,'base_branch':'main','event':'push','release_qualification':'separate',
            'required_workflows':[{'name':'CI','workflow_id':42}], 'excluded_pr_workflows':[{'name':'Other','workflow_id':44}]}
    (root/'config').mkdir();(root/POLICY_PATH).write_text(json.dumps(policy))
    git(root,'add','.');git(root,'commit','-m','policy')
    local_head=git(root,'rev-parse','HEAD'); tree=git(root,'rev-parse','HEAD^{tree}')
    full=DeliveryCIPolicy(REPO,'main',(RequiredWorkflow('CI',42),RequiredWorkflow('Other',44)),'b'*64)
    monkeypatch.setattr(lane,'load_policy',lambda *a,**k:full)
    monkeypatch.setattr(f.client,'workflow',lambda slug,wid:{'id':int(wid),'name':'CI' if wid=='42' else 'Other',
                         'path':'.github/workflows/'+('ci.yml' if wid=='42' else 'other.yml'),'state':'active'},raising=False)
    f.client.push_runs=[{'id':10,'run_attempt':1,'name':'CI','workflow_id':42,'event':'push','head_sha':MERGED,
                         'head_branch':'main','status':'completed','conclusion':'success',
                         'repository':{'full_name':REPO,'id':99},'head_repository':{'full_name':REPO,'id':99}}]
    if fault=='missing':f.client.push_runs=[]
    if fault=='repo':f.client.push_runs[0]['repository']['id']=100
    if fault=='skipped':monkeypatch.setattr(f.client,'run_attempt_jobs',lambda *a:[
        {'id':21,'run_id':10,'run_attempt':1,'status':'completed','conclusion':'success'},
        {'id':22,'run_id':10,'run_attempt':1,'status':'completed','conclusion':'skipped'}])
    if fault=='rerun':
        original=f.client.exact_workflow_runs; count=0
        def newer(*a,**kw):
            nonlocal count
            count+=1; rows=original(*a,**kw)
            if count>1:rows[0]['run_attempt']=2
            return rows
        monkeypatch.setattr(f.client,'exact_workflow_runs',newer)
    # This independent policy fixture has no original session's base object.
    binding={**f.client.b,'base_sha':local_head,'head_sha':local_head,'source_tree':tree}
    proof={'merge_commit':MERGED,'repository_id':99}
    if fault in ('trigger','duplicate-key','excluded'):
        with pytest.raises(journal.DeliverySessionError):lane._postmerge(f.client,binding,proof,root)
    else:
        result=lane._postmerge(f.client,binding,proof,root)
        assert result['postmerge_policy_qualified'] is (fault is None),result
        assert result['postmerge_policy']['required']=={'CI':42}
        assert result['postmerge_policy']['excluded_pr_workflows']=={'Other':44}
    assert f.client.writes==1


def test_canonical_merge_cli_json_uses_native_session_and_graph(fixture, monkeypatch, tmp_path, capsys):
    from devtool.cli import build_parser
    from devtool.delivery_cli import run_delivery_command
    f = fixture
    # Locate the same native receipt through normal XDG state discovery.
    import shutil
    state = tmp_path/'canonical-state'; dest=state/'delivery'/'sessions'
    dest.parent.mkdir(parents=True); shutil.move(str(f.state), str(dest))
    # The fixture's write callback inspects its original explicit state path.
    # The actual CLI and provider still operate on the same exact journal.
    def write(client, slug, number, expected):
        assert (slug,number,expected)==(REPO,74,f.pr['head_sha'])
        assert journal.status(f.sid,state_root=dest)['pr_merge_intent']['state']=='unresolved'
        client.writes+=1;client.finish();return {'merged':True,'sha':MERGED}
    monkeypatch.setattr(provider,'merge_pr_once',write)
    monkeypatch.setattr(lane,'_client',lambda auth:f.client)
    monkeypatch.setenv('DEVTOOL_XDG_DIR',str(state))
    parser=build_parser()
    def cli(operation,*flags):
        args=parser.parse_args(['--repo',str(f.root),'delivery','session',operation,'--id',f.sid,'--json',*flags])
        rc=run_delivery_command(args); output=capsys.readouterr()
        return rc,json.loads(output.out) if output.out else None
    rc,p=cli('merge-plan'); assert rc==0 and p['lifecycle_plan']['permissions']['merge'] is False
    rc,payload=cli('merge','--expected-plan',p['plan_sha256']);assert rc==2 and payload is None and f.client.writes==0
    rc,result=cli('merge','--expected-plan',p['plan_sha256'],'--approve-merge','--acknowledge-base-race')
    assert rc==0 and _nodes(result)['merge-confirm']['status']=='succeeded' and f.client.writes==1
    rc,status=cli('merge-status'); assert rc==0 and not status['remote_mutation_requested']
    rc,post=cli('postmerge');assert rc==2 and post['postmerge_policy_qualified'] is False


def test_postmerge_continuation_qualified_read_only(fixture, monkeypatch):
    f = fixture
    root = f.root
    base = f.pr['base_sha']
    wf = root/'.github/workflows'; wf.mkdir(parents=True)
    (wf/'ci.yml').write_text('name: CI\non:\n  push:\n    branches: [main]\n  pull_request:\n    branches: [main]\njobs: {}\n')
    (wf/'other.yml').write_text('name: Other\non:\n  pull_request:\n    branches: [main]\njobs: {}\n')
    (root/'config').mkdir(exist_ok=True)
    (root/'config/delivery-postmerge-ci.json').write_text(json.dumps({
        'schema_version':1,'repository':REPO,'base_branch':'main','event':'push','release_qualification':'separate',
        'required_workflows':[{'name':'CI','workflow_id':42}],
        'excluded_pr_workflows':[{'name':'Other','workflow_id':44}]}))
    git(root,'add','.'); git(root,'commit','-m','Separate push policy')
    state = root.parent/'postmerge-state'
    row = journal.start(root,base_sha=base,state_root=state)
    sid,head = row['id'],row['head_sha']
    key = f'{REPO}:refs/heads/feature/merge:{head}'
    journal.record_intent(sid,'push',key,approved=True,state_root=state)
    journal.confirm_intent(sid,'push',key,{'head_sha':head},state_root=state)
    journal.record_pr_observation(sid,{**f.pr,'head_sha':head},state_root=state)
    binding,_ = lane._binding(sid,root,state)
    client = Fake(binding); client.finish()
    full = DeliveryCIPolicy(REPO,'main',(RequiredWorkflow('CI',42),RequiredWorkflow('Other',44)),'b'*64)
    monkeypatch.setattr(lane,'load_policy',lambda *a,**k:full)
    monkeypatch.setattr(client,'workflow',lambda slug,wid:{'id':int(wid),'name':'CI' if wid=='42' else 'Other',
                         'path':'.github/workflows/'+('ci.yml' if wid=='42' else 'other.yml'),'state':'active'},raising=False)
    client.push_runs=[{'id':10,'run_attempt':1,'name':'CI','workflow_id':42,'event':'push','head_sha':MERGED,
                         'head_branch':'main','status':'completed','conclusion':'success',
                         'repository':{'full_name':REPO,'id':99},'head_repository':{'full_name':REPO,'id':99}}]
    original = (state/(sid+'.json')).read_bytes()
    result = lane.run('postmerge',sid,root,state_root=state,client=client,durable=True)
    assert result['postmerge_policy_qualified'] is True
    assert _nodes(result)['postmerge']['status']=='succeeded'
    assert _nodes(result)['merge-write']['status']=='not-selected'
    assert result['release_qualified'] is False and client.writes==0
    assert (state/(sid+'.json')).read_bytes()==original


@pytest.mark.parametrize('width,height',[(28,12),(80,24)])
def test_merge_continuation_real_pty_single_owner(tmp_path,width,height):
    import os
    import sys
    import pexpect
    from io import StringIO
    root = Path(__file__).resolve().parents[1]
    script = r'''
import sys,termios,signal
from pathlib import Path
from pytest import MonkeyPatch
from test_delivery_pr_merge import fixture,provider,plan,_nodes
from devtool.native_lifecycle_events import active_observation
from devtool.live_controller import ForegroundLiveController
fd=sys.stdin.fileno(); before=termios.tcgetattr(fd)
handlers={k:signal.getsignal(k) for k in (signal.SIGINT,signal.SIGTERM,signal.SIGHUP)}
with MonkeyPatch.context() as mp:
    f=fixture.__wrapped__(Path(sys.argv[1]),mp)
    digest=plan(f)
    original=provider.merge_pr_once
    def checked(*args):
        view=active_observation().presentation
        assert view is not None and view.live_active and ForegroundLiveController._active is view
        return original(*args)
    mp.setattr(provider,'merge_pr_once',checked)
    result=f.run('merge',approved=True,expected_plan=digest,acknowledge_base_race=True,display=True)
    assert _nodes(result)['merge-confirm']['status']=='succeeded' and f.client.writes==1
assert ForegroundLiveController._active is None
assert termios.tcgetattr(fd)==before and all(signal.getsignal(k)==v for k,v in handlers.items())
print('NLS03-RESTORED',flush=True)
'''
    env = {**os.environ,'TERM':'xterm-256color','HOME':str(tmp_path),
           'PYTHONPATH':os.pathsep.join((str(root),str(root/'tests'),os.environ.get('PYTHONPATH','')))}
    for key in ('CI','NO_COLOR','CLICOLOR','COLUMNS','LINES','DEVTOOL_EXECUTION_PRESENTATION','DEVTOOL_JOB_UI'):
        env.pop(key,None)
    child=pexpect.spawn(sys.executable,['-B','-c',script,str(tmp_path)],env=env,
                       encoding='utf-8',timeout=25,dimensions=(height,width))
    log=StringIO();child.logfile_read=log
    try:
        child.expect('NLS03-RESTORED');child.expect(pexpect.EOF);child.close()
        output=log.getvalue()
        assert child.exitstatus==0,output[-6000:]
        assert '\x1b[' in output and '\x1b[?1049h' not in output
        assert 'M6_PRESENTATION_WARNING' not in output and 'Traceback' not in output
    finally:
        if child.isalive(): child.close(force=True)


@pytest.mark.parametrize('fault',['changed','deleted','symlink'])
def test_nls07_candidate_cannot_replace_target_policy(fixture, fault):
    f = fixture
    path = f.root/'config/delivery-required-ci.json'
    if fault == 'changed':
        path.write_text(path.read_text().replace('42','43'))
    elif fault == 'deleted':
        path.unlink()
    else:
        path.unlink(); path.symlink_to('../source')
    git(f.root,'add','-A'); git(f.root,'commit','-m','candidate policy drift')
    binding = {**f.client.b,'head_sha':git(f.root,'rev-parse','HEAD')}
    with pytest.raises(journal.DeliverySessionError,match='policy'):
        lane._reviewed_merge_policy(f.root,binding)
    assert f.client.writes == 0


@pytest.mark.parametrize('target,source,fault',[
    ('required','inventory','wrong-pr'),('required','inventory','wrong-name'),
    ('required','get','wrong-pr'),('ci24','inventory','wrong-pr'),
    ('ci24','get','wrong-pr'),('ci24','get','empty'),('ci24','inventory','wrong-base'),
    ('ci24','get','foreign-repo'),('ci24','inventory','ambiguous'),
    ('ci24','get','wrong-id'),
])
def test_nls07_final_pr_association_drift(fixture,monkeypatch,target,source,fault):
    f=fixture; digest=plan(f); wid=42 if target=='required' else 43
    def alter(row):
        if row['workflow_id'] != wid: return row
        if fault=='wrong-name': row['name']='Other'
        elif fault=='empty': row['pull_requests']=[]
        elif fault=='wrong-pr': row['pull_requests'][0]['number']=75
        elif fault=='wrong-id': row['pull_requests'][0]['id']=741
        elif fault=='wrong-base': row['pull_requests'][0]['base']['ref']='other'
        elif fault=='foreign-repo': row['pull_requests'][0]['head']['repo']={'id':100}
        elif fault=='ambiguous': row['pull_requests'].append(deepcopy(row['pull_requests'][0]))
        return row
    if source=='get':
        original=f.client.get_run
        monkeypatch.setattr(f.client,'get_run',lambda *a:alter(original(*a)))
    else:
        original=f.client.exact_workflow_runs
        monkeypatch.setattr(f.client,'exact_workflow_runs',lambda *a,**k:[alter(row) for row in original(*a,**k)])
    with pytest.raises(journal.DeliverySessionError,match='changed before merge'):
        approved(f,digest)
    assert f.client.writes==0 and 'pr_merge_intent' not in journal.status(f.sid,state_root=f.state)


@pytest.mark.parametrize('op',['merge-status','postmerge','merge'])
def test_nls07_confirmed_merge_proof_cannot_be_replaced(fixture,op):
    f=fixture; digest=plan(f); approved(f,digest)
    before=(f.state/(f.sid+'.json')).read_bytes()
    other='d'*40
    f.client.commits[other]={**deepcopy(f.client.commits[MERGED]),'sha':other}
    f.client.pr['merge_commit_sha']=other; f.client.branch['commit']['sha']=other
    with pytest.raises(journal.DeliverySessionError,match='conflicts with confirmed native receipt'):
        f.run(op,approved=op=='merge',expected_plan=digest if op=='merge' else None,acknowledge_base_race=op=='merge')
    assert f.client.writes==1 and (f.state/(f.sid+'.json')).read_bytes()==before


def test_nls07_provider_identity_changed_during_merge_readback(fixture,monkeypatch):
    f=fixture; f.client.finish(); before=(f.state/(f.sid+'.json')).read_bytes()
    original=f.client._get; reads=0
    def get(path):
        nonlocal reads
        row=original(path)
        if path=='/repos/'+REPO:
            reads+=1
            if reads>1: row['id']=100
        return row
    monkeypatch.setattr(f.client,'_get',get)
    with pytest.raises(journal.DeliverySessionError,match='repository identity changed'):
        f.run('merge-status')
    assert f.client.writes==0 and (f.state/(f.sid+'.json')).read_bytes()==before


def test_nls07_drift_after_intent_is_never_replayed(fixture,monkeypatch):
    f=fixture; digest=plan(f)
    original=journal.record_intent
    def record(*a,**k):
        receipt=original(*a,**k)
        if a[1]=='pr_merge': f.client.ci24_run['pull_requests'][0]['number']=75
        return receipt
    monkeypatch.setattr(journal,'record_intent',record)
    with pytest.raises(journal.DeliverySessionError,match='inventory changed'):
        approved(f,digest)
    before=(f.state/(f.sid+'.json')).read_bytes()
    assert journal.status(f.sid,state_root=f.state)['pr_merge_intent']['state']=='unresolved'
    f.client.ci24_run['pull_requests'][0]['number']=74
    assert approved(f,digest)['state']=='MERGE_RECONCILIATION_REQUIRED'
    assert f.client.writes==0 and (f.state/(f.sid+'.json')).read_bytes()==before


def test_nls07_exact_policy_bytes_and_association_fallback(fixture,monkeypatch):
    from devtool.delivery_ci_policy import load_policy
    f=fixture
    monkeypatch.setattr(lane,'load_policy',load_policy)
    policy=lane._reviewed_merge_policy(f.root,f.client.b)
    assert policy.workflow_ids=={'CI':42}
    assert lane._pr_association({'pull_requests':[]},f.client.b,99,pr_id=740,strict=False)
    assert not lane._pr_association({'pull_requests':[]},f.client.b,99,pr_id=740,strict=True)
    assert not lane._pr_association({},f.client.b,99,pr_id=740,strict=False)
    assert lane._pr_association(f.client.ci24_run,f.client.b,99,pr_id=740,strict=True)


@pytest.fixture
def automatic(fixture, monkeypatch):
    from devtool import delivery_merge_after_ci as auto
    f = fixture
    original = lane.run
    monkeypatch.setattr(lane, 'run', lambda op, sid, root, **kw: original(
        op, sid, root, state_root=f.state, client=f.client, **kw))
    monkeypatch.setattr(auto, 'bound_session', lambda repo, sid: journal.status(sid, state_root=f.state))
    args = SimpleNamespace(action='deliver', merge_after_ci=True, approve_remote=True,
                           ci24=True, approve_merge=False, expected_plan=None,
                           acknowledge_base_race=False, checks=2, interval=1)
    head = f.pr['head_sha']
    observed = {'required_ci_selected': True, 'required_ci_exit': 0, 'ci24_selected': True,
                'ci24_exit': 0, 'ci24': {'state': 'PASS_CI24_VERIFIED', 'ci_verified': True,
                'qualification_complete': True, 'qualification_scope': 'exact-source',
                'source_sha': head, 'tested_source_sha': head, 'repository': REPO,
                'event': 'pull_request', 'pr_number': 74}}
    def advance(): return auto.after_ci(f.root, f.sid, args, observed)
    def resume(): return auto.existing(f.root, f.sid, args)
    def approve(digest):
        args.approve_merge = args.acknowledge_base_race = True
        args.expected_plan = digest
    return SimpleNamespace(f=f, args=args, observed=observed, advance=advance, resume=resume, approve=approve)


def test_eor06_opt_in_exact_plan_no_replay(automatic):
    a = automatic; f = a.f
    a.args.merge_after_ci = False
    before = (f.state/(f.sid+'.json')).read_bytes()
    assert a.resume() is None and a.advance() == (0, a.observed)
    assert not f.client.calls
    a.args.merge_after_ci = True
    assert a.resume() is None
    rc, out = a.advance(); assert rc == 3
    review = out['merge_after_ci']; assert review['state'] == 'MERGE_PLAN_REVIEW_REQUIRED'
    assert (f.state/(f.sid+'.json')).read_bytes() == before and f.client.writes == 0
    a.approve(review['plan']['plan_sha256'])
    rc, out = a.advance(); assert rc == 3
    assert out['merge_after_ci']['state'] == 'MERGED_POSTMERGE_PENDING'
    assert f.client.writes == 1
    rc, out = a.resume(); assert rc == 3 and out['state'] == 'MERGED_POSTMERGE_PENDING'
    assert f.client.writes == 1 and out['release_qualified'] is False


@pytest.mark.parametrize('field,value',[('required_ci_exit',2),('ci24_exit',3),('required_ci_selected',False),('ci24_selected',False)])
def test_eor06_unqualified_ci_cannot_plan(automatic, field, value):
    a = automatic; a.observed[field] = value
    rc, out = a.advance()
    assert rc == 3 and out['merge_after_ci']['state'] == 'MERGE_CI_NOT_QUALIFIED'
    assert not a.f.client.calls and not a.f.client.writes


@pytest.mark.parametrize('field,value',[('pr_number',75),('source_sha','a'*40),('tested_source_sha','a'*40),('qualification_complete',False),('event','push'),('repository','Other/repo')])
def test_eor06_wrong_ci24_proof(automatic, field, value):
    from devtool.launcher_v4_package import PackageError
    a = automatic; a.observed['ci24'][field] = value
    with pytest.raises(PackageError,match='Exact CI24 proof'): a.advance()
    assert not a.f.client.writes


def test_eor06_stale_plan_refuses(automatic):
    from devtool.launcher_v4_package import PackageError
    a = automatic; a.approve('a'*64)
    with pytest.raises(PackageError,match='differs from fresh'): a.advance()
    assert not a.f.client.writes


@pytest.mark.parametrize('flags',[{'approve_remote':False},{'ci24':False},{'approve_merge':True},
                                  {'expected_plan':'a'*64},{'acknowledge_base_race':True},
                                  {'action':'diagnose'},{'merge_after_ci':False,'approve_merge':True}])
def test_eor06_flag_refusal(automatic, flags):
    from devtool.launcher_v4_package import PackageError, validate_merge_after_ci
    for key,value in flags.items(): setattr(automatic.args,key,value)
    with pytest.raises(PackageError): validate_merge_after_ci(automatic.args)


def test_eor06_lost_response_original_intent(automatic, monkeypatch):
    a = automatic; f = a.f
    _, out = a.advance(); digest = out['merge_after_ci']['plan']['plan_sha256']; a.approve(digest)
    def lost(c, *args):
        c.writes += 1; c.finish(); raise OSError('response lost')
    monkeypatch.setattr(provider,'merge_pr_once',lost)
    try: a.advance()
    except (OSError, journal.DeliverySessionError): pass
    assert f.client.writes == 1
    a.args.approve_merge = False
    rc, out = a.resume(); assert rc == 3 and out['state'] == 'MERGE_RECONCILIATION_REQUIRED'
    a.approve(digest)
    rc, out = a.resume(); assert rc == 3 and out['state'] == 'MERGED_POSTMERGE_PENDING'
    assert journal.status(f.sid,state_root=f.state)['pr_merge_intent']['state'] == 'confirmed'
    assert f.client.writes == 1


def _eor06_push(f, status='queued', conclusion=None, attempt=1):
    return {'id':10,'run_attempt':attempt,'name':'CI','workflow_id':42,'event':'push','head_sha':MERGED,
            'head_branch':'main','status':status,'conclusion':conclusion,
            'repository':{'full_name':REPO,'id':99},'head_repository':{'full_name':REPO,'id':99}}


def test_eor06_bounded_postmerge_registration(fixture, monkeypatch):
    from devtool import delivery_postmerge_policy
    f=fixture; f.client.finish()
    monkeypatch.setattr(delivery_postmerge_policy,'load_push_policy',lambda *a:{'required':{'CI':42}})
    calls=[]
    def register(seconds):
        calls.append(seconds); f.client.push_runs=[_eor06_push(f,'completed','success')]
    monkeypatch.setattr(lane,'_postmerge_sleep',register)
    out=f.run('postmerge',postmerge_checks=3,postmerge_interval=1)
    assert out['postmerge_policy_qualified'] is True and calls == [1]
    assert out['postmerge_checks_observed'] == 2 and f.client.writes == 0


def test_eor06_postmerge_terminal_exact_get_not_retried(fixture, monkeypatch):
    from devtool import delivery_postmerge_policy
    f=fixture; f.client.finish(); f.client.push_runs=[_eor06_push(f)]
    monkeypatch.setattr(delivery_postmerge_policy,'load_push_policy',lambda *a:{'required':{'CI':42}})
    monkeypatch.setattr(f.client,'get_run',lambda *a:_eor06_push(f,'completed','failure'))
    monkeypatch.setattr(lane,'_postmerge_sleep',lambda *a:pytest.fail('terminal failure must not retry'))
    out=f.run('postmerge',postmerge_checks=3,postmerge_interval=1)
    assert not out['postmerge_policy_qualified'] and not out['postmerge_retryable']
    assert out['postmerge_checks_observed'] == 1


def test_eor06_postmerge_attempt_change_refuses(fixture, monkeypatch):
    from devtool import delivery_postmerge_policy
    f=fixture; f.client.finish(); f.client.push_runs=[_eor06_push(f)]
    monkeypatch.setattr(delivery_postmerge_policy,'load_push_policy',lambda *a:{'required':{'CI':42}})
    monkeypatch.setattr(lane,'_postmerge_sleep',lambda *a:f.client.push_runs.__setitem__(0,_eor06_push(f,attempt=2)))
    with pytest.raises(journal.DeliverySessionError,match='run identity changed'):
        f.run('postmerge',postmerge_checks=3,postmerge_interval=1)
    assert f.client.writes == 0


@pytest.mark.parametrize('required_rc,ci24_rc,selected,advance',[(0,0,True,True),(2,0,True,False),(0,3,True,False),(0,0,False,False)])
def test_eor06_native_watch_only_advances_successful_selected(automatic,monkeypatch,required_rc,ci24_rc,selected,advance):
    from devtool import launcher_v4_native as native, delivery_merge_after_ci as auto
    a=automatic; a.args.merge_after_ci=selected
    monkeypatch.setattr(native.v3,'required_ci_preflight',lambda *a:{'policy':True})
    monkeypatch.setattr(native,'_observe_required_ci',lambda *a:required_rc)
    monkeypatch.setattr(native,'_ci24',lambda *a:(ci24_rc,automatic.observed['ci24']))
    invoked=[]
    def next_stage(repo,sid,args,observation):
        invoked.append(observation);return 3,{'merge_after_ci':{'state':'MERGE_PLAN_REVIEW_REQUIRED'}}
    monkeypatch.setattr(auto,'after_ci',next_stage)
    rc,result=native._watch(a.f.root,a.f.root,{},a.f.sid,a.args)
    assert bool(invoked)==advance
    assert rc==(3 if advance else required_rc or ci24_rc)
    assert ('merge_after_ci' in result)==advance


def test_eor06_real_launcher_flag_parsers():
    from devtool import launcher_v4 as shared, launcher_v4_native as native, launcher_v4_package as p
    base=['deliver','--package','x.zip','--sha256','a'*64,'--repo','repo','--runtime','runtime',
          '--runtime-commit','b'*40,'--runtime-tree','c'*40,'--session-id','a'*32,
          '--approve-remote','--ci24','--merge-after-ci','--approve-merge','--expected-plan','d'*64,'--acknowledge-base-race']
    for parser,extra in ((shared.parser(),[]),(native.parser(),['--result','out.json'])):
        args=parser.parse_args(base+extra);p.validate_merge_after_ci(args)
        assert args.merge_after_ci and args.approve_merge and args.acknowledge_base_race
        assert args.expected_plan=='d'*64
        args.approve_remote=False
        with pytest.raises(p.PackageError):p.validate_merge_after_ci(args)
