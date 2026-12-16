"""Actual closed Python source, dynamic package imports and graph execution."""
import subprocess
import sys

import pytest

from devtool import qualification_deterministic_runtime as vm
from devtool import qualification_effective_inputs as e
from devtool import qualification_guest_gate as guest
from devtool import qualification_selective_invalidation as graph
from test_qre41_guest_gate import scenario, runtime, options, commit, states  # noqa: F401
from test_qre20_local_source_qualification import worker  # noqa: F401

ENTRY = b'''from importlib import import_module
from devtool import read_text, emit

def qualify():
    selected = read_text("virtual/selector")
    plugin = import_module(selected)
    assert plugin == import_module(selected)
    import plugins.alpha as alpha
    from plugins import helper
    assert alpha == import_module(".alpha", "plugins")
    assert helper.adjust(-7) == -3
    total = 0
    for i in range(1, 5):
        total = total + i
    assert total == 10
    result = plugin.transform(read_text("source/data"))
    emit(result)
    return 0
'''
FILES = {
    'virtual/selector': b'plugins.alpha',
    'source/data': b'payload',
    'source/python/plugins/__init__.py': b'from . import helper\n',
    'source/python/plugins/helper.py': b'def adjust(x):\n    return x // 3\n',
    'source/python/plugins/alpha.py': b'from .helper import adjust\ndef transform(value):\n    return value + str(adjust(-7))\n',
    'source/python/plugins/beta.py': b'def transform(value):\n    return value + "B"\n',
    'source/python/unused.py': b'import os\nclass Unsupported: pass\n',
}


def execute(source, files, options, **kw):
    return vm.execute(source, files, **{**options, 'abi': vm.PYTHON_ABI, **kw})


def test_dynamic_packages_real_source_and_independent_python_oracle(options, tmp_path, monkeypatch):
    first = execute(ENTRY, FILES, options)
    assert first['qualification_passed'] and bytes.fromhex(first['result']['output']) == b'payload-3'
    # Independent CPython oracle for this *trusted fixture*, not the admission
    # adapter. The production executor never executes these sources natively.
    for name, data in FILES.items():
        if name.startswith('source/python/'):
            target = tmp_path / name.removeprefix('source/python/')
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
    (tmp_path/'devtool.py').write_text('def read_text(path):\n    return {"virtual/selector":"plugins.alpha", "source/data":"payload"}[path]\ndef emit(value):\n    print(value,end="")\n')
    (tmp_path/'entry.py').write_bytes(ENTRY + b'\nraise SystemExit(qualify())\n')
    oracle = subprocess.run([sys.executable, '-E', '-B', str(tmp_path/'entry.py')], cwd=tmp_path, capture_output=True, check=True)
    assert bytes.fromhex(first['result']['output']) == oracle.stdout
    # An ambient module and data file deliberately conflict with reviewed slots.
    (tmp_path/'plugins/alpha.py').write_text('def transform(value): return "ambient"\n')
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('PYTHONPATH', str(tmp_path))
    monkeypatch.setenv('NODE_OPTIONS', '--invalid')
    assert vm.verify_fresh(first, ENTRY, dict(reversed(list(FILES.items()))), **options, abi=vm.PYTHON_ABI) == first
    alternate = execute(ENTRY, {**FILES, 'virtual/selector': b'plugins.beta'}, options)
    assert bytes.fromhex(alternate['result']['output']) == b'payloadB'
    with pytest.raises(vm.DeterministicRefusal, match='PYTHON_IMPORT_UNDECLARED'):
        execute(ENTRY, {**FILES, 'virtual/selector': b'os'}, options)
    with pytest.raises(vm.DeterministicRefusal, match='PYTHON_IMPORTED_SOURCE_REFUSED'):
        execute(ENTRY, {**FILES, 'virtual/selector': b'unused'}, options)


def test_virtual_ambient_controls_and_failure(options):
    source = b'''from devtool import clock_ns, entropy_u32, read_bytes, emit

def qualify():
    assert clock_ns() == 123456789
    assert clock_ns() == 123457789
    assert entropy_u32() >= 0
    value = read_bytes("source/data")
    assert value[-1] == 255
    emit(value + b"!")
    return 0
'''
    files = {'source/data': b'\x00\xff'}
    first = execute(source, files, options)
    assert first['qualification_passed'] and first['result']['clock_reads'] == 2 and first['result']['entropy_reads'] == 1
    assert bytes.fromhex(first['result']['output']) == b'\x00\xff!'
    assert vm.verify_fresh(first, source, files, **options, abi=vm.PYTHON_ABI) == first
    failure = execute(b'def qualify():\n    assert False\n    return 0\n', {}, options)
    assert not failure['qualification_passed'] and failure['result']['status'] == 1
    with pytest.raises(vm.DeterministicRefusal, match='PYTHON_FILE_UNDECLARED'):
        execute(source, {}, options)


