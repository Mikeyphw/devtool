"""Real Node WebAssembly execution; no Docker or provider mocks."""
from __future__ import annotations

import copy
from pathlib import Path
import shutil
import subprocess

import pytest

from devtool import qualification_deterministic_runtime as d


def u(n):
    result = bytearray()
    while True:
        b, n = n & 127, n >> 7
        result.append(b | (128 if n else 0))
        if not n:
            return bytes(result)


def vec(*values):
    return u(len(values)) + b''.join(values)


def name(s):
    b = s.encode('ascii')
    return u(len(b)) + b


def section(n, body):
    return bytes([n]) + u(len(body)) + body


def module(code=b'\x41\x00\x0b', *, imports=(('devtool', 'fuel', 0),),
           memory=None, types=(b'\x60\x00\x00', b'\x60\x00\x01\x7f'),
           locals_=b'\x00', extra=b''):
    body = locals_ + code
    return (b'\x00asm\x01\x00\x00\x00' + section(1, vec(*types))
            + section(2, vec(*(name(m)+name(n)+b'\x00'+u(t) for m,n,t in imports)))
            + section(3, vec(b'\x01'))
            + (section(5, vec(memory)) if memory is not None else b'')
            + section(7, vec(name('qualify')+b'\x00'+u(len(imports))))
            + extra + section(10, vec(u(len(body))+body)))


@pytest.fixture(scope='module')
def options():
    path = shutil.which('node')
    if not path:
        pytest.skip('real Node WebAssembly engine not available')
    node = Path(path).resolve()
    return dict(node=node, expected_node_sha256=d._file_hash(node), seed=b'\x01'*32,
                epoch_ns=123456789, fuel=20000)


@pytest.fixture(scope='module')
def compiled(tmp_path_factory):
    clang = shutil.which('clang')
    if not clang or not shutil.which('wasm-ld'):
        pytest.skip('Wasm C toolchain unavailable')
    root = tmp_path_factory.mktemp('wasm-guest')
    source = root / 'guest.c'
    source.write_text(r'''
#define IMP(n) __attribute__((import_module("devtool"),import_name(n)))
IMP("fuel") void meter(void);
IMP("clock_ns") unsigned long long clock_ns(void);
IMP("entropy_u32") unsigned entropy(void);
IMP("input_count") int count(void);
IMP("input_len") int length(int);
IMP("input_byte") int read_byte(int,int);
IMP("name_byte") int read_name(int,int);
IMP("emit_byte") void emit(int);
int qualify(void) {
  meter();
  unsigned long long a=clock_ns(), b=clock_ns();
  if(b-a!=1000 || count()!=2) return 1;
  for(int i=0;i<8;i++) emit((a>>(8*i))&255);
  unsigned r=entropy();
  for(int i=0;i<4;i++) emit((r>>(8*i))&255);
  int slot=read_name(0,0)=='i'?0:1;
  unsigned char scratch[32];
  int n=length(slot);
  if(n>32) return 2;
  for(int i=0;i<n;i++) scratch[i]=read_byte(slot,i)^0x5a;
  for(int i=0;i<n;i++) emit(scratch[i]);
  return 0;
}
''')
    target = root / 'guest.wasm'
    p = subprocess.run([clang,'--target=wasm32','-nostdlib','-O1','-fno-builtin',
                        '-Wl,--no-entry','-Wl,--export=qualify','-Wl,--strip-all',
                        '-Wl,--initial-memory=131072','-Wl,--max-memory=131072',
                        str(source),'-o',str(target)],capture_output=True,text=True)
    assert p.returncode == 0, p.stderr
    return target.read_bytes()


def test_actual_compiled_c_reproducibility(compiled, options, monkeypatch):
    inputs = {'identity':b'virtual-host-7', 'source':b'payload'}
    before = d.execute(compiled, inputs, **options)
    monkeypatch.setenv('HOSTNAME','different-host')
    monkeypatch.setenv('TZ','Pacific/Honolulu')
    monkeypatch.setenv('NODE_OPTIONS','--not-a-valid-option')
    after = d.verify_fresh(before, compiled, dict(reversed(list(inputs.items()))), **options)
    assert after == before
    assert before['qualification_passed'] and not before['historical_reuse_authorized']
    result = before['result']
    assert result['clock_reads'] == 2 and result['entropy_reads'] == 1
    data = bytes.fromhex(result['output'])
    assert int.from_bytes(data[:8], 'little') == options['epoch_ns']
    assert data[12:] == bytes(c ^ 0x5a for c in inputs['identity'])


