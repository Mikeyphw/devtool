"""Real compiled closed-file ABI and runtime equivalence, not native reuse."""
import shutil
import subprocess

import pytest

from devtool import qualification_deterministic_runtime as vm
from devtool import qualification_effective_inputs as e
from devtool import qualification_guest_gate as guest
from devtool import qualification_selective_invalidation as graph
from test_qre41_guest_gate import runtime, scenario, commit, states  # noqa: F401
from test_qre41_deterministic_runtime import options  # noqa: F401
from test_qre20_local_source_qualification import worker  # noqa: F401


@pytest.fixture(scope='module')
def closed_module(tmp_path_factory):
    clang = shutil.which('clang')
    if not clang or not shutil.which('wasm-ld'):
        pytest.skip('real Wasm C compiler unavailable')
    root = tmp_path_factory.mktemp('closed-file-guest')
    source = root/'qualify.c'
    source.write_text(r'''
#define W(n) __attribute__((import_module("wasi_snapshot_preview1"),import_name(n)))
#define D(n) __attribute__((import_module("devtool"),import_name(n)))
typedef unsigned int u32;
typedef unsigned long long u64;
struct iov { void *base; u32 length; };
D("fuel") void fuel(void);
W("path_open") int open_file(int,int,const char*,u32,int,u64,u64,int,int*);
W("fd_read") int read_file(int,struct iov*,int,u32*);
W("fd_write") int write_file(int,struct iov*,int,u32*);
W("fd_close") int close_file(int);
W("fd_seek") int seek_file(int,long long,int,u64*);
W("fd_tell") int tell_file(int,u64*);
W("clock_time_get") int clock_get(int,u64,u64*);
W("random_get") int entropy(void*,u32);
W("environ_sizes_get") int env_size(u32*,u32*);
W("args_sizes_get") int arg_size(u32*,u32*);
int qualify(void) {
  fuel(); int fd; char path[128], data[4096]; u32 n,m; u64 pos,now;
  if(env_size(&n,&m)||n||m||arg_size(&n,&m)||n||m) return 1;
  if(open_file(3,0,"virtual/selector",16,0,2,0,0,&fd))return 2;
  struct iov i={path,128};
  if(read_file(fd,&i,1,&n)||close_file(fd)||!n)return 3;
  if(open_file(3,0,"/etc/passwd",11,0,2,0,0,&fd)!=76)return 4;
  if(open_file(3,0,"../secret",9,0,2,0,0,&fd)!=76)return 5;
  if(open_file(3,0,"virtual/missing",15,0,2,0,0,&fd)!=44)return 6;
  if(open_file(3,0,path,n,0,64,0,0,&fd)!=76)return 7;
  if(open_file(3,0,path,n,0,2|4|32,0,0,&fd))return 8;
  if(seek_file(fd,0,2,&pos)||pos>4096||tell_file(fd,&now)||now!=pos||seek_file(fd,0,0,&pos))return 9;
  i.base=data;i.length=4096;
  if(read_file(fd,&i,1,&n)||write_file(fd,&i,1,&m)!=76||close_file(fd))return 10;
  i.length=n;
  if(write_file(1,&i,1,&m)||m!=n)return 11;
  if(clock_get(0,0,&now))return 12;
  i.base=&now;i.length=8;if(write_file(1,&i,1,&m))return 13;
  if(entropy(data,32))return 14;
  i.base=data;i.length=32;if(write_file(1,&i,1,&m))return 15;
  return 0;
}
''')
    out = root/'qualify.wasm'
    p = subprocess.run([clang, '--target=wasm32', '-nostdlib', '-O1', '-fno-builtin',
                        '-Wl,--no-entry', '-Wl,--export=qualify', '-Wl,--strip-all',
                        '-Wl,--initial-memory=131072', '-Wl,--max-memory=131072',
                        str(source), '-o', str(out)], capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    return out.read_bytes()


def test_dynamic_virtual_file_and_ambient_independence(closed_module, options, monkeypatch, tmp_path):
    opts = {**options, 'abi': vm.FILE_ABI}
    files = {'virtual/selector': b'source/data', 'source/data': b'payload'}
    first = vm.execute(closed_module, files, **opts)
    assert first['qualification_passed'], first
    assert bytes.fromhex(first['result']['output']).startswith(b'payload'+options['epoch_ns'].to_bytes(8,'little'))
    (tmp_path/'source').mkdir(); (tmp_path/'source/data').write_bytes(b'ambient')
    monkeypatch.chdir(tmp_path); monkeypatch.setenv('NODE_OPTIONS', '--invalid'); monkeypatch.setenv('SECRET', 'ambient')
    assert vm.verify_fresh(first, closed_module, dict(reversed(list(files.items()))), **opts) == first
    changed = vm.execute(closed_module, {**files, 'source/data': b'changed'}, **opts)
    assert changed['qualification_passed'] and changed['request_sha256'] != first['request_sha256']
    assert bytes.fromhex(changed['result']['output']).startswith(b'changed')
    missing = vm.execute(closed_module, {'virtual/selector': b'source/data'}, **opts)
    assert not missing['qualification_passed'] and missing['result']['status'] == 8
    with pytest.raises(vm.DeterministicRefusal, match='AMBIENT_IMPORT_REFUSED'):
        vm.execute(closed_module, files, **options)
    with pytest.raises(vm.DeterministicRefusal, match='VIRTUAL_FILE_PATH'):
        vm.execute(closed_module, {'../outside': b'no'}, **opts)
    with pytest.raises(vm.DeterministicRefusal, match='VIRTUAL_FILE_NAMESPACE_CONFLICT'):
        vm.execute(closed_module, {'source': b'a', 'source/file': b'b'}, **opts)


def test_closed_abi_graph_retain_and_dynamic_invalidation(scenario, closed_module):
    root, store, _, policy, node = scenario
    (root/'guest.wasm').write_bytes(closed_module)
    policy = {**policy, 'abi': vm.FILE_ABI, 'virtual': {'selector': b'source/inputs/data'.hex()}, 'fuel': 20000}
    base = commit(root, 'closed file adapter')
    gates = [{'id':policy['gate'], 'paths':policy['paths'], 'profile':'deterministic-guest', 'requires':[], 'resources':[]}]
    def execute(target, fresh=False, resume_id=None):
        plan = graph.plan(root, base, target, gates, gates)
        review = {'schema':graph.GRAPH_REVIEW,'repository':policy['repository'], 'repository_id':policy['repository_id'],
                  'previous_gates':gates,'gates':gates,'reviews':{policy['gate']:e.digest(policy)},'retired_gates':{},
                  'integration_gates':[],'plan_sha256':plan['plan_sha256']}
        return graph.execute_local_graph(root, store, plan, base, target, gates, gates, review, e.digest(review),
                                         {policy['gate']:policy}, node=node, fresh=fresh, resume_id=resume_id)
    first = execute(base)
    assert first['local_coverage_complete'], first
    (root/'notes').write_text('unrelated'); second_commit = commit(root, 'unrelated')
    retained = execute(second_commit, resume_id='closed-file-session')
    assert states(retained)=={policy['gate']:'RETAINED_PASS'}
    assert execute(second_commit, resume_id='closed-file-session') == retained
    independent = execute(second_commit, fresh=True)
    assert independent['gates'][0]['result']['receipt'] == first['gates'][0]['result']['receipt']
    (root/'inputs/data').write_text('changed dependency'); changed = commit(root, 'runtime dependency')
    final = execute(changed)
    assert states(final)=={policy['gate']:'EXECUTED_PASS'}
    assert final['gates'][0]['direct_evidence']['output'] != first['gates'][0]['direct_evidence']['output']
    scope = guest._scope(store, policy)
    history,_ = guest._history(scope)
    boundary=history[-1][0]['effective']['runtime_boundary']
    assert boundary['boundary']=='closed-virtual-inputs' and boundary['abi']==vm.FILE_ABI
    assert boundary['material']['source/inputs/data']==guest.sha(b'changed dependency')


def test_native_boundary_never_claims_equivalence():
    for adapter in ('pytest-campaign','oci'):
        boundary=e.runtime_boundary(adapter, material={'input':'a'*64})
        assert boundary['boundary']=='fresh-only'
        assert boundary['ambient']['clock']==boundary['ambient']['entropy']=='unproven'
        with pytest.raises(e.InputRefusal, match='RUNTIME_ADAPTER_UNSUPPORTED'):
            e.runtime_boundary(adapter, material={}, abi=vm.FILE_ABI)


def test_retained_runtime_reobserved_before_publication(scenario, monkeypatch):
    from test_qre41_guest_gate import run
    first = run(scenario)
    assert first['qualification_passed']
    measure = vm.measure_backend
    calls = []
    def changed(**kwargs):
        value = measure(**kwargs)
        calls.append(value)
        if len(calls) == 2:
            return {**value, 'backend': {**value['backend'], 'guard_sha256': '0'*64}}
        return value
    with monkeypatch.context() as patch:
        patch.setattr(vm, 'measure_backend', changed)
        result = run(scenario)
        assert result['state'] == 'REFUSED' and result['reason'] == 'RUNTIME_CHANGED'
    assert len(calls) == 2
    assert run(scenario)['state'] == 'EXECUTED_PASS'


def test_closed_abi_memory_and_import_bounds(options):
    from test_qre41_deterministic_runtime import name, section, vec, u
    def wasm(import_name, code):
        body = b'\x00' + code
        return (b'\x00asm\x01\x00\x00\x00' +
                section(1, vec(b'\x60\x00\x00', b'\x60\x00\x01\x7f', b'\x60\x02\x7f\x7f\x01\x7f')) +
                section(2, vec(name('devtool') + name('fuel') + b'\x00\x00',
                               name('wasi_snapshot_preview1') + name(import_name) + b'\x00\x02')) +
                section(3, vec(b'\x01')) + section(5, vec(b'\x01\x01\x01')) +
                section(7, vec(name('qualify') + b'\x00\x02', name('memory') + b'\x02\x00')) +
                section(10, vec(u(len(body)) + body)))
    opts = {**options, 'abi': vm.FILE_ABI}
    # i32.const -1, i32.const 32, call random_get, end.
    with pytest.raises(vm.DeterministicRefusal, match='WASI_MEMORY_RANGE'):
        vm.execute(wasm('random_get', bytes.fromhex('417f412010010b')), {}, **opts)
    with pytest.raises(vm.DeterministicRefusal, match='AMBIENT_IMPORT_REFUSED'):
        vm.execute(wasm('sock_accept', bytes.fromhex('4100410010010b')), {}, **opts)


def test_mixed_campaign_generated_file_abi(tmp_path, worker, runtime, options, closed_module):
    from test_qre41_mixed_graph import make_mixed
    run, root, store, _, policies, _ = make_mixed(tmp_path, worker, runtime, options,
        consumer_module=closed_module, consumer_abi=vm.FILE_ABI)
    first = run(resume_id='closed-native')
    assert first['local_coverage_complete'], first
    native_output = bytes.fromhex(first['gates'][1]['direct_evidence']['output'])
    guest_output = bytes.fromhex(first['gates'][2]['direct_evidence']['output'])
    assert guest_output[:-40] == native_output
    assert run(resume_id='closed-native') == first
    second = run()
    assert states(second) == {'a':'RETAINED_PASS','b':'EXECUTED_PASS','c':'EXECUTED_PASS'}
    native_history, _ = guest._history(guest._scope(store, policies['b']))
    assert native_history[-1][0]['effective']['runtime_boundary']['boundary'] == 'fresh-only'
    consumer_history, _ = guest._history(guest._scope(store, policies['c']))
    assert consumer_history[-1][0]['effective']['runtime_boundary']['material']['prerequisite/b/output'] == guest.sha(
        bytes.fromhex(second['gates'][1]['direct_evidence']['output']))
