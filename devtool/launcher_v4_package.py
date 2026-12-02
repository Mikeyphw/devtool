"""Strict data-only Launcher v4 package; no extraction or executable bootstrap.

An expected archive digest is an independently supplied trust decision, never
obtained from the archive. Native plan commands remain inside the reviewed
native overlay contract; no package-defined launcher commands are interpreted.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
from fnmatch import fnmatchcase
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import struct
import zipfile
from typing import Any

from .launcher_runtime_compat import require_version
from .launcher_validation_contract import verify_metadata_manifest, validation_execution_mode

VERSION = '4.4.0'
SCHEMA = 'devtool.launcher-data.v1'
PROJECT_SCHEMA = 'devtool.launcher-data.v2'
PROFILE_SCHEMA = 'devtool.launcher-validation-profile.v1'
RECIPE_SCHEMA = 'devtool.launcher-validation-profile.v2'
FORWARD_SCHEMA = 'devtool.launcher-validation-profile.v3'
UNIT_MODULE = re.compile(r'(?:[A-Za-z_][A-Za-z0-9_]*/)+test[A-Za-z0-9_]*\.py\Z')
# Runtime-owned code, not an author-supplied Python command. Bind module import
# to its reviewed path and reject empty or entirely skipped test suites.
UNIT_BOOT = ("import importlib,pathlib,sys,unittest; p=pathlib.Path(sys.argv[1]); "
             "m=importlib.import_module('.'.join(p.with_suffix('').parts)); "
             "sys.exit(2) if pathlib.Path(m.__file__).resolve()!=p.resolve() else None; "
             "s=unittest.defaultTestLoader.loadTestsFromModule(m); "
             "r=unittest.TextTestRunner(verbosity=2).run(s); "
             "sys.exit(0 if r.wasSuccessful() and r.testsRun>len(r.skipped) else 1)")
# This is an audited provider, not a package-selected arbitrary workflow.
CI24_PROVIDER = 'devtool-ci24-v1'
CI24_BLOBS = {
    '.github/workflows/devtool-full-repository-pytest.yml': '1144477afdfc3756ac3c24341cc4a49bff5b9fad',
    'tools/actions_full_pytest_ci.py': 'c66dbd309484e360f6d8825b8311c8ac27ca8119',
}
DEPENDENCIES = frozenset({'pytest','pexpect','cryptography','coverage','rich','textual'})
TEST_MODULE = re.compile(r'tests/(?:[A-Za-z0-9_]+/)*test_[A-Za-z0-9_]+\.py\Z')
TEST_NODE = re.compile(r'tests/(?:[A-Za-z0-9_]+/)*test_[A-Za-z0-9_]+\.py(?:::[A-Za-z_][A-Za-z0-9_]*){0,2}\Z')
INTERFACE = 'devtool.native-interface.v1'
MAX_ARCHIVE = 64 * 1024 * 1024
MAX_MEMBER = 8 * 1024 * 1024
MAX_JSON = 1024 * 1024
MAX_MEMBERS = 2048
MAX_ENTRIES = 128
MAX_NATIVE_FILES = 48
SHA = re.compile(r'[0-9a-f]{64}\Z')
GIT = re.compile(r'[0-9a-f]{40}\Z')
ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z')
REPO = re.compile(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z')
BRANCH = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.\-/]{0,119}\Z')


class PackageError(ValueError):
    pass


def require(condition: bool, reason: str) -> None:
    if not condition:
        raise PackageError(reason)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def token(value: Any, pattern: re.Pattern, label: str) -> str:
    require(isinstance(value, str) and pattern.fullmatch(value) is not None, 'invalid '+label)
    return value


def require_forward_runtime(source: str) -> None:
    """Check the independently attested runtime protocol, without importing it."""
    markers=re.findall(r"^VERSION = '([0-9]+\.[0-9]+\.[0-9]+)'$",source,re.M)
    require(len(markers)==1,'native Launcher protocol version unavailable')
    require_version(markers[0],{'major':4,'minimum':'4.4.0'})


def label(value: Any, maximum: int) -> str:
    require(isinstance(value, str) and 0 < len(value) <= maximum and value.strip() == value
            and all(c.isprintable() for c in value), 'invalid display text')
    return value


def obj(value: Any, keys: set[str], context: str) -> dict:
    require(isinstance(value, dict) and set(value) == keys, 'invalid '+context+' fields')
    return value


def safe_name(value: Any) -> str:
    require(isinstance(value, str) and 0 < len(value) <= 300 and value.isascii()
            and '\\' not in value and all(32 < ord(c) < 127 for c in value)
            and not value.startswith('/') and PurePosixPath(value).as_posix() == value
            and not any(c.casefold() in ('', '.', '..', '.git') for c in value.split('/')),
            'unsafe archive path')
    return value


def strict_json(raw: bytes) -> dict:
    require(len(raw) <= MAX_JSON, 'JSON size limit')
    def pairs(items):
        out = {}
        for k, v in items:
            require(k not in out, 'duplicate JSON key')
            out[k] = v
        return out
    def nonfinite(_):
        raise PackageError('nonfinite JSON')
    try:
        value = json.loads(raw.decode('utf-8'), object_pairs_hook=pairs, parse_constant=nonfinite)
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise PackageError('malformed JSON') from exc
    require(isinstance(value, dict), 'JSON object required')
    return value


def canonical(value: Any) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False)+'\n').encode()


def pinned_read(path: Path, expected: str, *, limit: int = MAX_ARCHIVE) -> bytes:
    token(expected, SHA, 'independent SHA-256')
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, 'O_NOFOLLOW', 0))
    with os.fdopen(fd, 'rb') as stream:
        first = os.fstat(stream.fileno())
        require(stat.S_ISREG(first.st_mode) and 0 < first.st_size <= limit, 'unsafe input or archive size')
        raw = stream.read(first.st_size+1)
        last = os.fstat(stream.fileno())
    require(len(raw) == first.st_size and (first.st_dev, first.st_ino, first.st_size, first.st_mtime_ns, first.st_ctime_ns)
            == (last.st_dev, last.st_ino, last.st_size, last.st_mtime_ns, last.st_ctime_ns)
            and sha(raw) == expected, 'input SHA-256 or identity mismatch')
    return raw


def zip_members(raw: bytes) -> dict[str, bytes]:
    require(22 < len(raw) <= MAX_ARCHIVE and raw.startswith(b'PK\x03\x04') and raw[-22:-18]==b'PK\x05\x06', 'invalid ZIP framing')
    disk,central_disk,local_count,count,central_size,central_offset,comment=struct.unpack('<4H2IH',raw[-18:])
    require(disk==central_disk==comment==0 and local_count==count and 0<count<=MAX_MEMBERS
            and central_offset+central_size==len(raw)-22, 'noncanonical ZIP directory')
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            require(not archive.comment, 'archive comment refused')
            infos = archive.infolist()
            require(len(infos)==count and archive.start_dir==central_offset, 'archive member or directory limit')
            total = 0
            names = set()
            for info in infos:
                name = safe_name(info.orig_filename)
                require(name == info.filename and name.casefold() not in names, 'duplicate archive member')
                names.add(name.casefold())
                mode = info.external_attr >> 16
                require(not info.is_dir() and stat.S_IFMT(mode) == stat.S_IFREG
                        and not (mode & 0o7111) and info.flag_bits in (0,0x800)
                        and info.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED), 'unsafe archive entry')
                require(0 <= info.file_size <= MAX_MEMBER, 'archive member size limit')
                total += info.file_size
                require(total <= MAX_ARCHIVE, 'archive expansion limit')
            offset=0
            for info in sorted(infos,key=lambda i:i.header_offset):
                require(info.header_offset==offset and raw[offset:offset+4]==b'PK\x03\x04' and offset+30<=central_offset,'overlapping or undeclared local ZIP entries')
                header=struct.unpack('<4s5H3I2H',raw[offset:offset+30])
                require(header[2]==info.flag_bits and header[3]==info.compress_type
                        and header[6]==info.CRC and header[7]==info.compress_size and header[8]==info.file_size,'local ZIP header differs')
                offset+=30+header[9]+header[10]+info.compress_size
                require(offset<=central_offset,'local ZIP entry exceeds directory')
            require(offset==central_offset,'undeclared ZIP bytes')
            require(not any('/'.join(n.split('/')[:i]) in names for n in names for i in range(1,len(n.split('/')))), 'archive file/directory collision')
            out = {}
            for info in infos:
                with archive.open(info) as source:
                    data = source.read(info.file_size+1)
                require(len(data) == info.file_size, 'archive member size mismatch')
                out[info.filename] = data
            return out
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError, OSError, EOFError) as exc:
        raise PackageError('invalid or corrupt ZIP') from exc


def archive_bytes(members: dict[str, bytes]) -> bytes:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for path, data in sorted(members.items()):
            info = zipfile.ZipInfo(safe_name(path), (1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | 0o644) << 16
            z.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
    return stream.getvalue()


def _branch(value):
    token(value, BRANCH, 'branch')
    require(not any(x in value for x in ('..', '//', '@{')) and all(x and not x.startswith('.') and not x.endswith(('.', '.lock')) for x in value.split('/')), 'unsafe branch')
    return value


def native_manifest(m: dict, payload: dict[str, bytes], repository: str) -> None:
    obj(m, {'schema','name','source','devtool','plan','inventory','delivery','limitations','artifact_metadata'}, 'native manifest')
    require(m['schema'] == 'devtool.launcher-contract.v3', 'unsupported native manifest')
    token(m['name'], ID, 'native name')
    source = obj(m['source'], {'repository','branch','source_sha','source_tree'}, 'source')
    require(source['repository'] == repository, 'native repository mismatch')
    _branch(source['branch'])
    for k in ('source_sha','source_tree'):
        token(source[k], GIT, k)
    dev = obj(m['devtool'], {'repository','source_sha','source_tree','schema_blob','module_blob','runtime_compatibility','bootstrap_profile'}, 'native runtime provenance')
    require(dev['repository'] == 'Mikeyphw/devtool' and dev['bootstrap_profile'] == 'native-terminal-v1', 'native runtime profile mismatch')
    for k in ('source_sha','source_tree','schema_blob','module_blob'):
        token(dev[k], GIT, k)
    requirement = obj(dev['runtime_compatibility'], {'major','minimum'}, 'native ABI')
    require(requirement['major'] == 3, 'unsupported native ABI')
    require_version(requirement['minimum'], requirement)
    delivery = obj(m['delivery'], {'base','commit_message','pr_title','pr_body'}, 'delivery')
    require(_branch(delivery['base']) != source['branch'], 'base branch apply refused')
    label(delivery['commit_message'], 240); label(delivery['pr_title'], 160)
    require(isinstance(delivery['pr_body'], str) and len(delivery['pr_body']) <= 8000
            and all(c in '\n\t' or c.isprintable() for c in delivery['pr_body']), 'invalid PR body')
    limitations = obj(m['limitations'], {'release_qualified','device_qualified','auto_merge_permitted','local_gradle_permitted'}, 'limitations')
    require(all(v is False for v in limitations.values()), 'package cannot confer authority')
    plan = m['plan']
    require(isinstance(plan, dict) and type(plan.get('schema_version')) is int and validation_execution_mode(plan) == 'full'
            and plan.get('validation', {}).get('required') is True
            and plan['validation'].get('rollback_on_failure') is True, 'new data packages require full rollback-safe native validation')
    verify_metadata_manifest(plan, m['artifact_metadata'])
    require(isinstance(m['inventory'], list) and 0 < len(m['inventory']) <= MAX_NATIVE_FILES, 'native file count limit')
    expected, changes = {}, []
    for item in m['inventory']:
        obj(item, {'path','action','source_blob_sha','payload_sha256'}, 'native inventory item')
        name = safe_name(item['path'])
        require(name not in ('manifest.json','__main__.py') and len(name) <= 220 and name not in expected, 'invalid native path')
        require(item['action'] in ('add','modify'), 'unsupported native action')
        if item['action'] == 'modify': token(item['source_blob_sha'], GIT, 'preimage')
        else: require(item['source_blob_sha'] == '', 'add preimage refused')
        expected[name] = token(item['payload_sha256'], SHA, 'payload hash')
        changes.append({'path':name,'action':item['action']})
    require(plan['changes'] == changes, 'native plan/inventory mismatch')
    for item in m['artifact_metadata']:
        name = safe_name(item['path'])
        require(name not in expected and name in payload and len(payload[name]) == item['size'], 'native hook inventory mismatch')
        expected[name] = item['sha256']
    require(set(payload) == set(expected) and sum(map(len,payload.values())) <= 6*1024*1024 + 512*1024, 'native payload inventory/size mismatch')
    for name, digest in expected.items():
        require(len(payload[name]) <= 5*1024*1024 and sha(payload[name]) == digest, 'native payload digest mismatch')

# Reviewed native validation rosters, reconstructed from the retained original
# project packages. These are fixed runtime authority, not package code.
_RECIPES = {'iceravenx-b05-v1': ('mikeyphw/iceravenx',
                      [{'command': ['python3', '-B', 'tools/qa.py', 'fast', '--require-policy'],
                        'id': 'bootstrap-contract',
                        'required': True,
                        'runner': 'command'},
                       {'command': ['python3', '-B', '-m', 'unittest', 'discover', '-s', 'tests', '-t', '.'],
                        'id': 'foundation-fast',
                        'required': True,
                        'runner': 'command'}]),
 'hooklab-uxm01a-hf02-v1': ('mikeyphw/mikeyshooklab',
                            [{'command': ['python3',
                                          '-B',
                                          '-m',
                                          'unittest',
                                          'discover',
                                          '-s',
                                          'scripts/qa',
                                          '-p',
                                          'test_uxm_reference_raster.py'],
                              'id': 'reference-raster-regressions',
                              'required': True,
                              'runner': 'python'},
                             {'command': ['python3',
                                          '-B',
                                          '-m',
                                          'unittest',
                                          'discover',
                                          '-s',
                                          'scripts/qa',
                                          '-p',
                                          'test_uxm*.py'],
                              'id': 'uxm-regressions',
                              'required': True,
                              'runner': 'python'},
                             {'command': ['python3', '-B', 'scripts/check_contract.py'],
                              'id': 'project-contract',
                              'required': True,
                              'runner': 'python'}]),
 'autonexus-an-f1d-v1': ('mikeyphw/autonexus',
                         [{'command': ['python3', '-B', 'tools/verify_bootstrap.py', '--repo', '.'],
                           'id': 'autonexus-bootstrap',
                           'required': True,
                           'runner': 'python'},
                          {'command': ['python3',
                                       '-B',
                                       '-m',
                                       'unittest',
                                       'discover',
                                       '-s',
                                       'tools',
                                       '-p',
                                       'test_*.py',
                                       '-v'],
                           'id': 'autonexus-an-f1d-regression',
                           'required': True,
                           'runner': 'python'}]),
 'obtainx-final-hf02-v1': ('mikeyphw/obtainx',
                           [{'command': ['python3',
                                         '-B',
                                         '-m',
                                         'unittest',
                                         'discover',
                                         '-s',
                                         'scripts/ci',
                                         '-p',
                                         'test_final_acceptance_session.py',
                                         '-v'],
                             'id': 'acceptance-session',
                             'required': True,
                             'runner': 'python'},
                            {'command': ['python3',
                                         '-B',
                                         '-m',
                                         'unittest',
                                         'discover',
                                         '-s',
                                         'scripts/ci',
                                         '-p',
                                         'test_final_acceptance_campaign.py',
                                         '-v'],
                             'id': 'acceptance-campaign',
                             'required': True,
                             'runner': 'python'},
                            {'command': ['python3',
                                         '-B',
                                         '-m',
                                         'unittest',
                                         'discover',
                                         '-s',
                                         'scripts/ci',
                                         '-p',
                                         'test_r12_release_contract.py',
                                         '-v'],
                             'id': 'release-contract',
                             'required': True,
                             'runner': 'python'}]),
 'instadmx-m09-v1': ('mikeyphw/instadmx',
                     [{'command': ['python3',
                                   '-B',
                                   '-m',
                                   'unittest',
                                   'discover',
                                   '-s',
                                   'tests',
                                   '-p',
                                   'test_*release*.py',
                                   '-v'],
                       'id': 'instadmx-m09-release-regression',
                       'required': True,
                       'runner': 'python'},
                      {'command': ['python3',
                                   '-B',
                                   '-m',
                                   'unittest',
                                   'discover',
                                   '-s',
                                   'tests',
                                   '-p',
                                   'test_instadmx.py',
                                   '-v'],
                       'id': 'instadmx-m09-fork-regression',
                       'required': True,
                       'runner': 'python'}])}


def recipe_tests(value: dict, repository: str) -> list[dict]:
    obj(value, {'schema','recipe','dependencies','local_pytest','hosted_pytest','hosted_provider'}, 'validation recipe')
    require(value['schema']==RECIPE_SCHEMA and isinstance(value['recipe'],str)
            and value['recipe'] in _RECIPES, 'unsupported validation recipe')
    owner, tests = _RECIPES[value['recipe']]
    require(repository.casefold()==owner, 'recipe repository differs')
    require(value['dependencies']==[] and value['local_pytest']==[]
            and value['hosted_pytest']==[] and value['hosted_provider']=='none',
            'recipe cannot change validation roster or defer checks')
    # Return independent containers to prevent callers mutating trusted rosters.
    return json.loads(canonical(tests))


def recipe_requirements(value: dict, repository: str) -> tuple[list[str],list[tuple[str,str]]]:
    scripts=[]; discovery=[]
    for test in recipe_tests(value,repository):
        argv=test['command']
        if argv[2:5]==['-m','unittest','discover']:
            start=argv[argv.index('-s')+1] if '-s' in argv else '.'
            pattern=argv[argv.index('-p')+1] if '-p' in argv else 'test*.py'
            discovery.append((start,pattern))
        else:
            scripts.append(argv[2])
    return scripts,discovery


def recipe_covered(path: str, discovery: list[tuple[str,str]]) -> bool:
    name=PurePosixPath(path)
    return any(name.is_relative_to(root) and fnmatchcase(name.name,pattern)
               for root,pattern in discovery)


def forward_tests(value: dict, repository: str, changes: list[dict]) -> list[dict]:
    """Add typed future unittest modules without changing any retained recipe.

    A selected baseline remains mandatory in its entirety. New modules are
    whole-module tests, not arbitrary commands, partial selectors or skip flags.
    Unknown runner families need a reviewed native adapter before authoring.
    """
    obj(value, {'schema','recipe','local_unittest','dependencies','local_pytest',
                'hosted_pytest','hosted_provider'}, 'forward validation profile')
    require(value['schema']==FORWARD_SCHEMA and value['local_pytest']==[]
            and value['hosted_pytest']==[] and value['hosted_provider']=='none',
            'forward unittest profile cannot defer or substitute checks')
    deps=value['dependencies']; modules=value['local_unittest']; recipe=value['recipe']
    require(isinstance(deps,list) and len(deps)<=len(DEPENDENCIES)
            and all(isinstance(x,str) and x in DEPENDENCIES for x in deps)
            and len(set(deps))==len(deps), 'invalid forward dependencies')
    require(isinstance(modules,list) and len(modules)<=128
            and all(isinstance(x,str) and len(x)<=220 and UNIT_MODULE.fullmatch(x) for x in modules)
            and len(set(modules))==len(modules), 'invalid forward unittest modules')
    require(recipe is None or isinstance(recipe,str), 'invalid baseline recipe')
    tests=[]; discovery=[]
    if recipe is not None:
        baseline={'schema':RECIPE_SCHEMA,'recipe':recipe,'dependencies':[],
                  'local_pytest':[],'hosted_pytest':[],'hosted_provider':'none'}
        tests=recipe_tests(baseline,repository)
        _,discovery=recipe_requirements(baseline,repository)
    require(bool(tests or modules),'forward profile has no executable checks')
    changed_tests={x['path'] for x in changes if PurePosixPath(x['path']).name.startswith('test')
                   and x['path'].endswith('.py')}
    require(all(path in modules or recipe_covered(path,discovery) for path in changed_tests),
            'changed test module missing forward coverage')
    for i,path in enumerate(modules,1):
        tests.append({'id':f'forward-unittest-{i}','runner':'python','required':True,
                      'command':['python3','-B','-c',UNIT_BOOT,path]})
    return tests


def validation_profile(value: dict, repository: str, changes: list[dict]) -> dict:
    """Compile a bounded declarative profile into the existing native plan.

    There are no raw command strings, environment variables, skip flags, hooks
    or optional test results in this profile. Hosted deferral is available only
    for a reviewed complete-collection provider; the runtime checks the pins.
    """
    if isinstance(value,dict) and value.get('schema')==FORWARD_SCHEMA:
        tests=forward_tests(value,repository,changes)
        return {'schema_version':1,'changes':changes,'delivery_validation_mode':'full',
                'validation':{'required':True,'mode':'required','rollback_on_failure':True,
                              'restore':False,'build':False,'test':False,'tests':tests}}
    if isinstance(value,dict) and value.get('schema')==RECIPE_SCHEMA:
        tests=recipe_tests(value,repository)
        _,discovery=recipe_requirements(value,repository)
        changed_tests={x['path'] for x in changes
                       if PurePosixPath(x['path']).name.startswith('test_') and x['path'].endswith('.py')}
        require(all(recipe_covered(path,discovery) for path in changed_tests),
                'changed test module missing recipe coverage')
        return {'schema_version':1,'changes':changes,'delivery_validation_mode':'full',
                'validation':{'required':True,'mode':'required','rollback_on_failure':True,
                              'restore':False,'build':False,'test':False,'tests':tests}}
    obj(value, {'schema','dependencies','local_pytest','hosted_pytest','hosted_provider'}, 'validation profile')
    require(value['schema']==PROFILE_SCHEMA, 'unsupported validation profile')
    deps=value['dependencies']; local=value['local_pytest']; hosted=value['hosted_pytest']; provider=value['hosted_provider']
    require(isinstance(deps,list) and 0<len(deps)<=len(DEPENDENCIES)
            and all(isinstance(x,str) and x in DEPENDENCIES for x in deps)
            and len(set(deps))==len(deps) and 'pytest' in deps,'invalid local dependency roster')
    require(isinstance(local,list) and 0<len(local)<=128 and all(isinstance(x,str) and len(x)<=220 and TEST_NODE.fullmatch(x) for x in local)
            and len(set(local))==len(local),'invalid mandatory local test selectors')
    require(isinstance(hosted,list) and len(hosted)<=1024 and all(isinstance(x,str) and TEST_MODULE.fullmatch(x) for x in hosted)
            and len(set(hosted))==len(hosted),'invalid hosted module roster')
    require(provider in ('none', CI24_PROVIDER), 'unknown hosted validation provider')
    require((provider=='none' and not hosted) or (provider==CI24_PROVIDER and repository.casefold()=='mikeyphw/devtool' and bool(hosted)),
            'hosted deferral lacks reviewed provider')
    local_modules={x for x in local if '::' not in x}
    require(not any(x.split('::')[0] in local_modules and '::' in x for x in local),'duplicate local module coverage')
    require(not local_modules.intersection(hosted),'duplicate whole-module placement')
    changed_tests={x['path'] for x in changes if TEST_MODULE.fullmatch(x['path'])}
    require(changed_tests <= local_modules|set(hosted),'changed test module missing full coverage')
    if provider==CI24_PROVIDER:
        require(not any(x['path'] in CI24_BLOBS for x in changes),'reviewed hosted provider changes require separate qualification')
    return {'schema_version':1,'changes':changes,'delivery_validation_mode':'full',
            'validation':{'required':True,'mode':'required','rollback_on_failure':True,
                          'restore':False,'build':False,'test':False,
                          'tests':[{'id':'launcher-profile-local','runner':'python','required':True,
                                    'command':['python3','-B','-m','pytest','-x','-q',*local]}]}}


@dataclass(frozen=True)
class Package:
    digest: str
    kind: str
    previous: str | None
    project: str
    repository: str
    current: str
    entries: tuple[dict, ...]
    members: dict[str, bytes]
    roadmap: dict
    protocol: str = SCHEMA

    def entry(self, entry_id: str | None = None) -> dict:
        found = [x for x in self.entries if x['id'] == (entry_id or self.current)]
        require(len(found) == 1, 'unknown registry entry')
        return found[0]

    def native(self, entry_id: str | None = None) -> tuple[dict, dict[str, bytes]]:
        e = self.entry(entry_id); prefix = 'payloads/'+e['id']+'/'
        m = strict_json(self.members[prefix+'manifest.json'])
        payload = {k[len(prefix+'files/'):]:v for k,v in self.members.items() if k.startswith(prefix+'files/')}
        native_manifest(m,payload,self.repository)
        return m, payload

    def profile(self, entry_id: str | None = None) -> dict | None:
        if self.protocol != PROJECT_SCHEMA: return None
        return strict_json(self.members['payloads/'+self.entry(entry_id)['id']+'/profile.json'])

    def summary(self, entry_id: str | None = None) -> dict:
        e = self.entry(entry_id); m, _ = self.native(e['id'])
        return {'schema':self.protocol,'sha256':self.digest,'kind':self.kind,'project':self.project,
                'repository':self.repository,'current':self.current,'selected':e['id'],
                'historical':e['id'] != self.current,'source':m['source'],'post_tree':e['post_tree'],
                'roadmap':self.roadmap,'registry':[dict(x) for x in self.entries],
                **({'validation_profile':self.profile(e['id']),'hosted_acceptance':'PENDING' if self.profile(e['id'])['hosted_pytest'] else 'NOT_APPLICABLE'} if self.protocol==PROJECT_SCHEMA else {}),
                'release_qualified':False,'device_qualified':False}


def load_bytes(raw: bytes, expected: str) -> Package:
    require(sha(raw) == token(expected, SHA, 'independent archive digest'), 'archive SHA-256 mismatch')
    files = zip_members(raw)
    require({'manifest.json','launcher.json','registry.json','roadmap.json'} <= files.keys(), 'missing package metadata')
    manifest = obj(strict_json(files['manifest.json']), {'schema','kind','previous_package_sha256','launcher_compatibility','native_interface','members'}, 'package manifest')
    protocol=manifest['schema']
    require(protocol in (SCHEMA,PROJECT_SCHEMA) and manifest['native_interface'] == INTERFACE, 'unsupported package protocol')
    require_version(VERSION, manifest['launcher_compatibility'])
    if protocol==PROJECT_SCHEMA:
        require_version(manifest['launcher_compatibility']['minimum'],{'major':4,'minimum':'4.1.0'})
    kind = manifest['kind']; previous = manifest['previous_package_sha256']
    require(kind in ('standalone','cumulative'), 'unknown package kind')
    if kind == 'standalone': require(previous is None, 'standalone predecessor refused')
    else: token(previous, SHA, 'predecessor archive')
    require(isinstance(manifest['members'], dict) and set(manifest['members']) == set(files)-{'manifest.json'}, 'package inventory mismatch')
    for name, record in manifest['members'].items():
        obj(record, {'size','sha256'}, 'member pin')
        require(type(record['size']) is int and record['size'] == len(files[name]) and sha(files[name]) == token(record['sha256'], SHA, 'member digest'), 'member hash/size mismatch')
    config = obj(strict_json(files['launcher.json']), {'project','repository'}, 'launcher config')
    project = label(config['project'], 80); repository = token(config['repository'], REPO, 'repository')
    registry = obj(strict_json(files['registry.json']), {'current','entries'}, 'registry')
    require(isinstance(registry['entries'], list) and 0 < len(registry['entries']) <= MAX_ENTRIES, 'registry entry count')
    entries = []; prior = None
    expected_names = {'manifest.json','launcher.json','registry.json','roadmap.json'}
    roadmap = obj(strict_json(files['roadmap.json']), {'id','revision','milestones'}, 'roadmap')
    token(roadmap['id'], ID, 'roadmap id'); label(roadmap['revision'], 40)
    require(isinstance(roadmap['milestones'], list) and 0 < len(roadmap['milestones']) <= 512, 'roadmap count')
    milestones = set()
    for row in roadmap['milestones']:
        obj(row, {'id','title'}, 'milestone'); key = token(row['id'], ID, 'milestone id')
        require(key not in milestones, 'duplicate milestone'); milestones.add(key); label(row['title'], 160)
    for e in registry['entries']:
        obj(e, {'id','predecessor','milestone','post_tree'}, 'registry entry')
        key = token(e['id'], ID, 'entry id'); token(e['post_tree'], GIT, 'postimage tree')
        require(e['predecessor'] == prior and e['milestone'] in milestones and key not in [x['id'] for x in entries], 'registry history mismatch')
        prefix = 'payloads/'+key+'/'
        name = prefix+'manifest.json'; require(name in files, 'missing native manifest')
        payload = {k[len(prefix+'files/'):]:v for k,v in files.items() if k.startswith(prefix+'files/')}
        native = strict_json(files[name]); native_manifest(native,payload,repository)
        if protocol==PROJECT_SCHEMA:
            profile_name=prefix+'profile.json'
            require(profile_name in files,'missing declarative validation profile')
            profile=strict_json(files[profile_name])
            if profile.get('schema')==FORWARD_SCHEMA:
                require_version(manifest['launcher_compatibility']['minimum'],{'major':4,'minimum':'4.4.0'})
            elif profile.get('schema')==RECIPE_SCHEMA:
                require_version(manifest['launcher_compatibility']['minimum'],{'major':4,'minimum':'4.3.0'})
            require(native['plan']==validation_profile(profile,repository,native['plan']['changes'])
                    and native['artifact_metadata']==[],'native validation differs from declarative profile')
            expected_names.add(profile_name)
        require(native['source']['source_tree'] != e['post_tree'], 'no-op registry entry')
        if entries:
            require(native['source']['source_tree'] == entries[-1]['post_tree'], 'non-contiguous registry source tree')
        expected_names.add(name); expected_names.update(prefix+'files/'+p for p in payload)
        entries.append(e); prior=key
    require(set(files) == expected_names and registry['current'] == prior, 'extraneous member or invalid current entry')
    require((kind == 'standalone' and len(entries) == 1) or (kind == 'cumulative' and len(entries) >= 2), 'invalid package history length')
    return Package(expected,kind,previous,project,repository,prior,tuple(entries),files,roadmap,protocol)


def load(path: Path, expected: str) -> Package:
    return load_bytes(pinned_read(path, expected), expected)


def verify_transition(old: Package, new: Package) -> None:
    require(new.protocol==old.protocol and new.kind == 'cumulative' and new.previous == old.digest and new.repository == old.repository
            and new.project == old.project and new.roadmap['id'] == old.roadmap['id'], 'predecessor identity mismatch')
    require(len(new.entries) == len(old.entries)+1 and new.entries[:-1] == old.entries, 'history replaced or skipped')
    require(new.roadmap['milestones'][:len(old.roadmap['milestones'])] == old.roadmap['milestones'], 'historical roadmap changed')
    for name, data in old.members.items():
        if name.startswith('payloads/'):
            require(new.members.get(name) == data, 'historic payload replaced')


def build_data(members: dict[str, bytes], *, predecessor: str | None = None, protocol: str = SCHEMA) -> bytes:
    """Deterministic library primitive; qualification/publishing are separate."""
    require('manifest.json' not in members, 'manifest generated, not caller supplied')
    require(protocol in (SCHEMA,PROJECT_SCHEMA),'unsupported build protocol')
    schemas={strict_json(v).get('schema') for k,v in members.items() if k.startswith('payloads/') and k.endswith('/profile.json')} if protocol==PROJECT_SCHEMA else set()
    minimum=('4.4.0' if FORWARD_SCHEMA in schemas else '4.3.0' if RECIPE_SCHEMA in schemas else
             '4.1.0' if protocol==PROJECT_SCHEMA else '4.0.0')
    manifest = {'schema':protocol,'kind':'cumulative' if predecessor else 'standalone',
                'previous_package_sha256':predecessor,'launcher_compatibility':{'major':4,'minimum':minimum},
                'native_interface':INTERFACE,'members':{k:{'size':len(v),'sha256':sha(v)} for k,v in members.items()}}
    raw = archive_bytes({**members,'manifest.json':canonical(manifest)})
    load_bytes(raw,sha(raw))
    return raw
