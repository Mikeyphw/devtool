"""Reviewed CI24 route descriptions; source inspection never imports consumer code.

Workflow names are not authority. An unknown, ambiguous or changed provider is
not admitted merely because its YAML advertises 24 shards. Transport, dispatch,
run correlation and durable receipts remain in qualification_workflows.
"""
from __future__ import annotations

from dataclasses import dataclass
import ast
import hashlib
import re
from pathlib import Path
from zipfile import ZipFile, BadZipFile
import xml.etree.ElementTree as ET

from .github_actions import GitHubActionsError
from .native_source_identity import git_bytes
from .native_runtime_preflight import NativePreflightError
from .launcher_v4_package import CI24_BLOBS, strict_json


@dataclass(frozen=True)
class Profile:
    id: str
    repository: str
    workflow: str
    job_template: str
    shard_template: str
    summary_job: str
    summary_artifact: str
    extra_jobs: tuple[str, ...]
    extra_artifacts: tuple[str, ...]
    pins: tuple[tuple[str, str], ...]

    pr_workflow: str | None = None
    pr_prefix: str = ''
    pr_required_jobs: tuple[str, ...] = ()
    pr_skipped_jobs: tuple[str, ...] = ()
    artifact_prefixes: tuple[str, ...] = ()

    def workflow_for(self, event='workflow_dispatch'):
        return (self.pr_workflow or self.workflow) if event=='pull_request' else self.workflow

    def jobs(self, event='workflow_dispatch'):
        names={self.job_template.format(shard=i) for i in range(1,25)}|{self.summary_job,*self.extra_jobs}
        if event=='pull_request' and self.pr_prefix:
            return {self.pr_prefix+n for n in names}|set(self.pr_required_jobs)
        return names

    def skipped_jobs(self, event):
        return set(self.pr_skipped_jobs) if event=='pull_request' else set()

    def summary_name(self, run=0):
        return self.summary_artifact.format(run=run,attempt=1)

    def shard_name(self, shard, run=0):
        return self.shard_template.format(shard=shard,run=run,attempt=1)

    def artifacts(self, run=0):
        return {self.shard_name(i,run) for i in range(1,25)}|{self.summary_name(run),*(n.format(run=run,attempt=1) for n in self.extra_artifacts)}


DEVTOOL=Profile('devtool-ci24-v1','mikeyphw/devtool','devtool-full-repository-pytest.yml',
    'Python 3.13 / shard {shard}/24','devtool-full-shard-{shard}',
    'Summarize all 24 shards (fail closed)','devtool-full-pytest-summary',(),(),tuple(sorted(CI24_BLOBS.items())))
ICERAVEN=Profile('iceravenx-ci24-v1','mikeyphw/iceravenx','iceravenx-ci24.yml',
    'Foundation regression / shard {shard}/24','iceravenx-ci24-shard-{shard}',
    'IceravenX CI24 required aggregate','iceravenx-ci24-summary',
    ('Exact source and foundation contract','Core JVM behavioral regression'),('iceravenx-ci24-jvm',),(
        ('.github/workflows/iceravenx-ci24.yml','f1b5bdbf6c6882c90fad1eec698165fa905dc5f3'),
        ('tools/qa.py','14a51e1e7512f763473c5f16d24a9e5530281cca'),
        ('tools/jvm_evidence.py','4e2592c423781326820b75437c9872fdfcb0dd10'),
        ('config/components.json','dbc4b3c75cbcf48acfe2eb4e3f8cb178c690544f'),
    ))
HOOKLAB=Profile('hooklab-ci24-v1','mikeyphw/mikeyshooklab','hooklab-ci24.yml',
    'JVM / shard {shard}/24','hooklab-ci24-{run}-{attempt}-shard-{shard}',
    'Summarize all 24 shards (fail closed)','hooklab-ci24-{run}-{attempt}-summary',
    ('Standalone dependency preparation',),('hooklab-dependencies-{run}-{attempt}',),(
        ('.github/workflows/hooklab-ci24.yml','d831203b1c16d86db1a6749c72298f16d96d6dcc'),
        ('.github/workflows/android.yml','e4d7afca49f8902fba9b307ea3f238d50f20358f'),
        ('scripts/qa/ci24.py','3c733a683d8669d60b7a6511b014a465e272db1d'),
        ('scripts/qa/dependency_prep.py','518835b819a179c08de4d1042a8a05b6790353f1'),
        ('gradle/ci/dependency-policy.json','0a64f786066e7341410f55b799263b6d79d13526'),
    ),pr_workflow='android.yml',pr_prefix='ci24 / ',pr_required_jobs=('Android build, unit tests and lint',),
    pr_skipped_jobs=('ci24 / Standalone dependency preparation',),artifact_prefixes=('hooklab-ci24-','hooklab-dependencies-'))
