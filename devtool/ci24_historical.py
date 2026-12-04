"""Data-only migration bridge for immutable named-test receipt schema v1.

An exact historical review is scoped to an existing PR/run/attempt and archive
inventory. It grants neither dispatch nor consumer source changes. Supported
schema types, not repository names, select the shared verification code.
"""
from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
import re
from pathlib import PurePosixPath

from . import ci24_receiver as r
from .launcher_v4_package import canonical, pinned_read
from .github_actions import GitHubActionsError

PROVIDER='ci24-named-receipts-v1-historical'


def review_path(root,repository,source):
    r.require(isinstance(source,str) and r.GIT.fullmatch(source),'invalid historical source')
    path=r._review_path(root,repository)
    return path.with_name(path.stem+'-'+source+'-historical.json')


def validate(root,source,repository,review):
    r.keys(review,'schema provider repository repository_id source tree workflow workflow_id branch pr_number run_id run_attempt scope producers jobs shard_artifact summary_artifact supplements archive_sha256')
    r.require(type(review['schema']) is int and review['schema']==1 and review['provider']==PROVIDER
              and isinstance(review['repository'],str) and review['repository'].casefold()==repository.casefold()
              and re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+',repository)
              and review['source']==source and review['tree']==r._tree(root,source),'historical review identity mismatch')
    r.require(all(r.positive(review[k]) for k in ('repository_id','workflow_id','pr_number','run_id','run_attempt')) and review['run_attempt']==1,'historical evidence first attempt only')
    r.require(isinstance(review['workflow'],str) and re.fullmatch(r'[A-Za-z0-9_.-]+\.ya?ml',review['workflow'])
              and isinstance(review['branch'],str) and re.fullmatch(r'[A-Za-z0-9_./-]{1,200}',review['branch'])
              and isinstance(review['scope'],str) and re.fullmatch(r'[a-z0-9-]{1,256}',review['scope']),'invalid historical identity fields')
    producers=review['producers'];r.require(isinstance(producers,dict) and 1<=len(producers)<=128 and '.github/workflows/'+review['workflow'] in producers,'missing reviewed workflow producer')
    for path,sha in producers.items():r.require(r.path_ok(path) and isinstance(sha,str) and r.HEX.fullmatch(sha) and r.digest(r._blob(root,source,path))==sha,'historical producer drift')
    jobs=review['jobs'];r.require(isinstance(jobs,list) and 25<=len(jobs)<=100 and all(isinstance(j,str) and 0<len(j)<=200 for j in jobs) and len(jobs)==len(set(jobs)),'historical job inventory invalid')
    template=review['shard_artifact'];r.require(isinstance(template,str) and re.fullmatch(r'[A-Za-z0-9_.-]+\{shard\}',template),'invalid historical shard naming')
    summary=review['summary_artifact'];r.require(isinstance(summary,str) and re.fullmatch(r'[A-Za-z0-9_.-]+',summary),'invalid historical summary naming')
    supplements=review['supplements'];r.require(isinstance(supplements,list) and len(supplements)<=8,'invalid historical supplements')
    names={};active=[];skipped=set();artifact_names={template.format(shard=i) for i in range(1,25)}|{summary}
    for spec in supplements:
        r.keys(spec,'id type artifact job component case_path test_class extension_root')
        name=spec['id'];r.require(isinstance(name,str) and r.NAME.fullmatch(name) and name not in names,'invalid supplement id');names[name]=spec
        r.require(spec['type'] in ('named-jvm-v1','named-web-xpi-v1') and isinstance(spec['artifact'],str) and re.fullmatch(r'[A-Za-z0-9_.-]+',spec['artifact']) and spec['artifact'] not in artifact_names and spec['job'] in jobs and r.path_ok(spec['case_path']),'unsupported historical supplement')
        if r.component_active(root,source,spec['component']):
            active.append(spec);artifact_names.add(spec['artifact']);r._blob(root,source,spec['case_path'])
            if spec['type']=='named-jvm-v1':r.require(isinstance(spec['test_class'],str) and re.fullmatch(r'[A-Za-z0-9_.$]+',spec['test_class']) and spec['extension_root'] is None,'invalid JVM receipt mapping')
            else:r.require(spec['test_class'] is None and r.path_ok(spec['extension_root']),'invalid Web/XPI mapping')
        else:skipped.add(spec['job'])
    digests=review['archive_sha256'];r.require(isinstance(digests,dict) and set(digests)==artifact_names and all(isinstance(x,str) and r.HEX.fullmatch(x) for x in digests.values()),'historical archive digest inventory differs')
    # Static discovery never executes consumer modules.
    from .ci24_profiles import unittest_roster
    roster=unittest_roster(root,source,named_receipts=True)
    return Profile(repository.casefold(),review,tuple(active),frozenset(skipped),roster)


