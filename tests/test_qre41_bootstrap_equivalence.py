"""Closed compiler bootstrap, independent combined-tree replay and IPC fence.

The compiler fixture is a small source language, not bootstrap equivalence for
Clang, CPython, Node or an arbitrary native compiler.
"""
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
import os
import signal
import json

import pytest

from devtool import qualification_deterministic_runtime as vm
from devtool import qualification_effective_inputs as e
from devtool import qualification_guest_gate as guest
from devtool import qualification_resource_fence as fence
from devtool import qualification_selective_invalidation as graph
from devtool import local_source_qualification as q
from test_qre41_guest_gate import scenario, runtime, options, module, git, commit, states  # noqa: F401


@pytest.fixture(scope='module')
def fenced_runtime(options):
    try:
        fence.identity()
    except OSError as exc:
        pytest.skip(str(exc))
    return vm.measure_backend(node=options['node'], expected_node_sha256=options['expected_node_sha256'],
                              resource_fence=True)


def test_kernel_fence_blocks_actual_named_resources(tmp_path, fenced_runtime):
    resource = tmp_path/'shared-cache'; resource.write_bytes(b'owner'); initial = set(tmp_path.iterdir())
    # Trusted syscall probe uses exactly the helper preceding the guest.
    probe = '''import ctypes, errno, fcntl, os, socket, sys
path = sys.argv[1]
def denied(fn):
    try: fn()
    except OSError as exc: assert exc.errno == errno.EPERM, exc
    else: raise AssertionError('shared capability admitted')
assert open(path, 'rb').read() == b'owner'
for flags in (os.O_WRONLY, os.O_RDWR, os.O_RDONLY|os.O_TRUNC, os.O_CREAT|os.O_WRONLY):
    denied(lambda: os.open(path, flags, 0o600))
denied(lambda: os.mkdir(path+'-dir'))
denied(lambda: os.unlink(path))
denied(lambda: os.rename(path, path+'-moved'))
denied(lambda: os.chmod(path, 0o777))
denied(lambda: os.symlink(path, path+'-link'))
denied(lambda: os.open('/dev/shm/devtool-fence-probe', os.O_CREAT|os.O_RDWR, 0o600))
denied(lambda: socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
denied(lambda: socket.socket(socket.AF_INET, socket.SOCK_STREAM))
denied(socket.socketpair)
fd = os.open(path, os.O_RDONLY)
try:
    denied(lambda: fcntl.flock(fd, fcntl.LOCK_EX|fcntl.LOCK_NB))
    denied(lambda: fcntl.lockf(fd, fcntl.LOCK_SH|fcntl.LOCK_NB))
finally: os.close(fd)
libc = ctypes.CDLL(None, use_errno=True)
assert libc.shmget(0, 4096, 0o1600) == -1 and ctypes.get_errno() == errno.EPERM
assert libc.semget(0, 1, 0o1600) == -1 and ctypes.get_errno() == errno.EPERM
assert libc.msgget(0, 0o1600) == -1 and ctypes.get_errno() == errno.EPERM
if hasattr(os, 'memfd_create'): denied(lambda: os.memfd_create('undeclared'))
print('kernel fence active')
'''
    info = fenced_runtime['backend']['resource_fence']; source = Path(fence.__file__).read_text()
    run = subprocess.run([sys.executable, '-I', '-B', '-c', source, info['library'], info['library_sha256'],
                          sys.executable, sys.executable, '-I', '-B', '-c', probe, str(resource)],
                         env=vm.HOST_ENV, capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    assert run.stdout.strip() == 'kernel fence active'
    assert resource.read_bytes() == b'owner' and set(tmp_path.iterdir()) == initial


def test_fenced_virtual_resources_are_per_execution(options, fenced_runtime, tmp_path, monkeypatch):
    source = b'const d = require("devtool"); exports.qualify = function(){ d.emit(d.readText("virtual/shared")); return 0; };'
    (tmp_path/'shared').write_text('ambient host file'); monkeypatch.chdir(tmp_path)
    opts = {**options, 'resource_fence':True, 'abi':vm.JAVASCRIPT_ABI}
    def execute(value):
        return vm.execute(source, {'virtual/shared':value}, **opts)
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(execute, (b'first store', b'second store')))
    assert [bytes.fromhex(r['result']['output']) for r in results] == [b'first store', b'second store']
    assert all(r['backend'] == fenced_runtime['backend'] for r in results)
    with pytest.raises(vm.DeterministicRefusal, match='JS_FILE_UNDECLARED'):
        vm.execute(source, {}, **opts)
    with pytest.raises(vm.DeterministicRefusal, match='JS_IMPORT_UNDECLARED'):
        vm.execute(b'const fs = require("fs"); exports.qualify = function(){return 0;};', {}, **opts)
    assert vm.verify_fresh(results[0], source, {'virtual/shared':b'first store'}, **opts) == results[0]
    assert (tmp_path/'shared').read_text() == 'ambient host file'


