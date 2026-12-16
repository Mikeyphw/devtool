"""Actual closed CommonJS source and runtime-selected module resolution."""
import subprocess

import pytest

from devtool import qualification_deterministic_runtime as vm
from devtool import qualification_effective_inputs as e
from devtool import qualification_guest_gate as guest
from devtool import qualification_selective_invalidation as graph
from test_qre41_guest_gate import scenario, runtime, options, commit, states  # noqa: F401

ENTRY=b'''const dev = require("devtool");
function qualify() {
    const plugin = require("./plugins/" + dev.readText("virtual/selector") + ".js");
    dev.assert(plugin === require("./plugins/" + dev.readText("virtual/selector") + ".js"));
    let sum = 0;
    for (const n of [1, 2, 3, 4]) { sum += n; }
    let count = 0;
    while (count < 3) { count++; }
    dev.assert(sum === 10 && count === 3);
    dev.assert(typeof process === "undefined" || typeof process === "object");
    dev.assert(dev.clockNs() === 123456789n);
    dev.assert(dev.entropyU32() >= 0);
    dev.emit(plugin.transform(dev.readText("source/data")));
    return 0;
}
module.exports = { qualify };
'''
FILES={'virtual/selector':b'alpha','source/data':b'payload',
       'source/javascript/plugins/alpha.js':b'const helper=require("../helper.js"); exports.transform=value=>helper.decorate(value);',
       'source/javascript/plugins/beta.js':b'module.exports={transform: value=>value+"B"};',
       'source/javascript/helper.js':b'let calls=0; exports.decorate=function(value){calls++;return value+String(calls);};',
       'source/javascript/unused.js':b'class Unsupported {}'}


def execute(source, files, options, **kwargs):
    return vm.execute(source, files, **{**options, 'abi':vm.JAVASCRIPT_ABI, **kwargs})


def test_runtime_selected_commonjs_and_reference_node(options,tmp_path,monkeypatch):
    first=execute(ENTRY,FILES,options)
    assert first['qualification_passed'] and bytes.fromhex(first['result']['output'])==b'payload1'
    assert first['result']['clock_reads']==1 and first['result']['entropy_reads']==1
    # Native Node is only an independent semantic oracle for this trusted
    # fixture, never the production qualification path.
    for name,data in FILES.items():
        if name.startswith('source/javascript/'):
            target=tmp_path/name.removeprefix('source/javascript/'); target.parent.mkdir(parents=True,exist_ok=True); target.write_bytes(data)
    package=tmp_path/'node_modules/devtool'; package.mkdir(parents=True)
    (package/'index.js').write_text('exports.readText=p=>({"virtual/selector":"alpha","source/data":"payload"})[p];exports.clockNs=()=>123456789n;exports.entropyU32=()=>42;exports.assert=v=>{if(!v)throw Error("assert");};exports.emit=v=>process.stdout.write(v);')
    (tmp_path/'entry.js').write_bytes(ENTRY+b'\nprocess.exitCode=module.exports.qualify();\n')
    oracle=subprocess.run([str(options['node']),str(tmp_path/'entry.js')],cwd=tmp_path,capture_output=True,check=True)
    assert oracle.stdout==bytes.fromhex(first['result']['output'])
    (tmp_path/'plugins/alpha.js').write_text('module.exports={transform:()=>"ambient"};')
    monkeypatch.chdir(tmp_path);monkeypatch.setenv('NODE_PATH',str(tmp_path/'node_modules'));monkeypatch.setenv('NODE_OPTIONS','--invalid')
    assert vm.verify_fresh(first,ENTRY,dict(reversed(list(FILES.items()))),**options,abi=vm.JAVASCRIPT_ABI)==first
    alternate=execute(ENTRY,{**FILES,'virtual/selector':b'beta'},options)
    assert bytes.fromhex(alternate['result']['output'])==b'payloadB'
    with pytest.raises(vm.DeterministicRefusal,match='JS_SYNTAX_UNSUPPORTED'):
        execute(b'module.exports=()=>{require("./unused.js");return 0;};',FILES,options)
    absent=execute(b'module.exports=()=>typeof process==="undefined"&&typeof globalThis==="undefined"?0:1;',{},options)
    assert absent['qualification_passed']


