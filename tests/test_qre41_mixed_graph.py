"""Actual guest/native campaign graph, independent checkpoints, conservative reuse."""
from pathlib import Path

import pytest

from devtool import qualification_effective_inputs as e
from devtool import qualification_guest_gate as guest
from devtool import qualification_native_gate as native
from devtool import qualification_selective_invalidation as graph
from devtool import local_source_qualification as q
from devtool import qualification_campaign_recovery as recovery
from test_qre41_guest_gate import runtime, options, module, git, commit, states  # noqa: F401
from test_qre20_local_source_qualification import worker, reviewed  # noqa: F401
from test_qre40_dependency_preflight import reviewed_spec, row


def make_mixed(tmp_path, worker, runtime, options, partitions=1, slow_last=False,
               consumer_module=None, consumer_abi=None):
    paths = [str(Path(worker['python']).parent), *worker['path']]
    binding = {**worker, 'path': paths, 'environment_sha256': recovery.pin(q.environment(worker['python'], paths, []))}
    root = tmp_path / 'repo'
    modules = {'test_graph.py': '''
import os
from pathlib import Path

def test_actual_guest_bytes():
    root = Path(os.environ['DEVTOOL_GRAPH_INPUTS'])
    assert (root / 'prerequisite/a/output').read_bytes() == b'A'
    assert (root / 'prerequisite/a/identity').is_file()
'''}
    if partitions == 2:
        modules['test_other.py'] = modules['test_graph.py'] + ('    import time; time.sleep(8)\n' if slow_last else '')
    reviewed_source = reviewed(root, binding, modules, partitions=partitions)
    (root/'data').write_text('material')
    (root/'producer.wasm').write_bytes(module(bytes.fromhex('41c100100141000b'),
                      imports=(('devtool','fuel',0),('devtool','emit_byte',2)),
                      types=(b'\x60\x00\x00',b'\x60\x00\x01\x7f',b'\x60\x01\x7f\x00')))
    # Native coverage summary is canonical JSON; consume the actual output slot.
    (root/'consumer.wasm').write_bytes(consumer_module if consumer_module is not None else module(bytes.fromhex('41014100100141fb00470b'),
                       imports=(('devtool','fuel',0),('devtool','input_byte',2)),
                       types=(b'\x60\x00\x00',b'\x60\x00\x01\x7f',b'\x60\x02\x7f\x7f\x01\x7f')))
    target = commit(root, 'graph'); base = reviewed_source['base_commit']
    reviewed_source.update(post_commit=target, post_tree=git(root,'rev-parse','HEAD^{tree}'))
    pre, _ = reviewed_spec(reviewed_source, [row('tests/' + name) for name in modules])
    store = q.private(tmp_path/'store', create=True)
    contracts = [{'id': name, 'paths': paths, 'requires': deps, 'resources': [], 'profile': profile}
                 for name, paths, deps, profile in [('a',['data'],[],'deterministic-guest'),
                 ('b',['tests'],['a'],'native'), ('c',['data'],['b'],'deterministic-guest')]]
    common = {'repository':'fixture/partition', 'repository_id':1}
    policies = {g['id']:{'schema':guest.REVIEW, **common, 'gate':g['id'], 'paths':g['paths'],
                 'requires':g['requires'], 'module': 'producer.wasm' if g['id']=='a' else 'consumer.wasm',
                 'external':{},'virtual':{},'seed':'01'*32,'epoch_ns':123,'fuel':100,'runtime':runtime}
                for g in contracts if g['profile']=='deterministic-guest'}
    if consumer_abi is not None:
        policies['c'].update(abi=consumer_abi, fuel=20000,
                             virtual={'selector': b'prerequisite/b/output'.hex()})
    policies['b']={'schema':native.REVIEW, **common, 'gate':'b','paths':['tests'],'requires':['a'],
                   'adapter':'pytest-campaign','execution':reviewed_source,'preflight':pre}
    plan=graph.plan(root,base,target,contracts,contracts)
    review={'schema':graph.GRAPH_REVIEW,**common,'previous_gates':contracts,'gates':contracts,
            'reviews':{k:e.digest(v) for k,v in policies.items()},'retired_gates':{},
            'integration_gates':[],'plan_sha256':plan['plan_sha256']}
    def run(**kwargs):
        return graph.execute_local_graph(root,store,plan,base,target,contracts,contracts,review,e.digest(review),
                                         policies,node=options['node'], **kwargs)
    from devtool import qualification_graph_session as session
    request={'schema':session.SCHEMA, 'base':base, 'target':target, 'store':str(store), 'node':str(options['node']),
             'plan':plan, 'graph_review':review,'graph_pin':e.digest(review),'reviews':policies,
             'external':{}, 'lanes':[], 'fresh':False}
    return run, root, store, common, policies, request


