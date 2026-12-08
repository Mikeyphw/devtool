"""Deletion is a reviewed absence, never an empty replacement or implicit unlink."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import zipfile

import pytest

from devtool import launcher_v4_author as author, launcher_v4_native as native, launcher_v4_package as p
from devtool.delivery_adoption import scaffold_overlay, AdoptionError
from devtool.launcher_v4_install import build
from devtool.launcher_validation_contract import DELETE_CONTRACT, validate_deletion_roster
from test_launcher_v4_declarative import ROOT, git, init, profile, target_for, runtime  # noqa: F401


def candidate(tmp_path, runtime, count=1, mixed=False, fail=False):
    repo=tmp_path/'author';init(repo)
    gone=[f'gone-{i:03}.txt' for i in range(count)]
    modified=[f'changed-{i:03}.txt' for i in range(101 if count==10 else int(mixed))]
    for i,name in enumerate(gone):
        (repo/name).write_bytes(b'' if i==0 else b'old\n')
        if i==0:(repo/name).chmod(0o755)
    for name in modified:(repo/name).write_bytes(b'old\n')
    (repo/'tests').mkdir()
    (repo/'tests/test_value.py').write_text('from pathlib import Path\ndef test_value():\n'
        +''.join(f'    assert not Path({name!r}).exists()\n' for name in gone)
        +''.join(f'    assert Path({name!r}).read_bytes() == b"new\\n"\n' for name in modified)
        +('    assert False, "intentional rollback fixture"\n' if fail else ''))
    git(repo,'add','.');git(repo,'commit','-m','base');git(repo,'switch','-c','feature/reference')
    base=git(repo,'rev-parse','HEAD');tree=git(repo,'rev-parse','HEAD^{tree}')
    for name in gone:git(repo,'rm',name)
    for name in modified:(repo/name).write_bytes(b'new\n')
    git(repo,'add','.');git(repo,'commit','-m','deletion')
    config={'schema':author.AUTHOR_SCHEMA,'project':'Private Showcase reference','repository':'example/showcase-private',
            'branch':'feature/reference','base_branch':'main','base_commit':base,'base_tree':tree,
            'post_commit':git(repo,'rev-parse','HEAD'),'post_tree':git(repo,'rev-parse','HEAD^{tree}'),
            'runtime_commit':git(runtime,'rev-parse','HEAD'),'runtime_tree':git(runtime,'rev-parse','HEAD^{tree}'),
            'entry':'one','milestone':'M1','roadmap':{'id':'showcase-private','revision':'1','milestones':[{'id':'M1','title':'Reference'}]},
            'name':'nls02-private','commit_message':'feat: private deletion','pr_title':'Private deletion','pr_body':'',
            'validation':profile()}
    return repo,config,gone,modified


@pytest.fixture
def deletion(tmp_path,runtime):  # noqa: F811
    repo,config,gone,modified=candidate(tmp_path,runtime)
    raw=author.author(repo,runtime,config);package=p.load_bytes(raw,p.sha(raw));return repo,config,raw,package,gone,modified


@pytest.mark.parametrize('count,mixed',[(1,False),(1,True),(10,True)])
def test_exact_deletion_authoring(tmp_path,runtime,count,mixed):  # noqa: F811
    repo,config,gone,modified=candidate(tmp_path,runtime,count,mixed)
    raw=author.author(repo,runtime,config);assert author.author(repo,runtime,config)==raw
    package=p.load_bytes(raw,p.sha(raw));m,payload=package.native()
    assert m['deletion_contract']==DELETE_CONTRACT
    assert len(m['inventory'])==len(gone)+len(modified) and set(payload)==set(modified)
    assert len([x for x in m['inventory'] if x['action']=='delete'])==len(gone)
    for row in m['inventory']:
        if row['action']=='delete':
            assert row['payload_sha256']=='' and row['source_mode']==('100755' if row['path']==gone[0] else '100644')
            assert row['source_sha256']==p.sha(b'' if row['path']==gone[0] else b'old\n')
            assert row['source_blob_sha']==git(repo,'rev-parse',config['base_commit']+':'+row['path'])
    assert native.derive_post_tree(repo,m,payload)==config['post_tree']
    assert not git(repo,'status','--porcelain')


@pytest.mark.parametrize('fault',['missing-contract','wrong-contract','member','digest','mode','blob','duplicate','static','old-protocol'])
def test_refuse_unreviewed_deletion(deletion,fault):
    repo,config,raw,package,gone,_=deletion;m,payload=package.native();m=copy.deepcopy(m);payload=dict(payload)
    if fault=='missing-contract':m.pop('deletion_contract')
    elif fault=='wrong-contract':m['deletion_contract']='unknown'
    elif fault=='member':payload[gone[0]]=b''
    elif fault=='digest':m['inventory'][0]['source_sha256']='0'*64
    elif fault=='mode':m['inventory'][0]['source_mode']='100644'
    elif fault=='blob':m['inventory'][0]['source_blob_sha']='0'*40
    elif fault=='duplicate':m['inventory'].append(dict(m['inventory'][0]));m['plan']['changes'].append(dict(m['plan']['changes'][0]))
    elif fault=='static':m['plan']['validation']['rollback_on_failure']=False
    elif fault=='old-protocol':
        members={k:v for k,v in package.members.items() if k!='manifest.json' and not k.endswith('/profile.json')}
        with pytest.raises(ValueError):p.build_data(members,protocol=p.SCHEMA)
        return
    with pytest.raises(ValueError):
        p.native_manifest(m,payload,package.repository);native.prove_post_tree(repo,m,payload,config['post_tree'])


@pytest.mark.parametrize('other',['GONE','gone/child','.git/config','.devtool-artifact.json'])
def test_deletion_roster_conflicts(other):
    with pytest.raises(ValueError):validate_deletion_roster([{'path':'gone','action':'delete'},{'path':other,'action':'add'}])


@pytest.mark.parametrize('path',['config/delivery-required-ci.json','.git/config','.devtool-artifact/a.py','.devtool-delete'])
def test_deletion_protected_paths(path):
    with pytest.raises(ValueError):validate_deletion_roster([{'path':path,'action':'delete'}])


def test_attestation_not_version_only():
    with pytest.raises(ValueError,match='deletion capability'):p.require_deletion_runtime("VERSION = '4.5.0'\n")
    p.require_deletion_runtime("VERSION = '4.5.0'\nNATIVE_DELETE_CAPABILITY = 'devtool.launcher-delete.v1'\n")


def test_scaffold_deletion_evidence(deletion,tmp_path):
    repo,config,raw,package,gone,_=deletion;m,payload=package.native();target=target_for(tmp_path,repo,config)
    folder=tmp_path/'payload';folder.mkdir();spec=tmp_path/'plan.json';spec.write_bytes(p.canonical(m['plan']));archive=tmp_path/'native.zip'
    scaffold_overlay(target,folder,spec,archive,expected_head=config['base_commit'])
    meta=native.verify_native_artifact(archive,p.sha(archive.read_bytes()),m,payload)
    assert meta['expected_post_sha256'][gone[0]] is None
    assert meta['inventory']['entries'][0]['source_mode']=='100755'
    with zipfile.ZipFile(archive) as z:assert z.namelist()==['.devtool-artifact.json']
    for field,value in [('source_mode','100644'),('source_sha256','0'*64)]:
        bad=copy.deepcopy(meta);bad['inventory']['entries'][0][field]=value
        forged=tmp_path/'forged.zip'
        with zipfile.ZipFile(forged,'w') as z:z.writestr('.devtool-artifact.json',p.canonical(bad))
        with pytest.raises(ValueError,match='deletion preimage'):native.verify_native_artifact(forged,p.sha(forged.read_bytes()),m,payload)
    (folder/gone[0]).write_bytes(b'')
    with pytest.raises(AdoptionError,match='payload'):scaffold_overlay(target,folder,spec,tmp_path/'invalid.zip',expected_head=config['base_commit'])
    assert git(target,'rev-parse','HEAD')==config['base_commit'] and not git(target,'status','--porcelain')


@pytest.mark.parametrize('fail,count',[(False,1),(False,10),(True,1)])
def test_real_native_delete_and_rollback(tmp_path,runtime,fail,count):  # noqa: F811
    repo,config,gone,modified=candidate(tmp_path,runtime,count,mixed=count==10,fail=fail)
    raw=author.author(repo,runtime,config);archive=tmp_path/'deletion.zip';archive.write_bytes(raw)
    executable=tmp_path/'launcher.pyz';executable.write_bytes(build(ROOT));assert build(ROOT)==executable.read_bytes()
    target=target_for(tmp_path,repo,config)
    env=dict(os.environ,DEVTOOL_XDG_DIR=str(tmp_path/'native-state'),XDG_STATE_HOME=str(tmp_path/'state'),XDG_DATA_HOME=str(tmp_path/'data'),PATH=str(Path(sys.executable).parent)+os.pathsep+os.environ['PATH'])
    common=['--sha256',p.sha(raw),'--repo',str(target),'--runtime',str(runtime),'--runtime-commit',config['runtime_commit'],'--runtime-tree',config['runtime_tree'],'--json']
    def run(action,*flags,expected=0):
        argv=[action,str(archive)] if action=='apply' else [action,'--package',str(archive)]
        proc=subprocess.run([sys.executable,'-I','-B',str(executable),*argv,*common,*flags],env=env,capture_output=True,text=True,timeout=240)
        assert proc.returncode==expected,(proc.stdout,proc.stderr)
        result=json.loads(proc.stdout);assert result['native_result_verified'];return result['native']['data']
    run('check');run('apply',expected=2)
    assert git(target,'rev-parse','HEAD')==config['base_commit']
    if fail:
        run('apply','--approve-apply',expected=1)
        assert git(target,'rev-parse','HEAD')==config['base_commit'] and not git(target,'status','--porcelain')
        assert (target/gone[0]).read_bytes()==b'' and (target/gone[0]).stat().st_mode & 0o111
        return
    result=run('apply','--approve-apply');session=result['session'];head=git(target,'rev-parse','HEAD')
    assert git(target,'rev-parse','HEAD^{tree}')==config['post_tree'] and head==session['head_sha']
    assert all(not (target/name).exists() for name in gone) and all((target/name).read_bytes()==b'new\n' for name in modified)
    assert not git(target,'status','--porcelain') and not session['remote_verified']
    assert run('status','--session-id',session['id'])['head_sha']==head
    run('status','--session-id','0'*32,expected=2)
    again=run('apply');assert again['operation']=='continued' and not again['operation_replayed'] and again['session']['id']==session['id']
    assert git(target,'rev-parse','HEAD')==head


def test_deleted_selected_test_refused(deletion):
    repo,config,raw,package,gone,_=deletion;m,payload=package.native()
    m=copy.deepcopy(m);m['inventory'].append({'path':'tests/test_value.py','action':'delete'})
    with pytest.raises(ValueError,match='test module deleted'):
        native.verify_profile_source(repo,m,payload,profile(),dependencies=False)


@pytest.mark.parametrize('fault',['missing','symlink','dirty','wrong-branch','stale-head','mode'])
def test_source_deletion_refusals(deletion,tmp_path,fault):
    from devtool import launcher_contract_v3 as v3
    repo,config,raw,package,gone,_=deletion;m,payload=package.native();target=target_for(tmp_path,repo,config)
    path=target/gone[0]
    if fault=='missing':path.unlink()
    elif fault=='symlink':path.unlink();path.symlink_to('tests/test_value.py')
    elif fault=='dirty':path.write_bytes(b'user changes')
    elif fault=='wrong-branch':git(target,'switch','-c','feature/wrong')
    elif fault=='stale-head':git(target,'commit','--allow-empty','-m','new source')
    elif fault=='mode':git(target,'config','core.filemode','false');path.chmod(0o644)
    before=git(target,'rev-parse','HEAD');status=git(target,'status','--porcelain')
    with pytest.raises((ValueError,RuntimeError)):v3.check_source(target,m)
    assert git(target,'rev-parse','HEAD')==before and git(target,'status','--porcelain')==status


def test_mixed_empty_add_not_delete(tmp_path,runtime):  # noqa: F811
    repo,config,gone,modified=candidate(tmp_path,runtime,mixed=True)
    (repo/'empty.txt').write_bytes(b'');git(repo,'add','empty.txt');git(repo,'commit','--amend','--no-edit')
    config.update(post_commit=git(repo,'rev-parse','HEAD'),post_tree=git(repo,'rev-parse','HEAD^{tree}'))
    raw=author.author(repo,runtime,config);m,payload=p.load_bytes(raw,p.sha(raw)).native()
    assert payload['empty.txt']==b'' and gone[0] not in payload
    assert {x['action'] for x in m['inventory']}=={'add','modify','delete'}
    assert native.derive_post_tree(repo,m,payload)==config['post_tree']


def test_interrupted_commit_deletion_adoption(deletion,tmp_path,monkeypatch):
    import select
    import time
    from devtool import launcher_v4_recovery as recovery
    from devtool.run_recovery import plan
    repo,config,raw,package,gone,_=deletion;m,payload=package.native();target=target_for(tmp_path,repo,config)
    monkeypatch.setenv('DEVTOOL_XDG_DIR',str(tmp_path/'native-state'));monkeypatch.setenv('XDG_STATE_HOME',str(tmp_path/'state'));monkeypatch.setenv('XDG_DATA_HOME',str(tmp_path/'data'))
    store=tmp_path/'state/devtool/launchers';store.mkdir(parents=True,mode=0o700)
    archive=store/(m['name']+'-'+config['base_commit'][:12]+'-12345678.zip')
    folder=tmp_path/'payload';folder.mkdir();spec=tmp_path/'plan.json';spec.write_bytes(p.canonical(m['plan']))
    scaffold_overlay(target,folder,spec,archive,expected_head=config['base_commit'])
    code='''import sys,time
from devtool import cli
def stop(args,rid,**kw):
 print('TERMINAL_BOUNDARY '+rid,flush=True);time.sleep(120)
cli._finalize_cli_run_instance=stop
raise SystemExit(cli.main(['--host','--repo',sys.argv[1],'--no-clipboard','apply','overlay',sys.argv[2],'--yes','--commit',sys.argv[3],'--commit-mode','new','--keep-artifact']))
'''
    env=dict(os.environ,DEVTOOL_NO_AUTO_HUD='1',DEVTOOL_TEXTUAL_APPLY_HOST='0',DEVTOOL_EXECUTION_PRESENTATION='plain')
    child=subprocess.Popen([sys.executable,'-B','-u','-c',code,str(target),str(archive),m['delivery']['commit_message']],cwd=ROOT,env=env,stdout=subprocess.PIPE,stderr=subprocess.STDOUT)
    try:
        deadline=time.monotonic()+120;buf=b'';rid=None
        while time.monotonic()<deadline:
            if not select.select([child.stdout],[],[],1)[0]:continue
            chunk=os.read(child.stdout.fileno(),65536)
            if not chunk:break
            buf+=chunk
            for line in buf.splitlines():
                if line.startswith(b'TERMINAL_BOUNDARY '):rid=line.split()[1].decode('ascii');break
            if rid:break
        assert rid,buf.decode('utf-8','replace')
        child.kill();child.wait(timeout=10)
        assert not (target/gone[0]).exists() and git(target,'rev-parse','HEAD^{tree}')==config['post_tree']
        head=git(target,'rev-parse','HEAD');assert plan(target,rid)['native_effect']['effect']=='committed'
        preview=recovery.recover_package(target,m,payload,config['post_tree']);assert not preview['mutation_performed']
        result=recovery.recover_package(target,m,payload,config['post_tree'],approved=True)
        assert result['next_action']=='adopt' and not result['replay_authorized']
        bound,digest=recovery.committed_artifact(target,m,payload,head)
        assert bound==archive and digest==p.sha(archive.read_bytes()) and git(target,'rev-parse','HEAD')==head
    finally:
        if child.poll() is None:child.kill()
        child.communicate(timeout=10)


@pytest.mark.parametrize('interrupt',[True,False])
def test_actual_mutation_boundary_rollback(deletion,tmp_path,monkeypatch,interrupt):
    from devtool import runners
    repo,config,raw,package,gone,_=deletion;m,payload=package.native();target=target_for(tmp_path,repo,config)
    monkeypatch.setenv('DEVTOOL_XDG_DIR',str(tmp_path/'native-state'));monkeypatch.setenv('XDG_STATE_HOME',str(tmp_path/'state'));monkeypatch.setenv('XDG_DATA_HOME',str(tmp_path/'data'))
    folder=tmp_path/'payload';folder.mkdir();spec=tmp_path/'plan.json';spec.write_bytes(p.canonical(m['plan']));archive=tmp_path/'native.zip'
    scaffold_overlay(target,folder,spec,archive,expected_head=config['base_commit'])
    index=target/'.git/index';before=index.read_bytes();mode=(target/gone[0]).stat().st_mode
    real=runners._execute_plan_mutations;observed=[]
    def cut(root,*args,**kwargs):
        result=real(root,*args,**kwargs);assert not (root/gone[0]).exists();observed.append(result)
        if interrupt:raise KeyboardInterrupt
        raise RuntimeError('injected failure after native deletion mutation')
    monkeypatch.setattr(runners,'_execute_plan_mutations',cut)
    result=runners.apply_overlay(target,str(archive),yes=True)
    assert observed and result.returncode==(130 if interrupt else 1)
    assert result.metadata['rollback_returncode']==0
    assert git(target,'rev-parse','HEAD')==config['base_commit'] and index.read_bytes()==before
    assert (target/gone[0]).read_bytes()==b'' and (target/gone[0]).stat().st_mode==mode
    assert not git(target,'status','--porcelain')


def test_scaffold_hidden_mode_change_refused(deletion,tmp_path):
    repo,config,raw,package,gone,_=deletion;m,payload=package.native();target=target_for(tmp_path,repo,config)
    git(target,'config','core.filemode','false');(target/gone[0]).chmod(0o644)
    assert not git(target,'status','--porcelain')
    folder=tmp_path/'payload';folder.mkdir();spec=tmp_path/'plan.json';spec.write_bytes(p.canonical(m['plan']))
    with pytest.raises(AdoptionError,match='mode differs'):
        scaffold_overlay(target,folder,spec,tmp_path/'native.zip',expected_head=config['base_commit'])
    assert (target/gone[0]).exists()


def test_v3_deletion_only_builder(deletion,tmp_path,runtime):  # noqa: F811
    import argparse
    from devtool import launcher_contract_v3 as v3
    repo,config,raw,package,gone,_=deletion;m,payload=package.native();target=target_for(tmp_path,repo,config)
    folder=tmp_path/'payload';folder.mkdir();spec=tmp_path/'plan.json';spec.write_bytes(p.canonical(m['plan']));out=tmp_path/'private.pyz'
    args=argparse.Namespace(repo=str(target),source_repo=str(target),devtool_repo=str(runtime),plan=str(spec),payload=str(folder),name=m['name'],commit_message=m['delivery']['commit_message'],pr_title=m['delivery']['pr_title'],pr_body='',base='main',output=str(out),allow_legacy_static=False,reviewed_legacy_runtime=git(runtime,'rev-parse','HEAD'))
    v3.build_package(args)
    manifest,files=v3.read_embedded_package(out)
    assert manifest['inventory']==m['inventory'] and manifest['deletion_contract']==DELETE_CONTRACT and not files
    with zipfile.ZipFile(out) as z:assert set(z.namelist())=={'__main__.py','manifest.json'}
    assert git(target,'rev-parse','HEAD')==config['base_commit'] and not git(target,'status','--porcelain')


def test_corrupt_deletion_archive(deletion):
    _,_,raw,_,_,_=deletion
    with pytest.raises(ValueError):p.load_bytes(raw[:-1],p.sha(raw))


def test_legacy_static_and_directory_delete_refused(deletion,tmp_path):
    repo,config,raw,package,gone,_=deletion;m,payload=package.native();target=target_for(tmp_path,repo,config)
    folder=tmp_path/'payload';folder.mkdir();spec=tmp_path/'plan.json'
    spec.write_bytes(p.canonical({'schema_version':1,'changes':[{'path':gone[0],'action':'delete'}]}))
    with pytest.raises(AdoptionError,match='rollback-safe'):
        scaffold_overlay(target,folder,spec,tmp_path/'static.zip',expected_head=config['base_commit'])
    plan=copy.deepcopy(m['plan']);plan['changes']=[{'path':'tests','action':'delete'}];spec.write_bytes(p.canonical(plan))
    with pytest.raises(AdoptionError,match='tracked regular'):
        scaffold_overlay(target,folder,spec,tmp_path/'directory.zip',expected_head=config['base_commit'])
    assert (target/'tests/test_value.py').is_file() and (target/gone[0]).is_file()
