"""Actual compiled code generator -> executable module, resource invalidation.

The one-byte language fixture is not a general compiler or a claim of native
build reproducibility. Its producer is a reviewed Wasm object.
"""
import shutil
import subprocess

import pytest

from devtool import qualification_deterministic_runtime as vm
from devtool import qualification_effective_inputs as e
from devtool import qualification_guest_gate as guest
from devtool import local_source_qualification as q
from devtool import qualification_selective_invalidation as graph
from test_qre41_guest_gate import scenario, runtime, options, module, git, commit, states  # noqa: F401


@pytest.fixture(scope='module')
def generator(tmp_path_factory):
    clang = shutil.which('clang')
    if not clang or not shutil.which('wasm-ld'):
        pytest.skip('Wasm C toolchain unavailable')
    directory = tmp_path_factory.mktemp('code-generator')
    source = directory / 'generator.c'
    target = directory / 'generator.wasm'
    template = module()
    assert template[-3:] == b'\x41\x00\x0b'
    source.write_text('''
#define IMP(n) __attribute__((import_module("devtool"),import_name(n)))
IMP("fuel") void meter(void);
IMP("input_count") int count(void);
IMP("input_len") int length(int);
IMP("input_byte") int get(int,int);
IMP("emit_byte") void emit(int);
static const unsigned char prefix[] = {''' + ','.join(str(x) for x in template[:-2]) + '''};
int qualify(void) {
    meter();
    if (count()!=1 || length(0)!=1) return 9;
    int op=get(0,0);
    if(op=='?') { for(int i=0;i<8;i++) emit(0); return 0; }
    if(op<'0'||op>'9') return 9;
    for(unsigned i=0;i<sizeof(prefix);i++) emit(prefix[i]);
    emit(op-'0'); emit(11);
    return 0;
}
''')
    subprocess.run([clang, '--target=wasm32', '-nostdlib', '-O1', '-fno-builtin',
                    '-Wl,--no-entry', '-Wl,--export=qualify', '-Wl,--strip-all',
                    '-Wl,--initial-memory=131072', '-Wl,--max-memory=131072',
                    str(source), '-o', str(target)], check=True, capture_output=True)
    return target.read_bytes(), source.read_bytes()


@pytest.fixture
def build(scenario, generator):
    root, store, _, template, node = scenario
    binary, source = generator
    (root/'generator.wasm').write_bytes(binary)
    (root/'generator.c').write_bytes(source)  # recorded for audit; not a rebuild proof
    (root/'program').write_bytes(b'0')
    (root/'independent').write_bytes(b'independent')
    (root/'guest.wasm').write_bytes(module())
    base = commit(root, 'reviewed generator and input language')
    contracts = [{'id':name,'paths':paths,'requires':deps,'resources':resources,'profile':'deterministic-guest'}
                 for name,paths,deps,resources in [('build',['program'],[],[]),
                  ('check',['inputs'],['build'],['schema']),('other',['independent'],[],[])]]
    reviews = {g['id']:{**template,'gate':g['id'],'paths':g['paths'],'requires':g['requires'],
                       'module': {'build':'generator.wasm','check':{'prerequisite':'build'},'other':'guest.wasm'}[g['id']],
                       'fuel':20000} for g in contracts}
    def run(target=base, *, fresh=False, resume_id=None, lanes=(), policies=None, integration=()):
        policies = reviews if policies is None else policies
        plan = graph.plan(root,base,target,contracts,contracts,lanes=lanes)
        policy={'schema':graph.GRAPH_REVIEW,'repository':template['repository'],
                'repository_id':template['repository_id'],'previous_gates':contracts,'gates':contracts,
                'reviews':{k:e.digest(v) for k,v in policies.items()},'retired_gates':{},
                'integration_gates':list(integration),'plan_sha256':plan['plan_sha256']}
        return graph.execute_local_graph(root,store,plan,base,target,contracts,contracts,policy,e.digest(policy),
                                         policies,node=node,fresh=fresh,resume_id=resume_id,lanes=lanes)
    return root, store, base, contracts, reviews, run


def rows(report):
    return {row['id']:row for row in report['gates']}


