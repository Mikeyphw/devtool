"""One declarative evidence receiver: exact policy, source, attempt and archives."""
from __future__ import annotations
from copy import deepcopy
from io import BytesIO
import json
from pathlib import Path
from zipfile import ZipFile
from xml.etree import ElementTree as ET

import pytest

from devtool import ci24_receiver as r, ci24_profiles as profiles, qualification_workflows as q
from devtool.github_actions import GitHubActionsError
from tests.test_ci24_profiles import git, init, commit


class API:
    _token='fixture-authenticated'
    def __init__(self,root,repository,source,route,branch='main',event='workflow_dispatch',attempt=2):
        self.root=root;self.repo=repository;self.source=source;self.route=route;self.branch=branch;self.event=event;self.attempt=attempt;self.posts=0;self.id=77
        self.pr_id=9
    def repository(self,slug):return {'id':81,'default_branch':'main','full_name':self.repo}
    def workflow(self,slug,identifier):
        return {'id':self.route['workflow_id'],'path':'.github/workflows/'+self.route['workflow'],'state':'active'}
    def _get(self,path):
        if '/git/commits/' in path:return {'sha':self.source,'tree':{'sha':git(self.root,'rev-parse',self.source+'^{tree}')}}
        if '/pulls/' in path:
            repo={'id':81,'full_name':self.repo}
            return {'id':55,'number':self.pr_id,'state':'open','merged':False,'head':{'repo':repo,'sha':self.source,'ref':self.branch},'base':{'repo':repo,'sha':'a'*40,'ref':'main'}}
        raise AssertionError(path)
    def get_run(self,slug,identity):
        repo={'id':81,'full_name':self.repo};raw={'id':identity,'workflow_id':self.route['workflow_id'],'path':'.github/workflows/'+self.route['workflow'],'head_sha':self.source,'head_branch':self.branch,'run_attempt':self.attempt,'event':self.event,'status':'completed','conclusion':'success','repository':repo,'head_repository':repo,'html_url':f'https://github.com/{self.repo}/actions/runs/{identity}','created_at':'2026-12-04T00:00:00Z','updated_at':'2026-12-04T00:01:00Z','pull_requests':[]}
        if self.event=='pull_request':raw['pull_requests']=[{'id':55,'number':self.pr_id,'head':{'sha':self.source,'ref':self.branch},'base':{'ref':'main'}}]
        return raw
    def exact_workflow_runs(self,*a,**kw):return [self.get_run(self.repo,self.id)]
    def run_attempt_jobs(self,slug,rid,attempt):return deepcopy(self.jobs)


def put(root,path,value):
    p=root/path;p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(value if isinstance(value,bytes) else r.canonical(value))


def make(tmp_path,monkeypatch,repo='unknown/consumer',*,integrated=False,active=True):
    root=tmp_path/'repo';init(root);git(root,'remote','add','origin','https://github.com/'+repo+'.git');monkeypatch.setenv('DEVTOOL_XDG_DIR',str(tmp_path/'operator-state'))
    roster={f'tests/test_{i:02}.py':[f'module{i:02}::test_case'] for i in range(24)}
    for path in roster:put(root,path,b'def test_case():\n    assert True\n')
    put(root,'config/tests.json',roster);put(root,'config/components.json',{'web':'active' if active else 'planned'})
    put(root,'tools/producer.py',b'# independently reviewed fixture producer\n')
    put(root,'.github/workflows/ci.yml',b'name: CI24\n')
    if active:put(root,'extension/manifest.json',b'{"name":"fixture"}\n')
    cond={'path':'config/components.json','key':'web','active':'active','inactive':'planned','source_root':'extension'}
    policy={'schema':2,'provider':r.PROVIDER,'repository':repo,'repository_id':81,'routes':{'workflow_dispatch':{'workflow':'ci.yml','workflow_id':41,'mode':'standalone','prefix':'','required_jobs':[]},'pull_request':{'workflow':'ci.yml','workflow_id':41,'mode':'integrated' if integrated else 'standalone','prefix':'ci24 / ' if integrated else '','required_jobs':['Parent build'] if integrated else []}},'producers':['.github/workflows/ci.yml','tools/producer.py'],'inventory':{'root':'tests','pattern':'test_*.py','roster':'config/tests.json'},'supplements':[{'id':'web','type':'source-zip-v1','inventory':None,'members':{'manifest.json':'extension/manifest.json'},'condition':cond}]}
    put(root,r.DECLARATION,policy);source=commit(root)
    api=API(root,repo,source,policy['routes']['pull_request' if integrated else 'workflow_dispatch'])
    review={**r._review_value(root,source,repo,policy),'predecessor_sha256':None};path=tmp_path/'review.json';path.write_bytes(r.canonical(review))
    return root,source,api,policy,path


