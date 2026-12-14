"""Batch E data-only authoring, test placement and scoped native recovery."""
from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import select
import shutil
import subprocess
import sys
import zipfile

import pytest

from devtool import launcher_v4_package as p, launcher_v4 as ui, launcher_v4_native as native
from devtool import launcher_v4_author as author, launcher_v4_recovery as recovery
from devtool.launcher_v4_install import build
from devtool.native_interruption import recover
from devtool.run_recovery import plan
from devtool.run_store import RunCatalog
from devtool.core_runtime import private_run_root
from devtool.delivery_adoption import scaffold_overlay

ROOT=Path(__file__).resolve().parents[1]
RID='9'*32


def git(repo,*args):
    return subprocess.check_output(['git','-C',str(repo),*args],text=True).strip()


def init(repo,remote='https://github.com/example/showcase-private.git'):
    repo.mkdir();git(repo,'init','-b','main');git(repo,'config','user.name','Disposable fixture')
    git(repo,'config','user.email','fixture@example.invalid');git(repo,'remote','add','origin',remote)


def profile(local=None,hosted=None,provider='none'):
    return {'schema':p.PROFILE_SCHEMA,'dependencies':['pytest'],
            'local_pytest':local or ['tests/test_value.py'],
            'hosted_pytest':hosted or [],'hosted_provider':provider}


def manifest(source='a'*40,tree='b'*40,repository='example/showcase-private',config=None):
    conf=config or profile();changes=[{'path':'value.txt','action':'modify'}]
    return {'schema':'devtool.launcher-contract.v3','name':'showcase-v3-private',
            'source':{'repository':repository,'branch':'feature/reference','source_sha':source,'source_tree':tree},
            'devtool':{'repository':'Mikeyphw/devtool','source_sha':'d'*40,'source_tree':'e'*40,
                       'schema_blob':'f'*40,'module_blob':'1'*40,'runtime_compatibility':{'major':3,'minimum':'3.2.1'},
                       'bootstrap_profile':'native-terminal-v1'},'plan':p.validation_profile(conf,repository,changes),
            'inventory':[{'path':'value.txt','action':'modify','source_blob_sha':'c'*40,'payload_sha256':p.sha(b'new\n')}],
            'delivery':{'base':'main','commit_message':'feat: private reference','pr_title':'Private reference','pr_body':''},
            'limitations':dict.fromkeys(('release_qualified','device_qualified','auto_merge_permitted','local_gradle_permitted'),False),
            'artifact_metadata':[]}


def members(m=None,config=None,post='2'*40):
    m=m or manifest(config=config);conf=config or profile()
    return {'launcher.json':p.canonical({'project':'Private Showcase reference','repository':m['source']['repository']}),
            'roadmap.json':p.canonical({'id':'showcase-private','revision':'1','milestones':[{'id':'M1','title':'Reference'}]}),
            'registry.json':p.canonical({'current':'one','entries':[{'id':'one','predecessor':None,'milestone':'M1','post_tree':post}]}),
            'payloads/one/manifest.json':p.canonical(m),'payloads/one/profile.json':p.canonical(conf),
            'payloads/one/files/value.txt':b'new\n'}


def test_typed_plan_and_deterministic_package():
    data=members();raw=p.build_data(data,protocol=p.PROJECT_SCHEMA)
    assert p.build_data(data,protocol=p.PROJECT_SCHEMA)==raw
    package=p.load_bytes(raw,p.sha(raw));assert package.protocol==p.PROJECT_SCHEMA
    assert package.profile()==profile() and package.summary()['hosted_acceptance']=='NOT_APPLICABLE'
    assert package.native()[0]['plan']['validation']['tests'][0]['command']==['python3','-B','-m','pytest','-x','-q','tests/test_value.py']
    assert '__main__.py' not in package.members and not any(x.startswith('devtool/') for x in package.members)
    old=members();old.pop('payloads/one/profile.json');legacy=p.build_data(old)
    assert p.load_bytes(legacy,p.sha(legacy)).protocol==p.SCHEMA
    with pytest.raises(ValueError):p.build_data(data)  # v1 cannot silently accept v2 profile data


