from __future__ import annotations

from dataclasses import replace
import hashlib
import json
from pathlib import Path
import subprocess
from zipfile import ZipFile
import xml.etree.ElementTree as ET

import pytest

from devtool import ci24_profiles as p
from devtool.github_actions import GitHubActionsError
from devtool import qualification_workflows as q

ROOT=Path(__file__).resolve().parents[1]


def git(root,*args):
    return subprocess.check_output(['git','-C',str(root),*args],text=True).strip()


def init(root):
    root.mkdir();git(root,'init','-b','main');git(root,'config','user.name','Fixture');git(root,'config','user.email','fixture@example.invalid')


def commit(root):
    git(root,'add','.');git(root,'commit','-m','fixture');return git(root,'rev-parse','HEAD')


def test_reviewed_devtool_committed_roster_and_workflow(tmp_path):
    source=git(ROOT,'rev-parse','HEAD')
    # No source import or test execution: derive independently from Git
    # objects and compare with the actual reviewed producer implementation.
    import importlib.util
    spec=importlib.util.spec_from_file_location('reviewed_ci24_producer',ROOT/'tools/actions_full_pytest_ci.py')
    mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(mod)
    p.bind(ROOT,source,p.DEVTOOL)
    entries=p.tree_entries(ROOT,source,'tests')
    names=sorted(n for n,r in entries.items() if Path(n).name.startswith('test_') and n.endswith('.py') and r[1]=='blob')
    # Reproduce the producer on a disposable directory using committed sizes,
    # since current candidate may contain uncommitted test additions.
    for n in names:
        dest=tmp_path/n;dest.parent.mkdir(parents=True,exist_ok=True);dest.touch()
        with dest.open('wb') as f:f.truncate(entries[n][3])
    groups=mod.partitions(tmp_path,names,24);digest=mod.inventory_digest(names)
    receipts=[{'shard':i+1,'modules':group,'inventory_sha256':digest,'inventory_count':len(names)} for i,group in enumerate(groups)]
    p.verify_devtool_roster(ROOT,source,receipts)
    receipts[0]['modules'],receipts[1]['modules']=receipts[1]['modules'],receipts[0]['modules']
    with pytest.raises(GitHubActionsError,match='assignment'):p.verify_devtool_roster(ROOT,source,receipts)


def test_discovery_and_source_pins_fail_closed(tmp_path):
    root=tmp_path/'repo';init(root)
    wf=root/'.github/workflows/ci24.yml';wf.parent.mkdir(parents=True);wf.write_text('name: CI24\n')
    src=commit(root)
    info=p.discover(root,src,'example/consumer')
    assert info['status']=='UNREVIEWED' and info['workflow_candidates']==['.github/workflows/ci24.yml']
    with pytest.raises(GitHubActionsError,match='no reviewed provider'):p.profile_for('example/consumer')
    provider=replace(p.DEVTOOL,pins=((str(wf.relative_to(root)),git(root,'rev-parse','HEAD:.github/workflows/ci24.yml')),))
    p.bind(root,src,provider)
    wf.write_text('name: changed\n');new=commit(root)
    with pytest.raises(GitHubActionsError,match='differs'):p.bind(root,new,provider)
    p.bind(root,src,provider) # no repinning historical source


def make_iceraven(tmp_path):
    root=tmp_path/'repo';init(root);(root/'tests').mkdir()
    (root/'tests/__init__.py').write_bytes(b'')
    (root/'tests/test_demo.py').write_text('import unittest\nclass Fixture(unittest.TestCase):\n'+''.join(f'    def test_{i:02d}(self): self.assertTrue(True)\n' for i in range(48)))
    case=root/p.CASE_FILE;case.parent.mkdir(parents=True);roster=[f'test_{i:02d}' for i in range(24)]
    case.write_text(''.join(f'    "{n}" to {{\n' for n in roster));source=commit(root)
    ident={'repository':'Mikeyphw/IceravenX','source_sha':source,'source_tree':git(root,'rev-parse','HEAD^{tree}'),'run_id':99,'run_attempt':1,'scope':'core-m00-m07a-python-and-jvm-regression'}
    names=p.unittest_roster(root,source);assert len(names)==48
    paths={};digests={}
    def archive(name,members):
        path=tmp_path/(name+'.zip');paths[name]=path
        with ZipFile(path,'w') as z:
            for key,raw in members.items():z.writestr(key,raw)
    def enc(obj):return json.dumps(obj,sort_keys=True).encode()
    for i in range(1,25):
        chosen=names[i-1::24];raw=enc({'schema_version':1,'identity':ident,'shard':i,'tests':chosen,'status':'PASS','ran':len(chosen),'failures':0,'errors':0,'skips':0,'expected_failures':0,'unexpected_successes':0})
        digests[str(i)]=hashlib.sha256(raw).hexdigest();archive(p.ICERAVEN.shard_template.format(shard=i),{'receipt.json':raw})
    xml=ET.Element('testsuite',{'tests':'24','failures':'0','errors':'0','skipped':'0'})
    for name in roster:ET.SubElement(xml,'testcase',{'classname':p.TEST_CLASS,'name':f'verify[{name}]'})
    raw=ET.tostring(xml);xml_name='TEST-fixture.xml';jvm={'cases':roster,'test_count':24,'xml_sha256':{xml_name:hashlib.sha256(raw).hexdigest()}}
    receipt=enc({'schema_version':1,'identity':ident,'status':'PASS',**jvm})
    archive('iceravenx-ci24-jvm',{'receipt.json':receipt,xml_name:raw})
    summary={'schema_version':1,'identity':ident,'status':'PASS','shards':24,'test_count':48,'receipt_sha256':digests,'release_qualified':False,'jvm':jvm,'jvm_receipt_sha256':hashlib.sha256(receipt).hexdigest()}
    archive(p.ICERAVEN.summary_artifact,{'summary.json':enc(summary)})
    return root,source,paths