def admit(root,source,api,path):return r.admit(root,source,api.repo,api,path,r.digest(path.read_bytes()),approved=True)


def xml(cases):
    s=ET.Element('testsuite',tests=str(len(cases)),errors='0',failures='0',skipped='0')
    for case in cases:
        classname,name=case.split('::');ET.SubElement(s,'testcase',classname=classname,name=name)
    return ET.tostring(s)


def archive_bytes(files):
    b=BytesIO()
    with ZipFile(b,'w') as z:
        for n,data in files.items():z.writestr(n,data)
    return b.getvalue()


def evidence(tmp_path,root,source,p,identity):
    paths={};receipt_hashes={};total=0
    def save(name,files,receipt=None):
        if receipt is not None:files['receipt.json']=r.canonical(receipt);receipt_hashes[name]=r.digest(files['receipt.json'])
        path=tmp_path/(name+'.zip');path.write_bytes(archive_bytes(files));paths[name]=path
    rid,attempt=identity['run_id'],identity['run_attempt']
    for i,group in enumerate(r.partition(p.roster),1):
        units=sorted(group);files={f'unit-{j+1}.xml':xml(group[u]) for j,u in enumerate(units)};n=sum(len(group[u]) for u in units);total+=n
        save(p.shard_name(i,rid,attempt),files,{'schema':2,'identity':identity,'label':f'shard-{i}','status':'PASS','units':units,'tests':n,'members':{n:r.digest(b) for n,b in files.items()}})
    if 'web' in p.active:
        static=r._blob(root,source,'extension/manifest.json');package=archive_bytes({'manifest.json':static});save(f'ci24-v2-{rid}-{attempt}-web',{'package.zip':package},{'schema':2,'identity':identity,'label':'web','status':'PASS','package_sha256':r.digest(package),'members':{'manifest.json':r.digest(static)},'release_qualified':False})
    summary={'schema':2,'identity':identity,'status':'PASS','shards':24,'tests':total,'supplemental_tests':0,'inventory_sha256':r.digest(r.canonical(p.roster)),'receipt_sha256':receipt_hashes,'device_qualified':False,'release_qualified':False}
    save(p.summary_name(rid,attempt),{'summary.json':r.canonical(summary)})
    return paths


def record_for(root,source,api,p):
    return {'schema':1,'kind':'ci24','repo_root':str(root.resolve()),'source_sha':source,'branch':api.branch,'repository':api.repo,'workflow':api.route['workflow'],'workflow_id':api.route['workflow_id'],'event':api.event,'provider':p.id,'state':'PR_RUN_ADOPTED','run_id':api.id,'run_correlated':True,**p.binding(),**({'pr_number':api.pr_id} if api.event=='pull_request' else {})}