@pytest.mark.parametrize('change',[
    {'command':['sh','-c','true']},{'env':{'PYTHONPATH':'evil'}},{'approve_remote':True},
    {'dependencies':['pytest','http://evil.invalid']},{'dependencies':[]},{'local_pytest':[]},
    {'local_pytest':['-k','anything']},{'local_pytest':['tests/test_value.py::test_ok[--skip]']},
    {'local_pytest':['../tests/test_value.py']},{'local_pytest':['tests/test_value.py','tests/test_value.py::test_x']},
    {'hosted_provider':'unknown'},{'hosted_provider':p.CI24_PROVIDER,'hosted_pytest':['tests/test_value.py']},
    {'hosted_pytest':['tests/test_value.py']},
])
def test_profile_refuses_orchestration_or_downgrade(change):
    conf=profile();conf.update(change)
    with pytest.raises(ValueError):p.validation_profile(conf,'example/showcase-private',[])


def test_profile_refuses_native_plan_tampering():
    m=manifest();m['plan']['validation']['tests'][0]['command']=['python3','-c','pass']
    with pytest.raises(ValueError):p.build_data(members(m),protocol=p.PROJECT_SCHEMA)
    m=manifest();m['plan']['validation']['rollback_on_failure']=False
    with pytest.raises(ValueError):p.build_data(members(m),protocol=p.PROJECT_SCHEMA)
    with pytest.raises(ValueError):p.validation_profile(profile(['tests/test_value.py::test_ok']),
               'example/showcase-private',[{'path':'tests/test_value.py','action':'modify'}])


def test_hosted_placement_exact_provider(monkeypatch,tmp_path):
    conf=profile(['tests/test_value.py::test_ok'],['tests/test_value.py','tests/test_heavy.py'],p.CI24_PROVIDER)
    m=manifest(repository='Mikeyphw/devtool',config=conf)
    payload={'value.txt':b'new\n','tests/test_value.py':b'def test_ok(): pass\n','tests/test_heavy.py':b'def test_heavy(): pass\n'}
    def exact(repo,*args):return p.CI24_BLOBS[args[-1].split(':',1)[1]]
    monkeypatch.setattr(native,'_git',exact)
    assert native.verify_profile_source(tmp_path,m,payload,conf,dependencies=False)['hosted_modules']==2
    monkeypatch.setattr(native,'_git',lambda *a:'0'*40)
    with pytest.raises(ValueError,match='provider'):native.verify_profile_source(tmp_path,m,payload,conf,dependencies=False)
    with pytest.raises(ValueError,match='provider changes'):p.validation_profile(conf,'Mikeyphw/devtool',[{'path':next(iter(p.CI24_BLOBS)),'action':'modify'}])


@pytest.fixture(scope='module')
def runtime(tmp_path_factory):
    rt=tmp_path_factory.mktemp('runtime-parent')/'runtime';init(rt,'https://github.com/Mikeyphw/devtool.git')
    # Native validation runs before added payload paths enter the Git index.
    # Include the reviewed Batch E/F runtime additions explicitly; do not copy
    # arbitrary untracked files or silently omit required native interfaces.
    added_modules=('launcher_v4_author','launcher_v4_recovery','launcher_v4_migrate',
                   'launcher_v4_lifecycle','launcher_v4_lifecycle_graph','launcher_v4_plan','ci24_profiles','ci24_hooklab','native_lifecycle_events',
                   'launcher_v4_failure', 'launcher_v4_cost', 'launcher_v4_cumulative',
                   'launcher_v4_owner_adoption',
                   # EOR modules are present in an applied overlay before its
                   # native commit, but not yet listed in the preimage index.
                   'ci24_receipts','delivery_merge_after_ci','execution_identity',
                   'global_config','log_index','milestone_ledger','native_refusal',
                   'native_refusal_transport','notification_broker','notification_policy',
                   'observer_recovery','source_reuse')
    names=set(git(ROOT,'ls-files','devtool').splitlines())|{'devtool/'+name+'.py' for name in added_modules}
    for name in sorted(names):
        path=rt/name;path.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(ROOT/name,path)
    git(rt,'add','.');git(rt,'commit','-m','Reviewed disposable runtime fixture');return rt


