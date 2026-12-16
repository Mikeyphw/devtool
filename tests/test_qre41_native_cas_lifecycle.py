"""Selective bytes, streaming native staging and conservative CAS lifecycle."""
import io
import subprocess
import sys
import pytest
from devtool import qualification_artifact_tree as a
from devtool import qualification_effective_inputs as e
from devtool import qualification_guest_gate as guest
from devtool import qualification_native_gate as native
from devtool import qualification_runtime_envelope as envelope
from devtool import local_source_qualification as q
from test_qre41_native_artifact_tree import archive
from test_qre41_native_build_isolation import native_runtime, compiler, scenario, toolchain, make, initialize, commit
from test_qre41_guest_gate import runtime, options  # noqa: F401


def put(store, rows):
    raw = archive(rows)
    with q.lock(store):
        return a.ingest(store, io.BytesIO(raw), len(raw))


def proof(manifest):
    return {'output':e.canonical(manifest).hex(), 'artifact_tree':manifest,
            'material_sha256':'0'*64,'receipt_sha256':'1'*64}


def test_projection_and_streaming(tmp_path, monkeypatch):
    store = q.private(tmp_path/'store', create=True)
    large = b'z'* (5*1024**2)
    manifest = put(store,[('large',b'0',large),('small',b'0',b'yes')])
    p = proof(manifest)
    projected = a.slots('build',p,store=store,selection=['small'],budget=4096)
    assert projected['prerequisite/build/artifacts/small']==b'yes'
    assert 'prerequisite/build/artifacts/large' not in projected
    assert not any(large[:1024] in x for x in projected.values())
    assert not any('/artifacts/' in k for k in a.slots('build',p,store=store,selection=[]))
    with pytest.raises(e.InputRefusal,match='MISSING_FILE'):
        a.slots('build',p,store=store,selection=['missing'])
    with pytest.raises(e.InputRefusal,match='MATERIAL_LIMIT'):
        a.slots('build',p,store=store,budget=4096)
    old = a._object; writes=[]
    def no_materialize(*args, **kw):
        assert not kw.get('materialize')
        if kw.get('target') is not None: writes.append(args[1])
        return old(*args, **kw)
    monkeypatch.setattr(a,'_object',no_materialize)
    slots = native.materials({'build':p},store=store,review={'artifact_projection':{'build':['large']}})
    assert type(slots['prerequisite/build/artifacts/large']) is a.ObjectRef
    envelope._stage(tmp_path/'stage',slots)
    assert writes==[guest.sha(large)]
    path=tmp_path/'stage/prerequisite/build/artifacts/large'
    assert q.file_hash(path)[0]==guest.sha(large) and path.stat().st_nlink==1
    obj=store/'artifact-cas-v1'/guest.sha(large)
    assert path.stat().st_ino != obj.stat().st_ino
    obj.chmod(0o600); obj.write_bytes(b'x'*len(large)); obj.chmod(0o400)
    with pytest.raises(e.InputRefusal,match='OBJECT_CHANGED'):
        envelope._stage(tmp_path/'changed',slots)


def test_projection_rejects_ambiguous_and_legacy():
    for value in ({'other':['file']},{'build':['../x']},{'build':['x','x']},{'build':['z','a']},{'build':'x'}):
        with pytest.raises(e.InputRefusal):
            a.projection_model({'requires':['build'],'artifact_projection':value})
    raw=archive([('secret',b'0',b'not selected')]); manifest,_=a.decode(raw)
    p={**proof(manifest),'output':raw.hex()}
    with pytest.raises(e.InputRefusal,match='REQUIRES_CAS'):
        a.slots('build',p,selection=[])


def test_gc_recovery_and_exclusive_lease(tmp_path):
    store=q.private(tmp_path/'store',create=True)
    put(store,[('a',b'0',b'a'),('b',b'0',b'b')])
    root=store/'artifact-cas-v1'
    with q.lock(store):
        with pytest.raises(q.Refusal,match='CAMPAIGN_BUSY'): a.collect(store,apply=True)
    before=a.collect(store); assert len(before['unreferenced_objects'])==2 and before['reclaimable_bytes']==2
    assert len(list(root.iterdir()))==2
    script='''import os,signal,sys
from pathlib import Path
from devtool import qualification_artifact_tree as a
old=Path.unlink
def unlink(p,*args,**kwargs):
    result=old(p,*args,**kwargs)
    if p.parent.name=='artifact-cas-v1': os.kill(os.getpid(),signal.SIGKILL)
    return result
Path.unlink=unlink
a.collect(sys.argv[1],apply=True)
'''
    result=subprocess.run([sys.executable,'-B','-c',script,str(store)],capture_output=True)
    assert result.returncode==-9,result.stderr
    assert len(list(root.iterdir()))==1
    assert a.collect(store,apply=True)['reclaimable_bytes']==1
    assert a.collect(store,apply=True)['reclaimable_bytes']==0


def test_projected_guest_and_real_gc_history(scenario,native_runtime,compiler):
    root,store,_,template,node=initialize(scenario)
    (root/'check.py').write_text('from devtool import read_text, emit\ndef qualify():\n    assert read_text("prerequisite/build/artifacts/small") == "yes"\n    emit("verified")\n    return 0\n')
    base=commit(root,'projected CAS consumer')
    chain={**compiler,**toolchain({'/usr/bin/tar':'/usr/bin/tar'})}
    argv=['/bin/sh','-c','printf yes > /tmp/small && /usr/bin/cat /deps/data > /tmp/large && /usr/bin/tar --format=ustar -cf - -C /tmp large small']
    review,_,request=make(root,store,base,template,node,native_runtime,chain,argv)
    review['execution']['artifact_output']=a.CAS_FORMAT
    payload=b'x'* (5*1024**2)
    review['execution']['external']['data']=guest.sha(payload)
    req=request(); req['reviews']['check']['artifact_projection']={'build':['small']}
    from devtool import qualification_selective_invalidation as graph
    req['graph_review']['reviews']['check']=e.digest(req['reviews']['check']); req['graph_pin']=e.digest(req['graph_review'])
    def run():
        policy=req['graph_review']
        return graph.execute_local_graph(root,store,req['plan'],base,base,policy['previous_gates'],policy['gates'],policy,req['graph_pin'],req['reviews'],node=node,external={'build':{'data':payload}},resume_id='projected')
    result=run(); assert result['local_coverage_complete'],result
    orphan=put(store,[('orphan',b'0',b'orphan')])['entries'][0]['sha256']
    gc=a.collect(store,apply=True)
    assert gc['unreferenced_objects']==[orphan] and gc['retained_objects']==2
    assert run()==result
    extra=put(store,[('extra',b'0',b'extra')])['entries'][0]['sha256']
    (store/'artifact-cas-v1'/guest.sha(payload)).unlink()
    with pytest.raises(OSError): a.collect(store,apply=True)
    assert (store/'artifact-cas-v1'/extra).is_file()