@pytest.mark.parametrize('source,reason', [
    (b'import os\ndef qualify(): return 0\n', 'PYTHON_IMPORT_UNDECLARED'),
    (b'def qualify():\n    open("/etc/passwd")\n    return 0\n', 'PYTHON_NAME_UNDECLARED'),
    (b'def qualify():\n    eval("1+1")\n    return 0\n', 'PYTHON_NAME_UNDECLARED'),
    (b'def qualify():\n    return (1).__class__\n', 'PYTHON_IDENTIFIER_REFUSED'),
    (b'def qualify():\n    return (1).constructor\n', 'PYTHON_ATTRIBUTE_REFUSED'),
    (b'def qualify():\n    from devtool import read_bytes\n    read_bytes("../outside")\n    return 0\n', 'PYTHON_FILE_PATH_REFUSED'),
    (b'def qualify():\n    from importlib import import_module\n    import_module("../os")\n    return 0\n', 'PYTHON_IMPORT_NAME_REFUSED'),
    (b'def qualify():\n    while True: pass\n', 'FUEL_EXHAUSTED'),
    (b'def qualify():\n    return qualify()\n', 'PYTHON_CALL_DEPTH'),
    (b'return 0\ndef qualify(): return 0\n', 'PYTHON_SOURCE_INVALID'),
    (b'value = 1\ndef qualify():\n    assert value\n    value = 2\n    return 0\n', 'PYTHON_UNBOUND_LOCAL'),
    (b'def qualify():\n    return 9223372036854775807 + 1\n', 'PYTHON_INTEGER_LIMIT'),
])
def test_refuse_ambient_or_unsupported_execution(source, reason, options):
    with pytest.raises(vm.DeterministicRefusal, match=reason):
        execute(source, {}, options, fuel=500)


def test_namespace_collisions_and_missing_package(options):
    source = b'import pkg.child\ndef qualify(): return 0\n'
    files = {'source/python/pkg/child.py': b'pass\n'}
    with pytest.raises(vm.DeterministicRefusal, match='PYTHON_IMPORT_UNDECLARED'):
        execute(source, files, options)
    with pytest.raises(vm.DeterministicRefusal, match='PYTHON_MODULE_NAMESPACE_CONFLICT'):
        execute(source, {**files, 'source/python/pkg.py': b'pass\n', 'source/python/pkg/__init__.py': b'pass\n'}, options)
    with pytest.raises(vm.DeterministicRefusal, match='PYTHON_RESERVED_MODULE'):
        execute(source, {'source/python/importlib.py': b'pass\n'}, options)


def test_graph_cross_tree_dynamic_imports_and_failure(scenario):
    root, store, _, policy, node = scenario
    (root/'qualify.py').write_bytes(ENTRY)
    for name, data in FILES.items():
        if name.startswith('source/'):
            path = root/name.removeprefix('source/')
            path.parent.mkdir(parents=True, exist_ok=True); path.write_bytes(data)
    policy = {**policy, 'module':'qualify.py', 'paths':['python','data'], 'abi':vm.PYTHON_ABI,
              'virtual':{'selector':FILES['virtual/selector'].hex()}, 'fuel':20000}
    base = commit(root,'closed Python workload')
    gates=[{'id':policy['gate'],'paths':policy['paths'],'profile':'deterministic-guest','requires':[],'resources':[]}]
    def run(target, *, fresh=False, resume_id=None):
        plan=graph.plan(root,base,target,gates,gates)
        review={'schema':graph.GRAPH_REVIEW,'repository':policy['repository'],'repository_id':policy['repository_id'],
                'previous_gates':gates,'gates':gates,'reviews':{policy['gate']:e.digest(policy)},'retired_gates':{},
                'integration_gates':[],'plan_sha256':plan['plan_sha256']}
        return graph.execute_local_graph(root,store,plan,base,target,gates,gates,review,e.digest(review),
                                         {policy['gate']:policy},node=node,fresh=fresh,resume_id=resume_id)
    first=run(base)
    assert first['local_coverage_complete'], first
    original=first['gates'][0]['result']['receipt']
    (root/'notes').write_text('unrelated'); target=commit(root,'unrelated')
    retained=run(target,resume_id='closed-python-graph')
    assert states(retained)=={policy['gate']:'RETAINED_PASS'}
    assert run(target,resume_id='closed-python-graph')==retained
    independent=run(target,fresh=True)
    assert independent['gates'][0]['result']['receipt']==original
    (root/'python/plugins/helper.py').write_text('def adjust(x):\n    return -2\n')
    failed=run(commit(root,'changed transitive runtime import'))
    assert states(failed)=={policy['gate']:'EXECUTED_FAIL'} and not failed['local_coverage_complete']
    history,_=guest._history(guest._scope(store,policy))
    assert history[-1][0]['effective']['runtime_boundary']['abi']==vm.PYTHON_ABI
    (root/'python/plugins/helper.py').write_bytes(FILES['source/python/plugins/helper.py'])
    repaired=run(commit(root,'restore transitive import'))
    assert states(repaired)=={policy['gate']:'EXECUTED_PASS'}