@pytest.fixture
def reference(tmp_path,runtime):
    repo=tmp_path/'author';init(repo)
    (repo/'tests').mkdir();(repo/'tests/test_value.py').write_text("from pathlib import Path\ndef test_value():\n    assert Path('value.txt').read_text() == 'new\\n'\n")
    (repo/'value.txt').write_text('old\n');git(repo,'add','.');git(repo,'commit','-m','base');git(repo,'switch','-c','feature/reference')
    base=git(repo,'rev-parse','HEAD');tree=git(repo,'rev-parse','HEAD^{tree}')
    (repo/'value.txt').write_text('new\n');git(repo,'add','.');git(repo,'commit','-m','reference')
    config={'schema':author.AUTHOR_SCHEMA,'project':'Private Showcase reference','repository':'example/showcase-private',
            'branch':'feature/reference','base_branch':'main','base_commit':base,'base_tree':tree,
            'post_commit':git(repo,'rev-parse','HEAD'),'post_tree':git(repo,'rev-parse','HEAD^{tree}'),
            'runtime_commit':git(runtime,'rev-parse','HEAD'),'runtime_tree':git(runtime,'rev-parse','HEAD^{tree}'),
            'entry':'one','milestone':'M1','roadmap':{'id':'showcase-private','revision':'1','milestones':[{'id':'M1','title':'Reference'}]},
            'name':'showcase-v3-private','commit_message':'feat: private reference','pr_title':'Private reference','pr_body':'',
            'validation':profile()}
    return repo,config


def test_author_exact_copy_and_cumulative(reference,runtime,tmp_path):
    repo,config=reference;raw=author.author(repo,runtime,config)
    assert raw==author.author(repo,runtime,config)
    old=p.load_bytes(raw,p.sha(raw));assert not git(repo,'status','--porcelain')
    before=copy.deepcopy(config);before['post_tree']='0'*40
    with pytest.raises(ValueError):author.author(repo,runtime,before)
    config['base_commit']=config['post_commit'];config['base_tree']=config['post_tree']
    (repo/'value.txt').write_text('newer\n');git(repo,'add','.');git(repo,'commit','-m','next')
    config.update(post_commit=git(repo,'rev-parse','HEAD'),post_tree=git(repo,'rev-parse','HEAD^{tree}'),entry='two')
    config['roadmap']['milestones'].append({'id':'M2','title':'Successor'});config['milestone']='M2'
    next_raw=author.author(repo,runtime,config,predecessor=old);new=p.load_bytes(next_raw,p.sha(next_raw));p.verify_transition(old,new)
    assert new.members['payloads/one/profile.json']==old.members['payloads/one/profile.json']
    bad=copy.deepcopy(config);bad['roadmap']['milestones'][0]['title']='Changed history'
    with pytest.raises(ValueError):author.author(repo,runtime,bad,predecessor=old)
    assert not git(repo,'status','--porcelain')


def test_author_refuses_unsupported_delta(reference,runtime):
    repo,config=reference;git(repo,'update-index','--chmod=+x','value.txt');(repo/'value.txt').chmod(0o755);git(repo,'commit','-m','mode transition')
    config.update(base_commit=config['post_commit'],base_tree=config['post_tree'],post_commit=git(repo,'rev-parse','HEAD'),post_tree=git(repo,'rev-parse','HEAD^{tree}'))
    with pytest.raises(ValueError,match='mode transition'):author.author(repo,runtime,config)


def test_author_cli_requires_exact_config(reference,runtime,tmp_path):
    repo,config=reference;source=tmp_path/'author.json';source.write_bytes(p.canonical(config));out=tmp_path/'reference.zip'
    args=['--repo',str(repo),'--runtime',str(runtime),'--config',str(source),'--output',str(out),'--config-sha256']
    assert author.main([*args,'0'*64])==2 and not out.exists()
    assert author.main([*args,p.sha(source.read_bytes())])==0
    assert out.read_bytes()==author.author(repo,runtime,config)
    assert author.main([*args,p.sha(source.read_bytes())])==2


def target_for(tmp_path,repo,config):
    target=tmp_path/'target';subprocess.run(['git','clone','--no-checkout',str(repo),str(target)],check=True,capture_output=True)
    git(target,'remote','set-url','origin','https://github.com/example/showcase-private.git')
    git(target,'config','user.name','Fixture');git(target,'config','user.email','fixture@example.invalid')
    git(target,'switch','-C',config['branch'],config['base_commit']);return target


