"""Private content-addressed artifacts and real CMake/Ninja qualification."""
from copy import deepcopy
import io
from pathlib import Path
import shutil
import subprocess

import pytest

from devtool import qualification_artifact_tree as artifacts
from devtool import qualification_effective_inputs as e
from devtool import qualification_guest_gate as guest
from devtool import qualification_selective_invalidation as graph
from devtool import local_source_qualification as q
from test_qre41_native_artifact_tree import archive
from test_qre41_native_build_isolation import native_runtime, compiler, scenario, toolchain, make, initialize, commit, states
from test_qre41_native_build_extended import linking_chain, policy
from test_qre41_guest_gate import runtime, options  # noqa: F401


def test_cas_dedup_and_integrity(tmp_path):
    store = q.private(tmp_path/'store', create=True)
    data = b'abc'*400000
    raw = archive([('a',b'0',data),('b',b'0',data)])
    with q.lock(store):
        manifest = artifacts.ingest(store,io.BytesIO(raw),len(raw))
        assert manifest == artifacts.ingest(store,io.BytesIO(raw),len(raw))
        objects = list((store/'artifact-cas-v1').iterdir())
        assert len(objects)==1 and objects[0].stat().st_size==len(data)
        assert artifacts.verify_cas(store,manifest,materialize=True)=={'a':data,'b':data}
        proof = {'output':e.canonical(manifest).hex(),'artifact_tree':manifest,'material_sha256':'0'*64,'receipt_sha256':'1'*64}
        assert artifacts.slots('p',proof,store=store)['prerequisite/p/artifacts/b']==data
        with pytest.raises(e.InputRefusal,match='MATERIAL_LIMIT'):
            artifacts.slots('p',proof,store=store,budget=100)
        objects[0].chmod(0o600); objects[0].write_bytes(b'z'*len(data)); objects[0].chmod(0o400)
        with pytest.raises(e.InputRefusal,match='OBJECT_CHANGED'):
            artifacts.verify_cas(store,manifest)


def test_cas_recovery_quota_and_links(tmp_path,monkeypatch):
    store = q.private(tmp_path/'store',create=True)
    raw=archive([('a',b'0',b'abc')])
    with q.lock(store):
        manifest=artifacts.ingest(store,io.BytesIO(raw),len(raw))
        root=store/'artifact-cas-v1'; pending=root/'.pending-abcdefgh';pending.write_bytes(b'incomplete')
        assert artifacts.ingest(store,io.BytesIO(raw),len(raw))==manifest and not pending.exists()
        monkeypatch.setattr(artifacts,'CAS_MAX_STORE',3)
        bigger=archive([('b',b'0',b'x')])
        with pytest.raises(e.InputRefusal,match='STORE_LIMIT'):
            artifacts.ingest(store,io.BytesIO(bigger),len(bigger))
        obj=root/manifest['entries'][0]['sha256'];obj.unlink();obj.symlink_to('/etc/passwd')
        with pytest.raises(OSError): artifacts.verify_cas(store,manifest)
        with pytest.raises(e.InputRefusal,match='UNSAFE_ROSTER'): artifacts.ingest(store,io.BytesIO(raw),len(raw))


@pytest.fixture(scope='module')
def cmake_chain(linking_chain):
    cmake=shutil.which('cmake');ninja=shutil.which('ninja')
    if not cmake or not ninja: pytest.skip('CMake or Ninja unavailable')
    version=subprocess.check_output([cmake,'--version'],text=True).split()[2].split('.')[:2]
    share=Path('/usr/share/cmake-'+'.'.join(version))
    if not (share/'Modules/CMakeDetermineSystem.cmake').is_file(): pytest.skip('CMake fixture modules unavailable')
    chain={**linking_chain,**toolchain({'/usr/bin/cmake':cmake,'/usr/bin/ninja':ninja,'/usr/bin/tar':'/usr/bin/tar','/usr/bin/mkdir':'/usr/bin/mkdir'})}
    for p in sorted((share/'Modules').rglob('*')):
        if p.is_file():
            chain[str(p).lstrip('/')]={'path':str(p.resolve()),'sha256':q.file_hash(p)[0],'mode':'100644'}
    return chain