@pytest.mark.parametrize('fault',[None,'wrong-run','wrong-roster','duplicate','jvm-failed','summary','mixed-attempt'])
def test_iceraven_independent_evidence(tmp_path,fault):
    root,source,paths=make_iceraven(tmp_path)
    assert p.ICERAVEN.workflow=='iceravenx-ci24.yml' and len(p.ICERAVEN.jobs())==27 and len(p.ICERAVEN.artifacts())==26
    if fault is None:
        outcome=p.verify_iceraven(root,source,99,paths)
        assert outcome['tests']==72 and outcome['modules']==1
        return
    name=p.ICERAVEN.shard_template.format(shard=1)
    path=paths[name]
    if fault in ('wrong-run','wrong-roster','duplicate','mixed-attempt'):
        with ZipFile(path) as z:row=json.loads(z.read('receipt.json'))
        if fault=='wrong-run':row['identity']['run_id']=100
        elif fault=='mixed-attempt':row['identity']['run_attempt']=2
        elif fault=='wrong-roster':row['tests'][0]='tests.fake.Fixture.test_fake'
        with ZipFile(path,'w') as z:
            z.writestr('receipt.json',json.dumps(row))
            if fault=='duplicate':
                with pytest.warns(UserWarning):z.writestr('receipt.json',json.dumps(row))
    elif fault=='jvm-failed':
        path=paths['iceravenx-ci24-jvm']
        with ZipFile(path) as z:members={n:z.read(n) for n in z.namelist()}
        members['TEST-fixture.xml']=members['TEST-fixture.xml'].replace(b'failures="0"',b'failures="1"')
        with ZipFile(path,'w') as z:
            for n,raw in members.items():z.writestr(n,raw)
    else:
        with ZipFile(paths[p.ICERAVEN.summary_artifact],'w') as z:z.writestr('summary.json','{"status":"PASS"}')
    with pytest.raises(GitHubActionsError):p.verify_iceraven(root,source,99,paths)


def test_committed_profile_selection_and_historical_source(tmp_path):
    root=tmp_path/'repo';init(root)
    wf=root/'.github/workflows/ci24.yml';wf.parent.mkdir(parents=True);wf.write_text('name: CI24\n')
    historic=commit(root)
    declaration=root/p.DECLARATION_PATH;declaration.parent.mkdir()
    declaration.write_text(json.dumps({'schema':1,'repository':p.DEVTOOL.repository,'provider':p.DEVTOOL.id}))
    approved=commit(root)
    assert p.select(root,approved,p.DEVTOOL.repository)==p.DEVTOOL
    declaration.write_text(json.dumps({'schema':1,'repository':p.DEVTOOL.repository,'provider':p.HOOKLAB.id}))
    assert p.select(root,approved,p.DEVTOOL.repository)==p.DEVTOOL # working-tree drift not authority
    rejected=commit(root)
    with pytest.raises(GitHubActionsError,match='not reviewed'):p.select(root,rejected,p.DEVTOOL.repository)
    assert p.select(root,historic,p.DEVTOOL.repository)==p.DEVTOOL
    declaration.write_text('{"schema":1,"schema":1,"repository":"mikeyphw/devtool","provider":"devtool-ci24-v1"}')
    duplicate=commit(root)
    with pytest.raises(GitHubActionsError,match='invalid committed'):p.select(root,duplicate,p.DEVTOOL.repository)
    declaration.unlink();declaration.symlink_to('../.github/workflows/ci24.yml');unsafe=commit(root)
    with pytest.raises(GitHubActionsError,match='unsafe committed'):p.select(root,unsafe,p.DEVTOOL.repository)


def test_unknown_repository_cannot_self_authorize_reviewed_verifier(tmp_path):
    root=tmp_path/'repo';init(root)
    declaration=root/p.DECLARATION_PATH;declaration.parent.mkdir()
    declaration.write_text(json.dumps({'schema':1,'repository':'owner/unknown','provider':p.DEVTOOL.id}))
    source=commit(root)
    with pytest.raises(GitHubActionsError,match='no reviewed provider'):p.select(root,source,'owner/unknown')
