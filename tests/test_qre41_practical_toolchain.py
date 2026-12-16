"""Practical artifact comparison and optional signed native reviews."""
from copy import deepcopy
import hashlib
import shutil
import pytest
from devtool import qualification_toolchain_attestation as trust
from devtool import qualification_native_build as build
from devtool import qualification_native_gate as native
from devtool import qualification_guest_gate as guest
from devtool import qualification_graph_session as session
from devtool import local_source_qualification as q
from devtool import qualification_artifact_tree as artifacts
from devtool import qualification_selective_invalidation as graph
from devtool import qualification_effective_inputs as e
from test_qre41_native_build_isolation import native_runtime, compiler, scenario, toolchain, initialize, commit, make, states
from test_qre41_native_build_extended import linking_chain
from test_qre41_guest_gate import runtime, options


def key():
    pytest.importorskip('cryptography')
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    return Ed25519PrivateKey.generate()


def sign(review, name, private, compiler_name):
    review['attestation']={'authority':name,'public_key':private.public_key().public_bytes_raw().hex(),
        'signature':'00'*64,'compiler':compiler_name,'source_sha256':'01'*32,'recipe_sha256':'02'*32}
    review['attestation']['signature']=private.sign(e.canonical(trust.statement(review,1))).hex()


@pytest.mark.parametrize('divergent,interrupted,branching',[(False,False,False),(True,False,False),(False,True,False),(False,False,True),(True,False,True)])
def test_direct_reproduced_native_elf(scenario,native_runtime,linking_chain,tmp_path,divergent,interrupted,branching):
    clang,lld=shutil.which('clang'),shutil.which('ld.lld')
    if not clang or not lld: pytest.skip('Clang/LLD not available')
    root,store,_,template,node=initialize(scenario)
    import io,struct,tarfile
    def elf(value):
        code=b'\xb8\x3c\x00\x00\x00\xbf'+bytes([value])+b'\x00\x00\x00\x0f\x05'
        if branching:
            # argc > 1: exec the next reviewed artifact; otherwise exit 0.
            # The final gate actually invokes two independently staged tools.
            code=bytes.fromhex('48833c24017e1a488b7c2410488d74241031d2b83b0000000f05bf11000000eb0231ffb83c0000000f05')
        eh=struct.pack('<16sHHIQQQIHHHHHH',b'\x7fELF\x02\x01\x01'+b'\0'*9,2,62,1,0x400078,64,0,0,64,56,1,0,0,0)
        ph=struct.pack('<IIQQQQQQ',1,5,0,0x400000,0x400000,120+len(code),120+len(code),4096)
        return eh+ph+code
    buf=io.BytesIO()
    with tarfile.open(fileobj=buf,mode='w',format=tarfile.USTAR_FORMAT) as tar:
        info=tarfile.TarInfo('program'); info.size=len(elf(0)); tar.addfile(info,io.BytesIO(elf(0)))
    source='static unsigned char archive[]={'+','.join(map(str,buf.getvalue()[:2048]))+'};\n'+r'''
static long sys(long n,long a,long b,long c){long r;__asm__ volatile("syscall":"=a"(r):"a"(n),"D"(a),"S"(b),"d"(c):"rcx","r11","memory");return r;}
void _start(void){char v=0;long fd=sys(2,(long)"/src/program",0,0);if(fd<0||sys(0,fd,(long)&v,1)!=1||v<'0'||v>'9')sys(60,3,0,0);
#ifndef BRANCHING
archive[638]=v-'0';
#endif
#ifdef DIVERGE
archive[638]=1;
#endif
long count=sys(1,1,(long)archive,sizeof archive);sys(60,count==sizeof archive?0:4,0,0);__builtin_unreachable();}
'''
    (root/'translator.c').write_text(source); (root/'program').write_text('0')
    base=commit(root,'reviewed translator and source')
    names=['gcc','clang']
    if branching: names.append('assembler')
    chains={'gcc':{**toolchain({'/bin/sh':'/bin/sh','/usr/bin/tar':'/usr/bin/tar'}), **linking_chain},
            'clang':toolchain({'/bin/sh':'/bin/sh','/usr/bin/tar':'/usr/bin/tar','/usr/bin/clang':clang,'/usr/bin/ld.lld':lld})}
    if branching:
        # A third, assembly-implemented translator. This is a test bootstrap
        # lineage, not evidence of a third independently sourced C compiler.
        asm=''' .global _start
.text
_start:
mov $2,%eax
lea input(%rip),%rdi
xor %esi,%esi
xor %edx,%edx
syscall
test %rax,%rax
js fail
mov %rax,%rdi
xor %eax,%eax
lea byte(%rip),%rsi
mov $1,%edx
syscall
cmp $1,%rax
jne fail
cmpb $48,byte(%rip)
jne fail
mov $1,%eax
mov $1,%edi
lea archive(%rip),%rsi
mov $2048,%edx
syscall
cmp $2048,%rax
jne fail
xor %edi,%edi
jmp done
fail: mov $4,%edi
done: mov $60,%eax
syscall
.data
input: .asciz "/src/program"
byte: .byte 0
archive: .byte '''+','.join(map(str,buf.getvalue()[:2048]))+'\n'
        if divergent:
            asm = asm.replace('mov $1,%eax\nmov $1,%edi\nlea archive', 'xorb $1,archive+638(%rip)\nmov $1,%eax\nmov $1,%edi\nlea archive')
        (root/'translator.S').write_text(asm)
        base=commit(root,'reviewed assembly translator')
        chains['assembler']=toolchain({'/bin/sh':'/bin/sh','/usr/bin/tar':'/usr/bin/tar','/usr/bin/as':'/usr/bin/as','/usr/bin/ld':'/usr/bin/ld'})
    contracts=[]; reviews={}
    def add(gid,paths,requires,argv,chain,generated=None):
        contracts.append({'id':gid,'paths':paths,'requires':requires,'resources':[],'profile':'native'})
        execution={'schema':build.SCHEMA,'paths':paths,'external':{},'argv':argv,'environment':{},'toolchain':chain,
                   'runtime':native_runtime,'timeout':90}
        if gid!='run': execution['artifact_output']=artifacts.CAS_FORMAT
        if generated: execution['generated_entry']=generated
        reviews[gid]={'schema':native.REVIEW,'repository':template['repository'],'repository_id':1,'gate':gid,
            'paths':paths,'requires':requires,'adapter':build.ADAPTER,'preflight':None,'execution':execution}
        return execution
    for name in names:
        command=('/usr/bin/gcc -fno-use-linker-plugin -nostdlib -static -no-pie -ffreestanding -fno-stack-protector -O2 /src/translator.c -o /tmp/compiler' if name=='gcc' else
                 '/usr/bin/clang -ffreestanding -fno-stack-protector -O1 '+('-DDIVERGE ' if divergent and not branching else '')+'-c /src/translator.c -o /tmp/compiler.o && /usr/bin/ld.lld --threads=1 -static -o /tmp/compiler /tmp/compiler.o')
        if name=='assembler':
            command='/usr/bin/as /src/translator.S -o /tmp/compiler.o && /usr/bin/ld -static -o /tmp/compiler /tmp/compiler.o'
        elif branching:
            command=command.replace(' -ffreestanding ', ' -DBRANCHING -ffreestanding ')
        review=add(name,['translator.S' if name=='assembler' else 'translator.c'],[],['/bin/sh','-c',command+' && /usr/bin/tar --format=ustar -cf - -C /tmp compiler'],chains[name])
        spec={'producer':name,'path':'compiler'}
        add(name+'-derive',['program'],[name],['/deps/'+build.generated_slot(spec)],{},spec)
    spec={'producer':'gcc-derive','path':'program','reproduced_by':'clang-derive'}
    if branching:
        spec['reproduced_by']=['clang-derive','assembler-derive']
        secondary={'producer':'clang-derive','path':'program'}
        add('run',['program'],['gcc-derive','clang-derive','assembler-derive'],['/deps/'+build.generated_slot(spec),'/deps/'+build.generated_slot(secondary)],{},spec)['generated_tools']=[secondary]
    else:
        add('run',['program'],['gcc-derive','clang-derive'],['/deps/'+build.generated_slot(spec)],{},spec)
    plan=graph.plan(root,base,base,contracts,contracts)
    p={'schema':graph.GRAPH_REVIEW,'repository':template['repository'],'repository_id':1,'previous_gates':contracts,'gates':contracts,
       'reviews':{k:e.digest(v) for k,v in reviews.items()},'retired_gates':{},'integration_gates':[],'plan_sha256':plan['plan_sha256']}
    if branching and not divergent:
        # Review refusals happen before any graph execution or CAS staging.
        def refusal(change, reason):
            candidate=deepcopy(reviews)
            change(candidate['run'])
            policy={**p,'reviews':{k:e.digest(v) for k,v in candidate.items()}}
            with pytest.raises(e.InputRefusal,match=reason):
                graph._graph_review(policy,e.digest(policy),contracts,contracts,candidate,())
        refusal(lambda r:r['execution']['generated_entry'].update(reproduced_by=['clang-derive','clang-derive']), 'REPRODUCTION_SCHEMA')
        refusal(lambda r:r['execution']['generated_entry'].update(reproduced_by=['clang-derive','absent']), 'PRODUCER_REQUIRED')
        refusal(lambda r:r['execution']['generated_tools'].append(deepcopy(r['execution']['generated_entry'])), 'TOOLS_DUPLICATE')
        refusal(lambda r:r.update(artifact_projection={'assembler-derive':[]}), 'ARTIFACT_NOT_PROJECTED')
    def run(): return graph.execute_local_graph(root,store,plan,base,base,contracts,contracts,p,e.digest(p),reviews,node=node,resume_id='derivation')
    if interrupted:
        import subprocess,sys
        request={'schema':session.SCHEMA,'base':base,'target':base,'store':str(store),'node':str(node),'plan':plan,
                 'graph_review':p,'graph_pin':e.digest(p),'reviews':reviews,'external':{},'lanes':[],'fresh':False}
        raw=e.canonical(request); path=tmp_path/'request.json'; path.write_bytes(raw)
        script="""import os,signal,sys
from devtool import qualification_native_build as build
from devtool import qualification_graph_session as session
old=build.execute
def interrupt(*a,**kw):
    result=old(*a,**kw)
    if a[2].get('generated_entry',{}).get('producer')=='gcc':
        os.kill(os.getpid(),signal.SIGKILL)
    return result
build.execute=interrupt
session.execute(*sys.argv[1:])
"""
        proc=subprocess.run([sys.executable,'-B','-c',script,str(root),str(path),guest.sha(raw),'derivation'],capture_output=True,timeout=120)
        assert proc.returncode==-9,proc.stderr.decode(errors='replace')
        saved={}
        for gid in ('gcc','clang','clang-derive'):
            receipt=guest._scope(store,reviews[gid])/'attempt-000001/result.json'
            saved[receipt]=receipt.read_bytes()
        journal=guest._scope(store,reviews['gcc-derive'])/'attempt-000001/namespace-journal'
        prior=journal/'run-000001/execution.json'; saved[prior]=prior.read_bytes()
        assert not (journal.parent/'result.json').exists()
    result=run(); rows={r['id']:r for r in result['gates']}
    if interrupted:
        assert (journal/'run-000002/execution.json').is_file()
        assert all(path.read_bytes()==raw for path,raw in saved.items())
    assert all(rows[k]['qualification_credit'] for k in ('gcc','clang','gcc-derive','clang-derive')), [(k,r['result'].get('reason'),(r['result'].get('receipt') or {}).get('actual',{}).get('stderr')) for k,r in rows.items()]
    assert result['local_coverage_complete'] is not divergent,str(result)[-16000:]
    if divergent:
        assert 'REPRODUCTION_MISMATCH' in rows['run']['result']['reason']
        assert not (guest._scope(store,reviews['run'])/'attempt-000001/namespace-journal').exists()
        if branching:
            assert rows['assembler-derive']['qualification_credit']
    else:
        receipt=rows['run']['result']['receipt']['actual']; assert receipt['generated_entry']['sha256']==hashlib.sha256(elf(0)).hexdigest()
        if branching:
            assert [p['producer'] for p in receipt['generated_entry']['reproductions']]==['clang-derive','assembler-derive']
            assert receipt['generated_tools'][0]['producer']=='clang-derive'
            assert len(result['native_bootstrap_derivations'][0]['references'])==2
            assert result['native_bootstrap_derivations'][0]['shared_toolchain_sha256']
            scope=guest._scope(store,reviews['run'])/'attempt-000001/namespace-journal/run-000001/rootfs/deps'
            assert (scope/build.generated_slot(spec)).stat().st_mode & 0o777 == 0o555
            assert (scope/build.generated_slot(secondary)).stat().st_mode & 0o777 == 0o555
            assert (scope/build.generated_slot({'producer':'assembler-derive','path':'program'})).stat().st_mode & 0o777 == 0o444
        else:
            assert receipt['generated_entry']['reproduction']['producer']=='clang-derive'
        assert 'toolchain_authority' not in receipt
        assert native.evidence(store,reviews['run'],rows['run']['result'])
    assert run()==result