PROFILES={p.repository:p for p in (DEVTOOL,ICERAVEN,HOOKLAB)}
ICERAVEN_TEST_PINS={
    'tests/__init__.py':'e69de29bb2d1d6434b8b29ae775ad8c2e48c5391',
    'tests/test_app_links_contract.py':'a4d96955e73a87d35da9e3b49a10210959b17371',
    'tests/test_foundation.py':'3db2f02d15c3233c7fd235f3fb0148d51db6ef61',
    'tests/test_hosted_sdk.py':'4293dda6da2ddef65d84a418ba20ec50da968769',
    'tests/test_qa.py':'6d826dee037b381fb3cd422012843ef57534ec89',
}
CASE_FILE='app/src/test/kotlin/io/github/mikeyphw/iceravenx/foundation/FoundationCases.kt'
TEST_CLASS='io.github.mikeyphw.iceravenx.foundation.FoundationTest'


def require(ok, message):
    if not ok: raise GitHubActionsError('CI24 provider: '+message)


def profile_for(repository: str) -> Profile:
    p=PROFILES.get(repository.casefold())
    require(p is not None,'no reviewed provider for this repository')
    return p


# A committed consumer declaration selects a reviewed verifier; it cannot
# introduce executable verifier code or override the reviewed roster/pins.
DECLARATION_PATH = 'config/delivery-ci24.json'


def _declared_profile(root: Path, source: str, repository: str):
    rows=tree_entries(root,source,DECLARATION_PATH)
    if not rows:
        from .ci24_receiver import forbid_legacy_downgrade
        forbid_legacy_downgrade(root,source,repository)
        return None
    row=rows.get(DECLARATION_PATH)
    require(row is not None and len(rows)==1 and row[0]=='100644' and
            row[1]=='blob' and 0<row[3]<=65536,'unsafe committed CI24 declaration')
    try:
        value=strict_json(git_bytes(root,'cat-file','blob',row[2]))
    except (ValueError,TypeError,RuntimeError,NativePreflightError):
        raise GitHubActionsError('CI24 provider: invalid committed CI24 declaration') from None
    if isinstance(value,dict) and type(value.get('schema')) is int and value['schema']==2:
        from .ci24_receiver import select as select_protocol
        return select_protocol(root,source,repository,value)
    require(isinstance(value,dict) and set(value)=={'schema','repository','provider'} and
            type(value['schema']) is int and value['schema']==1 and
            isinstance(value['repository'],str) and value['repository'].casefold()==repository.casefold(),
            'invalid committed CI24 declaration identity')
    from .ci24_receiver import forbid_legacy_downgrade
    forbid_legacy_downgrade(root,source,repository)
    selected=profile_for(repository)
    require(value['provider']==selected.id,'declared CI24 verifier is not reviewed for this repository')
    return selected


def select(root: Path, source: str, repository: str) -> Profile:
    """Source-bound reviewed selection, with historical implicit selection."""
    declared=_declared_profile(root,source,repository)
    if declared is not None:return declared
    from .ci24_historical import select as historical_select
    return historical_select(root,source,repository) or profile_for(repository)


def tree_entries(root: Path, source: str, *paths: str):
    require(isinstance(source,str) and re.fullmatch('[a-f0-9]{40}',source),'invalid source identity')
    rows={}
    for record in git_bytes(root,'ls-tree','-r','-z','-l',source,'--',*paths).split(b'\0'):
        if not record: continue
        meta,name=record.split(b'\t',1);mode,kind,blob,size=meta.decode('ascii').split()
        name=name.decode('utf-8')
        require(name not in rows,'duplicate committed path')
        rows[name]=(mode,kind,blob,int(size) if size!='-' else -1)
    return rows


def bind(root: Path, source: str, profile: Profile) -> None:
    declared=_declared_profile(root,source,profile.repository)
    from .ci24_receiver import is_protocol
    if is_protocol(profile):
        found=select(root,source,profile.repository)
        require(is_protocol(found) and found.id==profile.id and found.binding()==profile.binding(),
                'committed CI24 policy differs from reviewed verifier')
        return
    require(declared is None or declared==profile,'committed CI24 declaration differs from reviewed verifier')
    rows=tree_entries(root,source,*(path for path,_ in profile.pins))
    for path,expected in profile.pins:
        row=rows.get(path)
        require(row is not None and row[0] in ('100644','100755') and row[1]=='blob' and row[2]==expected,
                'reviewed workflow or evidence producer differs; no automatic qualification')
    if profile.id==ICERAVEN.id:
        tests=tree_entries(root,source,'tests')
        observed={name:row[2] for name,row in tests.items() if name.endswith('.py')}
        require(observed==ICERAVEN_TEST_PINS,'IceravenX discovery layout changed; review new source roster')


