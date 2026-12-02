"""Exact committed-source and reusable-workflow controls; never invokes Gradle."""
from __future__ import annotations
import json
from pathlib import Path
import subprocess
from zipfile import ZipFile
import xml.etree.ElementTree as ET

import pytest
from devtool import ci24_profiles as p
from devtool import ci24_hooklab as h
from devtool.github_actions import GitHubActionsError


def fixture(tmp_path,event):
    root=tmp_path/'repo';root.mkdir()
    def git(*a):return subprocess.check_output(['git','-C',str(root),*a],text=True).strip()
    git('init','-b','main');git('config','user.name','Fixture');git('config','user.email','fixture@example.invalid')
    def file(name,data):
        path=root/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_text(data)
    for i in range(48):file(f'app/src/test/java/fixture/C{i:02d}Test.java',f'package fixture; public class C{i:02d}Test {{ @Test public void verifies() {{}} /* @Test fake */ }}')
    policy={'central':'https://repo.maven.apache.org/maven2/','mirror':'https://maven-central.storage-download.googleapis.com/maven2/','primary_fingerprint':'BC900CD2FC9A9D906ECBA48BE3822B59020A349D','signing_fingerprint':'E7DC75FC24FB3C8DFE8086AD3D5839A2262CBBFB','coordinates':{'org.jetbrains.kotlinx:kotlinx-coroutines-core-jvm:1.7.1':['pom','module','jar'],'org.jetbrains.kotlinx:kotlinx-coroutines-bom:1.7.1':['pom']}}
    file('gradle/ci/dependency-policy.json',json.dumps(policy));file('app/build.gradle.kts','plugins {}\n');file('.github/workflows/android.yml','name: Fixture\n');git('add','.');git('commit','-m','fixture')
    source=git('rev-parse','HEAD');tree=git('rev-parse','HEAD^{tree}');ident={'repository':'Mikeyphw/MikeysHookLab','source_sha':source,'source_tree':tree,'run_id':'99','run_attempt':'1'}
    graph,resolution=h.graph_digests(root,source);full=event=='pull_request';profile='full' if full else 'jvm'
    locks=['app.lockfile','probe-target.lockfile'] if full else ['app.lockfile'];files={n:'a'*64 for n in ['modules/test','wrapper/test','repository/.hooklab-attestation.json',*('locks/'+n for n in locks)]};mirror=[]
    if full:
        for c,exts in sorted(policy['coordinates'].items()):
            group,module,version=c.split(':')
            for ext in exts:
                name=f'{group.replace(".","/")}/{module}/{version}/{module}-{version}.{ext}'
                item={'path':name,'sha256':'b'*64,'endpoint':policy['central'],'verification':{'method':'CANONICAL_HTTPS'}}
                if ext=='module':item['metadata_identity']={'requested':[group,module,version],'component':[group,module,version],'owner_url':None}
                files['repository/'+name]=item['sha256'];mirror.append(item)
    tasks=[':app:assembleDebug',':app:assembleDebugAndroidTest',':app:testDebugUnitTest',':app:lintDebug',':probe-target:assembleDebug',':probe-target:lintDebug',':app:assembleRelease'] if full else [':app:testDebugUnitTest']
    ready={'schema':'hooklab.dependencies.v2',**ident,'graph_sha256':graph,'resolution_sha256':resolution,'profile':profile,'tasks':tasks,'offline_result':'PASS','elapsed_seconds':1,'reused_ready':False,'locks':locks,'files':files,'mirror':{'primary':policy['primary_fingerprint'],'signer':policy['signing_fingerprint'],'files':mirror}}
    paths={};rows=[]
    def enc(x):return json.dumps(x,sort_keys=True).encode()
    def arc(name,members):
        path=tmp_path/(name+'.zip');paths[name]=path
        with ZipFile(path,'w') as z:
            for k,v in members.items():z.writestr(k,v)
    ready_raw=enc(ready);dep=h.digest(ready_raw);arc('hooklab-dependencies-99-1',{'ready.json':ready_raw})
    inv=h.inventory(root,source);assert len(inv)==48
    for i in range(1,25):
        chosen={k:inv[k] for k in list(inv)[i-1::24]};cases=sorted([[k,m] for k,v in chosen.items() for m in v['methods']]);xml=ET.Element('testsuite',{'tests':str(len(cases)),'failures':'0','errors':'0','skipped':'0','disabled':'0'})
        for k,m in cases:ET.SubElement(xml,'testcase',{'classname':k,'name':m})
        raw=ET.tostring(xml);hashes={'TEST-fixture.xml':h.digest(raw)}
        receipt={'schema':'hooklab.ci24.shard.v1',**ident,'dependency_receipt_sha256':dep,'shard':i,'shards':24,'classes':chosen,'status':'PASS','gradle_exit':0,'release_qualified':False,'physical_device_qualified':False,'junit_sha256':hashes,'tests':cases,'test_count':len(cases)}
        r=enc(receipt);arc(p.HOOKLAB.shard_name(i,99),{'receipt.json':r,'junit/TEST-fixture.xml':raw})
        rows.append({'shard':i,'receipt_sha256':h.digest(r),'test_count':len(cases),'classes':sorted(chosen),'junit_sha256':hashes})
    summary={'schema':'hooklab.ci24.summary.v1',**ident,'dependency_receipt_sha256':dep,'overall':'PASS_CI24_VERIFIED','shard_count':24,'class_count':len(inv),'test_count':48,'shards':rows,'release_qualified':False,'physical_device_qualified':False,'emulator_ui_qualified':False};arc(p.HOOKLAB.summary_name(99),{'CI24_SUMMARY.json':enc(summary)})
    return root,source,paths


