"""Real post-bootstrap kernel read restriction, not an interpreter mock."""
from copy import deepcopy
from pathlib import Path
import os
import shutil
import subprocess
import sys

import pytest

from devtool import qualification_deterministic_runtime as vm
from devtool import qualification_resource_fence as fence
from devtool import qualification_guest_gate as guest
from devtool import qualification_effective_inputs as e
from devtool import qualification_selective_invalidation as graph
from devtool import local_source_qualification as q
from test_qre41_guest_gate import scenario, runtime, options, commit, git, states  # noqa: F401
from test_qre41_runtime_equivalence import closed_module  # noqa: F401


@pytest.fixture(scope='module')
def read_options(options, tmp_path_factory):
    cc = shutil.which('cc')
    headers = next((p for p in (options['node'].parent.parent/'include/node', Path('/usr/include/node'))
                    if (p/'node_api.h').is_file()), None)
    if not sys.platform.startswith('linux') or not cc or not headers:
        pytest.skip('Linux C compiler and reviewed Node headers required')
    try:
        fence.identity()
    except OSError as exc:
        pytest.skip(str(exc))
    if os.uname().machine not in ('x86_64', 'aarch64'):
        pytest.skip('read-fence architecture unsupported')
    out = tmp_path_factory.mktemp('read-fence')/'helper.node'
    source = Path(vm.__file__).with_name('qualification_read_fence.c')
    subprocess.run([cc,'-std=c11','-Wall','-Wextra','-Werror','-O2','-shared','-fPIC','-I'+str(headers),str(source),'-o',str(out)], check=True)
    return {**options,'resource_fence':True,'read_fence':{'path':str(out),'sha256':vm._file_hash(out)}}


@pytest.fixture(scope='module')
def read_runtime(read_options):
    return vm.measure_backend(**{k:read_options[k] for k in ('node','expected_node_sha256','resource_fence','read_fence')})


def _host_probe(opts, source, *args, pass_fds=()):
    info = fence.identity()
    node = str(opts['node'])
    return subprocess.run([sys.executable,'-I','-B','-c',Path(fence.__file__).read_text(),info['library'],info['library_sha256'],node,node,*vm.NODE_ARGS,source,*map(str,args)],
                          capture_output=True,input=b'',env=vm.HOST_ENV,timeout=30,pass_fds=pass_fds)


def test_actual_kernel_read_denial_and_existing_thread(read_options, tmp_path):
    secret = tmp_path/'secret'; secret.write_bytes(b'not virtual')
    alias = tmp_path/'alias'; alias.symlink_to(secret)
    # An existing worker is created before admission. It must receive the same
    # filter as the main thread, rather than relying on a per-thread sandbox.
    code = r'''
const fs=require('fs'), {Worker}=require('worker_threads');
const path=process.argv[1], alias=process.argv[2], helper=process.argv[3];
const addon=require(helper), out=process.stdout; void process.stderr;void process.stdin;
const signal=new Int32Array(new SharedArrayBuffer(12));
const worker=new Worker(`const fs=require('fs'),{workerData}=require('worker_threads');
 const {signal,path}=workerData; Atomics.store(signal,0,1);Atomics.notify(signal,0);
 while(Atomics.load(signal,1)===0)Atomics.wait(signal,1,0);
 try{fs.readFileSync(path);Atomics.store(signal,2,2);}catch(e){Atomics.store(signal,2,e.code==='EPERM'?1:3);}
 Atomics.notify(signal,2);`,{eval:true,workerData:{signal,path}});
while(Atomics.load(signal,0)===0)Atomics.wait(signal,0,0,5000);
if(!addon.install())throw Error('not installed');
function denied(f){try{f();}catch(e){if(e.code==='EPERM')return;throw e;}throw Error('read admitted');}
for(const p of [path,alias,'/etc/passwd','/proc/self/maps','/proc/self/fd/0']){
 denied(()=>fs.readFileSync(p)); denied(()=>fs.statSync(p)); denied(()=>fs.openSync(p,'r'));
}
denied(()=>fs.readlinkSync(alias));denied(()=>fs.readdirSync('/proc/self/fd'));
Atomics.store(signal,1,1);Atomics.notify(signal,1);
while(Atomics.load(signal,2)===0)Atomics.wait(signal,2,0,5000);
if(Atomics.load(signal,2)!==1)throw Error('thread escaped');out.write('all reads denied\n');
'''
    result = _host_probe(read_options,code,secret,alias,read_options['read_fence']['path'])
    assert result.returncode == 0, result.stderr
    assert result.stdout == b'all reads denied\n'


