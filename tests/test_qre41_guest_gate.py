"""Actual deterministic gate execution and cross-tree retained evidence."""
from copy import deepcopy
from pathlib import Path
import subprocess

import pytest

from devtool import qualification_deterministic_runtime as vm
from devtool import qualification_effective_inputs as e
from devtool import qualification_guest_gate as gate
from devtool import local_source_qualification as q
from test_qre41_deterministic_runtime import module, options, compiled  # noqa: F401


def git(root, *args):
    return subprocess.check_output(['git', '-C', str(root), *args], text=True).strip()


def commit(root, label):
    git(root, 'add', '.'); git(root, 'commit', '-qm', label)
    return git(root, 'rev-parse', 'HEAD')


@pytest.fixture(scope='module')
def runtime(options):
    return vm.measure_backend(node=options['node'], expected_node_sha256=options['expected_node_sha256'])


@pytest.fixture
def scenario(tmp_path, runtime, options):
    root = tmp_path / 'repo'; root.mkdir(); git(root, 'init', '-q', '-b', 'main')
    git(root, 'config', 'user.name', 'Fixture'); git(root, 'config', 'user.email', 'fixture@example.invalid')
    git(root, 'remote', 'add', 'origin', 'https://github.com/fixture/project.git')
    (root / 'guest.wasm').write_bytes(module())
    (root / 'inputs').mkdir(); (root / 'inputs/data').write_text('input')
    (root / 'notes').write_text('first'); base = commit(root, 'base')
    store = q.private(tmp_path / 'store', create=True)
    review = {'schema': gate.REVIEW, 'repository': 'fixture/project', 'repository_id': 1,
              'gate': 'integer', 'module': 'guest.wasm', 'paths': ['inputs'], 'external': {}, 'virtual': {},
              'seed': '01'*32, 'epoch_ns': 123, 'fuel': 100, 'runtime': runtime, 'requires': []}
    return root, store, base, review, options['node']


def run(scenario, commit=None, review=None, **kw):
    root, store, base, policy, node = scenario
    if review is not None: policy = review
    return gate.run(root, commit or base, store, policy, e.digest(policy), node=node, **kw)


def test_cross_tree_reuse_and_independent_fresh(scenario, monkeypatch):
    root, _, base, _, _ = scenario
    first = run(scenario); assert first['state'] == 'EXECUTED_PASS'
    (root / 'notes').write_text('second'); head = commit(root, 'unrelated')
    assert base != head
    original = vm.execute
    calls = []
    def observe(module, *args, **kwargs):
        calls.append(module)
        return original(module, *args, **kwargs)
    monkeypatch.setattr(vm, 'execute', observe)
    second = run(scenario, head)
    assert second['state'] == 'RETAINED_PASS' and second['origin_sha256'] == first['sha256']
    assert calls == [vm.PROBE_MODULE, vm.PROBE_MODULE]  # runtime probes only, not the guest
    independent = run(scenario, head, fresh=True)
    assert independent['state'] == 'EXECUTED_PASS' and independent['receipt'] == first['receipt']
    assert independent['source_tree'] != first['source_tree']


def test_changed_inputs_modes_and_guest(scenario):
    root, _, _, _, _ = scenario
    original = run(scenario)
    (root / 'inputs/data').chmod(0o755); mode = commit(root, 'mode')
    assert run(scenario, mode)['state'] == 'EXECUTED_PASS'
    (root / 'inputs/data').write_text('changed'); changed = commit(root, 'data')
    fresh = run(scenario, changed)
    assert fresh['state'] == 'EXECUTED_PASS' and fresh['effective_sha256'] != original['effective_sha256']
    (root / 'guest.wasm').write_bytes(module(b'\x41\x01\x0b')); failed = commit(root, 'fail')
    assert run(scenario, failed)['state'] == 'EXECUTED_FAIL'
    # The old pass cannot be retained across a later failed attempt.
    assert run(scenario, changed)['state'] == 'EXECUTED_PASS'


def test_revocation_and_tamper(scenario):
    root, store, base, review, _ = scenario
    first = run(scenario)
    gate.revoke(store, review, e.digest(review), first['sha256'])
    second = run(scenario)
    assert second['state'] == 'EXECUTED_PASS'
    assert run(scenario)['state'] == 'RETAINED_PASS'
    scope = next(p for p in store.iterdir() if p.is_dir())
    receipt = scope / 'attempt-000002/result.json'
    receipt.write_text(receipt.read_text().replace('EXECUTED_PASS', 'EXECUTED_FAIL'))
    with pytest.raises(vm.DeterministicRefusal, match='EVIDENCE_DIGEST_CHANGED'):
        run(scenario)


def test_runtime_drift_refuses_and_invalidates(scenario):
    first = run(scenario); assert first['qualification_passed']
    review = deepcopy(scenario[3]); review['runtime']['engine']['runtime_sha256'] = 'a'*64
    assert run(scenario, review=review)['reason'] == 'RUNTIME_CHANGED'
    assert run(scenario)['state'] == 'EXECUTED_PASS'