@pytest.mark.parametrize('event',['pull_request','workflow_dispatch'])
@pytest.mark.parametrize('fault',[None,'readiness','mixed-attempt','junit','summary'])
def test_hooklab_evidence(tmp_path,event,fault):
    root,source,paths=fixture(tmp_path,event)
    assert set(paths)==p.HOOKLAB.artifacts(99)
    if not fault:
        assert h.verify(root,source,99,event,paths)['tests']==48
        return
    name,member={'readiness':('hooklab-dependencies-99-1','ready.json'),'mixed-attempt':(p.HOOKLAB.shard_name(1,99),'receipt.json'),'junit':(p.HOOKLAB.shard_name(1,99),'junit/TEST-fixture.xml'),'summary':(p.HOOKLAB.summary_name(99),'CI24_SUMMARY.json')}[fault]
    path=paths[name]
    with ZipFile(path) as z:members={k:z.read(k) for k in z.namelist()}
    if fault=='junit':members[member]=members[member].replace(b'failures="0"',b'failures="1"')
    else:
        row=json.loads(members[member]);row[{'readiness':'graph_sha256','mixed-attempt':'run_attempt','summary':'test_count'}[fault]]={'readiness':'0'*64,'mixed-attempt':'2','summary':47}[fault];members[member]=json.dumps(row).encode()
    with ZipFile(path,'w') as z:
        for k,v in members.items():z.writestr(k,v)
    with pytest.raises(GitHubActionsError):h.verify(root,source,99,event,paths)


def test_hooklab_route_distinguishes_parent_and_standalone():
    profile=p.profile_for('Mikeyphw/MikeysHookLab')
    assert profile.workflow_for('pull_request')=='android.yml' and profile.workflow_for()=='hooklab-ci24.yml'
    assert 'ci24 / JVM / shard 24/24' in profile.jobs('pull_request') and 'JVM / shard 24/24' in profile.jobs()
    assert profile.skipped_jobs('pull_request')=={'ci24 / Standalone dependency preparation'} and not profile.skipped_jobs('workflow_dispatch')
    assert 'Android build, unit tests and lint' in profile.jobs('pull_request') and len(profile.artifacts(99))==26
