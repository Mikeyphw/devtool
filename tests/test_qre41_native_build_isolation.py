"""Real Linux namespace build isolation, not OCI inspection fixtures."""
from copy import deepcopy
from pathlib import Path
import os
import shutil
import subprocess
import sys
import time

import pytest

from devtool import qualification_native_build as build
from devtool import qualification_native_gate as native
from devtool import qualification_effective_inputs as e
from devtool import qualification_guest_gate as guest
from devtool import qualification_deterministic_runtime as vm
from devtool import qualification_selective_invalidation as graph
from devtool import qualification_graph_session as session
from devtool import local_source_qualification as q
from test_qre41_guest_gate import scenario, runtime, options, git, commit, states  # noqa: F401


@pytest.fixture(scope='module')
def native_runtime():
    if sys.platform != 'linux' or os.uname().machine != 'x86_64' or not shutil.which('unshare'):
        pytest.skip('reviewed native namespace platform unavailable')
    probe = subprocess.run(['/usr/bin/unshare','-Urmpf','--kill-child','--net','--ipc','--uts','/bin/true'],capture_output=True)
    if probe.returncode:
        pytest.skip('kernel namespace support unavailable: '+probe.stderr.decode(errors='replace'))
    return build.runtime_identity()


def toolchain(files):
    # ldd only discovers the trusted fixture's libraries. Production admits
    # an explicit independently pinned file roster, never ldd output alone.
    rows = {}
    def add(dest, path, executable=False):
        source = Path(path).resolve(strict=True)
        rows[dest.lstrip('/')] = {'path':str(source),'sha256':q.file_hash(source)[0],
                                 'mode':'100755' if executable else '100644'}
    for dest, path in files.items():
        add(dest,path,True)
        output = subprocess.check_output(['ldd',str(path)],text=True)
        for line in output.splitlines():
            path = line.strip().split(' => ')[-1].split(' ')[0]
            if path.startswith('/'):
                add(path,path,True)
    return rows


@pytest.fixture(scope='module')
def compiler(native_runtime):
    gcc = shutil.which('gcc')
    if not gcc or not shutil.which('as'):
        pytest.skip('native GCC toolchain unavailable')
    cc1 = subprocess.check_output([gcc,'-print-prog-name=cc1'],text=True).strip()
    if not Path(cc1).is_file(): pytest.skip('GCC cc1 unavailable')
    return toolchain({'/usr/bin/gcc':gcc,cc1:cc1,'/usr/bin/as':'/usr/bin/as',
                      '/bin/sh':'/bin/sh','/usr/bin/cat':'/usr/bin/cat'})