def test_generated_executable_actual_build_retention_and_failure(build):
    root,store,base,_,reviews,run = build
    first = run()
    assert first['local_coverage_complete'], first
    first_rows = rows(first)
    assert bytes.fromhex(first_rows['build']['direct_evidence']['output']) == module()
    check = first_rows['check']['result']['receipt']
    assert check['module_sha256'] == guest.sha(module())
    history,_ = guest._history(guest._scope(store,reviews['check']))
    derivation = history[-1][0]['effective']['module']
    assert derivation == {'kind':'prerequisite-output','producer':'build','sha256':guest.sha(module()),'size':len(module()),
                          'material_sha256':first_rows['build']['direct_evidence']['material_sha256'],
                          'receipt_sha256':first_rows['build']['direct_evidence']['receipt_sha256']}
    (root/'notes').write_text('unrelated')
    unrelated = commit(root,'unrelated source')
    retained = run(unrelated, resume_id='generated')
    assert states(retained) == dict.fromkeys(('build','check','other'),'RETAINED_PASS')
    assert run(unrelated, resume_id='generated') == retained
    independent = run(unrelated, fresh=True)
    assert independent['local_coverage_complete']
    assert rows(independent)['check']['result']['receipt'] == check
    (root/'program').write_bytes(b'1')
    changed = commit(root,'program now fails')
    failure = run(changed)
    assert states(failure) == {'build':'EXECUTED_PASS','check':'EXECUTED_FAIL','other':'RETAINED_PASS'}
    assert rows(failure)['check']['result']['receipt']['module_sha256'] == guest.sha(module(b'\x41\x01\x0b'))
    assert not failure['local_coverage_complete']
    (root/'program').write_bytes(b'?')
    malformed = run(commit(root,'malformed generated artifact'))
    assert rows(malformed)['check']['result']['state'] == 'REFUSED'
    assert rows(malformed)['check']['result']['reason'] == 'GENERATED_MODULE_FORMAT'
    (root/'program').write_bytes(b'!')
    blocked = run(commit(root,'producer fails'))
    assert states(blocked) == {'build':'EXECUTED_FAIL','check':'BLOCKED','other':'RETAINED_PASS'}
    (root/'program').write_bytes(b'0')
    recovered = run(commit(root,'fixed program'))
    assert states(recovered) == {'build':'EXECUTED_PASS','check':'EXECUTED_PASS','other':'RETAINED_PASS'}
    assert recovered['local_coverage_complete']


def test_generated_review_pin_and_revocation(build):
    _,store,_,_,reviews,run = build
    exact={**reviews, 'check':{**reviews['check'], 'module':{'prerequisite':'build','sha256':guest.sha(module())}}}
    initial=run(policies=exact)
    assert initial['local_coverage_complete']
    origin=rows(initial)['build']['direct_evidence']['origin_sha256']
    guest.revoke(store,reviews['build'],e.digest(reviews['build']),origin)
    repeated=run(policies=exact)
    assert states(repeated)=={'build':'EXECUTED_PASS','check':'EXECUTED_PASS','other':'RETAINED_PASS'}
    assert rows(repeated)['check']['result']['receipt']==rows(initial)['check']['result']['receipt']
    wrong={**exact,'check':{**exact['check'],'module':{'prerequisite':'build','sha256':'0'*64}}}
    refused=run(policies=wrong)
    assert rows(refused)['check']['result']['reason']=='GENERATED_MODULE_PIN_CHANGED'
    assert not refused['local_coverage_complete']
    for spec in ({'prerequisite':'other'}, {'prerequisite':'build','sha256':None}, {'prerequisite':'build','path':'other'}):
        invalid={**reviews['check'],'module':spec}
        with pytest.raises(vm.DeterministicRefusal, match='GENERATED_MODULE_REVIEW_REQUIRED'):
            guest.review_model(invalid,e.digest(invalid))
    invalid={**reviews['check'],'requires':[]}
    with pytest.raises(vm.DeterministicRefusal, match='GENERATED_MODULE_REVIEW_REQUIRED'):
        guest.review_model(invalid,e.digest(invalid))