@pytest.mark.parametrize('projected',[False,True])
def test_real_cmake_ninja_cas_pipeline(scenario,native_runtime,cmake_chain,projected):
    root,store,_,template,node=initialize(scenario)
    (root/'input.c').write_text('extern int puts(const char *), answer(void); int main(void){if(answer()!=42)return 1;puts("cmake-ninja-isolated");return 0;}\n')
    (root/'answer.c').write_text('int answer(void){return 42;}\n')
    (root/'CMakeLists.txt').write_text('''cmake_minimum_required(VERSION 3.20)
project(Isolated C)
add_executable(program input.c answer.c)
''')
    (root/'check.py').write_text('from devtool import read_text, emit\ndef qualify():\n    assert read_text("prerequisite/test/output") == "cmake-ninja-isolated\\n"\n    emit("verified")\n    return 0\n')
    base=commit(root,'CMake/Ninja isolated C build')
    command='/usr/bin/cmake -S /src -B /tmp/build -G Ninja -DCMAKE_MAKE_PROGRAM=/usr/bin/ninja -DCMAKE_C_COMPILER=/usr/bin/gcc -DCMAKE_C_FLAGS="-nostdinc -fno-use-linker-plugin -no-pie" >&2 && /usr/bin/cmake --build /tmp/build --parallel 2 >&2 && /usr/bin/mkdir -p /tmp/out && /usr/bin/cat /tmp/build/program > /tmp/out/program && /usr/bin/cat /deps/data > /tmp/out/large && /usr/bin/tar --format=ustar -cf - -C /tmp/out program large'
    review,_,request=make(root,store,base,template,node,native_runtime,cmake_chain,['/bin/sh','-c',command],timeout=90)
    req=request();contracts=req['graph_review']['gates'];reviews=req['reviews']
    review['paths']=['input.c','answer.c','CMakeLists.txt'];review['execution']['paths']=review['paths'];contracts[0]['paths']=review['paths']
    review['execution']['artifact_output']=artifacts.CAS_FORMAT
    review['execution']['build_system']='cmake-ninja-v1'
    review['execution']['execution_policy']=policy(threads=True,executable=True)
    payload=b'data'*1300000
    review['execution']['external']['data']=guest.sha(payload)
    test=deepcopy(review);test.update(gate='test',requires=['build']);test['execution'].pop('artifact_output');test['execution'].pop('build_system')
    test['execution']['toolchain']=toolchain({'/bin/sh':'/bin/sh','/usr/bin/cat':'/usr/bin/cat','/usr/bin/chmod':'/usr/bin/chmod'})
    test['execution']['external']={'data':guest.sha(b'data')}
    test['execution']['argv']=['/bin/sh','-c','/usr/bin/cat /deps/prerequisite/build/artifacts/program > /tmp/program && /usr/bin/chmod 700 /tmp/program && /tmp/program']
    if projected:
        test['artifact_projection']={'build':['program']}
        test['execution']['argv'][-1]='test ! -e /deps/prerequisite/build/artifacts/large && '+test['execution']['argv'][-1]
    contracts.insert(1,{**contracts[0],'id':'test','requires':['build']});reviews['test']=test
    contracts[-1]['requires']=['test'];reviews['check']['requires']=['test']
    plan=graph.plan(root,base,base,contracts,contracts)
    rp={**req['graph_review'],'previous_gates':contracts,'gates':contracts,'reviews':{k:e.digest(v) for k,v in reviews.items()},'plan_sha256':plan['plan_sha256']}
    def run(resume_id='cas'):
        return graph.execute_local_graph(root,store,plan,base,base,contracts,contracts,rp,e.digest(rp),reviews,node=node,external={'build':{'data':payload},'test':{'data':b'data'}},resume_id=resume_id)
    result=run();assert result['local_coverage_complete'],str(result)[:16000]
    proof=result['gates'][0]['direct_evidence'];manifest=proof['artifact_tree']
    assert len(bytes.fromhex(proof['output']))<4096
    assert artifacts.verify_cas(store,manifest,materialize=True)['large']==payload
    assert run()==result
    first_count=len(list((store/'artifact-cas-v1').iterdir()))
    second=run('fresh-cas');assert second['local_coverage_complete'],str(second)[:16000]
    assert len(list((store/'artifact-cas-v1').iterdir()))==first_count
    assert second['gates'][0]['direct_evidence']['origin_sha256']!=proof['origin_sha256']