def test_virtual_controls_and_lexical_semantics(options):
    source=b'''const dev=require("devtool");
module.exports=()=>{
  dev.assert(hoisted(2)===3);
  function hoisted(n){return n+1;}
  let total=0;
  for(const n of [1,2,3,4]){ if(n===2)continue; if(n===4)break; total+=n; }
  dev.assert(total===4);
  const bytes=dev.readBytes("source/data");
  dev.assert(bytes.length===2&&bytes[1]===255);
  dev.assert(dev.readBytes("source/data")!==bytes);
  dev.assert(dev.clockNs()===123456789n&&dev.clockNs()===123457789n);
  dev.emit(bytes);return 0;
};'''
    files={'source/data':b'\x00\xff'}
    first=execute(source,files,options)
    assert first['qualification_passed'] and first['result']['output']=='00ff'
    assert vm.verify_fresh(first,source,files,**options,abi=vm.JAVASCRIPT_ABI)==first
    failed=execute(b'const d=require("devtool");module.exports=()=>{d.assert(false);return 0;};',{},options)
    assert not failed['qualification_passed'] and failed['result']['status']==1


@pytest.mark.parametrize('source,reason',[
    (b'module.exports=()=>{require("fs");return 0;};','JS_IMPORT_UNDECLARED'),
    (b'module.exports=()=>{require("node:fs");return 0;};','JS_IMPORT_NAME_REFUSED'),
    (b'module.exports=()=>{require("../outside.js");return 0;};','JS_IMPORT_PATH_ESCAPE'),
    (b'module.exports=()=>{require("./devtool");return 0;};','JS_IMPORT_UNDECLARED'),
    (b'module.exports=()=>{return process.exit(0);};','JS_NAME_UNDECLARED'),
    (b'module.exports=()=>{return eval("0");};','JS_NAME_UNDECLARED'),
    (b'module.exports=()=>{return Function("return 0")();};','JS_NAME_UNDECLARED'),
    (b'module.exports=()=>{return ({}).constructor;};','JS_PROPERTY_REFUSED'),
    (b'module.exports=()=>{const p="constructor";return ({})[p];};','JS_PROPERTY_REFUSED'),
    (b'module.exports=()=>{require("devtool").emit=()=>0;return 0;};','JS_PROPERTY_WRITE_REFUSED'),
    (b'module.exports=()=>{require("devtool").readBytes("/etc/passwd");return 0;};','JS_FILE_PATH_REFUSED'),
    (b'module.exports=()=>{require("devtool").readBytes("source/missing");return 0;};','JS_FILE_UNDECLARED'),
    (b'module.exports=()=>{while(true){} };','FUEL_EXHAUSTED'),
    (b'function f(){return f();}module.exports=f;','JS_CALL_DEPTH'),
    (b'module.exports=()=>{const x=1;x=2;return 0;};','JS_CONST_ASSIGNMENT'),
    (b'module.exports=()=>{let x=x;return 0;};','JS_UNINITIALIZED_BINDING'),
    (b'module.exports=()=>{let x="1";x++;return 0;};','JS_NUMERIC_TYPE_REFUSED'),
    (b'module.exports=()=>{return 9007199254740991+1;};','JS_SAFE_INTEGER_REQUIRED'),
    (b'module.exports=()=>{return 1/2;};','JS_SAFE_INTEGER_REQUIRED'),
    (b'module.exports=async()=>0;','JS_FUNCTION_SIGNATURE_REFUSED'),
])
def test_closed_commonjs_refusals(source,reason,options):
    with pytest.raises(vm.DeterministicRefusal,match=reason):
        execute(source,{},options,fuel=1000)


def test_explicit_module_slot_mapping(options):
    source=b'const d=require("devtool");module.exports=()=>{d.emit(require("built").value);return 0;};'
    files={'prerequisite/build/output':b'exports.value="generated";','external/module':b'exports.value="external";'}
    first=execute(source,files,options,javascript_imports={'built':'prerequisite/build/output'})
    assert bytes.fromhex(first['result']['output'])==b'generated'
    second=execute(source,files,options,javascript_imports={'built':'external/module'})
    assert bytes.fromhex(second['result']['output'])==b'external' and first['request_sha256']!=second['request_sha256']
    with pytest.raises(vm.DeterministicRefusal,match='JS_IMPORT_SLOT_UNDECLARED'):
        execute(source,{},options,javascript_imports={'built':'prerequisite/build/output'})
    with pytest.raises(vm.DeterministicRefusal,match='JS_MODULE_NAMESPACE_CONFLICT'):
        execute(source,{**files,'source/javascript/plugin.js':b'exports.value=0;'},options,javascript_imports={'plugin.js':'external/module'})
    with pytest.raises(vm.DeterministicRefusal,match='JS_IMPORT_MAP_SCHEMA'):
        execute(source,files,options,javascript_imports={'devtool':'external/module'})


