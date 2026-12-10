"""EOR07: correlation is exact, bounded and distinct from native authority."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from devtool import execution_identity as ident
from devtool import launcher_v4 as launcher, launcher_v4_install as install
from devtool import launcher_v4_package as package, launcher_v4_native as native
from devtool import cli
from devtool.core_runtime import private_run_root
from devtool.run_store import RunCatalog
from devtool.native_lifecycle_events import LifecycleObservation
from devtool.core.events.bus import EventBus
from tests.test_tlo_m33_lifecycle_plan import plan

ROOT=Path(__file__).resolve().parents[1]
DIGEST='a'*64
RUNTIME='b'*40
TREE='c'*40


def proc(code, env, *args):
    cp=subprocess.run([sys.executable,'-B','-c',code,*args],cwd=ROOT,env=env,
                      capture_output=True,text=True,timeout=40)
    assert cp.returncode==0,cp.stderr
    return json.loads(cp.stdout)


def consume_in_child(env, role, *args):
    return proc('import json,sys;from devtool.execution_identity import consume;print(json.dumps(consume(sys.argv[1],package_sha256=sys.argv[2])))',env,role,*args)


def test_carrier_launcher_native_real_chain():
    carrier=ident.carrier_identity(DIGEST,'d'*64,job_id='e'*32)
    env=os.environ.copy()
    code='''import os,json,sys,subprocess
from devtool import execution_identity as i
launcher=i.launcher_identity(sys.argv[1]); env=os.environ.copy()
with i.handoff(env,'launcher',launcher):
    cp=subprocess.run([sys.executable,'-B','-c',"import json,sys;from devtool.execution_identity import native_scope,current;exec('with native_scope(sys.argv[1]): print(json.dumps(current()))')",sys.argv[1]],env=env,capture_output=True,text=True,check=True)
print(json.dumps({'launcher':launcher,'native':json.loads(cp.stdout)}))'''
    with ident.handoff(env,'carrier',carrier):
        observed=proc(code,env,DIGEST)
        assert consume_in_child(env,'carrier',DIGEST) is None
    assert observed['launcher']==observed['native']
    assert all(observed['native'][key]==value for key,value in carrier.items())
    assert observed['launcher']['launcher_invocation_id']!=carrier['carrier_invocation_id']
    assert ident.ENV not in env


@pytest.mark.parametrize('fault',['symlink','hardlink','mode','stale','future','parent','parent_start','digest','oversize','duplicate','foreign-field','bad-role'])
def test_bad_handoff_not_consumed_or_removed(fault,tmp_path):
    env=os.environ.copy(); identity=ident.fresh(DIGEST,launcher=True)
    with ident.handoff(env,'launcher',identity):
        path=Path(env[ident.ENV]); row=json.loads(path.read_bytes())
        if fault=='symlink':
            real=tmp_path/'original';path.rename(real);path.symlink_to(real)
        elif fault=='hardlink':
            os.link(path,tmp_path/'hardlink')
        elif fault=='mode':
            path.chmod(0o644)
        elif fault=='stale':
            row['created_ns']=time.time_ns()-ident.MAX_AGE_NS-1;path.write_bytes(ident.canonical(row))
        elif fault=='future':
            row['created_ns']=time.time_ns()+10**12;path.write_bytes(ident.canonical(row))
        elif fault=='parent':
            row['parent_pid']+=1;path.write_bytes(ident.canonical(row))
        elif fault=='parent_start':
            row['parent_start']='0';path.write_bytes(ident.canonical(row))
        elif fault=='oversize':
            path.write_bytes(b'x'*(ident.MAX_BYTES+1))
        elif fault=='duplicate':
            path.write_bytes(b'{"role":"launcher","role":"launcher"}')
        elif fault=='foreign-field':
            row['identity']['secret']='secret-fixture';path.write_bytes(ident.canonical(row))
        elif fault=='bad-role':
            row['role']='carrier';path.write_bytes(ident.canonical(row))
        before=path.read_bytes()
        assert consume_in_child(env,'launcher','0'*64 if fault=='digest' else DIGEST) is None
        assert path.read_bytes()==before and not (path.parent/'consumed').exists()


def test_forged_ambient_path_is_not_deleted(tmp_path):
    path=tmp_path/'private-user-file';path.write_text('private')
    env={**os.environ,ident.ENV:str(path),'DEVTOOL_CORRELATION_ID':'d'*32}
    actual=proc('import json;from devtool.execution_identity import launcher_identity;print(json.dumps(launcher_identity("a"*64)))',env)
    assert actual['correlation_id']!='d'*32
    assert path.read_text()=='private'


def test_distinct_attempts_do_not_reuse_correlation():
    a,b=ident.fresh(DIGEST,launcher=True),ident.fresh(DIGEST,launcher=True)
    assert a['correlation_id']!=b['correlation_id']


def test_native_scope_attestation_and_exo(tmp_path,monkeypatch):
    monkeypatch.delenv(ident.ENV,raising=False)
    with ident.native_scope(DIGEST):
        before=ident.current(); assert 'runtime_commit' not in before
        ident.bind_runtime(SimpleNamespace(root=tmp_path,commit=RUNTIME,tree=TREE))
        assert ident.current()==before
        ident.bind_runtime(SimpleNamespace(root=ROOT,commit=RUNTIME,tree=TREE))
        identity=ident.current(); assert identity['runtime_commit']==RUNTIME
        assert identity['cli_sha256']==hashlib.sha256((ROOT/'devtool/cli.py').read_bytes()).hexdigest()
        obs=LifecycleObservation(plan(tmp_path),bus=EventBus())
        with obs:
            obs.observed('startup');obs.finish(0)
        assert obs.reference()['execution_identity']==identity
        assert obs.run_id!=identity['correlation_id']
        assert obs._metadata()['execution_identity']==identity
    assert ident.current() is None


def test_actual_cli_catalog_and_digest_binding(tmp_path,monkeypatch):
    repo=tmp_path/'repo';repo.mkdir()
    subprocess.run(['git','-C',str(repo),'init','-q'],check=True)
    state=tmp_path/'state';state.mkdir(mode=0o700)
    monkeypatch.setenv('DEVTOOL_XDG_DIR',str(state))
    env=os.environ.copy()
    args=['--host','--repo',str(repo),'--no-clipboard','status']
    # Real child registration, dispatch and finalization; no live mutation.
    # Invoke the same native registration functions using exact argv and a
    # real private RUN catalog, independent of the CLI status route's output.
    code='''import argparse,json,sys,uuid
from devtool.cli import _register_cli_run_instance,_mark_cli_run_dispatched,_finalize_cli_run_instance
from devtool.core_runtime import private_run_root
from devtool.run_store import RunCatalog
from pathlib import Path
argv=sys.argv[1:]; a=argparse.Namespace(repo=argv[2],command='status');rid=uuid.uuid4().hex
_register_cli_run_instance(a,argv,rid);_mark_cli_run_dispatched(a,rid);_finalize_cli_run_instance(a,rid,status='failed',exit_code=7)
print(json.dumps(RunCatalog.open(private_run_root(Path(a.repo))).runs[rid]))'''
    with ident.native_scope(DIGEST):
        ident.bind_runtime(SimpleNamespace(root=ROOT,commit=RUNTIME,tree=TREE))
        identity=ident.current()
        with ident.child_handoff('required-ci',[sys.executable,'-B','-m','devtool',*args],env):
            row=proc(code,env,*args)
        with ident.child_handoff('required-ci',[sys.executable,'-B','-m','devtool',*args],env):
            wrong=proc(code,env,*args,'--extra')
    expected={**identity,'command_sha256':ident.command_digest(args),'native_stage':'required-ci'}
    assert row['execution_identity']==expected and row['exit_code']==7
    assert row['run_id']!=identity['correlation_id']
    assert 'execution_identity' not in wrong
    catalog=RunCatalog.open(private_run_root(repo))
    assert catalog.runs[row['run_id']]['execution_identity']==expected
    assert 'execution_identity' not in catalog.runs[wrong['run_id']]


def test_direct_cli_ambient_cannot_assign_producer(tmp_path,monkeypatch):
    repo=tmp_path/'repo';repo.mkdir();monkeypatch.setenv('DEVTOOL_XDG_DIR',str(tmp_path/'state'))
    monkeypatch.setenv('DEVTOOL_CORRELATION_ID','f'*32)
    args=SimpleNamespace(repo=str(repo),command='status')
    cli._register_cli_run_instance(args,['status'],'a'*32)
    row=RunCatalog.open(private_run_root(repo)).runs['a'*32]
    assert 'execution_identity' not in row


def test_transcript_and_receipt_match(tmp_path):
    identity=ident.fresh(DIGEST,launcher=True)
    t=launcher.Transcript(tmp_path,'apply',DIGEST,tty=False,identity=identity)
    result={'exit_code':7,'execution_identity':identity,'native_correlation_verified':True}
    t.close(result)
    start=json.loads(t.path.read_text().splitlines()[0]);saved=json.loads(t.path.with_suffix('.receipt.json').read_text())
    assert start['execution_identity']==saved['execution_identity']==identity
    assert saved==result


def test_native_result_keeps_existing_envelope(tmp_path,monkeypatch):
    monkeypatch.setattr(native,'load',lambda *_: SimpleNamespace(kind='initial'))
    monkeypatch.setattr(native,'execute',lambda *_:(3,{'provider_pending':True}))
    args=['ci','--package',str(tmp_path/'p'),'--sha256',DIGEST,'--repo',str(tmp_path/'r'),
          '--runtime',str(ROOT),'--runtime-commit',RUNTIME,'--runtime-tree',TREE,
          '--result',str(tmp_path/'result.json'),'--session-id','1'*32]
    assert native.main(args)==3
    result=json.loads((tmp_path/'result.json').read_bytes())
    assert result['data']['provider_pending'] and result['data']['execution_identity']['package_sha256']==DIGEST
    assert set(result)=={'schema','action','package_sha256','exit_code','ok','data','release_qualified','device_qualified'}
    assert not result['ok'] and not result['release_qualified'] and ident.current() is None


def test_historical_shared_build_and_new_inventory(tmp_path):
    # Historical inventory compatibility is structural; the retained actual
    # executable is independently checked outside this portable regression.
    # Model the historical inventory without mixing current diagnostic imports
    # into an archive that predates both additive modules.
    members={'__main__.py':install.BOOT}
    # Explicit historical inventory: later broker/alert modules did not exist
    # when identity was introduced. Do not derive a hybrid from MODULES.
    for name in ('__init__', 'launcher_v4', 'launcher_v4_package', 'launcher_v4_install',
                 'launcher_runtime_compat', 'launcher_validation_contract',
                 'native_runtime_preflight', 'native_source_identity', 'host_capabilities',
                 'host_context', 'process_identity'):
        members['devtool/'+name+'.py']=b'# historical module inventory fixture\n'
    members['devtool/launcher_v4.py']=b'def main(): return 0\n'
    def archive(m):
        manifest={'schema':install.BUILD_SCHEMA,'version':package.VERSION,'members':{k:package.sha(v) for k,v in m.items()}}
        return package.archive_bytes({**m,'launcher-build.json':package.canonical(manifest)})
    assert install.verify_build(archive(members))['schema']==install.BUILD_SCHEMA
    assert install.verify_build(install.build(ROOT))['members']['devtool/execution_identity.py']
    members['devtool/launcher_v4.py']=b'from . import execution_identity\n'
    with pytest.raises(ValueError):install.verify_build(archive(members))
    members['devtool/execution_identity.py']=b'# historical identity module\n'
    assert install.verify_build(archive(members))['schema']==install.BUILD_SCHEMA
    members['devtool/launcher_v4.py']=(ROOT/'devtool/launcher_v4.py').read_bytes()
    with pytest.raises(ValueError):install.verify_build(archive(members))


def test_actual_native_cli_ingress(tmp_path,monkeypatch):
    from devtool import launcher_contract_v3 as v3
    repo=tmp_path/'repo';repo.mkdir()
    subprocess.run(['git','-C',str(repo),'init','-q'],check=True)
    monkeypatch.setenv('DEVTOOL_XDG_DIR',str(tmp_path/'state'))
    # Absent session is a real non-success read-only native command. The
    # command's own exit, not the diagnostic identity, decides its outcome.
    with ident.native_scope(DIGEST):
        ident.bind_runtime(SimpleNamespace(root=ROOT,commit=RUNTIME,tree=TREE))
        expected=ident.current()
        with pytest.raises(v3.NativeCommandRefused):
            v3.native(repo,ROOT,'delivery','session','status','--id','9'*32,'--json',stage='session-status')
    rows=list(RunCatalog.open(private_run_root(repo),create=False).runs.values())
    linked=[row for row in rows if row.get('execution_identity',{}).get('correlation_id')==expected['correlation_id']]
    assert len(linked)==1
    row=linked[0]
    assert row['command_id']=='delivery' and row['exit_code']!=0
    assert row['execution_identity']['native_stage']=='session-status'
    assert row['execution_identity']['command_sha256']==ident.command_digest(['--host','--repo',str(repo),'--no-clipboard','delivery','session','status','--id','9'*32,'--json'])