@pytest.fixture(scope='module')
def probe_chain(native_runtime,tmp_path_factory):
    gcc = shutil.which('gcc')
    if not gcc: pytest.skip('native C fixture compiler unavailable')
    root = tmp_path_factory.mktemp('native-probe'); source=root/'probe.c'; target=root/'probe'
    source.write_text(r'''
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <sched.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ipc.h>
#include <sys/mount.h>
#include <sys/shm.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <unistd.h>
#define CHECK(x) do { if (!(x)) { fprintf(stderr,"failed line %d errno %d\n",__LINE__,errno); return 19; } } while(0)
int main(int argc,char **argv) {
    CHECK(getpid()==1);
    CHECK(getenv("HOST_SECRET")==NULL);
    CHECK(open(argv[1],O_RDONLY)==-1);
    CHECK(open("/etc/passwd",O_RDONLY)==-1);
    CHECK(open("/proc/self/fd/0",O_RDONLY)==-1);
    CHECK(open("/dev/mem",O_RDONLY)==-1);
    CHECK(open("/src/../../etc/passwd",O_RDONLY)==-1);
    CHECK(open("/src/new-file",O_WRONLY|O_CREAT,0600)==-1 && errno==EROFS);
    CHECK(open("/src/input.c",O_WRONLY)==-1 && (errno==EROFS || errno==EACCES));
    CHECK(open("/deps/new-file",O_WRONLY|O_CREAT,0600)==-1 && errno==EROFS);
    CHECK(open("/deps/data",O_WRONLY)==-1 && (errno==EROFS || errno==EACCES));
    CHECK(open("/bin/probe",O_WRONLY)==-1 && (errno==EROFS || errno==EACCES || errno==ETXTBSY));
    for (int fd=3;fd<128;fd++) CHECK(fcntl(fd,F_GETFD)==-1 && errno==EBADF);
    CHECK(socket(AF_INET,SOCK_STREAM,0)==-1 && errno==EPERM);
    CHECK(socket(AF_UNIX,SOCK_STREAM,0)==-1 && errno==EPERM);
    CHECK(shmget(IPC_PRIVATE,4096,IPC_CREAT|0600)==-1 && errno==EPERM);
    CHECK(unshare(CLONE_NEWUSER)==-1 && errno==EPERM);
    CHECK(mount("none","/tmp","tmpfs",0,NULL)==-1 && errno==EPERM);
    CHECK(chroot("/tmp")==-1 && errno==EPERM);
    CHECK(open("/tmp/forbidden-device",O_WRONLY)==-1);
    CHECK(mknod("/tmp/forbidden-device",S_IFCHR|0600,0)==-1 && errno==EPERM);
    CHECK(symlink(argv[1],"/tmp/escape")==0);
    CHECK(open("/tmp/escape",O_RDONLY)==-1);
    int fd=open("/deps/data",O_RDONLY); char data[4]; CHECK(fd>=0);
    CHECK(read(fd,data,4)==4 && !memcmp(data,"data",4)); close(fd);
    fd=open("/tmp/file",O_WRONLY|O_CREAT|O_EXCL,0600); CHECK(fd>=0); CHECK(write(fd,"x",1)==1); close(fd);
    pid_t child=fork(); CHECK(child>=0);
    if (child==0) { if(setsid()<0) _exit(9); if (argc>2) sleep(5); _exit(0); }
    if(argc>2) { puts("live"); fflush(stdout); }
    int status; CHECK(waitpid(child,&status,0)==child && WIFEXITED(status) && WEXITSTATUS(status)==0);
    puts("isolated"); return 0;
}
''')
    subprocess.run([gcc,str(source),'-O2','-o',str(target)],check=True,capture_output=True)
    return toolchain({'/bin/probe':target})


def make(root, store, base, template, node, native_runtime, chain, argv, *, consumer=True, timeout=30):
    contracts=[{'id':'build','paths':['input.c'],'requires':[],'resources':[],'profile':'native'}]
    review={'schema':native.REVIEW,'repository':template['repository'],'repository_id':template['repository_id'],
            'gate':'build','paths':['input.c'],'requires':[],'adapter':build.ADAPTER,'preflight':None,
            'execution':{'schema':build.SCHEMA,'paths':['input.c'],'external':{'data':guest.sha(b'data')},
                         'argv':argv,'environment':{},'toolchain':chain,'runtime':native_runtime,'timeout':timeout}}
    reviews={'build':review}
    if consumer:
        contracts.append({'id':'check','paths':['inputs'],'requires':['build'],'resources':[],'profile':'deterministic-guest'})
        reviews['check']={**template,'gate':'check','requires':['build'],'module':'check.py','abi':vm.PYTHON_ABI,'fuel':20000}
    def request(target=base):
        plan=graph.plan(root,base,target,contracts,contracts)
        policy={'schema':graph.GRAPH_REVIEW,'repository':template['repository'],'repository_id':template['repository_id'],
                'previous_gates':contracts,'gates':contracts,'reviews':{k:e.digest(v) for k,v in reviews.items()},
                'retired_gates':{},'integration_gates':[],'plan_sha256':plan['plan_sha256']}
        return {'schema':session.SCHEMA,'base':base,'target':target,'store':str(store),'node':str(node),'plan':plan,
                'graph_review':policy,'graph_pin':e.digest(policy),'reviews':reviews,
                'external':{'build':{'data':b'data'.hex()}},'lanes':[],'fresh':False}
    def run(target=base,resume_id=None):
        req=request(target)
        return graph.execute_local_graph(root,store,req['plan'],base,target,contracts,contracts,req['graph_review'],req['graph_pin'],
                                         reviews,node=node,external={'build':{'data':b'data'}},resume_id=resume_id)
    return review,run,request