def executable(value):
    # i32.const value; call emit_byte; i32.const 0; end. Actual Wasm.
    return module(bytes([0x41, value, 0x10, 1, 0x41, 0, 0x0b]),
                  imports=(('devtool','fuel',0),('devtool','emit_byte',2)),
                  types=(b'\x60\x00\x00', b'\x60\x00\x01\x7f', b'\x60\x01\x7f\x00'))


@pytest.fixture
def bootstrap(scenario, fenced_runtime):
    root, store, _, template, node = scenario
    template = {**template, 'runtime':fenced_runtime, 'fuel':20000}
    binary = executable(0); split = len(binary)-6
    assert binary[split] == 0 and executable(9) == binary[:split] + b'\x09' + binary[split+1:]
    prefix, suffix = binary[:split], binary[split+1:]
    # Translate reviewed compiler specification into a source compiler, which
    # itself compiles actual program source into executable bytes.
    js_prefix = 'const d=require("devtool"); exports.qualify=function(){ const offset='
    js_suffix = ('; d.assert(Number(d.readText("source/compiler.spec"))===offset); '
                 'const result=Number(d.readText("source/program"))+offset; '
                 'd.assert(result>=0 && result<=63); for(const b of '+str(list(prefix))+
                 ') d.emitByte(b); d.emitByte(result); for(const b of '+str(list(suffix))+
                 ') d.emitByte(b); return 0; };')
    translator = ('from devtool import read_text, emit\ndef qualify():\n'
                  '    offset = int(read_text("source/compiler.spec"))\n'
                  '    assert offset >= 0 and offset <= 9\n'
                  f'    emit({js_prefix!r} + str(offset) + {js_suffix!r})\n    return 0\n')
    reference = ('from devtool import read_text, emit, emit_byte\ndef qualify():\n'
                 '    number = int(read_text("source/program")) + int(read_text("source/compiler.spec"))\n'
                 '    assert number >= 0 and number <= 63\n'
                 f'    emit({prefix!r})\n    emit_byte(number)\n    emit({suffix!r})\n    return 0\n')
    (root/'bootstrap.py').write_text(translator); (root/'reference.py').write_text(reference)
    (root/'compiler.spec').write_text('2'); (root/'program').write_text('3')
    base = commit(root, 'reviewed compiler source and reference implementation')
    contracts = [{'id':gid,'paths':paths,'requires':deps,'resources':[], 'profile':'deterministic-guest'}
                 for gid, paths, deps in [('bootstrap',['compiler.spec'],[]),
                      ('build',['compiler.spec','program'],['bootstrap']),
                      ('reference',['compiler.spec','program'],[]),
                      ('check',['inputs'],['build','reference'])]]
    specs = {'bootstrap':('bootstrap.py',vm.PYTHON_ABI),
             'build':({'prerequisite':'bootstrap'},vm.JAVASCRIPT_ABI),
             'reference':('reference.py',vm.PYTHON_ABI),
             'check':({'prerequisite':'build','reproduced_by':'reference'},vm.DEFAULT_ABI)}
    reviews = {g['id']:{**template,'gate':g['id'],'paths':g['paths'],'requires':g['requires'],
                        'module':specs[g['id']][0],'abi':specs[g['id']][1]} for g in contracts}
    def request(target=base, *, lanes=(), policies=None):
        policies = reviews if policies is None else policies
        plan = graph.plan(root,base,target,contracts,contracts,lanes=lanes)
        policy = {'schema':graph.GRAPH_REVIEW,'repository':template['repository'],'repository_id':template['repository_id'],
                  'previous_gates':contracts,'gates':contracts,'reviews':{k:e.digest(v) for k,v in policies.items()},
                  'retired_gates':{},'integration_gates':['check'] if lanes else [],'plan_sha256':plan['plan_sha256'],
                  'resource_boundary':fence.POLICY}
        return (plan,base,target,contracts,contracts,policy,e.digest(policy),policies)
    return root, store, base, node, reviews, request


