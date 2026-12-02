"""Independent, committed-source verification for the reviewed HookLab CI24 contract.

No consumer code is executed; Gradle stays on hosted CI. The caller owns exact
run/job/attempt and authenticated archive-byte verification.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import stat
import xml.etree.ElementTree as ET
from zipfile import ZipFile, BadZipFile

from . import ci24_profiles as p
from .github_actions import GitHubActionsError
from .native_source_identity import git_bytes


def digest(data):
    return hashlib.sha256(data).hexdigest()


def hex64(value):
    return isinstance(value,str) and re.fullmatch('[a-f0-9]{64}',value) is not None


def document(raw):
    def pairs(items):
        result={}
        for key,value in items:
            p.require(key not in result,'duplicate evidence key')
            result[key]=value
        return result
    def reject(_):
        raise ValueError('nonfinite evidence')
    obj=json.loads(raw,object_pairs_hook=pairs,parse_constant=reject)
    p.require(isinstance(obj,dict),'evidence object required')
    return obj


def archive(path, *, junit=False):
    with ZipFile(path) as z:
        result={};total=0
        p.require(0<len(z.infolist())<=2048,'invalid archive inventory')
        for item in z.infolist():
            name=item.filename;parts=PurePosixPath(name).parts
            p.require(name not in result and len(parts)>0 and not name.startswith('/') and '\\' not in name and not any(x in ('.','..') for x in name.split('/')) and not item.is_dir() and stat.S_IFMT(item.external_attr>>16) in (0,stat.S_IFREG),'unsafe evidence archive member')
            p.require(len(parts)==1 or (junit and len(parts)==2 and parts[0]=='junit' and re.fullmatch(r'TEST-[^/]+\.xml',parts[1])),'unexpected nested evidence')
            total+=item.file_size
            p.require(0<item.file_size<=16*1024*1024 and total<=64*1024*1024,'evidence size limit')
            result[name]=z.read(item)
        return result


def source_data(root, row):
    p.require(row[0] in ('100644','100755') and row[1]=='blob' and 0<=row[3]<=32*1024*1024,'unsafe source member')
    data=git_bytes(root,'cat-file','blob',row[2]);p.require(len(data)==row[3],'source member size differs');return data


def inventory(root, source):
    inv={}
    for name,row in sorted(p.tree_entries(root,source,'app/src/test').items()):
        if not name.endswith(('.java','.kt')):continue
        raw=source_data(root,row)
        clean=re.sub(r'//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'',' ',raw.decode(),flags=re.S)
        count=len(re.findall(r'@(?:org\.junit\.)?Test\b',clean))
        if not count:
            p.require(not name.endswith(('Test.java','Test.kt')),'empty test class');continue
        p.require(name.endswith('.java') and not re.search(r'@(?:Ignore|RunWith|Parameterized)\b',clean),'unreviewed JVM test form')
        pkg=re.search(r'\bpackage\s+([\w.]+)\s*;',clean)
        methods=re.findall(r'@(?:org\.junit\.)?Test\b(?:\s*\([^)]*\))?\s*(?:public\s+)?(?:final\s+)?void\s+(\w+)\s*\(',clean)
        p.require(pkg is not None and len(methods)==len(set(methods))==count,'unsupported JVM roster')
        fq=pkg[1]+'.'+Path(name).stem
        p.require(re.fullmatch(r'(?:[A-Za-z_$][\w$]*\.)+[A-Za-z_$][\w$]*',fq,flags=re.ASCII) and fq not in inv,'duplicate or unsafe class')
        inv[fq]={'path':name,'sha256':digest(raw),'methods':sorted(methods)}
    p.require(len(inv)>=24,'insufficient committed test classes')
    return dict(sorted(inv.items()))


def graph_digests(root,source):
    graph=hashlib.sha256();resolution=hashlib.sha256()
    for name,row in sorted(p.tree_entries(root,source).items()):
        build=(name.endswith(('.gradle','.gradle.kts','.lockfile')) or Path(name).name in ('gradle.properties','gradle-wrapper.properties','gradle-wrapper.jar','libs.versions.toml','verification-metadata.xml','versions.properties','gradle.lockfile') or name.startswith(('gradle/','buildSrc/','build-logic/')) or name=='gradlew')
        qa=name.startswith(('.github/actions/','.github/workflows/','scripts/qa/','config/qualification-')) or name=='scripts/ci_gradle_retry.sh'
        if not (build or qa):continue
        line=name.encode()+b'\0'+digest(source_data(root,row)).encode()+b'\n'
        graph.update(line)
        if build:resolution.update(line)
    return graph.hexdigest(),resolution.hexdigest()


def readiness(root,source,raw,ident,event):
    row=document(raw);profile='full' if event=='pull_request' else 'jvm'
    tasks=[':app:assembleDebug',':app:assembleDebugAndroidTest',':app:testDebugUnitTest',':app:lintDebug',':probe-target:assembleDebug',':probe-target:lintDebug',':app:assembleRelease'] if profile=='full' else [':app:testDebugUnitTest']
    graph,resolution=graph_digests(root,source)
    p.require(all(row.get(k)==v for k,v in {**ident,'schema':'hooklab.dependencies.v2','graph_sha256':graph,'resolution_sha256':resolution,'profile':profile,'tasks':tasks,'offline_result':'PASS'}.items()),'dependency readiness identity differs')
    p.require(type(row['elapsed_seconds']) is int and row['elapsed_seconds']>=0 and type(row['reused_ready']) is bool,'invalid dependency timing evidence')
    files=row['files'];p.require(isinstance(files,dict) and files and all(isinstance(k,str) and '/' in k and not PurePosixPath(k).is_absolute() and '..' not in PurePosixPath(k).parts and hex64(v) for k,v in files.items()),'invalid dependency inventory')
    p.require(all(any(k.startswith(prefix+'/') for k in files) for prefix in ('modules','wrapper','repository','locks')),'missing dependency snapshot roots')
    locks=row['locks'];required={'app.lockfile','probe-target.lockfile'} if profile=='full' else {'app.lockfile'}
    p.require(isinstance(locks,list) and locks==sorted(set(locks)) and required<=set(locks) and all('locks/'+n in files for n in locks),'lock receipt differs')
    policy=document(p.blob(root,source,'gradle/ci/dependency-policy.json'));mirror=row['mirror'];rows=mirror['files']
    p.require(mirror['primary']==policy['primary_fingerprint'] and mirror['signer']==policy['signing_fingerprint'],'mirror trust differs')
    expected=[]
    if profile=='full':
        for coordinate,exts in sorted(policy['coordinates'].items()):
            group,module,version=coordinate.split(':')
            p.require(group=='org.jetbrains.kotlinx' and module in ('kotlinx-coroutines-core-jvm','kotlinx-coroutines-bom') and version=='1.7.1','unreviewed coordinate')
            for ext in exts:
                p.require(ext in ('pom','module','jar'),'unreviewed extension');expected.append(f'{group.replace(".","/")}/{module}/{version}/{module}-{version}.{ext}')
    alternative=[x for n in expected for x in ([n,n[:-4]+'.module'] if 'coroutines-bom' in n and n.endswith('.pom') else [n])]
    p.require([r['path'] for r in rows] in (expected,alternative),'mirror inventory differs')
    signed=False
    for item in rows:
        name=item['path'];p.require(files.get('repository/'+name)==item['sha256'] and hex64(item['sha256']),'mirror artifact digest differs')
        if name.endswith('.module'):
            module,version=PurePosixPath(name).parts[-3:-1];group='org.jetbrains.kotlinx';want=[group,module,version];mid=item['metadata_identity']
            p.require(mid.get('requested')==want and ((mid.get('component') in (None,want) and mid.get('owner_url') is None) or (module=='kotlinx-coroutines-core-jvm' and mid.get('component')==[group,'kotlinx-coroutines-core',version] and mid.get('owner_url')==f'../../kotlinx-coroutines-core/{version}/kotlinx-coroutines-core-{version}.module')),'metadata identity differs')
        v=item['verification'];method=v['method']
        if method=='CANONICAL_HTTPS':p.require(item['endpoint']==policy['central'],'canonical origin differs')
        elif method=='CANONICAL_CHECKSUM':
            length={'sha256':64,'sha512':128}.get(v['algorithm']);p.require(item['endpoint']==policy['mirror'] and length is not None and re.fullmatch('[a-f0-9]{'+str(length)+'}',v['expected']) and (length!=64 or v['expected']==item['sha256']),'canonical checksum differs')
        elif method=='PINNED_PGP':
            signed=True;p.require(item['endpoint']==policy['mirror'] and v['primary']==policy['primary_fingerprint'] and v['signer']==policy['signing_fingerprint'] and hex64(v['signature_sha256']) and files.get('repository/'+name+'.asc')==v['signature_sha256'],'signature proof differs')
        else:p.require(False,'unreviewed mirror method')
    p.require('repository/.hooklab-attestation.json' in files and (not signed or (hex64(mirror.get('certificate_sha256')) and files.get('repository/publisher.asc')==mirror['certificate_sha256'])),'mirror attestation missing')
    return digest(raw)


def verify(root,source,run,event,archives):
    try:
        ident={'repository':'Mikeyphw/MikeysHookLab','source_sha':source,'source_tree':git_bytes(root,'rev-parse',source+'^{tree}').decode().strip(),'run_id':str(run),'run_attempt':'1'}
        dep=archive(archives[f'hooklab-dependencies-{run}-1']);p.require(set(dep)=={'ready.json'},'dependency receipt inventory differs')
        dep_hash=readiness(root,source,dep['ready.json'],ident,event);inv=inventory(root,source);rows=[]
        for i in range(1,25):
            selected={k:inv[k] for k in list(inv)[i-1::24]};members=archive(archives[p.HOOKLAB.shard_name(i,run)],junit=True);raw=members.pop('receipt.json');receipt=document(raw)
            want={'schema':'hooklab.ci24.shard.v1',**ident,'dependency_receipt_sha256':dep_hash,'shard':i,'shards':24,'classes':selected,'status':'PASS','gradle_exit':0,'release_qualified':False,'physical_device_qualified':False}
            p.require(all(receipt.get(k)==v and type(receipt.get(k)) is type(v) for k,v in want.items()),'shard receipt identity differs')
            cases=set();hashes={};expected={(k,m) for k,v in selected.items() for m in v['methods']}
            for name,xml in sorted(members.items()):
                p.require(name.startswith('junit/TEST-') and name.endswith('.xml') and len(xml)<=8*1024*1024 and b'<!DOCTYPE' not in xml.upper() and b'<!ENTITY' not in xml.upper(),'unsafe JVM evidence')
                el=ET.fromstring(xml);children=el.findall('testcase');p.require(el.tag=='testsuite' and int(el.get('tests','-1'))==len(children)>0 and all(int(el.get(k,'0'))==0 for k in ('failures','errors','skipped','disabled')),'failed JVM suite')
                for case in children:
                    key=(case.get('classname'),case.get('name'));p.require(key in expected and key not in cases and not any(case.find(k) is not None for k in ('failure','error','skipped')),'failed, duplicate or unknown JVM method');cases.add(key)
                hashes[Path(name).name]=digest(xml)
            p.require(cases==expected and receipt['junit_sha256']==hashes and receipt['tests']==sorted([list(k) for k in cases]) and type(receipt['test_count']) is int and receipt['test_count']==len(cases),'JVM evidence differs from source')
            rows.append({'shard':i,'receipt_sha256':digest(raw),'test_count':len(cases),'classes':sorted(selected),'junit_sha256':hashes})
        summary=archive(archives[p.HOOKLAB.summary_name(run)]);p.require(set(summary)=={'CI24_SUMMARY.json'},'summary inventory differs');raw=summary['CI24_SUMMARY.json']
        expected={'schema':'hooklab.ci24.summary.v1',**ident,'dependency_receipt_sha256':dep_hash,'overall':'PASS_CI24_VERIFIED','shard_count':24,'class_count':len(inv),'test_count':sum(x['test_count'] for x in rows),'shards':rows,'release_qualified':False,'physical_device_qualified':False,'emulator_ui_qualified':False}
        p.require(document(raw)==expected,'summary not independently reproduced')
        return {'tests':expected['test_count'],'modules':len(inv),'summary_json_sha256':digest(raw)}
    except (OSError,ValueError,KeyError,TypeError,ET.ParseError,BadZipFile,RecursionError) as exc:
        raise GitHubActionsError('CI24 provider: malformed HookLab evidence') from exc
