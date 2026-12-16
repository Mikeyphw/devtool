"""A3.10 extended real native execution and cgroup journal coverage."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

import pytest

from devtool import qualification_native_build as build
from devtool import qualification_native_cgroup as cg
from devtool import qualification_effective_inputs as e
from devtool import qualification_guest_gate as guest
from devtool import local_source_qualification as q
from test_qre41_native_build_isolation import (native_runtime, compiler, probe_chain, scenario, toolchain, make, initialize, commit, states)
from test_qre41_guest_gate import runtime, options  # noqa: F401


def policy(*, threads=False, executable=False, aggregate=None):
    return {'threads':threads,'scratch_executable':executable,'aggregate':aggregate}


@pytest.fixture(scope='module')
def linking_chain(compiler):
    gcc = '/usr/bin/gcc'
    chain = dict(compiler)
    collect = Path(subprocess.check_output([gcc,'-print-prog-name=cc1'],text=True).strip()).with_name('collect2')
    chain.update(toolchain({'/usr/bin/ld':'/usr/bin/ld',str(collect):collect}))
    # Explicit roster, not ambient library lookup at execution time. The
    # dynamic loader script contains canonical /lib and /usr/lib aliases.
    for name in ('crt1.o','crti.o','crtn.o','crtbegin.o','crtend.o','libgcc.a','libgcc_s.so','libc.so','libc_nonshared.a','libpthread.a'):
        raw = subprocess.check_output([gcc,'-print-file-name='+name],text=True).strip()
        path = Path(raw)
        if not path.is_file(): pytest.skip('linker fixture input unavailable: '+name)
        dest = os.path.normpath(raw).lstrip('/')
        chain[dest] = {'path':str(path.resolve()), 'sha256':q.file_hash(path)[0], 'mode':'100644'}
    # libgcc_s.so is a linker script or symlink; its actual dependency has
    # already been pinned by ldd of the native compiler components.
    for raw in ('/lib/x86_64-linux-gnu/libc.so.6','/lib/x86_64-linux-gnu/libgcc_s.so.1','/usr/lib/x86_64-linux-gnu/libc_nonshared.a','/lib64/ld-linux-x86-64.so.2'):
        path=Path(raw)
        if not path.is_file(): pytest.skip('linker fixture input unavailable: '+raw)
        chain[raw.lstrip('/')]={'path':str(path.resolve()),'sha256':q.file_hash(path)[0],'mode':'100755' if '.so.' in raw else '100644'}
    return chain


THREAD_SOURCE = r'''
/* Headerless fixture so the roster need not copy host include directories. */
typedef unsigned long pthread_t;
extern int pthread_create(pthread_t *,const void *,void *(*)(void *),void *);
extern int pthread_join(pthread_t,void **);
extern int puts(const char *);
extern int open(const char *,int,...);
extern int socket(int,int,int);
extern int unshare(int);
static void *worker(void *p) {
    if (open("/etc/passwd",0)!=-1 || open("/proc/self/status",0)!=-1 ||
        socket(2,1,0)!=-1 || unshare(0x10000000)!=-1) return (void *)1;
    return p;
}
int main(void) {
    pthread_t a,b; void *x=0,*y=0;
    if (pthread_create(&a,0,worker,(void *)41) || pthread_create(&b,0,worker,(void *)42)) return 11;
    if (pthread_join(a,&x) || pthread_join(b,&y) || x!=(void *)41 || y!=(void *)42) return 12;
    puts("linked-thread-isolated"); return 0;
}
'''


def test_link_and_run_real_threaded_native_executable(scenario,native_runtime,linking_chain):
    root,store,_,template,node=initialize(scenario)
    (root/'input.c').write_text(THREAD_SOURCE)
    base=commit(root,'reviewed threaded test source')
    argv=['/bin/sh','-c','/usr/bin/gcc -fno-use-linker-plugin -no-pie -pthread -nostdinc /src/input.c -o /tmp/test && /tmp/test']
    review,run,_=make(root,store,base,template,node,native_runtime,linking_chain,argv,consumer=False)
    review['execution']['execution_policy']=policy(threads=True,executable=True)
    result=run(); assert result['local_coverage_complete'],result
    assert bytes.fromhex(result['gates'][0]['direct_evidence']['output'])==b'linked-thread-isolated\n'


def test_default_policy_no_scratch_exec_and_no_threads(scenario,native_runtime,linking_chain):
    root,store,_,template,node=initialize(scenario)
    (root/'input.c').write_text(THREAD_SOURCE)
    base=commit(root,'reviewed threaded test source')
    argv=['/bin/sh','-c','/usr/bin/gcc -fno-use-linker-plugin -no-pie -pthread -nostdinc /src/input.c -o /tmp/test && /tmp/test']
    review,run,_=make(root,store,base,template,node,native_runtime,linking_chain,argv,consumer=False)
    # Positive compilation but direct exec in noexec scratch is refused.
    first=run(); assert not first['local_coverage_complete'],first
    first_actual=first['gates'][0]['result']['receipt']['actual']
    assert first_actual['exit_code']==126 and b'Permission denied' in bytes.fromhex(first_actual['stderr'])
    # Permit execution, but not clone with pthread flags.
    review['execution']['execution_policy']=policy(executable=True)
    second=run(); assert not second['local_coverage_complete'],second
    assert second['gates'][0]['result']['receipt']['actual']['exit_code']==11


def test_parallel_lld_link_and_executable(scenario,native_runtime,compiler):
    lld=shutil.which('ld.lld')
    if not lld: pytest.skip('parallel LLD unavailable')
    chain={**compiler,**toolchain({'/usr/bin/ld.lld':lld})}
    root,store,_,template,node=initialize(scenario)
    # Freestanding static ELF, no ambient CRT or host library resolution.
    (root/'input.c').write_text('void _start(void) { __asm__ volatile("mov $60, %%rax; xor %%rdi, %%rdi; syscall" ::: "rax", "rdi", "rcx", "r11", "memory"); __builtin_unreachable(); }\n')
    base=commit(root,'static parallel linker input')
    argv=['/bin/sh','-c','/usr/bin/gcc -ffreestanding -nostdinc -fno-stack-protector -c /src/input.c -o /tmp/input.o && /usr/bin/ld.lld --threads=2 -o /tmp/test /tmp/input.o && /tmp/test && /usr/bin/cat /tmp/test']
    review,run,_=make(root,store,base,template,node,native_runtime,chain,argv,consumer=True,timeout=60)
    review['execution']['execution_policy']=policy(threads=True,executable=True)
    result=run(); assert result['local_coverage_complete'],result
    assert states(result)=={'build':'EXECUTED_PASS','check':'EXECUTED_PASS'}
    assert bytes.fromhex(result['gates'][0]['direct_evidence']['output']).startswith(b'\x7fELF')


def aggregate(parent):
    return {'parent':str(parent),'cpu_quota_us':100000,'memory_bytes':512*1024**2,'pids':32}


def test_cgroup_fail_closed_without_real_delegation(scenario,native_runtime,compiler,tmp_path):
    root,store,base,template,node=initialize(scenario)
    fake=tmp_path/'not-cgroup'; fake.mkdir()
    review,run,_=make(root,store,base,template,node,native_runtime,compiler,['/bin/sh','-c','echo should-not-run'],consumer=False)
    review['execution']['execution_policy']=policy(aggregate=aggregate(fake))
    result=run(); assert states(result)=={'build':'REFUSED'},result
    assert result['gates'][0]['result']['reason']=='NATIVE_BUILD_CGROUP_V2_REQUIRED'
    assert not list(store.rglob('resource-created.json'))
    if Path('/sys/fs/cgroup').exists() and os.statvfs('/sys/fs/cgroup').f_flag & os.ST_RDONLY:
        with pytest.raises(e.InputRefusal,match='DELEGATION_UNAVAILABLE'):
            cg.parent(aggregate('/sys/fs/cgroup'))


@pytest.fixture
def delegated_parent():
    raw=os.environ.get('DEVTOOL_TEST_CGROUP_PARENT')
    if not raw: pytest.skip('exclusive writable delegated cgroup v2 parent not supplied')
    return cg.parent(aggregate(Path(raw).resolve()))


def test_live_cgroup_aggregate_and_receipt(scenario,native_runtime,linking_chain,delegated_parent):
    root,store,_,template,node=initialize(scenario)
    (root/'input.c').write_text(THREAD_SOURCE)
    base=commit(root,'cgroup isolated linked threads')
    argv=['/bin/sh','-c','/usr/bin/gcc -fno-use-linker-plugin -no-pie -pthread -nostdinc /src/input.c -o /tmp/test && /tmp/test']
    review,run,_=make(root,store,base,template,node,native_runtime,linking_chain,argv,consumer=False)
    review['execution']['execution_policy']=policy(threads=True,executable=True,aggregate=aggregate(delegated_parent))
    result=run(); assert result['local_coverage_complete'],result
    actual=result['gates'][0]['direct_evidence']; assert 'aggregate_evidence_sha256' in actual
    done=list(store.rglob('resource-cleanup.json')); assert len(done)==1
    evidence=q.load(done[0]); assert e.digest(evidence)==actual['aggregate_evidence_sha256']
    assert evidence['stats']['cpu']['usage_usec']>0 and evidence['stats']['limits_unchanged']
    assert not (delegated_parent/q.load(done[0].with_name('resource-intent.json'))['name']).exists()


def test_parallel_thinlto_compiler_backend(scenario,native_runtime,compiler):
    clang,lld=shutil.which('clang'),shutil.which('ld.lld')
    if not clang or not lld: pytest.skip('Clang ThinLTO toolchain unavailable')
    chain={**compiler,**toolchain({'/usr/bin/clang':clang,'/usr/bin/ld.lld':lld})}
    root,store,_,template,node=initialize(scenario)
    (root/'input.c').write_text('''#ifdef START
extern int value(void);
void _start(void) { long status=value()==42?0:1; __asm__ volatile("syscall" :: "a"(60L), "D"(status):"rcx","r11","memory"); __builtin_unreachable(); }
#else
int value(void) { return 42; }
#endif
''')
    base=commit(root,'two-module ThinLTO')
    argv=['/bin/sh','-c','/usr/bin/clang -ffreestanding -nostdinc -flto=thin -O2 -DSTART -c /src/input.c -o /tmp/main.o && /usr/bin/clang -ffreestanding -nostdinc -flto=thin -O2 -c /src/input.c -o /tmp/value.o && /usr/bin/ld.lld --threads=2 --thinlto-jobs=2 -o /tmp/test /tmp/main.o /tmp/value.o && /tmp/test && /usr/bin/cat /tmp/test']
    review,run,_=make(root,store,base,template,node,native_runtime,chain,argv,consumer=True,timeout=90)
    review['execution']['execution_policy']=policy(threads=True,executable=True)
    result=run(); assert result['local_coverage_complete'],result
    assert states(result)=={'build':'EXECUTED_PASS','check':'EXECUTED_PASS'}


@pytest.fixture
def cgroup_journal_fixture(tmp_path,monkeypatch):
    """Simulated control files ONLY for publication and ownership logic.

    The production parent() rejects this filesystem. Never count as real
    kernel admission, attachment, quota enforcement or cleanup evidence.
    """
    parent=tmp_path/'fake-delegation'; parent.mkdir()
    journal=tmp_path/'journal'; q.private(journal,create=True)
    value=aggregate(parent); calls=[]
    original_mkdir=Path.mkdir; original_rmdir=Path.rmdir; original_write=cg.write
    def mkdir(path,*args,**kwargs):
        original_mkdir(path,*args,**kwargs)
        if path.parent==parent:
            for name,content in {'cgroup.kill':'','cgroup.procs':'','cgroup.events':'populated 0\n',
                                 'cpu.stat':'usage_usec 77\nnr_throttled 2\n','pids.events':'max 0\n',
                                 'memory.events':'oom 0\noom_kill 0\n'}.items():
                (path/name).write_text(content)
    def rmdir(path):
        if path.parent==parent:
            for child in path.iterdir(): child.unlink()
        original_rmdir(path)
    def write(path,val):
        calls.append((path.name,str(val)))
        original_write(path,val)
        if path.name=='cgroup.kill': (path.parent/'cgroup.events').write_text('populated 0\n')
    monkeypatch.setattr(cg,'parent',lambda _:parent)
    monkeypatch.setattr(Path,'mkdir',mkdir)
    monkeypatch.setattr(Path,'rmdir',rmdir)
    monkeypatch.setattr(cg,'write',write)
    return journal,value,calls


def test_resource_journal_cleanup_and_evidence(cgroup_journal_fixture):
    journal,value,calls=cgroup_journal_fixture
    admitted=cg.reserve(journal,value); group=Path(admitted['parent'])/admitted['name']
    (group/'cgroup.events').write_text('populated 1\n')
    result=cg.cleanup(journal,value,completed=True)
    assert ('cgroup.kill','1') in calls and not group.exists()
    cg.verify(journal,value,e.digest(result))
    assert cg.cleanup(journal,value)==result
    with pytest.raises(e.InputRefusal,match='EVIDENCE_CHANGED'):
        cg.verify(journal,value,'0'*64)


def test_resource_journal_refuses_unpinned_populated_and_recovers_empty(cgroup_journal_fixture):
    journal,value,calls=cgroup_journal_fixture
    admitted=cg.reserve(journal,value); group=Path(admitted['parent'])/admitted['name']
    (journal/'resource-created.json').unlink()  # crash before identity publication
    (group/'cgroup.events').write_text('populated 1\n')
    with pytest.raises(q.Refusal,match='RECOVERY_PENDING.*UNPINNED_POPULATED'):
        build._recover_resources(journal,value)
    assert ('cgroup.kill','1') not in calls and group.exists()
    (group/'cgroup.events').write_text('populated 0\n')
    result=build._recover_resources(journal,value)
    assert result['stats'] is None and result['removed'] and not group.exists()


def test_resource_journal_refuses_replaced_group(cgroup_journal_fixture):
    journal,value,calls=cgroup_journal_fixture
    admitted=cg.reserve(journal,value); group=Path(admitted['parent'])/admitted['name']
    # Preserve the old inode so the replacement cannot reuse it.
    group.rename(group.with_name('original'))
    group.mkdir()
    with pytest.raises(q.Refusal,match='RECOVERY_PENDING.*OWNERSHIP_CHANGED'):
        build._recover_resources(journal,value)
    assert ('cgroup.kill','1') not in calls and group.exists()


def test_resource_limit_event_never_qualifies(cgroup_journal_fixture):
    journal,value,calls=cgroup_journal_fixture
    admitted=cg.reserve(journal,value); group=Path(admitted['parent'])/admitted['name']
    (group/'pids.events').write_text('max 1\n')
    with pytest.raises(e.InputRefusal,match='LIMIT_HIT_OR_UNVERIFIED'):
        build._recover_resources(journal,value,completed=True)
    assert not group.exists()
    result=q.load(journal/'resource-cleanup.json')
    with pytest.raises(e.InputRefusal,match='EVIDENCE_CHANGED'):
        cg.verify(journal,value,e.digest(result))


def test_live_cgroup_pid_quota_refusal(scenario,native_runtime,linking_chain,delegated_parent):
    root,store,_,template,node=initialize(scenario)
    (root/'input.c').write_text('''extern int fork(void); extern unsigned sleep(unsigned); extern int wait(int*);
int main(void) { int n=0; for(int i=0;i<20;i++){ int p=fork(); if(p==0){sleep(1);return 0;} if(p<0)break; n++; }
while(n--)wait(0); return 0; }''')
    base=commit(root,'bounded pid quota probe')
    argv=['/bin/sh','-c','/usr/bin/gcc -fno-use-linker-plugin -no-pie -pthread -nostdinc /src/input.c -o /tmp/test && /tmp/test']
    review,run,_=make(root,store,base,template,node,native_runtime,linking_chain,argv,consumer=False)
    review['execution']['execution_policy']=policy(executable=True,aggregate={**aggregate(delegated_parent),'pids':8})
    result=run(); assert states(result)=={'build':'REFUSED'},result
    assert result['gates'][0]['result']['reason']=='NATIVE_BUILD_CGROUP_LIMIT_HIT_OR_UNVERIFIED'
    done=list(store.rglob('resource-cleanup.json')); assert len(done)==1
    assert q.load(done[0])['stats']['pids']['max']>0
    assert not (delegated_parent/q.load(done[0].with_name('resource-intent.json'))['name']).exists()


def test_live_cgroup_memory_and_cpu_quotas(scenario,native_runtime,linking_chain,delegated_parent):
    root,store,_,template,node=initialize(scenario)
    (root/'input.c').write_text('''extern void *malloc(unsigned long); extern int puts(const char*);
int main(int argc,char **argv){
    if(argc>1){volatile unsigned char *p=malloc(96UL*1024*1024); if(!p)return 7;
    for(unsigned long i=0;i<96UL*1024*1024;i+=4096)p[i]=1; return 0;}
    volatile unsigned long n=0; for(unsigned long i=0;i<100000000UL;i++)n+=i;
    puts("cpu"); return 0; }''')
    base=commit(root,'bounded memory and cpu quota probe')
    argv=['/bin/sh','-c','/usr/bin/gcc -fno-use-linker-plugin -no-pie -pthread -nostdinc /src/input.c -o /tmp/test && /tmp/test']
    review,run,_=make(root,store,base,template,node,native_runtime,linking_chain,argv,consumer=False,timeout=60)
    review['execution']['execution_policy']=policy(executable=True,aggregate={**aggregate(delegated_parent),'cpu_quota_us':10000})
    first=run(); assert first['local_coverage_complete'],first
    done=list(store.rglob('resource-cleanup.json')); assert len(done)==1
    assert q.load(done[0])['stats']['cpu']['nr_throttled']>0
    review['execution']['argv'][2]+=' memory'
    review['execution']['execution_policy']=policy(executable=True,aggregate={**aggregate(delegated_parent),'memory_bytes':64*1024**2})
    second=run(); assert not second['local_coverage_complete'],second
    done=sorted(store.rglob('resource-cleanup.json')); assert len(done)==2
    assert q.load(done[1])['stats']['memory']['oom_kill']>0


def test_live_cgroup_controller_death_and_exact_resume(scenario,native_runtime,probe_chain,delegated_parent,tmp_path):
    root,store,base,template,node=initialize(scenario)
    secret=tmp_path/'host-secret'; secret.write_text('host')
    review,run,request=make(root,store,base,template,node,native_runtime,probe_chain,['/bin/probe',str(secret),'slow'],consumer=False)
    value=aggregate(delegated_parent)
    review['execution']['execution_policy']=policy(aggregate=value)
    raw=q.canonical(request()); path=tmp_path/'request.json'; path.write_bytes(raw)
    journal=guest._scope(store,review)/'attempt-000001/namespace-journal'; first=journal/'run-000001'
    proc=subprocess.Popen([sys.executable,'-B','-m','devtool.qualification_graph_session','--repo',str(root),
                           '--request',str(path),'--sha256',guest.sha(raw),'--session-id','aggregate-crash'],
                          stdout=subprocess.PIPE,stderr=subprocess.PIPE)
    group=None
    try:
        deadline=time.monotonic()+30
        while time.monotonic()<deadline and proc.poll() is None:
            if (first/'resource-created.json').exists():
                group=delegated_parent/q.load(first/'resource-intent.json')['name']
                if len(cg.read(group/'cgroup.procs').split())>=3: break
            time.sleep(.02)
        else: pytest.fail('live native cgroup did not contain descendants')
        proc.kill(); proc.wait(timeout=15)
        assert proc.returncode==-9
        deadline=time.monotonic()+15
        while time.monotonic()<deadline:
            try:
                with q.lock(journal):
                    if cg.counters(group,'cgroup.events')['populated']==0: break
            except q.Refusal: pass
            time.sleep(.02)
        else: pytest.fail('native namespace/lease not reaped after controller SIGKILL')
        assert not (first/'execution.json').exists()
        with pytest.raises(q.Refusal,match='CGROUP_RECOVERY_PENDING:RESUME_ORIGINAL_GRAPH'):
            run(resume_id='different')
        result=run(resume_id='aggregate-crash'); assert result['local_coverage_complete'],result
        assert not group.exists() and (first/'resource-cleanup.json').exists()
        assert (journal/'run-000002/execution.json').exists()
    finally:
        if proc.poll() is None: proc.kill();proc.wait(timeout=15)
        proc.stdout.close();proc.stderr.close()
        if group is not None and group.exists():
            with q.lock(journal): cg.cleanup(first,value)


def test_ambiguous_cleanup_keeps_original_graph_resumable(scenario,native_runtime,compiler,cgroup_journal_fixture,monkeypatch,tmp_path,capsys):
    from devtool import qualification_graph_session as session
    _,value,calls=cgroup_journal_fixture
    root,store,base,template,node=initialize(scenario)
    review,run,request=make(root,store,base,template,node,native_runtime,compiler,['/bin/sh','-c','echo no-credit'],consumer=False)
    review['execution']['execution_policy']=policy(aggregate=value)
    # Explicitly synthetic launch: exercise the ownership/status state machine
    # without pretending to attach an actual workload to the fake cgroup.
    def interrupted(root,review,lease,resource):
        group=Path(resource['parent'])/resource['name']
        (group/'cgroup.events').write_text('populated 1\n')
        raise e.InputRefusal('FIXTURE_INTERRUPTED')
    monkeypatch.setattr(build,'_launch',interrupted)
    real=cg.cleanup
    def uncertain(directory,aggregate,**kwargs):
        if (directory/'resource-created.json').exists():
            raise e.InputRefusal('FIXTURE_CLEANUP_UNAVAILABLE')
        return real(directory,aggregate,**kwargs)
    monkeypatch.setattr(cg,'cleanup',uncertain)
    raw=q.canonical(request()); path=tmp_path/'request.json'; path.write_bytes(raw)
    args=['--repo',str(root),'--request',str(path),'--sha256',guest.sha(raw),'--session-id','original']
    assert session.main(args)==130
    import json
    status=json.loads(capsys.readouterr().out)
    assert status['state']=='INTERRUPTED' and not status['local_coverage_complete']
    journal=guest._scope(store,review)/'attempt-000001/namespace-journal'
    first=journal/'run-000001'; assert (first/'resource-created.json').exists()
    assert not (first/'execution.json').exists() and not (journal.parent/'result.json').exists()
    with pytest.raises(q.Refusal,match='CGROUP_RECOVERY_PENDING:RESUME_ORIGINAL_GRAPH'):
        run(resume_id='different')
    monkeypatch.setattr(cg,'cleanup',real)
    # Resume only the original session, remove the reservation, then fail
    # before the next launch. No synthetic execution receives qualification.
    def refuse(*args,**kwargs): raise e.InputRefusal('FIXTURE_STOP_AFTER_RECOVERY')
    monkeypatch.setattr(build,'_launch',refuse)
    result=run(resume_id='original'); assert states(result)=={'build':'REFUSED'},result
    assert (first/'resource-cleanup.json').exists() and ('cgroup.kill','1') in calls
    assert not list(journal.glob('run-*/execution.json'))


def test_missing_resource_intent_refuses_cleanup(cgroup_journal_fixture):
    journal,value,calls=cgroup_journal_fixture
    admitted=cg.reserve(journal,value); group=Path(admitted['parent'])/admitted['name']
    (journal/'resource-intent.json').unlink()
    assert cg.journal_present(journal)
    with pytest.raises(q.Refusal,match='RECOVERY_PENDING.*INTENT_MISSING'):
        build._recover_resources(journal,value)
    assert ('cgroup.kill','1') not in calls and group.exists()


def test_native_compile_link_test_graph(scenario,native_runtime,linking_chain):
    from copy import deepcopy
    from devtool import qualification_selective_invalidation as graph
    root,store,_,template,node=initialize(scenario)
    (root/'input.c').write_text(THREAD_SOURCE)
    (root/'check.py').write_text('from devtool import read_text, emit\ndef qualify():\n    assert read_text("prerequisite/test/output") == "linked-thread-isolated\\n"\n    emit("verified native test")\n    return 0\n')
    base=commit(root,'isolated compile link executable test pipeline')
    argv=['/bin/sh','-c','/usr/bin/gcc -no-pie -pthread -nostdinc -c /src/input.c -o /tmp/input.o && /usr/bin/cat /tmp/input.o']
    review,_,request=make(root,store,base,template,node,native_runtime,linking_chain,argv)
    req=request(); contracts=req['graph_review']['gates']; reviews=req['reviews']
    contracts[0]['id']='compile'; reviews['compile']=reviews.pop('build'); reviews['compile']['gate']='compile'
    for name,dep,command,ep in (
        ('link','compile','/usr/bin/gcc -fno-use-linker-plugin -no-pie -pthread /deps/prerequisite/compile/output -o /tmp/test && /usr/bin/cat /tmp/test',policy()),
        ('test','link','/usr/bin/cat /deps/prerequisite/link/output > /tmp/test && /usr/bin/chmod 700 /tmp/test && /tmp/test',policy(threads=True,executable=True)),
    ):
        c={**contracts[0],'id':name,'requires':[dep]}; contracts.insert(-1,c)
        r=deepcopy(reviews['compile']); r.update(gate=name,requires=[dep]); r['execution'].update(argv=['/bin/sh','-c',command],execution_policy=ep)
        if name=='test': r['execution']['toolchain'].update(toolchain({'/usr/bin/chmod':'/usr/bin/chmod'}))
        reviews[name]=r
    contracts[-1]['requires']=['test']; reviews['check']['requires']=['test']
    plan=graph.plan(root,base,base,contracts,contracts)
    review_policy={**req['graph_review'],'previous_gates':contracts,'gates':contracts,'reviews':{k:e.digest(v) for k,v in reviews.items()},'plan_sha256':plan['plan_sha256']}
    def run():
        return graph.execute_local_graph(root,store,plan,base,base,contracts,contracts,review_policy,e.digest(review_policy),reviews,node=node,
                                         external={k:{'data':b'data'} for k in ('compile','link','test')},resume_id='compile-link-test')
    result=run(); assert result['local_coverage_complete'],result
    assert states(result)=={k:'EXECUTED_PASS' for k in ('compile','link','test','check')}
    rows={r['id']:r for r in result['gates']}
    for name,dep in (('link','compile'),('test','link')):
        stage=guest._scope(store,reviews[name])/'attempt-000001/namespace-journal/run-000001/rootfs'
        assert (stage/'deps'/f'prerequisite/{dep}/output').read_bytes()==bytes.fromhex(rows[dep]['direct_evidence']['output'])
    assert bytes.fromhex(rows['test']['direct_evidence']['output'])==b'linked-thread-isolated\n'
    assert run()==result