def test_real_mixed_campaign_consumes_output(tmp_path, worker, runtime, options):
    run, root, store, common, policies, _ = make_mixed(tmp_path, worker, runtime, options)
    first=run()
    assert first['local_coverage_complete'], first
    assert states(first)==dict.fromkeys(('a','b','c'),'EXECUTED_PASS')
    actual=first['gates'][1]['result']['receipt']['actual']
    assert actual['summary']['covered']==1 and len(actual['checkpoints'])==2
    assert actual['native_review']['extra_inputs'][-1].endswith('/graph-inputs')
    assert actual['material']['prerequisite/a/output']==guest.sha(b'A')
    second=run()
    assert second['local_coverage_complete'], second
    assert states(second)=={'a':'RETAINED_PASS','b':'EXECUTED_PASS','c':'EXECUTED_PASS'}
    assert first['gates'][1]['direct_evidence']['origin_sha256'] != second['gates'][1]['direct_evidence']['origin_sha256']
    scope=guest._scope(store,{**common,'gate':'$graph'})
    history,_=guest._history(scope)
    assert len(history)==2 and history[-1][1]['receipt']==second
    # Checkpoint tampering prevents a native pass from being used as proof.
    gate_scope=guest._scope(store,policies['b'])
    attempt=gate_scope/'attempt-000002'
    final=second['gates'][1]['result']['receipt']['actual']['checkpoints'][-1]
    (attempt/'checkpoints'/final/'evidence/partition-001/attempt-001/pytest.log').write_text('tamper')
    with pytest.raises(q.Refusal,match='CHECKPOINT_MEMBER_CHANGED'):
        native.evidence(store,policies['b'],second['gates'][1]['result'])


def test_oci_material_is_not_overwritten(monkeypatch, tmp_path):
    from devtool import qualification_runtime_envelope as oci
    from test_qre41_runtime_envelope import review
    r=review(); r['external']={'prerequisite/a/output':guest.sha(b'pin')}
    monkeypatch.setattr(oci.shutil,'which',lambda name:'/bin/true')
    with pytest.raises(e.InputRefusal,match='OCI_GRAPH_NAMESPACE_CONFLICT'):
        oci.execute(tmp_path,'a'*40,r,e.digest(r),external={'prerequisite/a/output':b'pin'},
                    _graph_material={'prerequisite/a/output':b'other'})


def test_interrupted_mixed_partition_resume(tmp_path, worker, runtime, options, monkeypatch):
    run, root, store, common, policies, request = make_mixed(tmp_path, worker, runtime, options, partitions=2)
    original = q.execute
    interrupted = []
    def interrupt_collection(repo, directory, review, modules, fd, **kwargs):
        if directory.name == 'collection' and directory.parent.name == 'campaign':
            raise KeyboardInterrupt
        return original(repo, directory, review, modules, fd, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(q, 'execute', interrupt_collection)
        with pytest.raises(KeyboardInterrupt):
            run(resume_id='validation-session-a')
    native_scope = guest._scope(store, policies['b'])
    attempt = native_scope / 'attempt-000001'
    epoch = q.read(attempt / 'native-epoch.json')
    assert (attempt/'campaign/collection').is_dir()
    assert not (attempt/'campaign/plan.json').exists()
    def interrupt(repo, directory, review, modules, fd, **kwargs):
        if directory.parent.name == 'partition-002' and directory.name == 'attempt-001':
            interrupted.append(directory)
            raise KeyboardInterrupt
        return original(repo, directory, review, modules, fd, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(q, 'execute', interrupt)
        with pytest.raises(KeyboardInterrupt):
            run(resume_id='validation-session-a')
    assert len(interrupted) == 1
    native_scope = guest._scope(store, policies['b'])
    attempt = native_scope / 'attempt-000001'
    history, _ = guest._history(native_scope)
    assert len(history) == 1 and history[-1][1] is None
    assert q.read(attempt / 'native-epoch.json') == epoch
    assert (attempt/'collection-retry-000001.json').is_file()
    assert not (attempt/'campaign/plan.json').exists()
    assert q.load(attempt/'native-plan.json')['origin'] == 'campaign-recovery-000001'
    partition = attempt / 'campaign-recovery-000001/partition-001/attempt-001/receipt.json'
    first_receipt = q.read(partition)
    material = attempt / 'graph-inputs/prerequisite/a/output'
    # Current native epoch verification must reject a changed generated input.
    # Test the read-only binding before resuming the real campaign.
    material.chmod(0o600); material.write_bytes(b'B')
    with pytest.raises(q.Refusal, match='ENVIRONMENT_DRIFT'):
        q.current_environment(guest.check_seal(q.load(attempt/'native-epoch.json'))['native_review'])
    material.write_bytes(b'A'); material.chmod(0o400)
    result = run(resume_id='validation-session-a')
    assert result['local_coverage_complete'], result
    assert states(result)==dict.fromkeys(('a','b','c'),'EXECUTED_PASS')
    assert q.read(partition) == first_receipt
    assert not (partition.parent.parent / 'attempt-002').exists()
    retry = interrupted[0].parent / 'attempt-002/admission.json'
    assert q.load(retry)['kind'] == 'INTERRUPTED'
    assert len(guest._history(native_scope)[0]) == 1
    assert len(guest._history(guest._scope(store, policies['a']))[0]) == 1
    assert run(resume_id='validation-session-a') == result
    # A newer independent graph cannot be adopted into the old session.
    # An unrelated terminal result is not a parent-owned child attempt.
    graph_scope=guest._scope(store,{**common,'gate':'$graph'})
    with q.lock(store):
        rows, prior = guest._history(graph_scope)
        binding={k:v for k,v in rows[-1][0].items() if k not in ('schema','sequence','previous','sha256')}
        binding['effective']={**binding['effective'],'resume_id':'validation-session-b'}
        binding['effective_sha256']=e.digest(binding['effective'])
        guest._attempt(graph_scope, rows, prior, binding)
    with pytest.raises(e.InputRefusal, match='GRAPH_RESUME_SUPERSEDED'):
        run(resume_id='validation-session-a')