def test_closed_js_graph_transitive_import_and_fresh_comparison(scenario):
    root,store,_,policy,node=scenario
    (root/'entry.js').write_bytes(ENTRY)
    for name,data in FILES.items():
        if name.startswith('source/'):
            p=root/name.removeprefix('source/');p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(data)
    policy={**policy,'module':'entry.js','paths':['javascript','data'],'abi':vm.JAVASCRIPT_ABI,
            'virtual':{'selector':b'alpha'.hex()},'epoch_ns':123456789,'fuel':20000}
    base=commit(root,'closed CommonJS')
    gates=[{'id':policy['gate'],'paths':policy['paths'],'profile':'deterministic-guest','requires':[],'resources':[]}]
    def run(target,fresh=False,resume_id=None):
        plan=graph.plan(root,base,target,gates,gates)
        review={'schema':graph.GRAPH_REVIEW,'repository':policy['repository'],'repository_id':policy['repository_id'],
                'previous_gates':gates,'gates':gates,'reviews':{policy['gate']:e.digest(policy)},'retired_gates':{},
                'integration_gates':[],'plan_sha256':plan['plan_sha256']}
        return graph.execute_local_graph(root,store,plan,base,target,gates,gates,review,e.digest(review),{policy['gate']:policy},node=node,fresh=fresh,resume_id=resume_id)
    first=run(base)
    assert first['local_coverage_complete'],first
    (root/'notes').write_text('unrelated');target=commit(root,'unrelated')
    retained=run(target,resume_id='js-graph')
    assert states(retained)=={policy['gate']:'RETAINED_PASS'} and run(target,resume_id='js-graph')==retained
    independent=run(target,fresh=True)
    assert independent['gates'][0]['result']['receipt']==first['gates'][0]['result']['receipt']
    (root/'javascript/helper.js').write_text('exports.decorate=value=>value+"changed";')
    changed=run(commit(root,'transitive import changed'))
    assert states(changed)=={policy['gate']:'EXECUTED_PASS'} and changed['gates'][0]['direct_evidence']['output']==b'payloadchanged'.hex()
    (root/'javascript/helper.js').write_text('exports.decorate=()=>{require("fs");};')
    refused=run(commit(root,'ambient import introduced'))
    assert states(refused)=={policy['gate']:'REFUSED'} and not refused['local_coverage_complete']


def test_cross_language_generated_javascript_source(scenario):
    root,store,_,template,node=scenario
    (root/'build.py').write_bytes(b'from devtool import read_bytes,emit\ndef qualify():\n    emit(read_bytes("source/program"))\n    return 0\n')
    (root/'program').write_bytes(b'exports.value="built by Python";')
    (root/'entry.js').write_bytes(b'const d=require("devtool");module.exports=()=>{d.emit(require(d.readText("virtual/selector")).value);return 0;};')
    base=commit(root,'Python to CommonJS')
    gates=[{'id':'build','paths':['program'],'profile':'deterministic-guest','requires':[],'resources':[]},
           {'id':'check','paths':['inputs'],'profile':'deterministic-guest','requires':['build'],'resources':[]}]
    policies={'build':{**template,'gate':'build','module':'build.py','paths':['program'],'abi':vm.PYTHON_ABI,'fuel':20000},
              'check':{**template,'gate':'check','module':'entry.js','paths':['inputs'],'requires':['build'],'abi':vm.JAVASCRIPT_ABI,'fuel':20000,
                       'virtual':{'selector':b'built'.hex()},'javascript_imports':{'built':'prerequisite/build/output'}}}
    def run(target,resume_id=None):
        plan=graph.plan(root,base,target,gates,gates)
        policy={'schema':graph.GRAPH_REVIEW,'repository':template['repository'],'repository_id':template['repository_id'],
                'previous_gates':gates,'gates':gates,'reviews':{k:e.digest(v) for k,v in policies.items()},'retired_gates':{},
                'integration_gates':[],'plan_sha256':plan['plan_sha256']}
        return graph.execute_local_graph(root,store,plan,base,target,gates,gates,policy,e.digest(policy),policies,node=node,resume_id=resume_id)
    first=run(base,resume_id='cross-language')
    assert first['local_coverage_complete'],first
    assert bytes.fromhex(first['gates'][1]['direct_evidence']['output'])==b'built by Python'
    assert run(base,resume_id='cross-language')==first
    (root/'program').write_bytes(b'exports.value="new source";');target=commit(root,'generated code changed')
    updated=run(target)
    assert states(updated)=={'build':'EXECUTED_PASS','check':'EXECUTED_PASS'}
    assert bytes.fromhex(updated['gates'][1]['direct_evidence']['output'])==b'new source'
