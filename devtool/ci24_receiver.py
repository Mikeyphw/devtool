"""Repository-neutral, data-only CI24 v2 receipt verification.

The consumer owns evidence production. An independently pinned local review
admits exact policy/producer bytes and a non-reducible baseline inventory.
No consumer scripts, plugins, or workflow YAML are executed by this receiver.
"""
from __future__ import annotations

from dataclasses import dataclass
from fnmatch import fnmatchcase
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
from zipfile import ZipFile, BadZipFile
from xml.etree import ElementTree as ET

from .github_actions import GitHubActionsError
from .launcher_v4_package import canonical, strict_json, pinned_read
from .native_source_identity import git_bytes
from .xdg import state_dir

PROVIDER = 'ci24-evidence-v2'
DECLARATION = 'config/delivery-ci24.json'
HEX = re.compile(r'[a-f0-9]{64}\Z')
GIT = re.compile(r'[a-f0-9]{40}\Z')
REVIEW_FIELDS = 'schema repository repository_id source tree policy_sha256 producers minimum_roster minimum_supplements minimum_active predecessor_sha256'
NAME = re.compile(r'[a-z][a-z0-9-]{0,47}\Z')
MAX = 8 * 1024 * 1024


def require(ok, message):
    if not ok:
        raise GitHubActionsError('CI24 receiver: ' + message)


def digest(value):
    return hashlib.sha256(value).hexdigest()


def exact(actual, expected, message):
    require(canonical(actual) == canonical(expected), message)


def path_ok(value):
    return (isinstance(value, str) and 0 < len(value) <= 256 and '\\' not in value
            and not any(ord(c) < 32 for c in value) and not value.startswith(('/', '-'))
            and all(p not in ('', '.', '..', '.git') for p in value.split('/')))


def positive(value):
    return type(value) is int and value > 0


def obj(raw):
    try:
        return strict_json(raw)
    except (ValueError, RuntimeError, TypeError, UnicodeError) as exc:
        raise GitHubActionsError('CI24 receiver: malformed JSON') from exc


def keys(value, names):
    require(isinstance(value, dict) and set(value) == set(names.split()), 'unexpected policy or receipt fields')


def _blob(root, source, path):
    from .ci24_profiles import blob
    return blob(root, source, path, limit=MAX)


def _tree(root, source):
    return git_bytes(root, 'rev-parse', source+'^{tree}').decode().strip()


def _regular_rows(root, source, prefix):
    from .ci24_profiles import tree_entries
    rows = tree_entries(root, source, prefix)
    require(all(path_ok(p) and r[0] in ('100644', '100755') and r[1] == 'blob' for p,r in rows.items()),
            'unsafe committed source inventory')
    return rows


def _inventory_spec(spec):
    keys(spec, 'root pattern roster')
    require(path_ok(spec['root']) and path_ok(spec['roster']) and isinstance(spec['pattern'], str)
            and 0<len(spec['pattern'])<=100 and '/' not in spec['pattern'], 'invalid inventory rule')

def _inventory(root, source, spec, minimum=1, *, payload=None, deleted=frozenset()):
    _inventory_spec(spec)
    rows = _regular_rows(root, source, spec['root'])
    payload=payload or {}
    require(spec['roster'] not in deleted, 'test roster deletion requires separate review')
    paths = sorted(p for p in (set(rows)|set(payload))-deleted if p.startswith(spec['root']+'/') and fnmatchcase(PurePosixPath(p).name,spec['pattern']))
    roster = obj(payload[spec['roster']] if spec['roster'] in payload else _blob(root, source, spec['roster']))
    require(0<len(paths)<=20000 and set(roster)==set(paths), 'committed test inventory incomplete or extra')
    cases = set()
    for path in paths:
        values = roster[path]
        require(isinstance(values,list) and 0<len(values)<=20000 and all(isinstance(v,str) and 0<len(v)<=512 and not any(ord(c)<32 for c in v) for v in values), 'invalid test identities')
        require(values==sorted(set(values)) and not cases.intersection(values), 'duplicate or unordered test identities')
        cases.update(values)
    require(minimum<=len(cases)<=200000, 'test roster outside coverage bounds')
    return roster