def test_unreviewed_inherited_descriptor_refused(read_options,tmp_path):
    node,host,_,_=vm._backend(read_options['node'],read_options['expected_node_sha256'])
    spec=read_options['read_fence']; raw="'use strict';const READ_FENCE_SPEC="+vm._canonical(spec).decode()+';\n'+host.decode()
    secret=tmp_path/'secret';secret.write_bytes(b'not reviewed')
    with secret.open('rb') as stream:
        result=_host_probe(read_options,raw,pass_fds=(stream.fileno(),))
    assert result.returncode==2, (result.stdout,result.stderr)
    assert b'READ_FENCE_UNREVIEWED_DESCRIPTOR' in result.stdout


@pytest.mark.parametrize('abi,source',[
    (vm.DEFAULT_ABI,vm.PROBE_MODULE),
    (vm.PYTHON_ABI,b'from devtool import read_text, emit\ndef qualify():\n    emit(read_text("virtual/value"))\n    return 0\n'),
    (vm.JAVASCRIPT_ABI,b'const d=require("devtool");exports.qualify=function(){d.emit(d.readText("virtual/value"));return 0;};'),
])
def test_closed_profiles_replay_and_ambient_changes(read_options,read_runtime,tmp_path,monkeypatch,abi,source):
    opts={**read_options,'abi':abi}; material={'virtual/value':b'exact'}
    receipt=vm.execute(source,material,**opts)
    assert receipt['qualification_passed'] and receipt['backend']==read_runtime['backend']
    if abi!=vm.DEFAULT_ABI: assert bytes.fromhex(receipt['result']['output'])==b'exact'
    monkeypatch.chdir(tmp_path);monkeypatch.setenv('HOME',str(tmp_path));(tmp_path/'value').write_text('ambient')
    assert vm.verify_fresh(receipt,source,material,**opts)==receipt
    if abi!=vm.DEFAULT_ABI:
        with pytest.raises(vm.DeterministicRefusal,match='UNDECLARED'):
            vm.execute(source,{},**opts)


def test_pins_and_no_downgrade(read_options,read_runtime):
    with pytest.raises(vm.DeterministicRefusal,match='RESOURCE_FENCE_POLICY'):
        vm.execute(vm.PROBE_MODULE,{},**{**read_options,'resource_fence':False})
    bad={**read_options['read_fence'],'sha256':'0'*64}
    with pytest.raises(vm.DeterministicRefusal,match='READ_FENCE_PIN_MISMATCH'):
        vm.execute(vm.PROBE_MODULE,{},**{**read_options,'read_fence':bad})
    bad=deepcopy(read_runtime);bad['backend'].pop('resource_fence')
    with pytest.raises(vm.DeterministicRefusal,match='READ_FENCE_RESOURCE_FENCE_REQUIRED'):
        guest._runtime_options(bad)


def test_strict_graph_read_boundary_and_independent_replay(scenario,read_runtime,tmp_path):
    root,store,base,review,node=scenario
    review={**review,'runtime':read_runtime};gid=review['gate']
    contracts=[{'id':gid,'paths':review['paths'],'requires':[],'resources':[],'profile':'deterministic-guest'}]
    def request(target):
        plan=graph.plan(root,base,target,contracts,contracts)
        policy={'schema':graph.GRAPH_REVIEW,'repository':review['repository'],'repository_id':review['repository_id'],
                'previous_gates':contracts,'gates':contracts,'reviews':{gid:e.digest(review)},'retired_gates':{},
                'integration_gates':[],'plan_sha256':plan['plan_sha256'],'resource_boundary':vm.READ_FENCE_POLICY}
        return plan,base,target,contracts,contracts,policy,e.digest(policy),{gid:review}
    first=graph.execute_local_graph(root,store,*request(base),node=node)
    assert first['local_coverage_complete'],first
    (root/'notes').write_text('unrelated');head=commit(root,'unrelated change')
    args=request(head)
    result=graph.compare_local_graph(root,store,q.private(tmp_path/'fresh',create=True),*args,node=node)
    assert result['closed_equivalence_verified'] and result['local_coverage_complete'],result
    assert states(result['optimized'])=={gid:'RETAINED_PASS'} and states(result['independent'])=={gid:'EXECUTED_PASS'}
    policy=deepcopy(args[5]);bad=deepcopy(review);bad['runtime']['backend'].pop('read_fence');policy['reviews']={gid:e.digest(bad)}
    with pytest.raises(e.InputRefusal,match='KERNEL_READ_FENCE_REQUIRED'):
        graph._graph_review(policy,e.digest(policy),contracts,contracts,{gid:bad},())