@pytest.mark.parametrize('repo,integrated',[('Mikeyphw/devtool',False),('Mikeyphw/IceravenX',False),('Mikeyphw/MikeysHookLab',True),('unseen/consumer',True)])
def test_shared_protocol_exact_archives_and_existing_run(tmp_path,monkeypatch,repo,integrated):
    root,source,api,policy,path=make(tmp_path,monkeypatch,repo,integrated=integrated)
    assert profiles.discover(root,source,repo)['status']=='SOURCE_DRIFT'
    assert admit(root,source,api,path)['status']=='ADMITTED'
    p=profiles.select(root,source,repo);assert p.id==r.PROVIDER and profiles.discover(root,source,repo)['status']=='REVIEWED_SOURCE'
    if integrated:git(root,'checkout','-b','feature');api.branch='feature';api.event='pull_request'
    rec=record_for(root,source,api,p);raw=api.get_run(repo,77);identity=r.remote_binding(api,p,root,rec,raw);paths=evidence(tmp_path,root,source,p,identity)
    assert r.verify(root,source,p,identity,paths)['tests']==24
    api.jobs=[{'id':i,'name':n,'status':'completed','conclusion':'success','run_id':77,'run_attempt':2} for i,n in enumerate(sorted(p.jobs(api.event)),1)]
    if integrated:api.jobs.append({'id':999,'name':'Other parent job','status':'completed','conclusion':'success','run_attempt':2,'run_id':77})
    catalog=[{'name':n,'id':i,'digest':'sha256:'+r.digest(f.read_bytes())} for i,(n,f) in enumerate(sorted(paths.items()),1)];by_id={x['id']:x for x in catalog}
    if integrated:catalog.append({'name':'unrelated','id':999,'digest':'sha256:'+'a'*64})
    monkeypatch.setattr(q,'artifact_list',lambda *a:{'artifacts':catalog})
    monkeypatch.setattr(q,'verify_download',lambda c,s,i,a,rt:{'archive_verified':True,'file':str(paths[by_id[a]['name']]),'sha256':by_id[a]['digest'][7:]})
    monkeypatch.setattr(q,'dispatch_workflow',lambda *a,**kw:pytest.fail('unexpected POST/dispatch'))
    if integrated:out=q.ci24_adopt_pr(root,pr_number=9,client=api,slug=repo)
    else:out=q.ci24_adopt_run(root,run_id=77,client=api,slug=repo)
    assert out['run_id']==77 and not out['ci_verified']
    result=q.ci24_resume(root,client=api,slug=repo);assert result['ci_verified'] and result['verification']['run_attempt']==2 and result['verification']['artifact_archives_verified']==26
    api.attempt=3
    with pytest.raises(GitHubActionsError,match='attempt'):q.ci24_resume(root,client=api,slug=repo)
    assert q._load(root,source,'ci24')['verification']['run_attempt']==2


@pytest.mark.parametrize('fault',['missing','extra','wrong-attempt','wrong-repository','wrong-source','forged-count','duplicate-case','summary','unsafe-zip','wrong-static'])
def test_refuse_forged_evidence(tmp_path,monkeypatch,fault):
    root,source,api,policy,path=make(tmp_path,monkeypatch);admit(root,source,api,path);p=profiles.select(root,source,api.repo)
    ident=r.remote_binding(api,p,root,record_for(root,source,api,p),api.get_run(api.repo,77));paths=evidence(tmp_path,root,source,p,ident)
    first=p.shard_name(1,77,2);target=paths[first];members=r._archive(target);receipt=r.obj(members['receipt.json'])
    if fault=='missing':paths.pop(first)
    elif fault=='extra':paths['unexpected']=target
    elif fault in ('wrong-attempt','wrong-repository','wrong-source'):
        receipt['identity'][{'wrong-attempt':'run_attempt','wrong-repository':'repository_id','wrong-source':'commit'}[fault]]=3 if fault=='wrong-attempt' else 999 if fault=='wrong-repository' else 'a'*40
        members['receipt.json']=r.canonical(receipt);target.write_bytes(archive_bytes(members))
    elif fault=='forged-count':receipt['tests']=2;members['receipt.json']=r.canonical(receipt);target.write_bytes(archive_bytes(members))
    elif fault=='duplicate-case':members['unit-1.xml']=xml(['module00::test_case','module00::test_case']);target.write_bytes(archive_bytes(members))
    elif fault=='unsafe-zip':members['../escape']=b'bad';target.write_bytes(archive_bytes(members))
    elif fault=='summary':f=paths[p.summary_name(77,2)];s=r.obj(r._archive(f)['summary.json']);s['tests']=99;f.write_bytes(archive_bytes({'summary.json':r.canonical(s)}))
    else:f=paths['ci24-v2-77-2-web'];m=r._archive(f);m['package.zip']=archive_bytes({'manifest.json':b'wrong'});f.write_bytes(archive_bytes(m))
    with pytest.raises(GitHubActionsError):r.verify(root,source,p,ident,paths)