def _condition(root, source, spec, payload, deleted=frozenset()):
    return component_active(root,source,spec.get('condition'),payload=payload,deleted=deleted)

def component_active(root,source,marker,*,payload=None,deleted=frozenset()):
    if marker is None:return True
    keys(marker,'path key active inactive source_root')
    require(path_ok(marker['path']) and path_ok(marker['source_root']) and isinstance(marker['key'],str)
            and isinstance(marker['active'],str) and isinstance(marker['inactive'],str) and marker['active']!=marker['inactive'],'invalid component rule')
    payload=payload or {}
    require(marker['path'] not in deleted, 'component marker deletion requires separate review')
    value=obj(payload[marker['path']] if marker['path'] in payload else _blob(root,source,marker['path'])).get(marker['key'])
    require(value in (marker['active'],marker['inactive']),'unknown component state')
    present=bool(set(_regular_rows(root,source,marker['source_root']))-deleted) or any(p.startswith(marker['source_root']+'/') for p in payload)
    require(present==(value==marker['active']),'component state hides or lacks committed source')
    return present


def _policy(root, source, repository, value, *, payload=None, deleted=frozenset()):
    payload=payload or {}
    keys(value, 'schema provider repository repository_id routes producers inventory supplements')
    require(type(value['schema']) is int and value['schema']==2 and value['provider']==PROVIDER
            and isinstance(value['repository'],str) and value['repository'].casefold()==repository.casefold()
            and re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+',repository) and positive(value['repository_id']), 'policy identity mismatch')
    routes = value['routes'];keys(routes, 'workflow_dispatch pull_request')
    require(any(v is not None for v in routes.values()), 'no admitted route')
    producers=value['producers']
    require(isinstance(producers,list) and 0<len(producers)<=128 and all(path_ok(p) for p in producers) and producers==sorted(set(producers)), 'invalid producer roster')
    for event,route in routes.items():
        if route is None: continue
        keys(route,'workflow workflow_id mode prefix required_jobs')
        require(isinstance(route['workflow'],str) and re.fullmatch(r'[A-Za-z0-9_.-]+\.ya?ml',route['workflow'])
                and '.github/workflows/'+route['workflow'] in producers and positive(route['workflow_id']), 'workflow not independently reviewable')
        require(route['mode'] in ('standalone','integrated') and (event=='pull_request' or route['mode']=='standalone')
                and isinstance(route['prefix'],str) and len(route['prefix'])<=80 and not any(ord(c)<32 for c in route['prefix'])
                and bool(route['prefix'])==(route['mode']=='integrated'), 'invalid execution mode')
        jobs=route['required_jobs'];require(isinstance(jobs,list) and len(jobs)<=100 and all(isinstance(n,str) and 0<len(n)<=200 for n in jobs) and len(jobs)==len(set(jobs)), 'invalid additional jobs')
    require(not set(producers).intersection(deleted), 'producer deletion requires separate review')
    roster=_inventory(root,source,value['inventory'],24,payload=payload,deleted=deleted)
    supplements=value['supplements'];require(isinstance(supplements,list) and len(supplements)<=24, 'invalid supplement inventory')
    names=set();supp_rosters={};active=[]
    for spec in supplements:
        require(isinstance(spec,dict),'invalid supplement')
        keys(spec,'id type inventory members'+(' condition' if 'condition' in spec else ''))
        name=spec['id'];require(isinstance(name,str) and NAME.fullmatch(name) and name not in names and name!='summary' and not name.startswith('shard-'), 'invalid supplemental identity');names.add(name)
        require(spec['type'] in ('junit-v1','source-zip-v1'), 'unsupported evidence schema')
        enabled=_condition(root,source,spec,payload,deleted)
        if enabled:active.append(name)
        if spec['type']=='junit-v1':
            require(spec['members']=={},'unexpected JUnit members');_inventory_spec(spec['inventory'])
            if enabled:supp_rosters[name]=_inventory(root,source,spec['inventory'],payload=payload,deleted=deleted)
        else:
            require(spec['inventory'] is None and isinstance(spec['members'],dict) and 0<len(spec['members'])<=512 and all(path_ok(k) and path_ok(v) for k,v in spec['members'].items()), 'invalid source-bound archive map')
            require(len({p.casefold() for p in spec['members']})==len(spec['members']), 'ambiguous archive member paths')
            if enabled:
                for source_path in spec['members'].values():
                    require(source_path not in deleted, 'supplement source deletion requires separate review')
                    if source_path not in payload:_blob(root,source,source_path)
    pins={p:digest(payload[p] if p in payload else _blob(root,source,p)) for p in producers}
    return roster,supp_rosters,pins,sorted(active)


def _review_path(root, repository):
    parent=state_dir()/'ci24-reviewed-policies'
    # The review is operator state, never a consumer-controlled committed file.
    require(not parent.resolve().is_relative_to(root.resolve()),'review state must be outside consumer checkout')
    require(not parent.is_symlink(),'unsafe review directory')
    if parent.exists():
        st=parent.stat();require(stat.S_ISDIR(st.st_mode) and st.st_uid==os.getuid() and not st.st_mode&0o077,'review directory is not private')
    return parent/(digest(repository.casefold().encode())+'.json')


def _load_review(path):
    try:
        fd=os.open(path,os.O_RDONLY|os.O_NONBLOCK|getattr(os,'O_NOFOLLOW',0))
        with os.fdopen(fd,'rb') as stream:
            st=os.fstat(stream.fileno());require(stat.S_ISREG(st.st_mode) and st.st_uid==os.getuid() and not st.st_mode&0o077 and 0<st.st_size<=MAX,'unsafe local review')
            raw=stream.read(MAX+1)
        return obj(raw)
    except FileNotFoundError:
        raise GitHubActionsError('CI24 receiver: independent policy review not admitted') from None


def _review_value(root,source,repository,policy):
    roster,supp,pins,active=_policy(root,source,repository,policy)
    return {'schema':2,'repository':repository.casefold(),'repository_id':policy['repository_id'],
            'source':source,'tree':_tree(root,source),'policy_sha256':digest(_blob(root,source,DECLARATION)),
            'producers':pins,'minimum_roster':roster,'minimum_supplements':supp,'minimum_active':active}


def _superset(current, minimum):
    return isinstance(minimum,dict) and all(p in current and isinstance(v,list) and set(v)<=set(current[p]) for p,v in minimum.items())


def verify_remote_source(client, repository, repo_id, source, tree):
    require(bool(getattr(client,'_token',None)), 'authenticated repository observation required')
    remote=client.repository(repository)
    require(type(remote.get('id')) is int and remote['id']==repo_id and remote.get('default_branch')=='main' and str(remote.get('full_name','')).casefold()==repository.casefold(),'numeric repository or base identity mismatch')
    commit=client._get(f'/repos/{repository}/git/commits/{source}')
    require(commit.get('sha')==source and isinstance(commit.get('tree'),dict) and commit['tree'].get('sha')==tree,'remote commit/tree mismatch')


def admit(root,source,repository,client,review_path,review_sha256,*,approved=False):
    """Explicit owner admission of a separately reviewed, hash-pinned record."""
    require(approved is True,'explicit policy approval required')
    review=obj(pinned_read(review_path,review_sha256,limit=MAX))
    from . import ci24_historical
    if review.get('provider')==ci24_historical.PROVIDER:
        return ci24_historical.admit(root,source,repository,client,review_path,review_sha256,approved=approved)
    policy=obj(_blob(root,source,DECLARATION)); expected=_review_value(root,source,repository,policy)
    keys(review,REVIEW_FIELDS)
    previous=review['predecessor_sha256'];require(previous is None or isinstance(previous,str) and HEX.fullmatch(previous),'invalid review predecessor')
    exact(review,{**expected,'predecessor_sha256':previous},'review not bound to exact source, policy and producer bytes')
    from .ci24_shard_reuse import config as shard_config
    shard_config(root,source,Profile(repository.casefold(),policy,review,expected['minimum_roster'],
                                    expected['minimum_supplements'],tuple(expected['minimum_active'])))
    verify_remote_source(client,repository,policy['repository_id'],source,expected['tree'])
    for route in policy['routes'].values():
        if route is None:continue
        remote=client.workflow(repository,route['workflow'])
        require(remote.get('id')==route['workflow_id'] and remote.get('path')=='.github/workflows/'+route['workflow'] and remote.get('state')=='active','reviewed workflow identity mismatch')
    path=_review_path(root,repository);path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    import fcntl
    lock=path.with_suffix('.lock')
    fd=os.open(lock,os.O_RDWR|os.O_CREAT|getattr(os,'O_NOFOLLOW',0),0o600)
    with os.fdopen(fd,'rb+') as stream:
        st=os.fstat(stream.fileno());require(stat.S_ISREG(st.st_mode) and st.st_uid==os.getuid() and not st.st_mode&0o077,'unsafe policy lock')
        fcntl.flock(stream,fcntl.LOCK_EX)
        if path.exists() or path.is_symlink():
            old=_load_review(path)
            if canonical(old)==canonical(review): return {'status':'ALREADY_ADMITTED','review_sha256':digest(canonical(old))}
            require(previous==digest(canonical(old)),'policy transition predecessor mismatch')
            keys(old,REVIEW_FIELDS)
            require(old['repository_id']==review['repository_id'] and _ancestor(root,old['source'],source), 'policy transition is not a descendant of the admitted baseline')
            _minimum_coverage(review['minimum_roster'],review['minimum_supplements'],review['minimum_active'],old)
            prior_policy=obj(_blob(root,old['source'],DECLARATION))
            for event,route in prior_policy['routes'].items():
                require(route is None or policy['routes'][event] is not None, 'required route removed')
                if route is not None:
                    require(set(route['required_jobs'])<=set(policy['routes'][event]['required_jobs']), 'required job removed')
            prior_specs={x['id']:x for x in prior_policy['supplements']}
            next_specs={x['id']:x for x in policy['supplements']}
            require(all(n in next_specs and spec['type']==next_specs[n]['type'] for n,spec in prior_specs.items()),'required evidence type removed')
            history=path.with_name(path.stem+'-'+previous+'.json')
            if history.exists() or history.is_symlink():exact(_load_review(history),old,'historical review mismatch')
            else:
                from .actions_dispatch import _durable_record
                _durable_record(history,old)
        else:require(previous is None,'missing predecessor review')
        from .actions_dispatch import _durable_record
        _durable_record(path,review)
        exact(_load_review(path),review,'review publication readback mismatch')
    return {'status':'ADMITTED','review_sha256':digest(canonical(review)),'source':source,'policy_sha256':expected['policy_sha256']}


@dataclass(frozen=True)
class Profile:
    repository: str
    policy: dict
    review: dict
    roster: dict
    supplemental_rosters: dict
    active: tuple[str,...]
    id: str = PROVIDER

    @property
    def pins(self): return tuple(sorted(self.review['producers'].items()))+((DECLARATION,self.review['policy_sha256']),)
    @property
    def workflow(self):
        route=self.policy['routes']['workflow_dispatch'] or self.policy['routes']['pull_request']
        return route['workflow']
    @property
    def pr_workflow(self):
        route=self.policy['routes']['pull_request'];return route['workflow'] if route else None
    @property
    def pr_prefix(self):
        route=self.policy['routes']['pull_request'];return route['prefix'] if route else ''
    @property
    def artifact_prefixes(self): return ('ci24-v2-',) if self.pr_prefix else ()
    def route(self,event):
        route=self.policy['routes'].get(event);require(route is not None,'event not reviewed');return route
    def workflow_for(self,event='workflow_dispatch'):return self.route(event)['workflow']
    def jobs(self,event='workflow_dispatch'):
        route=self.route(event);prefix=route['prefix']
        names={prefix+f'CI24 shard {i}/24' for i in range(1,25)}|{prefix+'CI24 aggregate'}|{prefix+'CI24 evidence '+s['id'] for s in self.policy['supplements']}
        require(not names.intersection(route['required_jobs']),'ambiguous job inventory')
        return names|set(route['required_jobs'])
    def skipped_jobs(self,event):
        prefix=self.route(event)['prefix']
        return {prefix+'CI24 evidence '+s['id'] for s in self.policy['supplements'] if s['id'] not in self.active}
    def summary_name(self,run=0,attempt=1):return f'ci24-v2-{run}-{attempt}-summary'
    def shard_name(self,shard,run=0,attempt=1):return f'ci24-v2-{run}-{attempt}-shard-{shard}'
    def artifacts(self,run=0,attempt=1):return {self.shard_name(i,run,attempt) for i in range(1,25)}|{self.summary_name(run,attempt)}|{f'ci24-v2-{run}-{attempt}-{s["id"]}' for s in self.policy['supplements'] if s['id'] in self.active}
    def binding(self):return {'repository_id':self.policy['repository_id'],'policy_sha256':self.review['policy_sha256'],'policy_review_sha256':digest(canonical(self.review))}


def _ancestor(root, earlier, later):
    require(isinstance(earlier,str) and GIT.fullmatch(earlier) and isinstance(later,str) and GIT.fullmatch(later),'invalid policy source')
    return git_bytes(root,'merge-base',earlier,later).decode().strip()==earlier


def _minimum_coverage(roster,supp,active,review):
    require(_superset(roster,review['minimum_roster']) and set(review['minimum_active'])<=set(active)
            and set(review['minimum_supplements'])<=set(supp)
            and all(_superset(supp[n],r) for n,r in review['minimum_supplements'].items()),'unapproved test or evidence coverage reduction')


def _matching_review(root,source,repository,value,pins):
    path=_review_path(root,repository);review=_load_review(path)
    policy_sha=digest(_blob(root,source,DECLARATION))
    # Historical reviews are immutable and can be used only for a source
    # preceding the current approved transition. A new head cannot select an
    # old weaker policy simply by restoring old committed bytes.
    seen=set()
    while True:
        keys(review,REVIEW_FIELDS)
        require(type(review['schema']) is int and review['schema']==2 and review['repository']==repository.casefold()
                and type(review['repository_id']) is int and review['repository_id']==value['repository_id'], 'review identity mismatch')
        require(_tree(root,review['source'])==review['tree'],'review tree mismatch')
        if review['policy_sha256']==policy_sha and review['producers']==pins and _ancestor(root,review['source'],source):
            return review
        previous=review['predecessor_sha256']
        require(isinstance(previous,str) and HEX.fullmatch(previous) and previous not in seen and len(seen)<64
                and source!=review['source'] and _ancestor(root,source,review['source']),'reviewed policy or producer drift')
        seen.add(previous)
        review=_load_review(path.with_name(path.stem+'-'+previous+'.json'))
        require(digest(canonical(review))==previous,'historical review digest mismatch')


def forbid_legacy_downgrade(root,source,repository):
    """An admitted v2 policy cannot be removed to regain a legacy route."""
    candidate=state_dir()/'ci24-reviewed-policies'/(digest(repository.casefold().encode())+'.json')
    if not candidate.exists() and not candidate.is_symlink():return
    path=_review_path(root,repository)
    review=_load_review(path);keys(review,REVIEW_FIELDS)
    require(review['repository']==repository.casefold(),'review identity mismatch')
    # Only an actual ancestor preceding the v2 admission may use the historical lane.
    require(source!=review['source'] and _ancestor(root,source,review['source']),'admitted v2 policy removed or downgraded')


def select(root,source,repository,value):
    roster,supp,pins,active=_policy(root,source,repository,value)
    review=_matching_review(root,source,repository,value,pins)
    _minimum_coverage(roster,supp,active,review)
    profile = Profile(repository.casefold(),value,review,roster,supp,tuple(active))
    from .ci24_shard_reuse import config as shard_config
    shard_config(root,source,profile)
    return profile


def validate_transition(root,source,profile,payload,*,deleted=frozenset()):
    """Check exact prospective inventory, retaining the admitted minimum coverage."""
    deleted=set(deleted)
    require(not set(payload).intersection(deleted),'conflicting payload and deletion roster')
    require(not (set(payload)|deleted).intersection(dict(profile.pins)),'policy or producer changes need separate review')
    roster,supp,pins,active=_policy(root,source,profile.repository,profile.policy,payload=payload,deleted=deleted)
    require(pins==profile.review['producers'],'producer drift')
    _minimum_coverage(roster,supp,active,{'minimum_roster':profile.roster,
        'minimum_active':list(profile.active),'minimum_supplements':profile.supplemental_rosters})
    return roster


def is_protocol(profile):
    from .ci24_historical import Profile as HistoricalProfile
    return isinstance(profile,(Profile,HistoricalProfile))

def remote_binding(client,profile,root,record,raw=None):
    if hasattr(profile,'check_record'):profile.check_record(record,raw)
    for k,v in profile.binding().items():exact(record.get(k),v,'durable policy binding differs')
    source=record['source_sha'];tree=_tree(root,source);repo=record['repository'];event=record.get('event','workflow_dispatch');route=profile.route(event)
    require(record['workflow_id']==route['workflow_id'] and record['workflow']==route['workflow'],'unreviewed workflow binding')
    verify_remote_source(client,repo,profile.policy['repository_id'],source,tree)
    workflow=client.workflow(repo,route['workflow'])
    require(workflow.get('id')==route['workflow_id'] and workflow.get('path')=='.github/workflows/'+route['workflow'] and workflow.get('state')=='active','remote workflow binding differs')
    if raw is None:return None
    for field in ('repository','head_repository'):
        value=raw.get(field);require(isinstance(value,dict) and type(value.get('id')) is int and value['id']==profile.policy['repository_id'] and str(value.get('full_name','')).casefold()==repo.casefold(),'run repository identity mismatch')
    require(record.get('run_id') in (None,raw.get('id')) and record.get('run_attempt') in (None,raw.get('run_attempt')),'durable run or attempt differs')
    require(positive(raw.get('id')) and positive(raw.get('run_attempt')) and raw.get('path')=='.github/workflows/'+route['workflow'] and raw.get('head_sha')==source and raw.get('head_branch')==record['branch'] and raw.get('event')==event and raw.get('workflow_id')==route['workflow_id'],'run binding mismatch')
    return {'repository':repo.casefold(),'repository_id':profile.policy['repository_id'],'commit':source,'tree':tree,
            'workflow_id':route['workflow_id'],'workflow_path':'.github/workflows/'+route['workflow'],'event':event,'branch':record['branch'],
            'pr_number':record.get('pr_number'),'run_id':raw['id'],'run_attempt':raw['run_attempt'],'policy_sha256':profile.binding()['policy_sha256']}


def _archive(path, *, limit=MAX):
    try:
        with ZipFile(path) as z:
            out={};seen=set();size=0
            require(0<len(z.infolist())<=4096,'archive member count outside bound')
            for info in z.infolist():
                n=info.filename;key=n.casefold();kind=stat.S_IFMT(info.external_attr>>16)
                require(path_ok(n) and key not in seen and kind in (0,stat.S_IFREG) and not info.flag_bits&1 and 0<info.file_size<=limit,'unsafe evidence archive member')
                require(info.file_size<=1024*1024 or info.file_size<=1000*max(1,info.compress_size),'unsafe compression')
                seen.add(key);size+=info.file_size;require(size<=32*1024*1024,'expanded evidence exceeds bound');out[n]=z.read(info)
            return out
    except (BadZipFile,OSError,ValueError,RuntimeError) as exc:
        raise GitHubActionsError('CI24 receiver: malformed evidence archive') from exc


def evidence_xml(raw):
    require(len(raw)<=MAX,'oversized XML')
    try:
        text=raw.decode('utf-8',errors='strict')
        require('\x00' not in text and '<!DOCTYPE' not in text.upper() and '<!ENTITY' not in text.upper(),'unsafe XML')
        return ET.fromstring(text)
    except (ET.ParseError,UnicodeError,ValueError) as exc:raise GitHubActionsError('CI24 receiver: invalid XML') from exc


def _junit(raw, expected):
    root=evidence_xml(raw)
    suites=[root] if root.tag=='testsuite' else list(root) if root.tag=='testsuites' else []
    require(suites and all(s.tag=='testsuite' for s in suites),'invalid JUnit suite')
    actual=[]
    for suite in suites:
        cases=suite.findall('testcase');require(cases and suite.get('tests')==str(len(cases)) and all(suite.get(k)=='0' for k in ('errors','failures','skipped')),'incomplete or failed JUnit suite')
        require(not any(e.tag in ('failure','error','skipped') for e in suite.iter()),'nonpassing JUnit case')
        for case in cases:
            require(bool(case.get('classname')) and bool(case.get('name')),'missing case identity');actual.append(case.get('classname')+'::'+case.get('name'))
    require(sorted(actual)==expected,'JUnit case inventory mismatch')
    return len(actual)


def _verify_test_archive(files, identity, units, roster, label):
    require('receipt.json' in files,'missing receipt')
    row=obj(files['receipt.json']);members={};total=0
    for i,unit in enumerate(units):
        name=f'unit-{i+1}.xml';require(name in files,'missing JUnit evidence');raw=files[name]
        total+=_junit(raw,roster[unit]);members[name]=digest(raw)
    require(set(files)=={'receipt.json',*members},'unexpected test evidence member')
    expected={'schema':2,'identity':identity,'label':label,'status':'PASS','units':units,'tests':total,'members':members}
    exact(row,expected,'test receipt does not match independently verified evidence')
    return total,digest(files['receipt.json'])


def partition(roster):
    """Deterministic language-neutral case partition, including small module rosters."""
    groups=[{} for _ in range(24)]
    for i,(case,path) in enumerate(sorted((case,path) for path,cases in roster.items() for case in cases)):
        groups[i%24].setdefault(path,[]).append(case)
    require(all(groups),'empty required shard')
    return groups


def verify_identity(root,source,profile,identity):
    route=profile.route(identity.get('event'))
    require(identity.get('repository')==profile.repository and identity.get('repository_id')==profile.policy['repository_id']
            and identity.get('commit')==source and identity.get('tree')==_tree(root,source)
            and identity.get('workflow_id')==route['workflow_id'] and identity.get('workflow_path')=='.github/workflows/'+route['workflow']
            and identity.get('policy_sha256')==profile.binding()['policy_sha256']
            and positive(identity.get('run_id')) and positive(identity.get('run_attempt'))
            and isinstance(identity.get('branch'),str) and bool(identity['branch'])
            and (positive(identity.get('pr_number')) if identity['event']=='pull_request' else identity.get('pr_number') is None),'evidence identity differs from reviewed source/route')


def verify(root,source,profile,identity,archives,*,client=None):
    verify_identity(root,source,profile,identity)
    from . import ci24_historical
    if isinstance(profile,ci24_historical.Profile):return ci24_historical.verify(root,source,profile,identity,archives)
    run,attempt=identity['run_id'],identity['run_attempt']
    require(set(archives)==profile.artifacts(run,attempt),'unexpected evidence inventory')
    roster=profile.roster;receipts={};total=0
    groups=partition(roster)
    from . import ci24_shard_reuse
    reuse_config=ci24_shard_reuse.config(root,source,profile)
    from .qualification_trust import guard, reviewed_ci24
    reviewed = reviewed_ci24(root,source,profile)
    archive_digests = {}
    def verified_archive(name):
        path = Path(archives[name])
        with path.open('rb') as stream:
            info = os.fstat(stream.fileno())
            require(stat.S_ISREG(info.st_mode) and info.st_size <= 64*1024*1024, 'unsafe compressed archive')
            raw = stream.read(info.st_size+1)
            after = os.fstat(stream.fileno())
            require(len(raw)==info.st_size and (info.st_size,info.st_mtime_ns,info.st_ctime_ns)==(after.st_size,after.st_mtime_ns,after.st_ctime_ns), 'archive changed during verification')
        archive_digests[name] = digest(raw)
        guard(profile.policy['repository_id'], identity, archive_digests[name], reviewed=reviewed)
        return _archive(BytesIO(raw))
    reused=[]; shard_provenance={}; failed={}; preserved=[]
    for n,group in enumerate(groups,1):
        name=profile.shard_name(n,run,attempt)
        if reuse_config is not None:
            # Reconcile all independently isolated shard proofs when the exact
            # archive roster is present. An incomplete campaign never reaches
            # the aggregate PASS path; old evidence is not promoted.
            from .source_reuse import ERRORS, invalidation_reason
            try:
                files=verified_archive(name)
                count,sha,provenance=ci24_shard_reuse.verify(root,source,profile,identity,n,files,client)
            except ERRORS as exc:
                failed[n]=invalidation_reason(exc)
                continue
            shard_provenance[str(n)]=provenance
            preserved.append(n)
            if provenance['origin'] is not None:reused.append(n)
        else:
            files=verified_archive(name)
            count,sha=_verify_test_archive(files,identity,sorted(group),group,f'shard-{n}')
        receipts[name]=sha;total+=count
    if failed:
        raise ci24_shard_reuse.CI24ShardInvalidation(failed, preserved)
    supplement_count=0
    for spec in profile.policy['supplements']:
        label=spec['id']
        if label not in profile.active:continue
        name=f'ci24-v2-{run}-{attempt}-{label}';files=verified_archive(name)
        if spec['type']=='junit-v1':
            sr=profile.supplemental_rosters[label];count,sha=_verify_test_archive(files,identity,sorted(sr),sr,label);supplement_count+=count
        else:
            require(set(files)=={'receipt.json','package.zip'},'archive supplement inventory mismatch')
            packaged=_archive(BytesIO(files['package.zip']));require(set(packaged)==set(spec['members']),'package member inventory differs')
            for member,path in spec['members'].items():require(packaged[member]==_blob(root,source,path),'packaged source bytes differ')
            exact(obj(files['receipt.json']),{'schema':2,'identity':identity,'label':label,'status':'PASS','package_sha256':digest(files['package.zip']),'members':{n:digest(b) for n,b in packaged.items()},'release_qualified':False},'package receipt mismatch');sha=digest(files['receipt.json'])
        receipts[name]=sha
    files=verified_archive(profile.summary_name(run,attempt));require(set(files)=={'summary.json'},'unexpected summary members')
    summary={'schema':2,'identity':identity,'status':'PASS','shards':24,'tests':total,'supplemental_tests':supplement_count,
             'inventory_sha256':digest(canonical(roster)),'receipt_sha256':receipts,'device_qualified':False,'release_qualified':False}
    exact(obj(files['summary.json']),summary,'aggregate receipt mismatch')
    guard(profile.policy['repository_id'], identity, profile.binding(), archive_digests, receipts, shard_provenance, reviewed=reviewed_ci24(root,source,profile))
    return {'tests':total,'supplemental_tests':supplement_count,'modules':len(roster),'summary_json_sha256':digest(files['summary.json']),**profile.binding(),**({'shards_reused':reused,'shards_fresh':[n for n in range(1,25) if n not in reused], 'shard_provenance':shard_provenance} if reuse_config is not None else {})}