@pytest.mark.parametrize('change,reason',[
    ({'reproduced_by':[]},'REPRODUCTION_SCHEMA'),
    ({'reproduced_by':['main']},'REPRODUCTION_SCHEMA'),
    ({'reproduced_by':['ref']*9},'REPRODUCTION_SCHEMA'),
    ({'reproduced_by':{'ref':True}},'REPRODUCTION_SCHEMA'),
    ({'path':'../program'},'PATH'),
])
def test_generated_comparison_schema(change,reason):
    spec={'producer':'main','path':'program',**change}
    with pytest.raises(e.InputRefusal,match=reason):
        build.generated_specs({'generated_entry':spec,'argv':['/deps/'+build.generated_slot(spec)]})


def test_generated_comparison_requires_distinct_verified_origins(tmp_path):
    spec={'producer':'a','path':'program','reproduced_by':['b','c']}
    members=['a','b','c']
    proofs={name:{'receipt_sha256':e.digest(name),'origin_sha256':e.digest('origin-'+name)} for name in members}
    slots={build.generated_slot({'producer':name,'path':'program'}):artifacts.ObjectRef(tmp_path,'a'*64,10) for name in members}
    result=native.generated_binding(spec,proofs,slots)
    assert [p['producer'] for p in result['reproductions']]==['b','c']
    proofs['c']['origin_sha256']=proofs['a']['origin_sha256']
    with pytest.raises(e.InputRefusal,match='REPRODUCTION_MISMATCH'):
        native.generated_binding(spec,proofs,slots)
    proofs['c']['origin_sha256']=e.digest('origin-c')
    slots[build.generated_slot({'producer':'c','path':'program'})]=b'not a verified CAS object'
    with pytest.raises(e.InputRefusal,match='REQUIRES_CAS'):
        native.generated_binding(spec,proofs,slots)