def test_external_material_and_policy_pin(scenario):
    root, store, base, review, node = scenario
    reviewed = {**review, 'external': {'dependency': gate.sha(b'verified')}}
    with pytest.raises(vm.DeterministicRefusal, match='EXTERNAL_INPUT_CHANGED'):
        run(scenario, review=reviewed, external={'dependency': b'changed'})
    result = run(scenario, review=reviewed, external={'dependency': b'verified'})
    assert result['state'] == 'EXECUTED_PASS'
    with pytest.raises(vm.DeterministicRefusal, match='GATE_REVIEW_PIN_REQUIRED'):
        gate.run(root, base, store, reviewed, '0'*64, node=node, external={'dependency': b'verified'})


def test_interrupted_attempt_never_retains_old_pass(scenario):
    _, store, _, _, _ = scenario
    run(scenario)
    scope = next(p for p in store.iterdir() if p.is_dir())
    old = q.load(scope / 'attempt-000001/intent.json'); result = q.load(scope / 'attempt-000001/result.json')
    directory = q.private(scope / 'attempt-000002', create=True)
    interrupted = {**old, 'sequence': 2, 'previous': result['sha256']}; interrupted.pop('sha256')
    gate._write(directory / 'intent.json', gate.seal(interrupted))
    assert run(scenario)['state'] == 'EXECUTED_PASS'


def test_three_gate_integrated_optimization_and_fresh_coverage(scenario):
    from devtool import qualification_selective_invalidation as selective
    root, store, _, review, node = scenario
    for name in ('a','b','c'):
        (root/name).mkdir();(root/name/'input').write_text('base-'+name)
    base=commit(root,'three independent inputs')
    gates=[{'id':name,'paths':[name],'profile':'deterministic-guest','requires':[],'resources':[]}
           for name in ('a','b','c')]
    policies={g['id']:{**review,'gate':g['id'],'paths':g['paths']} for g in gates}
    baseline_plan=selective.plan(root,base,base,gates,gates)
    initial={g['id']:selective.execute_local_guest(root,store,baseline_plan,base,base,gates,gates,g['id'],
                policies[g['id']],e.digest(policies[g['id']]),node=node) for g in gates}
    assert all(x['local_result']['state']=='EXECUTED_PASS' for x in initial.values())
    git(root,'checkout','-qb','left');(root/'a/input').write_text('left');left=commit(root,'left')
    git(root,'checkout','-qb','right',base);(root/'b/input').write_text('right');right=commit(root,'right')
    git(root,'merge','--no-ff','-qm','combined',left);target=git(root,'rev-parse','HEAD')
    lanes=[{'id':'left','base':base,'head':left,'resources':[]},{'id':'right','base':base,'head':right,'resources':[]}]
    integrated=selective.plan(root,base,target,gates,gates,lanes=lanes)
    assert [g['impact'] for g in integrated['local_gates']]==['CHANGED','CHANGED','UNCHANGED']
    optimized={g['id']:selective.execute_local_guest(root,store,integrated,base,target,gates,gates,g['id'],
                policies[g['id']],e.digest(policies[g['id']]),node=node,lanes=lanes) for g in gates}
    assert [r['local_result']['state'] for r in optimized.values()]==['EXECUTED_PASS','EXECUTED_PASS','RETAINED_PASS']
    fresh={g['id']:selective.execute_local_guest(root,store,integrated,base,target,gates,gates,g['id'],
                policies[g['id']],e.digest(policies[g['id']]),node=node,lanes=lanes,fresh=True) for g in gates}
    assert all(x['qualification_credit'] for x in optimized.values()) and all(x['qualification_credit'] for x in fresh.values())
    assert optimized['a']['local_result']['receipt']==fresh['a']['local_result']['receipt']
    assert optimized['b']['local_result']['receipt']==fresh['b']['local_result']['receipt']
    assert initial['c']['local_result']['receipt']==fresh['c']['local_result']['receipt']
    assert not any(x['aggregate_qualified'] for x in optimized.values())


def test_preparation_refusal_invalidates_previous_pass(scenario):
    reviewed = {**scenario[3], 'external': {'material': gate.sha(b'correct')}}
    assert run(scenario, review=reviewed, external={'material': b'correct'})['state'] == 'EXECUTED_PASS'
    with pytest.raises(vm.DeterministicRefusal, match='EXTERNAL_INPUT_CHANGED'):
        run(scenario, review=reviewed, external={'material': b'wrong'})
    assert run(scenario, review=reviewed, external={'material': b'correct'})['state'] == 'EXECUTED_PASS'