def discover(root: Path, source: str, repository: str) -> dict:
    # A bounded, committed-file inventory is useful for migration diagnosis;
    # it never grants admission to a route by its filename or YAML text.
    rows=tree_entries(root,source,'.github/workflows')
    names=sorted(path for path,row in rows.items() if row[1]=='blob' and path.endswith(('.yml','.yaml')))
    result={'repository':repository,'source':source,'workflow_candidates':names,'status':'UNREVIEWED','provider':None}
    try:
        p=select(root,source,repository)
        event='workflow_dispatch'
        from .ci24_receiver import is_protocol
        if is_protocol(p):
            event='workflow_dispatch' if p.policy['routes']['workflow_dispatch'] else 'pull_request'
            result.update(p.binding())
        result.update(provider=p.id,workflow=p.workflow,pr_workflow=p.pr_workflow or p.workflow,
                      jobs=sorted(p.jobs(event)),artifacts=sorted(p.artifacts()))
        bind(root,source,p)
    except (GitHubActionsError,NativePreflightError,ValueError,OSError):
        if repository.casefold() in PROFILES or tree_entries(root,source,DECLARATION_PATH):
            result['status']='SOURCE_DRIFT'
    else: result['status']='REVIEWED_SOURCE'
    return result


def verify_devtool_roster(root: Path, source: str, receipts: list[dict]) -> None:
    # Match the reviewed hosted producer's size-weighted deterministic
    # partition using Git blob sizes, not mutable checkout paths or self-reported totals.
    rows=tree_entries(root,source,'tests')
    modules={path:row[3] for path,row in rows.items()
             if Path(path).name.startswith('test_') and path.endswith('.py') and '__pycache__' not in Path(path).parts and row[0] in ('100644','100755') and row[1]=='blob'}
    require(len(modules)>=24,'committed module inventory is incomplete')
    groups=[[] for _ in range(24)];weights=[0]*24
    for name in sorted(modules,key=lambda n:(-modules[n],n)):
        i=min(range(24),key=lambda j:(weights[j],j));groups[i].append(name);weights[i]+=max(1,modules[name])
    digest=hashlib.sha256(('\n'.join(sorted(modules))+'\n').encode()).hexdigest()
    require(len(receipts)==24 and {r['shard'] for r in receipts}==set(range(1,25)),'missing or duplicate shard receipt')
    for row in receipts:
        require(row['modules']==sorted(groups[row['shard']-1]) and row['inventory_count']==len(modules) and row['inventory_sha256']==digest,
                'shard assignment differs from committed source inventory')


def blob(root: Path, source: str, path: str, *, limit=2*1024*1024):
    row=tree_entries(root,source,path).get(path)
    require(row is not None and row[0] in ('100644','100755') and row[1]=='blob' and 0<=row[3]<=limit,'unsafe or absent source evidence')
    data=git_bytes(root,'cat-file','blob',row[2]);require(len(data)==row[3],'source blob size differs')
    return data