@pytest.mark.parametrize('tamper',[None,'signature','argv','key'])
def test_signed_review(scenario,native_runtime,compiler,tamper):
    root,store,base,template,node=initialize(scenario)
    review,run,_=make(root,store,base,template,node,native_runtime,compiler,['/usr/bin/gcc','--version'],consumer=False)
    private=key(); sign(review['execution'],'gcc',private,'usr/bin/gcc')
    if tamper=='signature': review['execution']['attestation']['signature']='00'*64
    elif tamper=='argv': review['execution']['argv'].append('--help')
    elif tamper=='key': review['execution']['attestation']['public_key']=key().public_key().public_bytes_raw().hex()
    result=run(resume_id='signed')
    row=result['gates'][0]['result']
    if tamper:
        assert not result['local_coverage_complete'] and 'SIGNATURE_INVALID' in row['reason']
    else:
        assert result['local_coverage_complete'],result
        assert row['receipt']['actual']['toolchain_trust']['key_sha256']==hashlib.sha256(private.public_key().public_bytes_raw()).hexdigest()
        assert run(resume_id='signed')==result
        assert native.evidence(store,review,row)
        old=deepcopy(review)
        sign(review['execution'],'gcc',key(),'usr/bin/gcc')
        with pytest.raises(e.InputRefusal,match='REVIEW_CHANGED'): native.evidence(store,review,row)
        assert native.evidence(store,old,row)


@pytest.mark.parametrize('field',['startup_roster','self_hosted_ddc','native_boundary'])
def test_retired_review_refused(native_runtime,compiler,field):
    execution={'schema':build.SCHEMA,'paths':['input.c'],'external':{},'argv':['/usr/bin/gcc','--version'],
               'environment':{},'toolchain':compiler,'runtime':native_runtime,'timeout':30,field:{}}
    with pytest.raises(e.InputRefusal,match='REVIEW_PIN_REQUIRED'):
        build.review_model(execution,e.digest(execution))
