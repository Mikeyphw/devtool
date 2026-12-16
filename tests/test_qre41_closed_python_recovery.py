"""Actual publication interruption of closed source-language gates."""
import signal

import pytest

from devtool import local_source_qualification as q
from devtool import qualification_guest_gate as guest
from devtool import qualification_deterministic_runtime as vm
from devtool import qualification_effective_inputs as e
from test_qre41_crash_recovery import child, pytestmark  # noqa: F401
from test_qre41_guest_gate import scenario, runtime, options, commit  # noqa: F401


@pytest.mark.parametrize('after', [False, True])
@pytest.mark.parametrize('abi', [vm.PYTHON_ABI, vm.JAVASCRIPT_ABI])
def test_closed_source_final_attempt_publication_sigkill(scenario, after, abi, monkeypatch):
    root, store, _, template, node = scenario
    if abi == vm.PYTHON_ABI:
        entry, path_name = 'source.py', 'python'
        source=b'''from devtool import read_text, emit
from importlib import import_module

def qualify():
    emit(import_module(read_text("virtual/selector")).value)
    return 0
'''
        module_name, module = 'plugin.py', b'value = "verified source"\n'
    else:
        entry, path_name = 'source.js', 'javascript'
        source=b'''const d=require("devtool");module.exports=()=>{
    d.emit(require(d.readText("virtual/selector")+".js").value);return 0;
};'''
        module_name, module = 'plugin.js', b'exports.value="verified source";'
    (root/entry).write_bytes(source)
    (root/path_name).mkdir(); (root/path_name/module_name).write_bytes(module)
    target=commit(root,'closed source recovery')
    review={**template,'module':entry,'paths':[path_name],'abi':abi,'fuel':20000,
            'virtual':{'selector':b'plugin'.hex()}}
    path=root.parent/'review.json'; path.write_bytes(q.canonical(review)); pin=e.digest(review)
    scope=guest._scope(store,review); victim=scope/'attempt-000001/result.json'
    monkeypatch.setattr(guest,'MAX_ATTEMPTS',1)
    code='''from devtool import qualification_guest_gate as guest, local_source_qualification as q
from pathlib import Path
import json,os,signal,sys
root,store,review_path,node,victim=map(Path,sys.argv[1:6]); pin,target,after=sys.argv[6:9]
review=json.loads(review_path.read_bytes()); guest.MAX_ATTEMPTS=1
rename=q.rename_noreplace
def die(src,dst):
    if Path(dst)==victim:
        if after=='True': rename(src,dst)
        os.kill(os.getpid(),signal.SIGKILL)
    return rename(src,dst)
q.rename_noreplace=die
guest.run(root,target,store,review,pin,node=node)
'''
    proc=child(code,root,store,path,node,victim,pin,target,after)
    try:
        assert proc.wait(timeout=120)==-signal.SIGKILL
        intent=q.read(victim.parent/'intent.json')
        history,_=guest._history(scope)
        if after:
            assert victim.is_file() and victim.stat().st_nlink==1 and history[-1][1] is not None
            original=q.read(victim)
            with pytest.raises(vm.DeterministicRefusal,match='ATTEMPT_LIMIT'):
                guest.run(root,target,store,review,pin,node=node)
        else:
            assert not victim.exists() and history[-1][1] is None
            stage=list(victim.parent.glob('.publish-result.json-*')); assert len(stage)==1
            original=q.read(stage[0])
            resumed=guest.run(root,target,store,review,pin,node=node)
            assert resumed['qualification_passed']
            assert bytes.fromhex(resumed['receipt']['result']['output'])==b'verified source'
        assert q.read(victim)==original and q.read(victim.parent/'intent.json')==intent
        assert not (scope/'attempt-000002').exists()
    finally:
        if proc.poll() is None: proc.kill(); proc.wait()