@pytest.fixture
def interrupted(tmp_path,reference,runtime,monkeypatch):
    repo,config=reference;raw=author.author(repo,runtime,config);package=p.load_bytes(raw,p.sha(raw));m,payload=package.native()
    target=target_for(tmp_path,repo,config)
    monkeypatch.setenv('DEVTOOL_XDG_DIR',str(tmp_path/'native-state'));monkeypatch.setenv('XDG_STATE_HOME',str(tmp_path/'state'));monkeypatch.setenv('XDG_DATA_HOME',str(tmp_path/'data'))
    store=tmp_path/'state/devtool/launchers';store.mkdir(parents=True,mode=0o700)
    archive=store/(m['name']+'-'+config['base_commit'][:12]+'-12345678.zip');folder=tmp_path/'payload';folder.mkdir()
    for name,value in payload.items(): (folder/name).write_bytes(value)
    spec=tmp_path/'plan.json';spec.write_bytes(p.canonical(m['plan']));scaffold_overlay(target,folder,spec,archive,expected_head=config['base_commit'])
    code='''import argparse,os,sys,time
from pathlib import Path
from devtool.cli import _register_cli_run_instance,_mark_cli_run_dispatched
from devtool.cleanup_lifecycle import GeneratedOutputDescriptor,CleanupScope,build_cleanup_ownership_view,compile_cleanup_plan,apply_cleanup_plan,persist_cleanup_receipt
repo,archive,root=map(Path,sys.argv[1:4]);rid=sys.argv[4];a=argparse.Namespace(repo=str(repo),command='apply')
argv=['--host','--repo',str(repo),'--no-clipboard','apply','overlay',str(archive),'--yes','--commit','feat: private reference','--commit-mode','new','--keep-artifact']
_register_cli_run_instance(a,argv,rid);_mark_cli_run_dispatched(a,rid);os.environ['DEVTOOL_RUN_ID']=rid
path=root/'disposable-cache';path.mkdir();(path/'data').write_text('cache')
d=GeneratedOutputDescriptor.create(path,owner='fixture',provider='python',category='cache',producer_id='fixture',lifecycle='disposable',rebuild_cost='low',scope=CleanupScope.USER_GLOBAL)
v=build_cleanup_ownership_view(repo,[d],policy_generation='fixture');q=compile_cleanup_plan(v,scope=CleanupScope.USER_GLOBAL,include_user_global=True);r=apply_cleanup_plan(q,ownership=v,confirm=True);assert r.status=='applied';persist_cleanup_receipt(repo,r,run_id=rid)
print('ready',flush=True);time.sleep(120)
'''
    child=subprocess.Popen([sys.executable,'-B','-u','-c',code,str(target),str(archive),str(tmp_path),RID],cwd=ROOT,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
    try:
        assert select.select([child.stdout],[],[],45)[0], 'RUN fixture readiness timeout'
        assert child.stdout.readline().strip()=='ready'
        yield target,package,m,payload,archive,child
    finally:
        if child.poll() is None:child.kill()
        child.communicate(timeout=10)


def test_native_discovered_preallocation_recovery(interrupted):
    target,package,m,payload,archive,child=interrupted;post=package.entry()['post_tree']
    with pytest.raises(RuntimeError,match='owner'):recovery.recover_package(target,m,payload,post,approved=True)
    child.kill();child.wait(timeout=10)
    catalog=RunCatalog.open(private_run_root(target),create=False);original=copy.deepcopy(catalog.runs[RID])
    attachments={a.attachment_id:Path(a.path).read_bytes() for a in catalog.attachments.values() if a.run_id==RID}
    assert attachments
    preview=recovery.recover_package(target,m,payload,post);assert not preview['mutation_performed'] and preview['run_id']==RID
    assert RunCatalog.open(private_run_root(target),create=False).runs[RID]==original
    result=recovery.recover_package(target,m,payload,post,approved=True);assert result['ready'] and result['next_action']=='apply' and not result['replay_authorized']
    row=RunCatalog.open(private_run_root(target),create=False).runs[RID];assert row['native_recovery']['original_run']==original and 'exit_code' not in row
    assert recovery.recover_package(target,m,payload,post,approved=True)['mutation_performed'] is False
    assert {a.attachment_id:Path(a.path).read_bytes() for a in RunCatalog.open(private_run_root(target),create=False).attachments.values() if a.run_id==RID}==attachments
    assert git(target,'rev-parse','HEAD')==m['source']['source_sha'] and not git(target,'status','--porcelain')


@pytest.mark.parametrize('fault',['receipt','scaffold','foreign-package','dirty'])
def test_native_discovery_refuses_inconsistent_evidence(interrupted,fault):
    target,package,m,payload,archive,child=interrupted;child.kill();child.wait(timeout=10)
    catalog=RunCatalog.open(private_run_root(target),create=False);original=copy.deepcopy(catalog.runs[RID])
    if fault=='receipt':Path(next(a.path for a in catalog.attachments.values() if a.run_id==RID)).write_text('{}')
    elif fault=='scaffold':archive.rename(archive.with_suffix('.moved'))
    elif fault=='foreign-package':m['name']='foreign-package'
    elif fault=='dirty':(target/'value.txt').write_text('unrelated edit')
    with pytest.raises((ValueError,RuntimeError)):recovery.recover_package(target,m,payload,package.entry()['post_tree'],approved=True)
    assert RunCatalog.open(private_run_root(target),create=False).runs[RID]==original


def test_scoped_recovery_rejects_different_plan(interrupted):
    target,_,_,_,_,child=interrupted;child.kill();child.wait(timeout=10)
    with pytest.raises(RuntimeError,match='plan changed'):recover(target,approved=True,expected_run_id=RID,expected_plan_sha256='0'*64)
    assert plan(target,RID)['classification']=='review_required'


@pytest.mark.parametrize('count,large',[(1,False),(256,False),(256,True)])
def test_real_private_showcase_native_lifecycle(reference,runtime,tmp_path,count,large):
    """Hosted/agent integration only: actual exact data package and shared executable."""
    repo,config=reference
    if count>1:
        for i in range(count-1):
            (repo/f'capacity-{i:03}.txt').write_text('new\n')
        if large:
            # Incompressible data proves ZIP framing can exceed the source budget.
            import random
            rng=random.Random(35)
            remaining=16*1024*1024-4*(count-4)
            for i in range(4):
                size=min(5*1024*1024,remaining);remaining-=size
                (repo/f'capacity-{i:03}.txt').write_bytes(rng.randbytes(size))
        git(repo,'add','.');git(repo,'commit','--amend','--no-edit')
        config.update(post_commit=git(repo,'rev-parse','HEAD'),post_tree=git(repo,'rev-parse','HEAD^{tree}'))
    raw=author.author(repo,runtime,config);archive=tmp_path/'private-showcase-v3.zip';archive.write_bytes(raw)
    executable=tmp_path/'launcher.pyz';executable.write_bytes(build(ROOT));target=target_for(tmp_path,repo,config)
    env=dict(os.environ,DEVTOOL_XDG_DIR=str(tmp_path/'native-state'),XDG_STATE_HOME=str(tmp_path/'state'),XDG_DATA_HOME=str(tmp_path/'data'),PATH=str(Path(sys.executable).parent)+os.pathsep+os.environ['PATH'])
    common=['--package',str(archive),'--sha256',p.sha(raw),'--repo',str(target),'--runtime',str(runtime),'--runtime-commit',config['runtime_commit'],'--runtime-tree',config['runtime_tree'],'--json']
    def run(action,*args,expected=0):
        proc=subprocess.run([sys.executable,'-I','-B',str(executable),action,*common,*args],env=env,capture_output=True,text=True,timeout=240)
        assert proc.returncode==expected,(proc.stdout,proc.stderr)
        result=json.loads(proc.stdout);assert result['native_result_verified'];return result['native']['data']
    assert run('check')['test_placement']['local_required']==1
    assert run('recovery-plan')['ready']
    result=run('apply','--approve-apply');session=result['session'];head=git(target,'rev-parse','HEAD')
    assert head==session['head_sha'] and git(target,'rev-parse','HEAD^{tree}')==config['post_tree']
    assert session['remote_verified'] is False
    assert run('recover','--approve-recovery')['ready']
    adopted=run('adopt','--approve-recovery');assert adopted['session']['id']==session['id'] and not adopted['adopted']
    assert run('status','--session-id',session['id'])['head_sha']==head
    assert run('resume','--session-id',session['id'])['operation_replayed'] is False
    run('apply','--approve-apply',expected=2);assert git(target,'rev-parse','HEAD')==head


def test_profile_missing_local_dependency_and_module(monkeypatch,tmp_path):
    conf=profile();m=manifest(config=conf)
    monkeypatch.setattr(native,'_git',lambda *args:'')
    with pytest.raises(ValueError,match='missing from reviewed postimage'):
        native.verify_profile_source(tmp_path,m,{},conf,dependencies=False)
    from devtool import host_capabilities
    monkeypatch.setattr(host_capabilities,'probe_validation_python',lambda names:{'missing':names,'broken':[]})
    with pytest.raises(ValueError,match='required local validation dependency missing'):
        native.verify_profile_source(tmp_path,m,{'tests/test_value.py':b'def test_ok(): pass\n'},conf)


@pytest.mark.parametrize('forward',[False,True])
def test_single_command_prepares_and_continues(reference,runtime,tmp_path,forward,monkeypatch):
    repo,config=reference
    if forward:
        config.update(base_commit=config['post_commit'],base_tree=config['post_tree'])
        (repo/'qa_forward').mkdir()
        (repo/'qa_forward/__init__.py').write_bytes(b'')
        (repo/'qa_forward/test_value.py').write_text(
            "import unittest\nfrom pathlib import Path\nclass TestValue(unittest.TestCase):\n"
            "    def test_value(self): self.assertEqual(Path('value.txt').read_text(), 'next\\n')\n")
        (repo/'value.txt').write_text('next\n');git(repo,'add','.');git(repo,'commit','-m','Forward successor')
        config.update(post_commit=git(repo,'rev-parse','HEAD'),post_tree=git(repo,'rev-parse','HEAD^{tree}'),
                      validation={'schema':p.FORWARD_SCHEMA,'recipe':None,'local_unittest':['qa_forward/test_value.py'],
                                  'dependencies':[],'local_pytest':[],'hosted_pytest':[],'hosted_provider':'none'})
    raw=author.author(repo,runtime,config);archive=tmp_path/'lifecycle.zip';archive.write_bytes(raw)
    assert author.author(repo,runtime,config)==raw
    metrics=author.authoring_metrics(raw);assert metrics['embedded_launcher_bytes']==0 and metrics['legacy_current_entry_bootstrap_bytes']>0
    executable=tmp_path/'launcher.pyz';executable.write_bytes(build(ROOT))
    primary=tmp_path/'primary';subprocess.run(['git','clone','--no-checkout',str(repo),str(primary)],check=True,capture_output=True)
    git(primary,'remote','set-url','origin','https://github.com/example/showcase-private.git')
    git(primary,'config','user.name','Fixture');git(primary,'config','user.email','fixture@example.invalid')
    git(primary,'switch','-C','main',config['base_commit']);git(primary,'branch','-D',config['branch'])
    target=tmp_path/'candidate'
    env=dict(os.environ,DEVTOOL_XDG_DIR=str(tmp_path/'native-state'),XDG_STATE_HOME=str(tmp_path/'state'),XDG_DATA_HOME=str(tmp_path/'data'),PATH=str(Path(sys.executable).parent)+os.pathsep+os.environ['PATH'])
    common=['--sha256',p.sha(raw),'--repo',str(target),'--primary',str(primary),'--runtime',str(runtime),'--runtime-commit',config['runtime_commit'],'--runtime-tree',config['runtime_tree'],'--json']
    def run(action,*flags,expected=0):
        argv=[action,str(archive)] if action=='apply' else [action,'--package',str(archive)]
        result=subprocess.run([sys.executable,'-I','-B',str(executable),*argv,*common,*flags],env=env,capture_output=True,text=True,timeout=180)
        assert result.returncode==expected,(result.stdout,result.stderr)
        return json.loads(result.stdout)
    diagnosis=run('diagnose')['native']['data']
    assert diagnosis['preparation']['disposition']=='CREATE_FEATURE_BRANCH' and not target.exists()
    assert diagnosis['test_placement']['local_execution']=='required-on-apply'
    assert diagnosis['lifecycle_plan']['selection']['operation']=='apply'
    assert diagnosis['lifecycle_plan']['identity']['expected_post_tree']==config['post_tree']
    assert diagnosis['lifecycle_plan']['permissions']['ci24_dispatch'] is False
    run('apply','--approve-apply',expected=2);assert not target.exists()
    data=run('apply','--approve-prepare','--approve-apply')['native']['data']
    assert data['operation']=='applied';session=data['session'];head=git(target,'rev-parse','HEAD')
    assert data['lifecycle_plan']['selection']['operation']=='apply'
    assert data['lifecycle_plan']['permissions']['application'] is True
    assert head==session['head_sha'] and git(target,'rev-parse','HEAD^{tree}')==config['post_tree']
    assert git(primary,'rev-parse','HEAD')==config['base_commit']
    again=run('apply')['native']['data']
    assert again['operation']=='continued' and again['session']['id']==session['id'] and again['operation_replayed'] is False
    assert again['lifecycle_plan']['selection']['operation']=='continue'
    assert again['lifecycle_plan']['selection']['committed_evidence']['session_id']==session['id']
    assert again['test_placement']['local_execution']=='existing-committed-receipt'
    assert again['test_placement']['committed_evidence']['session_id']==session['id']
    assert again['session']['native_apply']==session['native_apply']
    assert [n['key'] for n in again['lifecycle_plan']['graph']['nodes']]==[n['key'] for n in diagnosis['lifecycle_plan']['graph']['nodes']]
    assert git(target,'rev-parse','HEAD')==head
    if not forward:
        # Actual exact native session continuation with the test dependency
        # probe forbidden. A fresh candidate must still refuse before writes.
        with monkeypatch.context() as mp:
            for key in ('DEVTOOL_XDG_DIR','XDG_STATE_HOME','XDG_DATA_HOME','PATH'):
                mp.setenv(key,env[key])
            def missing(profile):
                raise p.MissingValidationDependencies(['pytest'])
            mp.setattr(native,'verify_validation_dependencies',missing)
            args=native.parser().parse_args(['lifecycle','--package',str(archive),
                *[x for x in common if x!='--json'],'--result',str(tmp_path/'receipt.json')])
            package=p.load_bytes(raw,p.sha(raw))
            rc,continued=native.execute(args,package)
            assert rc==0 and continued['operation']=='continued'
            assert continued['session']['id']==session['id']
            assert continued['session']['native_apply']==session['native_apply']
            assert git(target,'rev-parse','HEAD')==head
            other=tmp_path/'independent-primary'
            subprocess.run(['git','clone','--single-branch','--branch','main',str(primary),str(other)],check=True,capture_output=True)
            git(other,'remote','set-url','origin','https://github.com/example/showcase-private.git')
            fresh=tmp_path/'fresh-candidate'
            args.repo=fresh;args.primary=other;args.approve_prepare=True;args.approve_apply=True
            def unexpected_proof(*args):
                pytest.fail('fresh missing dependency must refuse before post-tree proof')
            mp.setattr(native,'prove_post_tree',unexpected_proof)
            with pytest.raises(p.MissingValidationDependencies):
                native.execute(args,package)
            assert not fresh.exists() and git(other,'rev-parse','HEAD')==config['base_commit']
            assert git(target,'rev-parse','HEAD')==head

@pytest.mark.parametrize('count',[60,256,257])
def test_committed_delta_capacity(tmp_path,count):
    repo=tmp_path/'source';init(repo);(repo/'base').write_text('base');git(repo,'add','.');git(repo,'commit','-m','base')
    base=git(repo,'rev-parse','HEAD')
    for i in range(count):
        path=repo/('long-'+str(i).zfill(3)+'-'+('x'*150)+'.txt');path.write_text('new\n')
    git(repo,'add','.');git(repo,'commit','-m','capacity')
    post=git(repo,'rev-parse','HEAD')
    if count>256:
        with pytest.raises(ValueError,match='invalid native change count'):author.committed_delta(repo,base,post)
    else:
        inventory,payload=author.committed_delta(repo,base,post);assert len(inventory)==len(payload)==count