def initialize(scenario):
    root,store,_,template,node=scenario
    (root/'input.c').write_text('int qualify(void) { return 42; }\n')
    (root/'check.py').write_text('from devtool import read_bytes, emit\ndef qualify():\n    data = read_bytes("prerequisite/build/output")\n    assert data[0] == 127 and data[1] == 69 and data[2] == 76 and data[3] == 70\n    emit("ELF")\n    return 0\n')
    return root,store,commit(root,'native build input'),template,node


def test_actual_native_compile_and_guest_consumer(scenario,native_runtime,compiler):
    root,store,base,template,node=initialize(scenario)
    argv=['/bin/sh','-c','/usr/bin/gcc -ffreestanding -nostdinc -c /src/input.c -o /tmp/output.o && /usr/bin/cat /tmp/output.o']
    review,run,_=make(root,store,base,template,node,native_runtime,compiler,argv)
    first=run(resume_id='first'); assert first['local_coverage_complete'], first
    assert states(first)=={'build':'EXECUTED_PASS','check':'EXECUTED_PASS'}
    rows={row['id']:row for row in first['gates']}
    actual=rows['build']['result']['receipt']['actual']
    assert bytes.fromhex(actual['output']).startswith(b'\x7fELF')
    assert actual['historical_reuse_authorized'] is False
    assert run(resume_id='first')==first
    (root/'notes').write_text('unrelated'); head=commit(root,'unrelated')
    second=run(head); assert states(second)=={'build':'EXECUTED_PASS','check':'EXECUTED_PASS'},second
    # Even identical actual artifact bytes do not authorize native reuse.
    assert second['gates'][0]['result']['sha256']!=rows['build']['result']['sha256']
    scope=guest._scope(store,review)
    staged=scope/'attempt-000002/namespace-journal/run-000001/rootfs/src/input.c'
    staged.chmod(0o644); staged.write_text('tampered')
    with pytest.raises(e.InputRefusal,match='STAGED_MATERIAL_CHANGED'):
        native.evidence(store,review,second['gates'][0]['result'])


def test_actual_kernel_denials(scenario,native_runtime,probe_chain,tmp_path,monkeypatch):
    root,store,base,template,node=initialize(scenario)
    secret=tmp_path/'host-secret'; secret.write_text('host')
    monkeypatch.setenv('HOST_SECRET','not reviewed')
    _,run,_=make(root,store,base,template,node,native_runtime,probe_chain,['/bin/probe',str(secret)],consumer=False)
    result=run(); assert result['local_coverage_complete'],result
    assert bytes.fromhex(result['gates'][0]['direct_evidence']['output'])==b'isolated\n'
    assert secret.read_text()=='host'


def test_refuses_toolchain_drift_and_reserved_paths(scenario,native_runtime,probe_chain,tmp_path):
    root,store,base,template,node=initialize(scenario)
    altered=deepcopy(probe_chain); altered['bin/probe']['sha256']='0'*64
    review,run,_=make(root,store,base,template,node,native_runtime,altered,['/bin/probe','/secret'],consumer=False)
    report=run(); assert states(report)=={'build':'REFUSED'}
    assert report['gates'][0]['result']['reason']=='NATIVE_BUILD_TOOLCHAIN_CHANGED'
    review['execution']['toolchain']['proc/self/mem']=next(iter(altered.values()))
    with pytest.raises(e.InputRefusal,match='TOOLCHAIN_PIN'):
        native.review_model(review,e.digest(review))