def test_strict_launcher_rejects_inherited_pipe(read_options):
    node=str(read_options['node']); info=fence.identity()
    a,b=os.pipe()
    try:
        with open(node,'rb') as executable:
            result=subprocess.run([sys.executable,'-I','-B','-c',Path(fence.__file__).read_text(),info['library'],
                    info['library_sha256'],'--strict-read-bootstrap',f'/proc/self/fd/{executable.fileno()}',node,'-e','throw Error("executed")'],
                    input=b'',capture_output=True,pass_fds=(a,executable.fileno()),env=vm.HOST_ENV,timeout=30)
        assert result.returncode!=0 and b'READ_FENCE_UNREVIEWED_DESCRIPTOR' in result.stderr
        assert b'executed' not in result.stderr
    finally: os.close(a);os.close(b)


def test_wasi_virtual_file_execution_under_kernel_read_fence(read_options,closed_module):
    material={'virtual/selector':b'source/data','source/data':b'payload'}
    opts={**read_options,'abi':vm.FILE_ABI}
    result=vm.execute(closed_module,material,**opts)
    assert result['qualification_passed'],result
    assert bytes.fromhex(result['result']['output']).startswith(b'payload')
    assert vm.verify_fresh(result,closed_module,material,**opts)==result


def test_strict_operational_session(scenario,read_runtime,tmp_path,monkeypatch):
    from devtool import qualification_graph_session as adapter
    from devtool.validation_sessions import load_session
    root,store,target,review,node=scenario
    review={**review,'runtime':read_runtime};gid=review['gate']
    contracts=[{'id':gid,'paths':review['paths'],'requires':[],'resources':[],'profile':'deterministic-guest'}]
    plan=graph.plan(root,target,target,contracts,contracts)
    policy={'schema':graph.GRAPH_REVIEW,'repository':review['repository'],'repository_id':review['repository_id'],
            'previous_gates':contracts,'gates':contracts,'reviews':{gid:e.digest(review)},'retired_gates':{},
            'integration_gates':[],'plan_sha256':plan['plan_sha256'],'resource_boundary':vm.READ_FENCE_POLICY}
    independent=q.private(tmp_path/'independent',create=True)
    request={'schema':adapter.SCHEMA,'base':target,'target':target,'store':str(store),'node':str(node),
             'plan':plan,'graph_review':policy,'graph_pin':e.digest(policy),'reviews':{gid:review},
             'external':{},'lanes':[],'fresh':False,'independent_store':str(independent)}
    path=tmp_path/'request.json';raw=q.canonical(request);path.write_bytes(raw);pin=guest.sha(raw)
    monkeypatch.setenv('DEVTOOL_XDG_DIR',str(tmp_path/'xdg'))
    command=[sys.executable,'-B','-c','import sys; from devtool.cli import main; sys.exit(main())',
             '--repo',str(root),'--yes','--no-clipboard','validate']
    env={**os.environ,'PYTHONPATH':str(Path(__file__).resolve().parents[1])}
    def cli(*args):
        return subprocess.run([*command,*args],env=env,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,timeout=120)
    result=cli('start','--qualification-graph-request',str(path),'--qualification-graph-sha256',pin)
    assert result.returncode==0,result.stdout
    scope=guest._scope(store,{**review,'gate':'$comparison'})
    history,_=guest._history(scope);assert len(history)==1
    assert history[0][1]['receipt']['closed_equivalence_verified']
    sid=history[0][0]['effective']['resume_id']
    assert load_session(root,sid).complete
    result=cli('resume','--session',sid)
    assert result.returncode==0,result.stdout
    assert len(guest._history(scope)[0])==1
    path.write_bytes(raw+b' ')
    assert cli('resume','--session',sid).returncode!=0


@pytest.mark.skipif(bool(os.environ.get('TERMUX_VERSION')),reason='Linux private-agent publication crash test')
@pytest.mark.parametrize('after',[False,True])
def test_strict_source_final_attempt_publication_sigkill(scenario,read_runtime,monkeypatch,after):
    from test_qre41_closed_python_recovery import test_closed_source_final_attempt_publication_sigkill as exercise
    root,store,target,review,node=scenario
    exercise((root,store,target,{**review,'runtime':read_runtime},node),after,vm.JAVASCRIPT_ABI,monkeypatch)