def test_bootstrap_actual_compiler_and_combined_source_independent_audit(bootstrap, tmp_path):
    root, store, base, node, reviews, request = bootstrap
    first = graph.execute_local_graph(root,store,*request(),node=node)
    assert first['local_coverage_complete'],first
    rows = {r['id']:r for r in first['gates']}
    assert bytes.fromhex(rows['build']['direct_evidence']['output']) == executable(5)
    assert rows['build']['direct_evidence']['output'] == rows['reference']['direct_evidence']['output']
    assert rows['check']['direct_evidence']['output'] == '05'
    derivation=first['bootstrap_derivations'][0]
    assert derivation['artifact_sha256']==guest.sha(executable(5))
    assert [x['gate'] for x in derivation['primary']]==['bootstrap','build']
    assert [x['gate'] for x in derivation['reference']]==['reference']
    assert derivation['primary'][-1]['source_projection_sha256']==derivation['reference'][-1]['source_projection_sha256']
    history,_ = guest._history(guest._scope(store,reviews['check']))
    derived = history[-1][0]['effective']['module']
    assert derived['reproduction']['producer'] == 'reference'
    assert derived['reproduction']['sha256'] == guest.sha(executable(5))
    assert derived['reproduction']['receipt_sha256'] == rows['reference']['direct_evidence']['receipt_sha256']
    git(root,'checkout','-qb','left'); (root/'program').write_text('6'); left=commit(root,'new program')
    git(root,'checkout','-qb','right',base); (root/'notes').write_text('other lane'); right=commit(root,'unrelated lane')
    git(root,'merge','--no-ff','-qm','combined',left); target=git(root,'rev-parse','HEAD')
    lanes=[{'id':'left','base':base,'head':left,'resources':[]},{'id':'right','base':base,'head':right,'resources':[]}]
    independent=q.private(tmp_path/'fresh',create=True)
    args=request(target,lanes=lanes)
    compared=graph.compare_local_graph(root,store,independent,*args,node=node,lanes=lanes,resume_id='combined')
    assert compared['local_coverage_complete'] and compared['closed_equivalence_verified'],compared
    assert states(compared['optimized']) == {'bootstrap':'RETAINED_PASS','build':'EXECUTED_PASS',
                                             'reference':'EXECUTED_PASS','check':'EXECUTED_PASS'}
    assert states(compared['independent']) == dict.fromkeys(reviews,'EXECUTED_PASS')
    assert all(r['state']=='MATCH' for r in compared['comparison'])
    assert compared['optimized']['source'] == target and compared['independent']['source_tree'] == git(root,'rev-parse','HEAD^{tree}')
    result = next(r for r in compared['independent']['gates'] if r['id']=='check')
    assert result['direct_evidence']['output']=='08'
    assert graph.compare_local_graph(root,store,independent,*args,node=node,lanes=lanes,resume_id='combined') == compared
    with pytest.raises(e.InputRefusal,match='INDEPENDENT_COMPARISON_STORE_OVERLAP'):
        graph.compare_local_graph(root,store,store,*args,node=node,lanes=lanes)
    (root/'reference.py').write_text((root/'reference.py').read_text().replace('emit_byte(number)','emit_byte(number + 1)'))
    mismatch=commit(root,'divergent reference compiler')
    report=graph.execute_local_graph(root,store,*request(mismatch),node=node)
    assert not report['local_coverage_complete']
    row=next(r for r in report['gates'] if r['id']=='check')
    assert row['result']['state']=='REFUSED' and row['result']['reason']=='BOOTSTRAP_BINARY_MISMATCH'


def test_bootstrap_rejects_overlapping_lineage_and_unfenced_policy(bootstrap):
    _,_,_,_,reviews,request=bootstrap
    plan,base,target,previous,gates,policy,pin,policies=request()
    bad=deepcopy(policies); bad['build']['module']='bootstrap.py'
    policy['reviews']={k:e.digest(v) for k,v in bad.items()}
    with pytest.raises(e.InputRefusal,match='BOOTSTRAP_COMPILER_DERIVATION_REQUIRED'):
        graph._graph_review(policy,e.digest(policy),previous,gates,bad,())
    bad=deepcopy(reviews); bad['reference']['runtime']['backend'].pop('resource_fence')
    policy['reviews']={k:e.digest(v) for k,v in bad.items()}
    with pytest.raises(e.InputRefusal,match='KERNEL_RESOURCE_FENCE_REQUIRED'):
        graph._graph_review(policy,e.digest(policy),previous,gates,bad,())
    bad=deepcopy(reviews); previous=deepcopy(previous); gates=deepcopy(gates)
    for g in gates:
        if g['id']=='reference': g['requires']=['bootstrap']
    bad['reference']['requires']=['bootstrap']; policy['gates']=gates
    policy['reviews']={k:e.digest(v) for k,v in bad.items()}
    with pytest.raises(e.InputRefusal,match='BOOTSTRAP_COMPILER_LINEAGE_NOT_INDEPENDENT'):
        graph._graph_review(policy,e.digest(policy),previous,gates,bad,())