def test_additive_roster_and_conditional_admission(tmp_path,monkeypatch):
    root,source,api,policy,path=make(tmp_path,monkeypatch,active=False);admit(root,source,api,path);p=profiles.select(root,source,api.repo)
    assert len(p.artifacts())==25 and p.skipped_jobs('pull_request')=={'CI24 evidence web'}
    roster=deepcopy(p.roster);roster['tests/test_00.py'].append('module00::test_new')
    payload={'config/tests.json':r.canonical(roster),'tests/test_00.py':b'def test_case(): pass\ndef test_new(): pass\n','config/components.json':r.canonical({'web':'active'}),'extension/manifest.json':b'{}'}
    r.validate_transition(root,source,p,payload)
    for n,b in payload.items():put(root,n,b)
    new=commit(root);p2=profiles.select(root,new,api.repo);assert len(p2.artifacts())==26 and len(p2.roster['tests/test_00.py'])==2
    with pytest.raises(GitHubActionsError,match='component state'):r.validate_transition(root,new,p2,{'config/components.json':r.canonical({'web':'planned'})})
    with pytest.raises(GitHubActionsError,match='coverage reduction'):r.validate_transition(root,new,p2,{'config/tests.json':r.canonical(p.roster)})
    with pytest.raises(GitHubActionsError,match='producer changes'):r.validate_transition(root,new,p2,{'tools/producer.py':b'modified'})
    # New file without corresponding committed inventory cannot be silently ignored.
    with pytest.raises(GitHubActionsError,match='inventory'):r.validate_transition(root,new,p2,{'tests/test_added.py':b'pass'})


def test_refusal_without_review_and_wrong_identity(tmp_path,monkeypatch):
    root,source,api,policy,path=make(tmp_path,monkeypatch)
    with pytest.raises(GitHubActionsError,match='explicit'):r.admit(root,source,api.repo,api,path,r.digest(path.read_bytes()))
    with pytest.raises(GitHubActionsError,match='not admitted'):profiles.select(root,source,api.repo)
    old=api.repo;api.repo='different/repo'
    with pytest.raises(GitHubActionsError):admit(root,source,api,path)
    api.repo=old;admit(root,source,api,path)
    value=deepcopy(policy);value['supplements'][0]['type']='arbitrary-plugin';put(root,r.DECLARATION,value);new=commit(root)
    with pytest.raises(GitHubActionsError,match='unsupported'):profiles.select(root,new,api.repo)


def test_admitted_policy_transition_preserves_baseline(tmp_path,monkeypatch):
    root,source,api,policy,path=make(tmp_path,monkeypatch,repo='Mikeyphw/devtool')
    admitted=admit(root,source,api,path)
    old=profiles.select(root,source,api.repo)
    next_policy=deepcopy(policy)
    next_policy['routes']['pull_request']['required_jobs']=['Additional required job']
    put(root,r.DECLARATION,next_policy);new=commit(root);api.source=new
    with pytest.raises(GitHubActionsError,match='drift'):profiles.select(root,new,api.repo)
    review={**r._review_value(root,new,api.repo,next_policy),'predecessor_sha256':admitted['review_sha256']}
    path.write_bytes(r.canonical(review));new_review=admit(root,new,api,path)
    assert new_review['status']=='ADMITTED'
    assert admit(root,new,api,path)['status']=='ALREADY_ADMITTED'
    assert profiles.select(root,source,api.repo).binding()==old.binding()
    assert 'Additional required job' in profiles.select(root,new,api.repo).jobs('pull_request')
    put(root,r.DECLARATION,policy);weaker=commit(root);api.source=weaker
    review={**r._review_value(root,weaker,api.repo,policy),'predecessor_sha256':new_review['review_sha256']}
    path.write_bytes(r.canonical(review))
    with pytest.raises(GitHubActionsError,match='required job removed'):admit(root,weaker,api,path)
    (root/r.DECLARATION).unlink();downgraded=commit(root)
    with pytest.raises(GitHubActionsError,match='removed or downgraded'):profiles.select(root,downgraded,api.repo)
    put(root,r.DECLARATION,{'schema':1,'provider':profiles.DEVTOOL.id,'repository':api.repo});legacy=commit(root)
    with pytest.raises(GitHubActionsError,match='removed or downgraded'):profiles.select(root,legacy,api.repo)