@dataclass(frozen=True)
class Profile:
    repository:str
    review:dict
    active:tuple
    skipped:frozenset
    roster:list
    id:str=PROVIDER
    @property
    def policy(self):return {'repository_id':self.review['repository_id'],'routes':{'workflow_dispatch':None,'pull_request':self.route('pull_request')}}
    @property
    def pins(self):return tuple(sorted(self.review['producers'].items()))
    @property
    def workflow(self):return self.review['workflow']
    @property
    def pr_workflow(self):return self.workflow
    pr_prefix=''
    artifact_prefixes=()
    def route(self,event):
        r.require(event=='pull_request','historical observation has no dispatch authority')
        return {'workflow':self.workflow,'workflow_id':self.review['workflow_id']}
    def workflow_for(self,event='workflow_dispatch'):return self.route(event)['workflow']
    def jobs(self,event='workflow_dispatch'):self.route(event);return set(self.review['jobs'])
    def skipped_jobs(self,event):self.route(event);return set(self.skipped)
    def summary_name(self,run=0,attempt=1):return self.review['summary_artifact']
    def shard_name(self,shard,run=0,attempt=1):return self.review['shard_artifact'].format(shard=shard)
    def artifacts(self,run=0,attempt=1):return set(self.review['archive_sha256'])
    def binding(self):
        sha=r.digest(canonical(self.review))
        return {'repository_id':self.review['repository_id'],'policy_sha256':sha,'policy_review_sha256':sha}
    def check_record(self,record,raw):
        r.require(record.get('event')=='pull_request' and record.get('branch')==self.review['branch'] and record.get('pr_number')==self.review['pr_number'],'historical review permits only its original PR')
        if raw is not None:r.require(raw.get('id')==self.review['run_id'] and raw.get('run_attempt')==self.review['run_attempt'],'historical review permits only its original run/attempt')


def select(root,source,repository):
    # Absence must not change an unrelated legacy provider's behavior.
    candidate=r.state_dir()/'ci24-reviewed-policies'/(r.digest(repository.casefold().encode())+'-'+source+'-historical.json')
    if not candidate.exists() and not candidate.is_symlink():return None
    path=review_path(root,repository,source)
    return validate(root,source,repository,r._load_review(path))


def admit(root,source,repository,client,path,sha,*,approved=False):
    r.require(approved is True,'explicit historical review approval required')
    review=r.obj(pinned_read(path,sha,limit=r.MAX));profile=validate(root,source,repository,review)
    record={'repository':repository,'source_sha':source,'branch':review['branch'],'event':'pull_request','workflow':review['workflow'],'workflow_id':review['workflow_id'],'pr_number':review['pr_number'],**profile.binding()}
    raw=client.get_run(repository,review['run_id'])
    r.remote_binding(client,profile,root,record,raw)
    r.require(raw.get('status')=='completed' and raw.get('conclusion')=='success','historical run is not completed successfully')
    from .qualification_workflows import _ci24_pr_binding, _ci24_pr_run
    pr=_ci24_pr_binding(client,repository,review['pr_number'],source,review['branch']);_ci24_pr_run(client,raw,{**record,'provider':PROVIDER},pr)
    target=review_path(root,repository,source);target.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    # A private same-directory lock serializes immutable first publication.
    # Do not depend on hardlinks (restricted Android filesystems).
    import os,stat,fcntl
    from .actions_dispatch import _durable_record
    lock=target.with_suffix('.lock')
    fd=os.open(lock,os.O_RDWR|os.O_CREAT|getattr(os,'O_NOFOLLOW',0),0o600)
    with os.fdopen(fd,'rb+') as stream:
        st=os.fstat(stream.fileno());r.require(stat.S_ISREG(st.st_mode) and st.st_uid==os.getuid() and not st.st_mode&0o077,'unsafe historical review lock')
        fcntl.flock(stream,fcntl.LOCK_EX)
        if target.exists() or target.is_symlink():r.exact(r._load_review(target),review,'historical review conflict')
        else:_durable_record(target,review)
        r.exact(r._load_review(target),review,'historical review readback mismatch')
    return {'status':'ADMITTED_HISTORICAL_OBSERVATION','source':source,'run_id':review['run_id'],**profile.binding()}


def _named_cases(root,source,path,pattern):
    names=sorted(re.findall(pattern,r._blob(root,source,path).decode('utf-8'),re.M))
    r.require(len(names)>=24 and len(names)==len(set(names)),'invalid named test roster')
    return names


def _jvm(root,source,spec,files,ident):
    roster=_named_cases(root,source,spec['case_path'],r'^\s*"([a-z][a-z0-9_]+)" to \{')
    raw=files.pop('receipt.json',None);r.require(raw is not None and files,'missing JVM receipt');digests={};found=[]
    for name,xml in files.items():
        r.require(re.fullmatch(r'TEST-[A-Za-z0-9_.$-]+\.xml',name),'invalid JVM XML')
        el=r.evidence_xml(xml);cases=el.findall('testcase')
        r.require(el.tag=='testsuite' and cases and el.get('tests')==str(len(cases)) and all(el.get(k)=='0' for k in ('failures','errors','skipped')) and not any(e.tag in ('failure','error','skipped') for e in el.iter()),'failed JVM suite')
        for case in cases:
            match=re.fullmatch(r'verify\[([a-z][a-z0-9_]+)\]',case.get('name',''));r.require(match is not None and case.get('classname')==spec['test_class'],'invalid JVM case');found.append(match[1])
        digests[name]=r.digest(xml)
    r.require(sorted(found)==roster,'JVM test roster mismatch')
    data={'cases':roster,'test_count':len(roster),'xml_sha256':digests};r.exact(r.obj(raw),{'schema_version':1,'identity':ident,'status':'PASS',**data},'JVM receipt differs')
    return data,r.digest(raw)