def _named_non_test_helper(root: Path, source: str, module: ast.Module, node: ast.ClassDef) -> bool:
    """Recognize only reviewed static non-TestCase declarations in named receipts.

    HTMLParser is a standard-library non-test base. Do not infer that an
    arbitrary imported class, alias, mixin or decorated declaration is inert.
    This is a restricted source grammar, not a sandbox for consumer Python.
    """
    if node.keywords or node.decorator_list or not all(
            isinstance(n, ast.FunctionDef) and not n.name.startswith('test_')
            and not n.decorator_list for n in node.body):
        return False
    if not node.bases:
        return True
    if any(n.name.startswith('test') for n in node.body):
        return False
    if len(node.bases) != 1 or not isinstance(node.bases[0], ast.Name):
        return False
    base = node.bases[0]
    if base.id != 'HTMLParser':
        return False
    imports = [n for n in module.body if isinstance(n, ast.ImportFrom)
               and n.level == 0 and n.module == 'html.parser'
               and any(a.name == 'HTMLParser' and a.asname is None for a in n.names)]
    if (len(imports) != 1 or imports[0].lineno >= node.lineno
            or sum((a.asname or a.name) == base.id for a in imports[0].names) != 1
            or getattr(node, 'type_params', ())):
        return False
    # Do not admit a locally supplied module under the reviewed stdlib name.
    for prefix in ('', 'tools/', 'tests/'):
        raw = git_bytes(root, 'ls-tree', '-z', source, *(['--', prefix] if prefix else []))
        for record in raw.split(b'\0'):
            if not record:
                continue
            path = record.split(b'\t', 1)[1].decode('utf-8')
            name = path.removeprefix(prefix)
            if name == 'html' or name.startswith('html.'):
                return False
    # No alternate binding or use of the imported symbol except as a direct
    # base of a declaration. Each such declaration is checked separately.
    bases = {id(b) for cls in module.body if isinstance(cls, ast.ClassDef)
             for b in cls.bases if isinstance(b, ast.Name) and b.id == base.id}
    for n in ast.walk(module):
        if isinstance(n, ast.Name) and n.id == base.id and id(n) not in bases:
            return False
        if isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == base.id:
            return False
        if isinstance(n, ast.arg) and n.arg == base.id:
            return False
        if isinstance(n, (ast.Global, ast.Nonlocal)) and base.id in n.names:
            return False
        if isinstance(n, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and n.name == base.id:
            return False
        if isinstance(n, ast.MatchMapping) and n.rest == base.id:
            return False
        if isinstance(n, (ast.Import, ast.ImportFrom)) and n is not imports[0]:
            if any((a.asname or a.name.split('.')[0]) == base.id for a in n.names):
                return False
    # Helper class creation must not execute decorators, custom metaclass
    # machinery, annotations or default expressions. Only ordinary methods.
    for method in node.body:
        if ((method.name.startswith('__') and method.name != '__init__') or method.returns is not None
                or getattr(method, 'type_params', ())):
            return False
        args = method.args
        if args.defaults or any(x is not None for x in args.kw_defaults):
            return False
        if any(a.annotation is not None for a in ast.walk(args) if isinstance(a, ast.arg)):
            return False
    return True


def unittest_roster(root: Path, source: str, *, named_receipts=False):
    """Conservative static inventory of ordinary unittest.TestCase classes.

    Reject dynamic loaders, inheritance, imported TestCases and unsupported
    declaration shapes instead of executing source or guessing hidden tests.
    """
    rows=tree_entries(root,source,'tests');names=[]
    for path,row in sorted(rows.items()):
        if not path.endswith('.py'): continue
        if Path(path).name=='__init__.py':
            require(not blob(root,source,path).strip(),'nonempty test package initializer requires review')
            continue
        if not Path(path).name.startswith('test_'): continue
        require(all(part.isidentifier() for part in Path(path).with_suffix('').parts),'non-importable test module name')
        module=ast.parse(blob(root,source,path));prefix=path[:-3].replace('/','.')
        require(not any(isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef)) and n.name in ('load_tests','__getattr__','__getattribute__') for n in ast.walk(module)),'dynamic test discovery unsupported')
        for node in module.body:
            if isinstance(node,ast.ImportFrom):
                require(not any(a.name=='*' or a.name.endswith('TestCase') for a in node.names),'imported test classes require review')
            if isinstance(node,ast.ClassDef):
                if named_receipts and _named_non_test_helper(root,source,module,node):
                    continue  # reviewed, non-TestCase helper class; never execute it
                require(not node.decorator_list and not node.keywords and len(node.bases)==1 and ast.unparse(node.bases[0])=='unittest.TestCase','unsupported unittest inheritance or decorator')
                methods=[n.name for n in node.body if isinstance(n,ast.FunctionDef) and n.name.startswith('test_')]
                require(len(methods)==len(set(methods)),'duplicate test method')
                names.extend(prefix+'.'+node.name+'.'+m for m in methods)
            elif named_receipts and isinstance(node,ast.If) and ast.unparse(node)=="if __name__ == '__main__':\n    unittest.main()":
                continue  # inert under discovery; exact conventional entry point
            elif not isinstance(node,(ast.Import,ast.ImportFrom,ast.FunctionDef,ast.Expr,ast.Assign,ast.AnnAssign)):
                require(False,'unsupported module-level discovery construct')
    require(len(names)>=24 and len(set(names))==len(names),'invalid unittest source roster')
    return sorted(names)