def test_supplemental_junit_coverage(tmp_path,monkeypatch):
    root,source,api,policy,path=make(tmp_path,monkeypatch,active=False)
    put(root,'jvm/cases.kt',b'// reviewed fixture test module')
    roster={'jvm/cases.kt':['Example::case1','Example::case2']}
    put(root,'config/jvm.json',roster)
    policy['supplements'].append({'id':'jvm','type':'junit-v1','inventory':{'root':'jvm','pattern':'*.kt','roster':'config/jvm.json'},'members':{}})
    put(root,r.DECLARATION,policy);source=commit(root);api.source=source
    path.write_bytes(r.canonical({**r._review_value(root,source,api.repo,policy),'predecessor_sha256':None}))
    admit(root,source,api,path);p=profiles.select(root,source,api.repo)
    identity=r.remote_binding(api,p,root,record_for(root,source,api,p),api.get_run(api.repo,77))
    # Use the common proof routine for an actual supplementary XML inventory.
    raw=xml(roster['jvm/cases.kt']);members={'unit-1.xml':raw}
    receipt={'schema':2,'identity':identity,'label':'jvm','status':'PASS','units':['jvm/cases.kt'],'tests':2,'members':{'unit-1.xml':r.digest(raw)}}
    members['receipt.json']=r.canonical(receipt)
    assert r._verify_test_archive(members,identity,['jvm/cases.kt'],roster,'jvm')[0]==2
    members['unit-1.xml']=xml(['Example::case1'])
    with pytest.raises(GitHubActionsError):r._verify_test_archive(members,identity,['jvm/cases.kt'],roster,'jvm')


@pytest.mark.parametrize('encoding',['utf-8','utf-16','utf-32'])
def test_evidence_xml_refuses_entities_and_non_utf8(encoding):
    raw='<!DOCTYPE testsuite [<!ENTITY x "unsafe">]><testsuite>&x;</testsuite>'.encode(encoding)
    with pytest.raises(GitHubActionsError):r.evidence_xml(raw)