def graph_fixture(scenario):
    from devtool import qualification_selective_invalidation as selective
    root, store, _, review, node = scenario
    # Producer emits a real byte; consumer reads the prerequisite output
    # (identity is slot zero, output slot one, source input slot two).
    producer = module(bytes.fromhex('41c100100141000b'),
                      imports=(('devtool','fuel',0),('devtool','emit_byte',2)),
                      types=(b'\x60\x00\x00',b'\x60\x00\x01\x7f',b'\x60\x01\x7f\x00'))
    consumer = module(bytes.fromhex('41014100100141c100470b'),
                      imports=(('devtool','fuel',0),('devtool','input_byte',2)),
                      types=(b'\x60\x00\x00',b'\x60\x00\x01\x7f',b'\x60\x02\x7f\x7f\x01\x7f'))
    (root/'producer.wasm').write_bytes(producer); (root/'consumer.wasm').write_bytes(consumer)
    for name in ('a','b','c'):
        (root/name).mkdir(); (root/name/'input').write_text(name)
    base = commit(root,'dependent fixture')
    contracts = [{'id':name,'paths':[name],'profile':'deterministic-guest','requires':['a'] if name=='b' else [],'resources':[]}
                 for name in ('a','b','c')]
    reviews = {g['id']:{**review,'gate':g['id'],'paths':g['paths'],'requires':g['requires'],
               'module':{'a':'producer.wasm','b':'consumer.wasm','c':'guest.wasm'}[g['id']]} for g in contracts}
    def invoke(target=base, *, fresh=False, previous=None, current=None, policies=None, retire=None, integration=(), lanes=(), mutate=None):
        previous = contracts if previous is None else previous
        current = contracts if current is None else current
        policies = reviews if policies is None else policies
        plan = selective.plan(root,base,target,previous,current,lanes=lanes)
        policy = {'schema':selective.GRAPH_REVIEW,'repository':review['repository'],'repository_id':review['repository_id'],
                  'previous_gates':previous,'gates':current,'reviews':{k:e.digest(v) for k,v in policies.items()},
                  'retired_gates':retire or {},'integration_gates':list(integration),'plan_sha256':plan['plan_sha256']}
        pin=e.digest(policy)
        if mutate: mutate(policy,plan)
        return selective.execute_local_graph(root,store,plan,base,target,previous,current,policy,pin,policies,node=node,fresh=fresh,lanes=lanes)
    return root, store, base, contracts, reviews, invoke


def states(report):
    return {row['id']:row['result']['state'] for row in report['gates']}


def test_dependency_graph_actual_outputs_fresh_comparator_and_invalidation(scenario):
    root, store, base, contracts, reviews, invoke = graph_fixture(scenario)
    initial=invoke(); assert initial['local_coverage_complete']
    assert states(initial)==dict.fromkeys(('a','b','c'),'EXECUTED_PASS')
    assert initial['gates'][0]['direct_evidence']['output']=='41'
    (root/'notes').write_text('unrelated'); target=commit(root,'unrelated')
    retained=invoke(target); assert states(retained)==dict.fromkeys(('a','b','c'),'RETAINED_PASS')
    fresh=invoke(target,fresh=True); assert fresh['local_coverage_complete']
    assert states(fresh)==dict.fromkeys(('a','b','c'),'EXECUTED_PASS')
    assert [r['direct_evidence']['receipt_sha256'] for r in retained['gates']]==[r['direct_evidence']['receipt_sha256'] for r in fresh['gates']]
    (root/'a/input').write_text('producer input changed'); changed=commit(root,'changed producer')
    optimized=invoke(changed); assert states(optimized)=={'a':'EXECUTED_PASS','b':'EXECUTED_PASS','c':'RETAINED_PASS'}
    assert optimized['local_coverage_complete'] and not optimized['aggregate_qualified'] and not optimized['skip_authorized']
    gate.revoke(store,reviews['a'],e.digest(reviews['a']),optimized['gates'][0]['direct_evidence']['origin_sha256'])
    assert states(invoke(changed))=={'a':'EXECUTED_PASS','b':'EXECUTED_PASS','c':'RETAINED_PASS'}
    (root/'producer.wasm').write_bytes(module(b'\x41\x01\x0b')); failed=commit(root,'failure')
    report=invoke(failed)
    assert states(report)=={'a':'EXECUTED_FAIL','b':'BLOCKED','c':'RETAINED_PASS'}
    assert not report['local_coverage_complete']
    assert states(invoke(changed))=={'a':'EXECUTED_PASS','b':'EXECUTED_PASS','c':'RETAINED_PASS'}


def test_graph_contract_requires_review_and_no_standalone_bypass(scenario):
    root, store, base, contracts, reviews, invoke=graph_fixture(scenario)
    with pytest.raises(vm.DeterministicRefusal,match='STANDALONE_GATE_REQUIRED'):
        run(scenario,base,review=reviews['b'])
    with pytest.raises(e.InputRefusal,match='GRAPH_REVIEW_PIN_REQUIRED'):
        invoke(mutate=lambda policy,plan:policy.update(integration_gates=['c']))
    current=contracts[:2]; policies={k:reviews[k] for k in ('a','b')}
    with pytest.raises(e.InputRefusal,match='REMOVED_GATE_REVIEW_REQUIRED'):
        invoke(current=current,policies=policies)
    result=invoke(current=current,policies=policies,retire={'c':{'reason':'reviewed retirement','replacement':None}})
    assert result['local_coverage_complete'] and set(states(result))=={'a','b'}
    with pytest.raises(q.Refusal,match='CAMPAIGN_BUSY'):
        with q.lock(store): invoke()