def test_independent_runtime_divergence_revokes_both_origins_after_sigkill(scenario,tmp_path,monkeypatch):
    root,store,base,review,node=scenario
    gid=review['gate']; contracts=[{'id':gid,'paths':review['paths'],'requires':[], 'resources':[], 'profile':'deterministic-guest'}]
    plan=graph.plan(root,base,base,contracts,contracts)
    policy={'schema':graph.GRAPH_REVIEW,'repository':review['repository'],'repository_id':review['repository_id'],
            'previous_gates':contracts,'gates':contracts,'reviews':{gid:e.digest(review)},'retired_gates':{},
            'integration_gates':[],'plan_sha256':plan['plan_sha256']}
    args=(plan,base,base,contracts,contracts,policy,e.digest(policy),{gid:review})
    first=graph.execute_local_graph(root,store,*args,node=node)
    origin=first['gates'][0]['direct_evidence']['origin_sha256']
    independent=q.private(tmp_path/'fresh',create=True)
    # The child injects a valid but discrepant receipt after real independent
    # execution. Kill it *after* the first durable revocation. On recovery,
    # the unmodified controller must complete the second revocation without
    # re-running or re-crediting either original graph.
    script = """import json,os,signal,sys
from pathlib import Path
from devtool import qualification_selective_invalidation as graph, qualification_guest_gate as guest, qualification_deterministic_runtime as vm
root,store,independent,node,args=json.loads(sys.argv[1])
execute=graph.execute_local_graph; actual=vm.execute; revoke=guest._revoke_locked
def altered(*a,**kw):
    receipt=actual(*a,**kw)
    if a[0]!=vm.PROBE_MODULE:
        body={k:v for k,v in receipt.items() if k!='receipt_sha256'}
        body['result']={**body['result'],'output':'ff'}
        receipt={**body,'receipt_sha256':guest.sha(vm._canonical(body))}
    return receipt
def observe(root_,store_,*a,**kw):
    if Path(store_)==Path(independent):
        vm.execute=altered
        try: return execute(root_,store_,*a,**kw)
        finally: vm.execute=actual
    return execute(root_,store_,*a,**kw)
def crash(*a,**kw):
    revoke(*a,**kw); os.kill(os.getpid(),signal.SIGKILL)
graph.execute_local_graph=observe; guest._revoke_locked=crash
graph.compare_local_graph(root,store,independent,*args,node=node,resume_id='crash-audit')
"""
    env={**os.environ,'PYTHONPATH':str(Path(__file__).resolve().parents[1])}
    result=subprocess.run([sys.executable,'-B','-c',script,json.dumps([str(root),str(store),str(independent),str(node),args])],
                          env=env,capture_output=True,text=True,timeout=120)
    assert result.returncode == -signal.SIGKILL, result.stderr
    scope=guest._scope(store,{**review,'gate':'$comparison'})
    history,_=guest._history(scope)
    assert len(history)==1 and history[0][1] is None
    mismatch=q.load(scope/'attempt-000001'/'mismatch.json')
    assert mismatch['revoked_optimized_origins']==[{'gate':gid,'origin_sha256':origin}]
    assert (guest._scope(store,review)/('revoked-'+origin+'.json')).is_file()
    independent_origin=mismatch['revoked_independent_origins'][0]['origin_sha256']
    assert not (guest._scope(independent,review)/('revoked-'+independent_origin+'.json')).exists()
    original=graph.execute_local_graph
    with monkeypatch.context() as patch:
        def prohibited(*a,**kw): raise AssertionError('interrupted comparison re-executed a graph')
        patch.setattr(graph,'execute_local_graph',prohibited)
        report=graph.compare_local_graph(root,store,independent,*args,node=node,resume_id='crash-audit')
        assert report==mismatch
        assert graph.compare_local_graph(root,store,independent,*args,node=node,resume_id='crash-audit')==report
    assert not report['local_coverage_complete'] and not report['closed_equivalence_verified']
    assert report['comparison'][0]['state']=='MISMATCH'
    assert (guest._scope(independent,review)/('revoked-'+independent_origin+'.json')).is_file()
    assert guest._history(scope)[0][-1][1]['receipt']==report
    assert states(original(root,store,*args,node=node))=={gid:'EXECUTED_PASS'}
    assert states(original(root,independent,*args,node=node))=={gid:'EXECUTED_PASS'}