@pytest.mark.parametrize('with_helper', [False, True])
def test_historical_exact_run_only_and_generic_schema(tmp_path,monkeypatch,with_helper):
    from devtool import ci24_historical as h
    root=tmp_path/'repo';init(root);monkeypatch.setenv('DEVTOOL_XDG_DIR',str(tmp_path/'operator'))
    from tests.test_ci24_profiles import _HTML_HELPER
    repo='unknown/history';put(root,'tests/__init__.py',b'');put(root,'tests/test_case.py',('import unittest\n'+(_HTML_HELPER if with_helper else '')+'class Fixture(unittest.TestCase):\n'+''.join(f'    def test_{i:02d}(self): pass\n' for i in range(24))).encode())
    put(root,'.github/workflows/legacy.yml',b'name: immutable historical fixture\n');source=commit(root);tree=r._tree(root,source)
    identity={'repository':repo,'source_sha':source,'source_tree':tree,'run_id':77,'run_attempt':1,'scope':'reviewed-named-tests'}
    names=profiles.unittest_roster(root,source,named_receipts=True);paths={};digests={}
    for n in range(1,25):
        chosen=names[n-1::24];raw=r.canonical({'schema_version':1,'identity':identity,'shard':n,'tests':chosen,'status':'PASS','ran':len(chosen),'failures':0,'errors':0,'skips':0,'expected_failures':0,'unexpected_successes':0})
        digests[str(n)]=r.digest(raw);path=tmp_path/f'legacy-shard-{n}.zip';path.write_bytes(archive_bytes({'receipt.json':raw}));paths[f'legacy-shard-{n}']=path
    summary={'schema_version':1,'identity':identity,'status':'PASS','shards':24,'test_count':len(names),'receipt_sha256':digests,'release_qualified':False}
    path=tmp_path/'legacy-summary.zip';path.write_bytes(archive_bytes({'summary.json':r.canonical(summary)}));paths['legacy-summary']=path
    review={'schema':1,'provider':h.PROVIDER,'repository':repo,'repository_id':81,'source':source,'tree':tree,'workflow':'legacy.yml','workflow_id':41,'branch':'feature','pr_number':9,'run_id':77,'run_attempt':1,'scope':identity['scope'],'producers':{'.github/workflows/legacy.yml':r.digest((root/'.github/workflows/legacy.yml').read_bytes())},'jobs':[f'shard {i}' for i in range(1,25)]+['summary'],'shard_artifact':'legacy-shard-{shard}','summary_artifact':'legacy-summary','supplements':[],'archive_sha256':{n:r.digest(p.read_bytes()) for n,p in paths.items()}}
    git(root,'checkout','-b','feature');api=API(root,repo,source,{'workflow':'legacy.yml','workflow_id':41},branch='feature',event='pull_request',attempt=1)
    path=tmp_path/'review.json';path.write_bytes(r.canonical(review))
    assert h.admit(root,source,repo,api,path,r.digest(path.read_bytes()),approved=True)['status']=='ADMITTED_HISTORICAL_OBSERVATION'
    p=profiles.select(root,source,repo);rec=record_for(root,source,api,p);ident=r.remote_binding(api,p,root,rec,api.get_run(repo,77))
    assert r.verify(root,source,p,ident,paths)['tests']==24
    with pytest.raises(GitHubActionsError):p.workflow_for('workflow_dispatch')
    with pytest.raises(GitHubActionsError):r.verify(root,source,p,{**ident,'run_attempt':2},paths)
    with pytest.raises(GitHubActionsError):r.verify(root,source,p,{**ident,'repository':'other/repo'},paths)
    paths['legacy-shard-1'].write_bytes(b'forged')
    with pytest.raises(GitHubActionsError):r.verify(root,source,p,ident,paths)


@pytest.mark.parametrize('deleted,match',[
    ('tools/producer.py','producer changes'),
    ('config/tests.json','roster deletion'),
    ('tests/test_00.py','inventory'),
    ('config/components.json','marker deletion'),
    ('extension/manifest.json','component state'),
])
def test_deletion_preserves_admitted_coverage(tmp_path,monkeypatch,deleted,match):
    root,source,api,policy,path=make(tmp_path,monkeypatch)
    admit(root,source,api,path);p=profiles.select(root,source,api.repo)
    with pytest.raises(GitHubActionsError,match=match):r.validate_transition(root,source,p,{},deleted={deleted})
    r.validate_transition(root,source,p,{},deleted={'unrelated.txt'})
    with pytest.raises(GitHubActionsError,match='conflicting'):r.validate_transition(root,source,p,{deleted:b''},deleted={deleted})


def test_deleting_test_and_roster_entry_cannot_reduce_minimum(tmp_path,monkeypatch):
    root,source,api,policy,path=make(tmp_path,monkeypatch)
    admit(root,source,api,path);p=profiles.select(root,source,api.repo)
    roster=deepcopy(p.roster);roster.pop('tests/test_00.py')
    with pytest.raises(GitHubActionsError):r.validate_transition(root,source,p,{'config/tests.json':r.canonical(roster)},deleted={'tests/test_00.py'})