def _archive(path: Path, members: set[str]|None=None):
    try:
        with ZipFile(path) as z:
            names=z.namelist()
            require(len(names)==len(set(names)) and 0<len(names)<=1024,'duplicate or excessive evidence members')
            if members is not None: require(set(names)==members,'unexpected archive members')
            out={};size=0
            for info in z.infolist():
                require('/' not in info.filename and '\\' not in info.filename and info.filename not in ('.','..') and 0<info.file_size<=2*1024*1024,'unsafe evidence member')
                size+=info.file_size;require(size<=32*1024*1024,'evidence archive too large')
                out[info.filename]=z.read(info)
            return out
    except (OSError,BadZipFile,ValueError,RuntimeError) as exc:
        raise GitHubActionsError('CI24 provider: malformed archive') from exc


def _verify_iceraven(root: Path, source: str, run: int, archives: dict[str,Path]):
    tree=git_bytes(root,'rev-parse',source+'^{tree}').decode().strip()
    require(re.fullmatch('[a-f0-9]{40}',tree),'source tree unavailable')
    ident={'repository':'Mikeyphw/IceravenX','source_sha':source,'source_tree':tree,'run_id':run,'run_attempt':1,'scope':'core-m00-m07a-python-and-jvm-regression'}
    names=unittest_roster(root,source);digests={}
    for i in range(1,25):
        raw=_archive(archives[ICERAVEN.shard_template.format(shard=i)],{'receipt.json'})['receipt.json']
        row=strict_json(raw);chosen=names[i-1::24]
        expected={'schema_version':1,'identity':ident,'shard':i,'tests':chosen,'status':'PASS','ran':len(chosen),
                  'failures':0,'errors':0,'skips':0,'expected_failures':0,'unexpected_successes':0}
        require(row==expected and all(type(row[k]) is int for k in ('schema_version','shard','ran','failures','errors','skips','expected_failures','unexpected_successes')),'unittest shard receipt differs from exact source, run or roster')
        digests[str(i)]=hashlib.sha256(raw).hexdigest()
    kotlin=blob(root,source,CASE_FILE).decode('utf-8')
    roster=sorted(re.findall(r'^\s*"([a-z][a-z0-9_]+)" to \{',kotlin,re.M))
    require(len(roster)>=24 and len(set(roster))==len(roster),'invalid JVM roster')
    jvm=_archive(archives['iceravenx-ci24-jvm']);raw=jvm.pop('receipt.json',None);require(raw is not None and jvm,'JVM receipt missing')
    cases=[];xml_hashes={}
    for name,xml in sorted(jvm.items()):
        require(name.startswith('TEST-') and name.endswith('.xml') and b'<!DOCTYPE' not in xml.upper() and b'<!ENTITY' not in xml.upper(),'invalid JVM evidence member')
        el=ET.fromstring(xml);found=el.findall('testcase')
        require(el.tag=='testsuite' and int(el.attrib['tests'])==len(found)>0 and all(int(el.attrib[k])==0 for k in ('failures','errors','skipped')),'failed JVM suite')
        for case in found:
            m=re.fullmatch(r'verify\[([a-z][a-z0-9_]+)\]',case.get('name',''))
            require(case.get('classname')==TEST_CLASS and m is not None and not any(case.find(k) is not None for k in ('failure','error','skipped')),'invalid JVM case')
            cases.append(m[1])
        xml_hashes[name]=hashlib.sha256(xml).hexdigest()
    require(sorted(cases)==roster,'JVM evidence differs from committed case roster')
    jvm_data={'cases':roster,'test_count':len(roster),'xml_sha256':xml_hashes}
    require(strict_json(raw)=={'schema_version':1,'identity':ident,'status':'PASS',**jvm_data},'JVM receipt differs')
    summary=_archive(archives[ICERAVEN.summary_artifact],{'summary.json'})['summary.json']
    expected={'schema_version':1,'identity':ident,'status':'PASS','shards':24,'test_count':len(names),'receipt_sha256':digests,'release_qualified':False,'jvm':jvm_data,'jvm_receipt_sha256':hashlib.sha256(raw).hexdigest()}
    require(strict_json(summary)==expected,'summary not independently reproduced')
    return {'tests':len(names)+len(roster),'modules':len({n.rsplit('.',2)[0] for n in names}),'summary_json_sha256':hashlib.sha256(summary).hexdigest()}


def verify_iceraven(root: Path, source: str, run: int, archives: dict[str,Path]):
    try:
        return _verify_iceraven(root,source,run,archives)
    except (ET.ParseError,KeyError,TypeError,ValueError,SyntaxError,RecursionError) as exc:
        raise GitHubActionsError('CI24 provider: malformed consumer evidence') from exc
