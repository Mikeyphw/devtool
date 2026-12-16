"""QRE19 native admission, attempt provenance, transfer, resume and refusal."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
from pathlib import Path
import subprocess
import zipfile

import pytest

from devtool import partial_rerun_artifacts as q
from devtool import qualification_trust as trust
from devtool.artifact_registry import load_registry
from devtool.github_actions import GitHubActionsClient, GitHubActionsError

SLUG='owner/repo'; RID=48851040242; REPO_ID=1466229536; WF=425729236
PRODUCER='Android build, unit tests and lint'; CONSUMER='visual / Workspace calibration on isolated API36 emulator'
WORKFLOW='.github/workflows/android.yml'; UPLOAD='Run actions/upload-artifact@v7.0.2'


def git(root,*args):
    return subprocess.check_output(['git','-C',str(root),*args],text=True).strip()


def h(data):return hashlib.sha256(data).hexdigest()


def date(n):return (datetime(2026,12,11,18,0,tzinfo=timezone.utc)+timedelta(seconds=n)).isoformat()


WORKFLOW_BYTES=b"""name: test
jobs:
  build:
    steps:
      - uses: actions/upload-artifact@v7.0.2
        with:
          name: hooklab-matrix-apks-${{ github.run_id }}-${{ github.run_attempt }}