@pytest.mark.parametrize('field,value',[('seed',b'\x02'*32),('epoch_ns',123456790)])
def test_virtual_input_change(compiled,options,field,value):
    inputs={'identity':b'id','source':b'content'}
    original=d.execute(compiled,inputs,**options)
    changed=d.execute(compiled,inputs,**{**options,field:value})
    assert original['request_sha256']!=changed['request_sha256']
    assert original['result']['output']!=changed['result']['output']
    with pytest.raises(d.DeterministicRefusal,match='REPLAY_MISMATCH'):
        d.verify_fresh(original,compiled,inputs,**{**options,field:value})


def test_explicit_identity_and_generated_bytes_change(compiled,options):
    a=d.execute(compiled,{'identity':b'one','source':b'old'},**options)
    b=d.execute(compiled,{'identity':b'two','source':b'old'},**options)
    c=d.execute(compiled,{'identity':b'one','source':b'new'},**options)
    assert a['result']['output']!=b['result']['output']
    # Even a non-observed supplied file participates in request identity.
    assert a['result']['output']==c['result']['output']
    assert a['request_sha256']!=c['request_sha256']


def test_status_nonzero_is_not_qualification(options):
    result=d.execute(module(b'\x41\x07\x0b'),{},**options)
    assert result['result']['status']==7 and not result['qualification_passed']


@pytest.mark.parametrize('wasm,reason',[
    (module(imports=(('wasi_snapshot_preview1','clock_time_get',0),)), 'AMBIENT_IMPORT_REFUSED'),
    (module(imports=(('devtool','fuel',0),('env','random',0))), 'AMBIENT_IMPORT_REFUSED'),
    (module(b'\x41\x01\x40\x00\x0b',memory=b'\x01\x01\x01'), 'OPCODE_REFUSED_40'),
    (module(b'\x43\x00\x00\x00\x00\x1a\x41\x00\x0b'), 'OPCODE_REFUSED_43'),
    (module(memory=b'\x03\x01\x01'), 'FIXED_PRIVATE_MEMORY_REQUIRED'),
    (module(memory=b'\x01\x01\x02'), 'MEMORY_LIMIT'),
    (module(b'\x10\x01\x0b'), 'RECURSION_REFUSED'),
    (module(b'\x03\x40\x0c\x00\x0b\x41\x00\x0b'), 'FUEL_EXHAUSTED'),
    (module(b'\x00\x0b'), 'unreachable'),
    (module(imports=(('devtool','clock_ns',0),)), 'IMPORT_SIGNATURE'),
    (module(imports=()), 'METER_IMPORT_REQUIRED'),
    (b'\x00asm\x01\x00\x00\x00'+b'\x01\x80', 'INVALID_WASM'),
])
def test_unsupported_and_unbounded_guest_refused(wasm,reason,options):
    with pytest.raises(d.DeterministicRefusal,match=reason):
        d.execute(wasm,{},**{**options,'fuel':100})


def test_metered_loop_budget_is_deterministic(options):
    # local0=4; repeatedly decrement local0, branch until zero.
    code=bytes.fromhex('410421000340200041016b22000d000b41000b')
    wasm=module(code,locals_=bytes.fromhex('01017f'))
    r=d.execute(wasm,{},**options)
    assert r['result']['fuel_used']>4
    with pytest.raises(d.DeterministicRefusal,match='FUEL_EXHAUSTED'):
        d.execute(wasm,{},**{**options,'fuel':r['result']['fuel_used']-1})
    assert d.execute(wasm,{},**{**options,'fuel':r['result']['fuel_used']})['qualification_passed']


def test_mutable_receipt_cannot_authenticate_itself(options):
    wasm=module()
    r=d.execute(wasm,{},**options)
    forged=copy.deepcopy(r)
    forged['result']['output']='61'
    with pytest.raises(d.DeterministicRefusal,match='RECEIPT_DIGEST'):
        d.verify_fresh(forged,wasm,{},**options)
    forged['receipt_sha256']=d._sha(d._canonical({k:v for k,v in forged.items() if k!='receipt_sha256'}))
    with pytest.raises(d.DeterministicRefusal,match='REPLAY_MISMATCH'):
        d.verify_fresh(forged,wasm,{},**options)