def test_declared_resource_interaction_forces_fresh_without_file_change(build):
    root,_,base,contracts,_,run=build
    first=run()
    assert first['local_coverage_complete']
    git(root,'checkout','-qb','lane1'); (root/'notes').write_text('lane1'); left=commit(root,'lane1')
    git(root,'checkout','-qb','lane2',base); (root/'unrelated').write_text('lane2'); right=commit(root,'lane2')
    git(root,'merge','--no-ff','-qm','combined',left); target=git(root,'rev-parse','HEAD')
    lanes=[{'id':'left','base':base,'head':left,'resources':['schema']},
           {'id':'right','base':base,'head':right,'resources':['schema']}]
    plan=graph.plan(root,base,target,contracts,contracts,lanes=lanes)
    check=next(r for r in plan['local_gates'] if r['id']=='check')
    assert not check['changed_inputs'] and check['impact']=='CHANGED'
    assert check['resource_lanes']=={'left':['schema'],'right':['schema']}
    assert 'SHARED_RESOURCE_REVIEW_REQUIRED' in check['reasons']
    assert plan['input_plan']['conflicts']==[{'lanes':['left','right'],'paths':[],'resources':['schema']}]
    optimized=run(target,lanes=lanes,integration=['other'])
    assert states(optimized)=={'build':'RETAINED_PASS','check':'EXECUTED_PASS','other':'EXECUTED_PASS'}
    assert optimized['local_coverage_complete']
    independent=run(target,lanes=lanes,integration=['other'],fresh=True)
    assert independent['local_coverage_complete']
    assert rows(optimized)['check']['result']['receipt']==rows(independent)['check']['result']['receipt']


def test_native_compiler_artifact_and_physical_proof(scenario, monkeypatch):
    """Actual host Clang compilation through a simulated OCI engine.

    This checks the adapter, stage, journal and actual artifact execution; it
    does not qualify Docker isolation or the image's actual compiler.
    """
    from devtool import qualification_native_gate as native
    from devtool import qualification_runtime_envelope as oci
    from test_qre41_remaining_crash_recovery import fixture_engine
    clang = shutil.which('clang')
    if not clang or not shutil.which('wasm-ld'):
        pytest.skip('Wasm C toolchain unavailable')
    root,store,_,template,node=scenario
    (root/'b').mkdir()
    (root/'b/program.c').write_text('''
__attribute__((import_module("devtool"),import_name("fuel"))) void fuel(void);
int qualify(void) { fuel(); return 0; }
''')
    base=commit(root,'actual compiler input')
    review,script,state,log=fixture_engine(root.parent,build_clang=clang)
    registry=q.private(root.parent/'registry',create=True)
    monkeypatch.setattr(oci.shutil,'which',lambda name:str(script) if name=='docker' else None)
    monkeypatch.setattr(oci,'_engine_registry',lambda:registry)
    contracts=[{'id':'build','paths':['b'],'requires':[],'resources':[],'profile':'native'},
               {'id':'check','paths':['inputs'],'requires':['build'],'resources':[],'profile':'deterministic-guest'}]
    common={k:template[k] for k in ('repository','repository_id')}
    policies={'build':{'schema':native.REVIEW,**common,'gate':'build','paths':['b'],'requires':[],
                        'adapter':'oci','execution':review,'preflight':None},
              'check':{**template,'gate':'check','module':{'prerequisite':'build'},'requires':['build'],'fuel':20000}}
    plan=graph.plan(root,base,base,contracts,contracts)
    policy={'schema':graph.GRAPH_REVIEW,**common,'previous_gates':contracts,'gates':contracts,
            'reviews':{k:e.digest(v) for k,v in policies.items()},'retired_gates':{},'integration_gates':[],
            'plan_sha256':plan['plan_sha256']}
    def run(resume_id):
        return graph.execute_local_graph(root,store,plan,base,base,contracts,contracts,policy,e.digest(policy),
                                         policies,node=node,resume_id=resume_id)
    first=run('one'); assert first['local_coverage_complete'], first
    first_rows=rows(first)
    first_build=first_rows['build']['result']
    first_output=bytes.fromhex(first_rows['build']['direct_evidence']['output'])
    assert first_output.startswith(b'\x00asm\x01\x00\x00\x00')
    assert first_rows['check']['result']['receipt']['module_sha256']==guest.sha(first_output)
    assert first_build['execution_proof']['sequence']==1
    assert not first_build['receipt']['historical_reuse_authorized']
    assert run('one')==first
    assert len(log.read_text().splitlines())==3
    second=run('two'); assert second['local_coverage_complete'], second
    second_rows=rows(second)
    assert states(second)=={'build':'EXECUTED_PASS','check':'EXECUTED_PASS'}
    assert first_build['execution_proof']!=second_rows['build']['result']['execution_proof']
    assert first_rows['build']['direct_evidence']['output']==second_rows['build']['direct_evidence']['output']
    assert first_rows['check']['result']['receipt']==second_rows['check']['result']['receipt']
    assert len(log.read_text().splitlines())==6 and not state.exists()
    attempt=guest._scope(store,policies['build'])/'attempt-000002'
    journal=attempt/'oci-journal/run-000001'
    proof=journal/'execution.json'; original=q.read(proof); observed=q.load(proof)
    observed['before']['Config']['Labels'][oci.OWNER_LABEL]='f'*32
    observed['sha256']=e.digest({k:v for k,v in observed.items() if k!='sha256'})
    proof.write_bytes(q.canonical(observed))
    with pytest.raises(e.InputRefusal,match='OCI_GRAPH_EXECUTION_OBSERVATION_CHANGED'):
        run('two')
    proof.write_bytes(original)
    source=journal/'stage/source/b/program.c'; source.chmod(0o644); source.write_text('tamper')
    with pytest.raises(e.InputRefusal,match='OCI_GRAPH_EXECUTION_MATERIAL_CHANGED'):
        run('two')