def _web(root,source,spec,files,ident):
    r.require(set(files)=={'receipt.json','extension.xpi','results.json'},'Web evidence inventory mismatch')
    roster=_named_cases(root,source,spec['case_path'],r'^test\("([a-z][a-z0-9_]+)",')
    r.exact(r.obj(files['results.json']),{'schema_version':1,'cases':[{'name':n,'status':'PASS'} for n in roster]},'Web case roster mismatch')
    ext=spec['extension_root'];rows=r._regular_rows(root,source,ext)
    static={'manifest.json':ext+'/manifest.json'}|{p[len(ext)+1:]:p for p in rows if p.startswith(ext+'/ui/') and '/' not in p[len(ext+'/ui/'): ]}
    built={'build/'+PurePosixPath(p).stem+'.js' for p in rows if p.startswith(ext+'/src/') and p.endswith('.ts') and '/' not in p[len(ext+'/src/'): ]}
    packaged=r._archive(BytesIO(files['extension.xpi']));r.require(set(packaged)==set(static)|built,'XPI member inventory differs')
    for member,path in static.items():r.require(packaged[member]==r._blob(root,source,path),'XPI static source drift')
    data={'cases':roster,'test_count':len(roster),'result_sha256':r.digest(files['results.json']),'xpi_sha256':r.digest(files['extension.xpi']),'xpi_members':{n:r.digest(b) for n,b in packaged.items()},'signed':False}
    r.exact(r.obj(files['receipt.json']),{'schema_version':1,'identity':ident,'status':'PASS',**data},'Web/XPI receipt differs')
    return data,r.digest(files['receipt.json'])


def verify(root,source,profile,identity,archives):
    """Independently reconstruct aggregate from exact archived v1 evidence."""
    try:
        review=profile.review;profile.check_record({'event':identity['event'],'branch':identity['branch'],'pr_number':identity['pr_number']},{'id':identity['run_id'],'run_attempt':identity['run_attempt']})
        r.require(identity['commit']==source==review['source'] and identity['tree']==review['tree'] and identity['repository_id']==review['repository_id'],'historical evidence source mismatch')
        r.require(set(archives)==profile.artifacts(),'historical archive inventory mismatch')
        for name,path in archives.items():r.require(path.stat().st_size<=32*1024*1024 and r.digest(path.read_bytes())==review['archive_sha256'][name],'historical archive digest mismatch')
        ident={'repository':review['repository'],'source_sha':source,'source_tree':review['tree'],'run_id':review['run_id'],'run_attempt':review['run_attempt'],'scope':review['scope']}
        digests={};names=profile.roster
        for i in range(1,25):
            files=r._archive(archives[profile.shard_name(i)]);r.require(set(files)=={'receipt.json'},'unexpected shard archive members');raw=files['receipt.json'];chosen=names[i-1::24]
            r.exact(r.obj(raw),{'schema_version':1,'identity':ident,'shard':i,'tests':chosen,'status':'PASS','ran':len(chosen),'failures':0,'errors':0,'skips':0,'expected_failures':0,'unexpected_successes':0},'historical shard receipt differs');digests[str(i)]=r.digest(raw)
        summary={'schema_version':1,'identity':ident,'status':'PASS','shards':24,'test_count':len(names),'receipt_sha256':digests,'release_qualified':False};total=len(names)
        for spec in profile.active:
            verifier={'named-jvm-v1':_jvm,'named-web-xpi-v1':_web}[spec['type']]
            data,sha=verifier(root,source,spec,r._archive(archives[spec['artifact']]),ident);name=spec['id'];summary[name]=data;summary[name+'_receipt_sha256']=sha;total+=data['test_count']
        files=r._archive(archives[profile.summary_name()]);r.require(set(files)=={'summary.json'},'historical summary inventory differs');r.exact(r.obj(files['summary.json']),summary,'historical aggregate differs')
        return {'tests':total,'python_tests':len(names),'supplemental_tests':total-len(names),'modules':len({n.rsplit('.',2)[0] for n in names}),'summary_json_sha256':r.digest(files['summary.json']),**profile.binding()}
    except (ValueError,TypeError,KeyError,RuntimeError,SyntaxError) as exc:
        if isinstance(exc,GitHubActionsError):raise
        raise GitHubActionsError('CI24 receiver: malformed historical evidence') from exc