def test_crash_recovery_fresh_native_attempt(scenario,native_runtime,compiler,tmp_path):
    root,store,base,template,node=initialize(scenario)
    argv=['/bin/sh','-c','/usr/bin/gcc -ffreestanding -nostdinc -c /src/input.c -o /tmp/output.o && /usr/bin/cat /tmp/output.o']
    review,run,request=make(root,store,base,template,node,native_runtime,compiler,argv)
    raw=q.canonical(request()); path=tmp_path/'request.json';path.write_bytes(raw)
    # Kill the controller after native execution is durable but before graph
    # publication; the existing attempt must be resumed with fresh native work.
    script='''import os,signal,sys
from devtool import qualification_graph_session as session
from devtool import qualification_native_build as build
old=build.execute
def kill(*args,**kwargs):
    result=old(*args,**kwargs)
    os.kill(os.getpid(),signal.SIGKILL)
    return result
build.execute=kill
session.execute(*sys.argv[1:])
'''
    proc=subprocess.run([sys.executable,'-B','-c',script,str(root),str(path),guest.sha(raw),'crash'],
                        capture_output=True,timeout=90)
    assert proc.returncode==-9,proc.stderr.decode(errors='replace')
    journal=guest._scope(store,review)/'attempt-000001/namespace-journal'
    old=q.read(journal/'run-000001/execution.json')
    result=run(resume_id='crash'); assert result['local_coverage_complete'],result
    assert q.read(journal/'run-000001/execution.json')==old
    assert (journal/'run-000002/execution.json').is_file()