def test_generated_consumer_sigkill_preserves_build_origin(build):
    import signal
    from devtool import qualification_graph_session as session
    from test_qre41_crash_recovery import child
    root,store,base,contracts,reviews,_=build
    plan=graph.plan(root,base,base,contracts,contracts)
    common={k:reviews['build'][k] for k in ('repository','repository_id')}
    policy={'schema':graph.GRAPH_REVIEW,**common,'previous_gates':contracts,'gates':contracts,
            'reviews':{k:e.digest(v) for k,v in reviews.items()},'retired_gates':{},'integration_gates':[],
            'plan_sha256':plan['plan_sha256']}
    import pathlib
    node=shutil.which('node')
    request={'schema':session.SCHEMA,'base':base,'target':base,'store':str(store),
             'node':str(pathlib.Path(node).resolve()),'plan':plan,'graph_review':policy,'graph_pin':e.digest(policy),
             'reviews':reviews,'external':{},'lanes':[],'fresh':False}
    path=root.parent/'request.json'; path.write_bytes(q.canonical(request)); pin=guest.sha(path.read_bytes())
    producer=guest._scope(store,reviews['build'])/'attempt-000001/result.json'
    victim=guest._scope(store,reviews['check'])/'attempt-000001/result.json'
    code='''from devtool import qualification_graph_session as session, local_source_qualification as q
from pathlib import Path
import os,signal,sys
root,path=map(Path,sys.argv[1:3]); pin=sys.argv[3]; victim=Path(sys.argv[4])
original=q.rename_noreplace
def die(src,dst):
    if Path(dst)==victim: os.kill(os.getpid(),signal.SIGKILL)
    return original(src,dst)
q.rename_noreplace=die
session.execute(root,path,pin,'generated-crash')
'''
    proc=child(code,root,path,pin,victim)
    try:
        assert proc.wait(timeout=120)==-signal.SIGKILL
        assert producer.is_file() and not victim.exists()
        original=q.read(producer)
        staged=list(victim.parent.glob('.publish-result.json-*'))
        assert len(staged)==1
        unpublished=q.read(staged[0])
        recovered=session.execute(root,path,pin,'generated-crash')
        assert recovered['local_coverage_complete'], recovered
        assert q.read(producer)==original and q.read(victim)==unpublished
        assert not list(victim.parent.glob('.publish-result.json-*'))
        assert session.execute(root,path,pin,'generated-crash')==recovered
    finally:
        if proc.poll() is None: proc.kill(); proc.wait()