def test_node_identity_pin(options):
    with pytest.raises(d.DeterministicRefusal,match='NODE_PIN_MISMATCH'):
        d.execute(module(),{},**{**options,'expected_node_sha256':'0'*64})


def test_input_limit_and_invalid_seed(options):
    with pytest.raises(d.DeterministicRefusal,match='INPUT_LIMIT'):
        d.execute(module(),{'big':b'x'*(d.MAX_INPUT+1)},**options)
    with pytest.raises(d.DeterministicRefusal,match='SEED_LENGTH'):
        d.execute(module(),{},**{**options,'seed':b''})


def test_meter_follows_selected_control_flow(options):
    # if (1) { nop } else { nop; nop }; return 0.
    wasm=module(bytes.fromhex('41010440010501010b41000b'))
    r=d.execute(wasm,{},**options)
    assert r['result']['fuel_used']==4
    with pytest.raises(d.DeterministicRefusal,match='FUEL_EXHAUSTED'):
        d.execute(wasm,{},**{**options,'fuel':3})


def test_output_is_bounded(options):
    types=(b'\x60\x00\x00',b'\x60\x00\x01\x7f',b'\x60\x01\x7f\x00')
    imports=(('devtool','fuel',0),('devtool','emit_byte',2))
    # emit 65 in an infinite loop: output bound triggers before the fuel limit.
    wasm=module(bytes.fromhex('034041c10010010c000b41000b'),types=types,imports=imports)
    with pytest.raises(d.DeterministicRefusal,match='OUTPUT_LIMIT'):
        d.execute(wasm,{},**{**options,'fuel':1_000_000})


def test_guest_cannot_read_undeclared_input(options):
    types=(b'\x60\x00\x00',b'\x60\x00\x01\x7f',b'\x60\x02\x7f\x7f\x01\x7f')
    imports=(('devtool','fuel',0),('devtool','input_byte',2))
    wasm=module(bytes.fromhex('4100410010010b'),types=types,imports=imports)
    with pytest.raises(d.DeterministicRefusal,match='SLOT_RANGE'):
        d.execute(wasm,{},**options)
    with pytest.raises(d.DeterministicRefusal,match='BYTE_RANGE'):
        d.execute(wasm,{'empty':b''},**options)


def test_integer_trap_cannot_produce_success_receipt(options):
    with pytest.raises(d.DeterministicRefusal,match='divide by zero'):
        d.execute(module(bytes.fromhex('410141006d0b')),{},**options)


def test_host_timeout_refuses_without_success(options):
    with pytest.raises(d.DeterministicRefusal,match='HOST_TIMEOUT_NO_EVIDENCE'):
        d.execute(module(),{},**options,timeout=0.000001)


def test_source_projection_across_real_git_trees(compiled, options, tmp_path):
    git=shutil.which('git')
    if git is None:
        pytest.skip('Git not available')
    def g(*args):
        return subprocess.check_output([git,'-C',str(tmp_path),*args],stderr=subprocess.PIPE)
    g('init','-q');g('config','user.name','Fixture');g('config','user.email','fixture@example.invalid')
    (tmp_path/'identity').write_bytes(b'id');(tmp_path/'source').write_bytes(b'input');(tmp_path/'unmounted').write_bytes(b'one')
    g('add','.');g('commit','-qm','one');tree_a=g('rev-parse','HEAD^{tree}').strip()
    def projection():
        return {name:g('show',f'HEAD:{name}') for name in ('identity','source')}
    receipt=d.execute(compiled,projection(),**options)
    (tmp_path/'unmounted').write_bytes(b'two');g('commit','-qam','two')
    assert g('rev-parse','HEAD^{tree}').strip()!=tree_a
    # Real fresh comparison, deliberately not historical reuse authorization.
    assert d.verify_fresh(receipt,compiled,projection(),**options)==receipt
    (tmp_path/'source').write_bytes(b'changed');g('commit','-qam','three')
    with pytest.raises(d.DeterministicRefusal,match='REPLAY_MISMATCH'):
        d.verify_fresh(receipt,compiled,projection(),**options)