def test_build_system_local_events_do_not_grant_host_access(scenario,native_runtime,linking_chain):
    root,store,_,template,node=initialize(scenario)
    (root/'input.c').write_text(r'''
extern int open(const char *,int,...), close(int), read(int,void *,unsigned long);
extern int pipe(int *), ioctl(int,unsigned long,...), eventfd(unsigned int,int);
extern int socket(int,int,int), socketpair(int,int,int,int *), puts(const char *);
int main(void){
    int f[2],one=1; char c;
    if(open("/etc/passwd",0)>=0 || open("/proc/self/status",0)>=0 || open("/dev/null",1)>=0)return 1;
    int fd=open("/dev/null",0);if(fd<0 || read(fd,&c,1)!=0)return 2;close(fd);
    if(socket(1,1,0)>=0 || socket(2,1,0)>=0 || socketpair(1,1,0,f)>=0)return 3;
    if(pipe(f) || ioctl(f[0],0x5421,&one) || ioctl(f[0],0x5413,&one)>=0)return 4;
    if(eventfd(0,0)<0)return 5;
    puts("local event boundary verified");return 0;
}
''')
    base=commit(root,'local event boundary probe')
    argv=['/bin/sh','-c','/usr/bin/gcc -fno-use-linker-plugin -no-pie -nostdinc /src/input.c -o /tmp/probe && /tmp/probe']
    review,run,_=make(root,store,base,template,node,native_runtime,linking_chain,argv,consumer=False)
    review['execution']['execution_policy']=policy(executable=True)
    default=run();assert not default['local_coverage_complete']
    review['execution']['build_system']='cmake-ninja-v1'
    result=run();assert result['local_coverage_complete'],result
    assert bytes.fromhex(result['gates'][0]['direct_evidence']['output'])==b'local event boundary verified\n'


@pytest.mark.parametrize('boundary',['staged','object','execution'])
def test_cas_sigkill_recovery_and_guest(scenario,native_runtime,compiler,tmp_path,boundary):
    import sys
    root,store,_,template,node=initialize(scenario)
    (root/'check.py').write_text('from devtool import read_text, emit\ndef qualify():\n    assert read_text("prerequisite/build/artifacts/file") == "artifact"\n    emit("verified")\n    return 0\n')
    base=commit(root,'CAS crash recovery')
    chain={**compiler,**toolchain({'/usr/bin/tar':'/usr/bin/tar'})}
    argv=['/bin/sh','-c','printf artifact > /tmp/file && /usr/bin/tar --format=ustar -cf - -C /tmp file']
    review,run,request=make(root,store,base,template,node,native_runtime,chain,argv)
    review['execution']['artifact_output']=artifacts.CAS_FORMAT
    raw=q.canonical(request());path=tmp_path/'request.json';path.write_bytes(raw)
    script='''import os,signal,sys
from devtool import qualification_graph_session as session
from devtool import qualification_artifact_tree as artifacts
from devtool import qualification_native_build as build
from devtool import local_source_qualification as q
from pathlib import Path
boundary = sys.argv[1]
owner, name = {'staged': (q, 'rename_noreplace'), 'object': (artifacts, 'ingest'), 'execution': (build, 'execute')}[boundary]
old=getattr(owner,name)
def interrupt(*a,**kw):
    if boundary=='staged' and Path(a[1]).parent.name=='artifact-cas-v1':
        os.kill(os.getpid(),signal.SIGKILL)
    result=old(*a,**kw)
    if boundary!='staged':os.kill(os.getpid(),signal.SIGKILL)
    return result
setattr(owner,name,interrupt)
session.execute(*sys.argv[2:])
'''
    proc=subprocess.run([sys.executable,'-B','-c',script,boundary,str(root),str(path),guest.sha(raw),'cas-crash'],capture_output=True,timeout=90)
    assert proc.returncode==-9,proc.stderr.decode(errors='replace')
    journal=guest._scope(store,review)/'attempt-000001/namespace-journal'
    old_receipt=journal/'run-000001/execution.json'
    assert old_receipt.exists()==(boundary=='execution')
    prior=q.read(old_receipt) if old_receipt.exists() else None
    assert not (journal.parent/'result.json').exists()
    obj=store/'artifact-cas-v1'/guest.sha(b'artifact')
    if boundary=='staged':
        assert not obj.exists() and list(obj.parent.glob('.pending-*'))
        identity=None
    else:
        assert obj.read_bytes()==b'artifact'
        identity=obj.stat().st_ino
    if boundary=='execution':
        gc=artifacts.collect(store,apply=True)
        assert gc['retained_objects']==1 and not gc['unreferenced_objects'] and obj.stat().st_ino==identity
    elif boundary=='object':
        gc=artifacts.collect(store,apply=True)
        assert gc['unreferenced_objects']==[obj.name] and not obj.exists()
        identity=None
    else:
        gc=artifacts.collect(store,apply=True)
        assert gc['abandoned_staging'] and not list(obj.parent.glob('.pending-*'))
    result=run(resume_id='cas-crash');assert result['local_coverage_complete'],result
    assert (journal/'run-000002/execution.json').is_file() and obj.read_bytes()==b'artifact'
    assert not list(obj.parent.glob('.pending-*'))
    if identity is not None: assert obj.stat().st_ino==identity
    if prior is not None: assert q.read(old_receipt)==prior
    assert run(resume_id='cas-crash')==result
    obj.unlink()
    with pytest.raises((OSError,e.InputRefusal,q.Refusal)):
        run(resume_id='cas-crash')