def test_live_native_namespace_crash_reaps_escaped_child(scenario,native_runtime,probe_chain,tmp_path):
    root,store,base,template,node=initialize(scenario)
    secret=tmp_path/'host-secret'; secret.write_text('host')
    argv=['/bin/probe',str(secret),'slow']
    review,run,request=make(root,store,base,template,node,native_runtime,probe_chain,argv,consumer=False)
    raw=q.canonical(request()); path=tmp_path/'request.json'; path.write_bytes(raw)
    command=[sys.executable,'-B','-m','devtool.qualification_graph_session','--repo',str(root),
             '--request',str(path),'--sha256',guest.sha(raw),'--session-id','live-crash']
    journal=guest._scope(store,review)/'attempt-000001/namespace-journal'
    proc=subprocess.Popen(command,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
    # Identify the actual PID namespace and both workload processes by the
    # unique exact fixture argv, not by a broad process name or PID guess.
    def live():
        found={}
        for entry in Path('/proc').iterdir():
            if not entry.name.isdecimal(): continue
            try:
                if (entry/'cmdline').read_bytes().split(b'\0')[:-1] == [os.fsencode(arg) for arg in argv]:
                    found[int(entry.name)] = os.readlink(entry/'ns/pid')
            except (OSError,ProcessLookupError): pass
        return found
    try:
        deadline=time.monotonic()+20
        while time.monotonic()<deadline and proc.poll() is None:
            found=live()
            if len(found)==2: break
            time.sleep(.02)
        assert len(found)==2 and len(set(found.values()))==1 and next(iter(found.values()))!=os.readlink('/proc/self/ns/pid'),found
        proc.kill(); proc.wait(timeout=15)
        assert proc.returncode==-9
        deadline=time.monotonic()+15
        while time.monotonic()<deadline:
            if not live():
                try:
                    with q.lock(journal): pass
                    break
                except q.Refusal: pass
            time.sleep(.02)
        else: pytest.fail('native namespace or orphan lease remained alive')
        assert not (journal/'run-000001/execution.json').exists()
    finally:
        if proc.poll() is None: proc.kill(); proc.wait(timeout=15)
        proc.stdout.close();proc.stderr.close()
    result=run(resume_id='live-crash')
    assert result['local_coverage_complete'],result
    assert bytes.fromhex(result['gates'][0]['direct_evidence']['output'])==b'live\nisolated\n'
    assert (journal/'run-000002/execution.json').is_file()


def test_native_build_consumes_actual_generated_source(scenario,native_runtime,compiler):
    root,store,base,template,node=initialize(scenario)
    (root/'generate.py').write_text('from devtool import emit\ndef qualify():\n    emit("int generated(void) { return 31; }\\n")\n    return 0\n')
    base=commit(root,'generator')
    argv=['/bin/sh','-c','/usr/bin/gcc -ffreestanding -nostdinc -x c -c /deps/prerequisite/generate/output -o /tmp/output.o && /usr/bin/cat /tmp/output.o']
    _,_,request=make(root,store,base,template,node,native_runtime,compiler,argv)
    req=request(); reviews=req['reviews']; contracts=req['graph_review']['gates']
    contracts.insert(0,{'id':'generate','paths':['inputs'],'requires':[],'resources':[],'profile':'deterministic-guest'})
    contracts[1]['requires']=['generate']; reviews['build']['requires']=['generate']
    reviews['generate']={**template,'gate':'generate','module':'generate.py','abi':vm.PYTHON_ABI,'fuel':20000}
    plan=graph.plan(root,base,base,contracts,contracts)
    policy={**req['graph_review'],'previous_gates':contracts,'gates':contracts,'reviews':{k:e.digest(v) for k,v in reviews.items()},
            'plan_sha256':plan['plan_sha256']}
    result=graph.execute_local_graph(root,store,plan,base,base,contracts,contracts,policy,e.digest(policy),reviews,node=node,
                                    external={'build':{'data':b'data'}})
    assert result['local_coverage_complete'],result
    stage=guest._scope(store,reviews['build'])/'attempt-000001/namespace-journal/run-000001/rootfs'
    assert (stage/'deps/prerequisite/generate/output').read_bytes()==b'int generated(void) { return 31; }\n'
    assert bytes.fromhex(result['gates'][1]['direct_evidence']['output']).startswith(b'\x7fELF')


def test_operational_native_build_session(scenario,native_runtime,compiler,tmp_path,monkeypatch):
    from devtool.validation_sessions import load_session
    root,store,base,template,node=initialize(scenario)
    argv=['/bin/sh','-c','/usr/bin/gcc -ffreestanding -nostdinc -c /src/input.c -o /tmp/output.o && /usr/bin/cat /tmp/output.o']
    review,_,request=make(root,store,base,template,node,native_runtime,compiler,argv)
    raw=q.canonical(request()); path=tmp_path/'request.json'; path.write_bytes(raw); pin=guest.sha(raw)
    monkeypatch.setenv('DEVTOOL_XDG_DIR',str(tmp_path/'xdg'))
    env={**os.environ,'PYTHONPATH':str(Path(__file__).resolve().parents[1])}
    command=[sys.executable,'-B','-c','import sys; from devtool.cli import main; sys.exit(main())',
             '--repo',str(root),'--yes','--no-clipboard','validate']
    def cli(*args):
        return subprocess.run([*command,*args],env=env,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,timeout=120)
    result=cli('start','--qualification-graph-request',str(path),'--qualification-graph-sha256',pin)
    assert result.returncode==0,result.stdout
    scope=guest._scope(store,{**template,'gate':'$graph'}); history,_=guest._history(scope)
    session_id=history[0][0]['effective']['resume_id']
    assert load_session(root,session_id).complete and history[0][1]['receipt']['local_coverage_complete']
    receipt=guest._scope(store,review)/'attempt-000001/namespace-journal/run-000001/execution.json'
    original=q.read(receipt)
    result=cli('resume','--session',session_id)
    assert result.returncode==0,result.stdout
    assert q.read(receipt)==original and not (receipt.parent.parent/'run-000002').exists()
    path.write_bytes(raw+b' ')
    assert cli('resume','--session',session_id).returncode!=0


def test_native_build_timeout_is_not_qualification(scenario,native_runtime,probe_chain,tmp_path):
    root,store,base,template,node=initialize(scenario)
    secret=tmp_path/'host-secret'; secret.write_text('host')
    review,run,_=make(root,store,base,template,node,native_runtime,probe_chain,['/bin/probe',str(secret),'slow'],
                      consumer=False,timeout=1)
    report=run(); assert states(report)=={'build':'REFUSED'},report
    assert report['gates'][0]['result']['reason']=='NATIVE_BUILD_TIMEOUT'
    journal=guest._scope(store,review)/'attempt-000001/namespace-journal'
    assert not (journal/'run-000001/execution.json').exists()
    with q.lock(journal): pass