def test_explicit_import_map_requires_exact_slots(options):
    source = b'''from importlib import import_module
from devtool import emit

def qualify():
    plugin = import_module("built")
    emit(plugin.value)
    return 0
'''
    files = {'external/build.py': b'value = "external"\n', 'prerequisite/build/output': b'value = "generated"\n'}
    mapping = {'built': {'slot':'prerequisite/build/output','package':False}}
    result = execute(source, files, options, python_imports=mapping)
    assert bytes.fromhex(result['result']['output']) == b'generated'
    changed = execute(source, files, options, python_imports={'built': {'slot':'external/build.py','package':False}})
    assert changed['request_sha256'] != result['request_sha256'] and bytes.fromhex(changed['result']['output']) == b'external'
    with pytest.raises(vm.DeterministicRefusal, match='PYTHON_IMPORT_SLOT_UNDECLARED'):
        execute(source, {}, options, python_imports=mapping)
    with pytest.raises(vm.DeterministicRefusal, match='PYTHON_MODULE_NAMESPACE_CONFLICT'):
        execute(source, {**files,'source/python/built.py':b'pass\n'}, options, python_imports=mapping)


def test_generated_python_entry_and_runtime_import_graph(scenario):
    root, store, _, template, node = scenario
    (root/'build.py').write_bytes(b'from devtool import read_bytes, emit\ndef qualify():\n    emit(read_bytes("source/program"))\n    return 0\n')
    (root/'program').write_bytes(b'value = "generated plugin"\n')
    (root/'entry_source').write_bytes(b'from importlib import import_module\nfrom devtool import emit, read_text\ndef qualify():\n    emit(import_module(read_text("virtual/selector")).value)\n    return 0\n')
    (root/'entry_build.py').write_bytes(b'from devtool import read_bytes, emit\ndef qualify():\n    emit(read_bytes("source/entry_source"))\n    return 0\n')
    base=commit(root,'generated Python entry and plugin')
    contracts=[{'id':gid,'paths':paths,'requires':requires,'resources':[],'profile':'deterministic-guest'}
               for gid,paths,requires in [('build',['program'],[]),('entry',['entry_source'],[]),('check',['inputs'],['build','entry'])]]
    reviews={g['id']:{**template,'gate':g['id'],'paths':g['paths'],'requires':g['requires'],'abi':vm.PYTHON_ABI,'fuel':20000,
                      'module':{'build':'build.py','entry':'entry_build.py','check':{'prerequisite':'entry'}}[g['id']]} for g in contracts}
    reviews['check'].update(virtual={'selector':b'built'.hex()},python_imports={'built':{'slot':'prerequisite/build/output','package':False}})
    def run(target, fresh=False, resume_id=None):
        plan=graph.plan(root,base,target,contracts,contracts)
        review={'schema':graph.GRAPH_REVIEW,'repository':template['repository'],'repository_id':template['repository_id'],
                'previous_gates':contracts,'gates':contracts,'reviews':{k:e.digest(v) for k,v in reviews.items()},
                'retired_gates':{},'integration_gates':[],'plan_sha256':plan['plan_sha256']}
        return graph.execute_local_graph(root,store,plan,base,target,contracts,contracts,review,e.digest(review),reviews,
                                         node=node,fresh=fresh,resume_id=resume_id)
    result=run(base,resume_id='python-generated')
    rows={r['id']:r for r in result['gates']}
    assert result['local_coverage_complete'] and bytes.fromhex(rows['check']['direct_evidence']['output'])==b'generated plugin'
    assert run(base,resume_id='python-generated')==result
    (root/'program').write_bytes(b'value = "changed plugin"\n'); target=commit(root,'generated plugin changed')
    changed=run(target)
    assert states(changed)=={'build':'EXECUTED_PASS','entry':'RETAINED_PASS','check':'EXECUTED_PASS'}
    assert bytes.fromhex(next(r for r in changed['gates'] if r['id']=='check')['direct_evidence']['output'])==b'changed plugin'


def test_native_campaign_output_consumed_by_python(tmp_path, worker, runtime, options):
    from test_qre41_mixed_graph import make_mixed
    source=b'''from devtool import read_bytes, read_text, emit

def qualify():
    actual = read_bytes(read_text("virtual/selector"))
    assert actual[0] == 123
    emit(actual)
    return 0
'''
    run, _, _, _, _, _ = make_mixed(tmp_path,worker,runtime,options,consumer_module=source,consumer_abi=vm.PYTHON_ABI)
    first=run(resume_id='closed-python-native')
    assert first['local_coverage_complete'], first
    assert first['gates'][2]['direct_evidence']['output']==first['gates'][1]['direct_evidence']['output']
    assert run(resume_id='closed-python-native')==first
    second=run()
    assert states(second)=={'a':'RETAINED_PASS','b':'EXECUTED_PASS','c':'EXECUTED_PASS'}


def test_parser_observation_change_refuses_before_execution(options, monkeypatch):
    observe=vm._parser_identity
    calls=[]
    def changed():
        value=observe();calls.append(value)
        if len(calls)==3:
            return {**value,'python_ast_sha256':'0'*64}
        return value
    monkeypatch.setattr(vm,'_parser_identity',changed)
    with pytest.raises(vm.DeterministicRefusal,match='PYTHON_PARSER_CHANGED'):
        execute(b'def qualify(): return 0\n',{},options)
    assert len(calls)==3