"""


def policy():
    return {'schema':q.SCHEMA,'repository':SLUG,'repository_id':REPO_ID,'base_branch':'main',
            'workflow_id':WF,'workflow_path':WORKFLOW,'inputs':{WORKFLOW:h(WORKFLOW_BYTES)},
            'jobs':{PRODUCER:[],CONSUMER:[PRODUCER],'independent':[], 'downstream':[CONSUMER]},
            'transfers':{'shared-apks':{'producer':PRODUCER,'consumers':[CONSUMER],'producer_source':{'workflow':WORKFLOW,'job':'build','upload_uses':'actions/upload-artifact@v7.0.2'},'upload_step':UPLOAD,'upload_number':12,
                'name':'hooklab-matrix-apks-{run}-{attempt}',
                'receipt':{'path':'apk-build.json','schema':'hooklab.uxr04.shared-apks.v1','fields':{k:[k] for k in ('repository','source_sha','source_tree','run_id','run_attempt')}},
                'members':{name:{'sha256':['apks',key,'sha256'],'size':['apks',key,'size'],'max_bytes':32*1024*1024} for name,key in [('app.apk','app'),('android-test.apk','test')]}}}}


class Provider:
    _token='fixture-secret-never-log'
    timeout=2
    def __init__(self, head, tree, base, base_tree):
        self.head=head; self.tree=tree;self.base=base;self.base_tree=base_tree
        self._opener=self; self.attempt=2; self.downloads=0
        self.jobs={};self.artifacts=[];self.bytes={};self.mutate_after_download=None
        for n in (1,2):
            self.jobs[n]=[self.producer(n,150218078793 if n==1 else 150264838037),
                          {'name':CONSUMER,'id':150264843097+n,'head_sha':head,'run_id':RID,'run_attempt':n,'status':'in_progress'},
                          {'name':'independent','id':1000+n,'head_sha':head,'run_id':RID,'run_attempt':n,'status':'completed'}]
        self.make_artifact(1,16559780647)
    def producer(self,n,jid,start=2984,end=3176):
        return {'name':PRODUCER,'id':jid,'head_sha':self.head,'run_id':RID,'run_attempt':n,
                'status':'completed','conclusion':'success','started_at':date(start),'completed_at':date(end),
                'steps':[{'name':'Publish exact shared Android test APKs','number':11,'status':'completed','conclusion':'success'},
                         {'name':UPLOAD,'number':12,'status':'completed','conclusion':'success'}]}
    def make_artifact(self,n,aid,*,receipt_attempt=None,extra=None):
        contents={'app.apk':b'application bytes','android-test.apk':b'test bytes'}
        rec={'schema':'hooklab.uxr04.shared-apks.v1','repository':SLUG,'source_sha':self.head,'source_tree':self.tree,
             'run_id':str(RID),'run_attempt':str(n if receipt_attempt is None else receipt_attempt),
             'apks':{key:{'sha256':h(contents[name]),'size':len(contents[name])} for name,key in [('app.apk','app'),('android-test.apk','test')]}}
        data=io.BytesIO()
        with zipfile.ZipFile(data,'w') as z:
            for name,content in contents.items():z.writestr(name,content)
            z.writestr('apk-build.json',json.dumps(rec))
            if extra:z.writestr(extra,b'unsafe')
        value=data.getvalue();self.bytes[aid]=value
        row={'id':aid,'name':f'hooklab-matrix-apks-{RID}-{n}','size_in_bytes':len(value),'digest':'sha256:'+h(value),'expired':False,
             'created_at':date(3171 if n==1 else 7205),'updated_at':date(3171 if n==1 else 7205),
             'expires_at':(datetime.now(timezone.utc)+timedelta(days=10)).isoformat(),
             'workflow_run':{'id':RID,'head_sha':self.head,'head_branch':'feature','repository_id':REPO_ID,'head_repository_id':REPO_ID}}
        self.artifacts=[a for a in self.artifacts if a['id']!=aid]+[row]
        return row
    def repository(self,slug):return {'id':REPO_ID,'full_name':slug}
    def _get(self,path):
        if path.endswith('/git/ref/heads/main'):return {'ref':'refs/heads/main','object':{'sha':self.base}}
        if path.endswith('/git/commits/'+self.head):return {'sha':self.head,'tree':{'sha':self.tree},'parents':[{'sha':self.base}]}
        if path.endswith('/git/commits/'+self.base):return {'sha':self.base,'tree':{'sha':self.base_tree},'parents':[]}
        raise AssertionError(path)
    def workflow(self,slug,ident):return {'id':WF,'path':WORKFLOW,'state':'active'}
    def get_run_attempt(self,slug,rid,n):
        repository=self.repository(slug)
        return {'id':rid,'repository':repository,'head_repository':repository,'head_sha':self.head,'head_branch':'feature','workflow_id':WF,
                'path':WORKFLOW,'event':'pull_request','run_attempt':n,'created_at':date(2700),
                'run_started_at':date(2700 if n==1 else 7000+(n-2)*3600),'status':'completed' if n<self.attempt else 'in_progress'}
    def get_run(self,slug,rid):return self.get_run_attempt(slug,rid,self.attempt)
    def run_attempt_jobs(self,slug,rid,n):return deepcopy(self.jobs[n])
    def run_artifacts(self,slug,rid):return deepcopy(self.artifacts)
    def get_artifact(self,slug,aid):return deepcopy(next(a for a in self.artifacts if a['id']==aid))
    def artifact_download_location(self,slug,aid):return f'https://results.actions.githubusercontent.com/{aid}?sig=private'
    def open(self,request,timeout):
        assert request.get_header('Authorization') is None
        self.downloads+=1
        data=self.bytes[int(request.full_url.split('/')[-1].split('?')[0])]
        if self.mutate_after_download:self.mutate_after_download()
        class Stream(io.BytesIO):status=200
        return Stream(data)


@pytest.fixture
def fixture(tmp_path,monkeypatch):
    monkeypatch.setenv('DEVTOOL_XDG_DIR',str(tmp_path/'state')); monkeypatch.setenv('XDG_STATE_HOME',str(tmp_path/'legacy'))
    root=tmp_path/'repo';root.mkdir();git(root,'init','-q','-b','main');git(root,'config','user.email','fixture@example.invalid');git(root,'config','user.name','Fixture');git(root,'remote','add','origin','https://github.com/'+SLUG)
    for path,data in [(WORKFLOW,WORKFLOW_BYTES),(q.POLICY,json.dumps(policy(),sort_keys=True).encode())]:
        file=root/path;file.parent.mkdir(parents=True,exist_ok=True);file.write_bytes(data)
    git(root,'add','.');git(root,'commit','-qm','reviewed policy');base=git(root,'rev-parse','HEAD');base_tree=git(root,'rev-parse','HEAD^{tree}')
    (root/'unrelated.txt').write_text('source');git(root,'add','.');git(root,'commit','-qm','source');head=git(root,'rev-parse','HEAD');tree=git(root,'rev-parse','HEAD^{tree}')
    provider=Provider(head,tree,base,base_tree);out=tmp_path/'outputs';out.mkdir(mode=0o700)
    options={'slug':SLUG,'base':base,'head':head,'policy_sha256':h((root/q.POLICY).read_bytes()),'gate':'shared-apks','rid':RID,'attempt':2,'consumer':CONSUMER,'destination':out/'acquisition'}
    return root,provider,options


def invoke(fixture):
    root,provider,opts=fixture
    return q.acquire(root,provider,**opts)


def test_inherited_actual_download_materialization_registry_and_resume(fixture):
    root,provider,opts=fixture; result=invoke(fixture)
    assert result['acquisition_attempt']==1 and result['observed_attempt']==2 and result['producer_job_id']==150218078793 and result['observed_producer_job_id']==150264838037
    assert not result['qualification_conferred'] and not result['release_qualified'] and not result['dispatch_authorized']
    assert (opts['destination']/'members/app.apk').read_bytes()==b'application bytes'
    assert json.loads((opts['destination']/'members/apk-build.json').read_bytes())['run_attempt']=='1'
    assert (opts['destination']/'original.zip').read_bytes()==provider.bytes[16559780647]
    resume=invoke(fixture);assert resume['resumed'] and resume['registry_id']==result['registry_id'] and provider.downloads==1
    rows=load_registry(root)['items'];assert len(rows)==1 and rows[0]['metadata']['remote_run_attempt']==1 and rows[0]['metadata']['observation_attempt']==2


def test_fresh_attempt_does_not_relabel_earlier_archive(fixture):
    root,provider,opts=fixture;provider.jobs[2][0]=provider.producer(2,150264838037,start=7200,end=7220);provider.make_artifact(2,16559780648)
    result=invoke(fixture);assert result['acquisition_attempt']==2 and result['artifact_id']==16559780648


def test_three_attempts_and_independent_jobs(fixture):
    _,p,o=fixture;p.attempt=3;o['attempt']=3
    p.jobs[3]=deepcopy(p.jobs[2]);
    for row in p.jobs[3]:row['run_attempt']=3;row['id']+=100
    result=invoke(fixture);assert result['acquisition_attempt']==1 and result['observed_attempt']==3


@pytest.mark.parametrize('change,code',[
    ('foreign-repo','PROVIDER_IDENTITY_MISMATCH'),('wrong-source','PROVIDER_IDENTITY_MISMATCH'),('wrong-attempt','PROVIDER_IDENTITY_MISMATCH'),
    ('failed-producer','PRODUCER_NOT_SUCCESSFUL'),('upload-failed','PRODUCER_NOT_SUCCESSFUL'),('duplicate-job','PROVIDER_IDENTITY_MISMATCH'),
    ('step-drift','PRODUCER_LINEAGE_AMBIGUOUS'),('missing-artifact','ARTIFACT_MISSING'),('duplicate-artifact','ARTIFACT_AMBIGUOUS'),
    ('expired','ARTIFACT_EXPIRED'),('foreign-artifact','PROVIDER_IDENTITY_MISMATCH'),('late-artifact','PRODUCER_LINEAGE_AMBIGUOUS'),
    ('bad-receipt','RECEIPT_MISMATCH'),('digest','ARTIFACT_CORRUPT'),('size','ARTIFACT_CORRUPT'),('late-drift','PROVIDER_INVENTORY_CHANGED'),
    ('unreviewed-consumer','CONSUMER_NOT_REVIEWED'),('wrong-policy','POLICY_UNVERIFIED'),('wrong-base','POLICY_UNVERIFIED'),
])
def test_fail_closed(fixture,change,code):
    root,p,o=fixture; a=p.artifacts[0];j=p.jobs[2][0]
    if change=='foreign-repo':
        old=p.get_run;p.get_run=lambda *args:{**old(*args),'head_repository':{'id':123,'full_name':'foreign/repo'}}
    elif change=='wrong-source':j['head_sha']='f'*40
    elif change=='wrong-attempt':j['run_attempt']=1
    elif change=='failed-producer':j['conclusion']='failure'
    elif change=='upload-failed':j['steps'][1]['conclusion']='failure'
    elif change=='duplicate-job':p.jobs[2].append(deepcopy(j))
    elif change=='step-drift':j['steps'][0]['name']='Other step'
    elif change=='missing-artifact':p.artifacts=[]
    elif change=='duplicate-artifact':p.artifacts.append({**a,'id':123})
    elif change=='expired':a['expired']=True
    elif change=='foreign-artifact':a['workflow_run']['repository_id']=123
    elif change=='late-artifact':a['created_at']=date(8000)
    elif change=='bad-receipt':p.make_artifact(1,16559780647,receipt_attempt=2)
    elif change=='digest':a['digest']='sha256:'+'a'*64
    elif change=='size':a['size_in_bytes']+=1
    elif change=='late-drift':p.mutate_after_download=lambda:p.jobs[2][1].update(id=123)
    elif change=='unreviewed-consumer':o['consumer']='independent'
    elif change=='wrong-policy':o['policy_sha256']='f'*64
    elif change=='wrong-base':o['base']=o['head']
    with pytest.raises(q.Refusal) as e:invoke(fixture)
    assert e.value.code==code and not o['destination'].exists() and not load_registry(root)['items']


def test_original_attempt_revocation(fixture):
    root,p,o=fixture
    trust.deny(REPO_ID,{'kind':'run_attempt','value':f'{RID}:1','reason':'PROVENANCE_REVOKED'})
    with pytest.raises(q.s.ReuseInvalidation) as e:invoke(fixture)
    assert e.value.reason=='EVIDENCE_REVOKED' and p.downloads==0


def test_post_download_revocation(fixture):
    root,p,o=fixture
    p.mutate_after_download=lambda:trust.deny(REPO_ID,{'kind':'digest','value':p.artifacts[0]['digest'][7:],'reason':'PROVENANCE_REVOKED'})
    with pytest.raises(q.s.ReuseInvalidation):invoke(fixture)
    assert not o['destination'].exists()


def test_unsafe_zip_and_destination_conflicts(fixture):
    root,p,o=fixture;p.make_artifact(1,16559780647,extra='../outside')
    with pytest.raises(GitHubActionsError):invoke(fixture)
    assert not o['destination'].exists()
    p.make_artifact(1,16559780647);o['destination'].mkdir(mode=0o700)
    with pytest.raises(q.Refusal,match='DESTINATION_CONFLICT'):invoke(fixture)
    assert o['destination'].is_dir() and not list(o['destination'].iterdir())


def test_resume_detects_tampered_materialized_output(fixture):
    _,p,o=fixture;invoke(fixture);path=o['destination']/'members/app.apk';path.write_bytes(b'tampered')
    with pytest.raises(q.Refusal,match='ARTIFACT_CORRUPT'):invoke(fixture)
    assert path.read_bytes()==b'tampered' and p.downloads==1


def test_native_registry_interruption_recovered(fixture,monkeypatch):
    root,p,o=fixture;original=q.register_paths
    def interrupt(*args,**kwargs):raise OSError('injected storage interruption')
    monkeypatch.setattr(q,'register_paths',interrupt)
    with pytest.raises(OSError):invoke(fixture)
    assert (o['destination']/'provenance.json').is_file() and not load_registry(root)['items']
    monkeypatch.setattr(q,'register_paths',original)
    assert invoke(fixture)['resumed'] and p.downloads==1 and len(load_registry(root)['items'])==1


def test_policy_dependency_cycle_and_unreviewed_transfer():
    v=policy();v['jobs'][PRODUCER]=[CONSUMER]
    with pytest.raises(q.Refusal):q.reviewed_policy(json.dumps(v).encode(),SLUG,REPO_ID)
    v=policy();v['transfers']['shared-apks']['consumers']=['independent']
    with pytest.raises(q.Refusal):q.reviewed_policy(json.dumps(v).encode(),SLUG,REPO_ID)


def test_get_run_attempt_uses_exact_bounded_endpoint(monkeypatch):
    c=GitHubActionsClient('fixture');seen=[];monkeypatch.setattr(c,'_get',lambda p:seen.append(p) or {})
    c.get_run_attempt(SLUG,RID,2);assert seen==[f'/repos/{SLUG}/actions/runs/{RID}/attempts/2']
    with pytest.raises(GitHubActionsError):c.get_run_attempt(SLUG,RID,True)


def fresh_options(fixture):
    root,p,o=fixture
    o={k:v for k,v in o.items() if k!='destination'}
    old=p.get_run_attempt
    p.get_run_attempt=lambda *args:{**old(*args),'status':'completed'}
    p.jobs[2].append({'name':'downstream','id':1200,'head_sha':p.head,'run_id':RID,'run_attempt':2,'status':'completed','conclusion':'failure'})
    p.jobs[2][1].update(status='completed',conclusion='failure')
    return root,p,o


def test_narrow_fresh_plan_and_authorized_native_control_no_replay(fixture):
    root,p,o=fresh_options(fixture);calls=[]
    p.rerun_job=lambda slug,rid,jid:calls.append((slug,rid,jid)) or {'state':'request-accepted','run_id':rid,'action':'rerun-job','execution_complete':False,'outcome':'pending-remote-confirmation'}
    plan=q.plan_fresh(root,p,**o);digest=q.s.graph_hash(plan)
    assert plan['method']=='rerun-job' and plan['job_id']==150264838037 and plan['affected_jobs']==sorted([PRODUCER,CONSUMER,'downstream'])
    assert calls==[] and not plan['dispatch_authorized']
    with pytest.raises(q.Refusal,match='REMOTE_APPROVAL_REQUIRED'):q.execute_fresh(root,p,expected_plan_sha256=digest,approve_remote=False,**o)
    with pytest.raises(q.Refusal,match='FRESH_EXECUTION_PLAN_CHANGED'):q.execute_fresh(root,p,expected_plan_sha256='a'*64,approve_remote=True,**o)
    first=q.execute_fresh(root,p,expected_plan_sha256=digest,approve_remote=True,**o)
    second=q.execute_fresh(root,p,expected_plan_sha256=digest,approve_remote=True,**o)
    assert calls==[(SLUG,RID,150264838037)] and first['control']['control_id']==second['control']['control_id'] and second['control']['resumed']
    assert not first['qualification_conferred'] and not first['execution_complete']


def test_unknown_remote_outcome_never_replayed(fixture):
    from devtool.github_actions import GitHubDispatchOutcomeUnknown
    root,p,o=fresh_options(fixture);calls=[]
    def unknown(*args):calls.append(args);raise GitHubDispatchOutcomeUnknown('private signed URL')
    p.rerun_job=unknown;d=q.s.graph_hash(q.plan_fresh(root,p,**o))
    for _ in range(2):
        with pytest.raises(GitHubActionsError):q.execute_fresh(root,p,expected_plan_sha256=d,approve_remote=True,**o)
    assert len(calls)==1


def test_active_run_or_explicit_full_fallback(fixture):
    root,p,o=fixture;o={k:v for k,v in o.items() if k!='destination'}
    with pytest.raises(q.Refusal,match='FRESH_EXECUTION_NOT_READY'):q.plan_fresh(root,p,**o)
    root,p,o=fresh_options(fixture)
    with pytest.raises(q.Refusal,match='FRESH_EXECUTION_SCOPE_REVIEW_REQUIRED'):q.plan_fresh(root,p,full=True,**o)
    p.jobs[2]=[j for j in p.jobs[2] if j['name']!=PRODUCER]
    with pytest.raises(q.Refusal,match='FRESH_EXECUTION_SCOPE_REVIEW_REQUIRED'):q.plan_fresh(root,p,**o)
    plan=q.plan_fresh(root,p,full=True,**o)
    assert plan['method']=='rerun' and plan['job_id'] is None and 'independent' in plan['affected_jobs']


def test_job_control_transport_is_exact_and_token_not_forwarded_to_archive():
    class Opener:
        def open(self,req,timeout):
            assert req.full_url==f'https://api.github.com/repos/{SLUG}/actions/jobs/150264838037/rerun'
            assert req.get_method()=='POST' and req.get_header('Authorization')=='Bearer fixture'
            class Reply(io.BytesIO):status=201
            return Reply()
    c=GitHubActionsClient('fixture',opener=Opener());r=c.rerun_job(SLUG,RID,150264838037)
    assert r['state']=='request-accepted' and not r['execution_complete']


def test_cli_refusal_is_fixed_not_exception_prose(fixture,monkeypatch,capsys):
    root,p,o=fixture
    monkeypatch.setattr(q,'resolve_token',lambda **kwargs:('fixture-secret', 'fixture'))
    def failed(*args,**kwargs):raise GitHubActionsError('https://private.invalid/?secret=fixture-secret')
    monkeypatch.setattr(q,'acquire',failed)
    args=['--repo',str(root),'--reviewed-base',o['base'],'--source',o['head'],'--policy-sha256',o['policy_sha256'],
          '--gate',o['gate'],'--run',str(RID),'--attempt','2','--consumer',CONSUMER,'--output',str(o['destination'])]
    assert q.main(args)==2
    captured=capsys.readouterr().out;assert 'fixture-secret' not in captured and 'private.invalid' not in captured
    assert json.loads(captured)['state']=='REFUSED'


def test_resume_after_unrelated_inventory_growth(fixture):
    _,p,o=fixture; first=invoke(fixture)
    p.artifacts.append({**deepcopy(p.artifacts[0]),'id':12345,'name':'unrelated-output'})
    second=invoke(fixture)
    assert second['resumed'] and first['registry_id']==second['registry_id']
    assert first['provider_observation_sha256']==second['provider_observation_sha256']
    assert second['current_observation_sha256']!=first['provider_observation_sha256'] and p.downloads==1


def test_resume_refuses_altered_observation(fixture):
    _,p,o=fixture;invoke(fixture)
    path=o['destination']/'provider-observation.json';path.write_text('{}')
    with pytest.raises(q.Refusal,match='DESTINATION_CONFLICT'):invoke(fixture)


def test_qre42_inherited_archive_transfer_resume(fixture, monkeypatch):
    from test_actions_04_artifact_retrieval import InterruptedResponse, Response
    root,p,o=fixture
    blob = next(iter(p.bytes.values())); cut = len(blob)//2
    requests = []
    def transfer(request, timeout):
        requests.append(request)
        if len(requests) == 1:
            return InterruptedResponse(blob[:cut])
        assert request.get_header('Range') == f'bytes={cut}-'
        response = Response(blob[cut:]); response.status = 206
        response.headers = {'Content-Range': f'bytes {cut}-{len(blob)-1}/{len(blob)}'}
        return response
    monkeypatch.setattr(p, 'open', transfer)
    with pytest.raises(GitHubActionsError, match='interrupted'):
        invoke(fixture)
    assert not o['destination'].exists() and not load_registry(root)['items']
    result = invoke(fixture)
    assert result['acquisition_attempt'] == 1 and not result['qualification_conferred']
    assert (o['destination']/'original.zip').read_bytes() == blob
    assert len(requests) == 2 and not list(o['destination'].parent.glob('.download-*.part'))
