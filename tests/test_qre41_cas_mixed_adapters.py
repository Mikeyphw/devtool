"""Actual CAS producer/pytest/guest integration and inspected OCI engine fixture."""
from pathlib import Path
import shutil
import signal

import pytest

from devtool import local_source_qualification as q
from devtool import qualification_artifact_tree as a
from devtool import qualification_effective_inputs as e
from devtool import qualification_graph_session as session
from devtool import qualification_guest_gate as guest
from devtool import qualification_native_gate as native
from devtool import qualification_native_build as build
from devtool import qualification_runtime_envelope as oci
from devtool import qualification_campaign_recovery as recovery
from devtool import qualification_selective_invalidation as graph
from devtool import qualification_deterministic_runtime as vm
from test_qre41_native_build_isolation import native_runtime, toolchain
from test_qre41_guest_gate import runtime, options, commit, git, states, scenario
from test_qre20_local_source_qualification import worker, reviewed
from test_qre40_dependency_preflight import reviewed_spec, row
from test_qre41_remaining_crash_recovery import fixture_engine, child


def test_abandoned_staging_refuses_unsafe_roster(tmp_path):
    directory=q.private(tmp_path/'attempt',create=True)
    good=q.private(directory/'.graph-inputs-abcdefgh',create=True)
    (good/'partial').write_bytes(b'not published')
    bad=q.private(directory/'.graph-inputs-12345678',create=True)
    (bad/'link').symlink_to(good/'partial')
    with pytest.raises(e.InputRefusal,match='UNSAFE_INPUT_STAGING'):
        native._recover_input_staging(directory)
    assert (good/'partial').is_file()
    (bad/'link').unlink()
    published=q.private(directory/'graph-inputs',create=True)
    (published/'data').write_bytes(b'published')
    native._recover_input_staging(directory)
    assert not good.exists() and not bad.exists()
    assert (published/'data').read_bytes()==b'published'


def test_cas_native_pytest_oci_guest_recovery(tmp_path, worker, runtime, options, native_runtime, monkeypatch):
    data=b'abcde'*(512*1024)
    expected=guest.sha(data+data)
    paths=[str(Path(worker['python']).parent),*worker['path']]
    binding={**worker,'path':paths,'environment_sha256':recovery.pin(q.environment(worker['python'],paths,[]))}
    root=tmp_path/'repo'
    test_source=f'''import hashlib, os
from pathlib import Path

def test_actual_cas_bytes():
    root=Path(os.environ['DEVTOOL_GRAPH_INPUTS'])/'prerequisite/build/artifacts'
    p=root/'large'
    assert p.stat().st_size == {len(data)*2}
    assert p.stat().st_nlink == 1
    assert hashlib.sha256(p.read_bytes()).hexdigest() == {expected!r}
    assert not (root/'small').exists()
'''
    source=reviewed(root,binding,{'test_cas.py':test_source},partitions=1)
    (root/'input.c').write_text('int answer(void){return 42;}\n')
    (root/'check.py').write_text('from devtool import read_text, emit\ndef qualify():\n    assert read_text("prerequisite/oci/output") == "cas-verified"\n    emit("ok")\n    return 0\n')
    target=commit(root,'CAS mixed adapters'); base=source['base_commit']
    source.update(post_commit=target,post_tree=git(root,'rev-parse','HEAD^{tree}'))
    pre,_=reviewed_spec(source,[row('tests/test_cas.py')])
    store=q.private(tmp_path/'store',create=True)
    registry=q.private(tmp_path/'registry',create=True)
    oci_review, engine, state, log=fixture_engine(tmp_path,cas_input=expected)
    common={'repository':'fixture/partition','repository_id':1}
    chain=toolchain({'/bin/sh':'/bin/sh','/usr/bin/cat':'/usr/bin/cat','/usr/bin/tar':'/usr/bin/tar'})
    contracts=[{'id':name,'paths':paths,'requires':deps,'resources':[], 'profile':profile}
               for name,paths,deps,profile in [('build',['input.c'],[],'native'),
                   ('pytest',['tests'],['build'],'native'),('oci',['input.c'],['build','pytest'],'native'),
                   ('check',['check.py'],['oci'],'deterministic-guest')]]
    reviews={
        'build':{'schema':native.REVIEW,**common,'gate':'build','paths':['input.c'],'requires':[],
                 'adapter':build.ADAPTER,'preflight':None,'execution':{'schema':build.SCHEMA,'paths':['input.c'],
                 'external':{'data':guest.sha(data)},'environment':{},'toolchain':chain,'runtime':native_runtime,'timeout':30,
                 'argv':['/bin/sh','-c','/usr/bin/cat /deps/data /deps/data > /tmp/large && printf secret > /tmp/small && /usr/bin/tar --format=ustar -cf - -C /tmp large small'],
                 'artifact_output':a.CAS_FORMAT}},
        'pytest':{'schema':native.REVIEW,**common,'gate':'pytest','paths':['tests'],'requires':['build'],
                  'adapter':'pytest-campaign','execution':source,'preflight':pre,'artifact_projection':{'build':['large']}},
        'oci':{'schema':native.REVIEW,**common,'gate':'oci','paths':['input.c'],'requires':['build','pytest'],
               'adapter':'oci','execution':oci_review,'preflight':None,'artifact_projection':{'build':['large']}},
        'check':{'schema':guest.REVIEW,**common,'gate':'check','paths':['check.py'],'requires':['oci'],
                 'module':'check.py','abi':vm.PYTHON_ABI,'external':{},'virtual':{},'seed':'01'*32,'epoch_ns':123,
                 'fuel':20000,'runtime':runtime}}
    plan=graph.plan(root,base,target,contracts,contracts)
    policy={'schema':graph.GRAPH_REVIEW,**common,'previous_gates':contracts,'gates':contracts,
            'reviews':{k:e.digest(v) for k,v in reviews.items()},'retired_gates':{},'integration_gates':[],
            'plan_sha256':plan['plan_sha256']}
    request={'schema':session.SCHEMA,'base':base,'target':target,'store':str(store),'node':str(options['node']),
             'plan':plan,'graph_review':policy,'graph_pin':e.digest(policy),'reviews':reviews,
             'external':{'build':{'data':data.hex()}},'lanes':[],'fresh':False}
    request_path=tmp_path/'request.json'; request_path.write_bytes(q.canonical(request)); pin=guest.sha(request_path.read_bytes())
    code='''from devtool import qualification_graph_session as session, qualification_artifact_tree as a
from pathlib import Path
import os, signal, sys
old=a.write_material
def die(output,value):
    if type(value) is a.ObjectRef and '.graph-inputs-' in output.name:
        output.write(b'incomplete'); output.flush(); os.fsync(output.fileno())
        os.kill(os.getpid(),signal.SIGKILL)
    return old(output,value)
a.write_material=die
session.execute(Path(sys.argv[1]),Path(sys.argv[2]),sys.argv[3],'mixed-cas')
'''
    proc=child(code,root,request_path,pin)
    try:
        assert proc.wait(timeout=120)==-signal.SIGKILL
    finally:
        if proc.poll() is None: proc.kill(); proc.wait()
    build_dir=guest._scope(store,reviews['build'])/'attempt-000001'
    first=q.read(build_dir/'result.json')
    attempt=guest._scope(store,reviews['pytest'])/'attempt-000001'
    abandoned=list(attempt.glob('.graph-inputs-*'))
    assert len(abandoned)==1 and not (attempt/'native-epoch.json').exists()
    assert (abandoned[0]/'prerequisite/build/artifacts/large').read_bytes()==b'incomplete'
    assert a.collect(store,apply=True)['retained_objects']==2
    which=shutil.which
    monkeypatch.setattr(oci.shutil,'which',lambda name, *args, **kw: str(engine) if name=='docker' else which(name, *args, **kw))
    monkeypatch.setattr(oci,'_engine_registry',lambda:registry)
    original=a._object; streamed=[]
    def observe(*args,**kwargs):
        assert not kwargs.get('materialize'), 'native CAS staging must not allocate whole objects'
        if kwargs.get('target') is not None: streamed.append(args[1])
        return original(*args,**kwargs)
    monkeypatch.setattr(a,'_object',observe)
    result=session.execute(root,request_path,pin,'mixed-cas')
    assert result['local_coverage_complete'], str(result)[:16000]
    assert states(result)==dict.fromkeys(reviews,'EXECUTED_PASS')
    assert streamed.count(expected)==2 and len(streamed)==2
    assert not abandoned[0].exists() and q.read(build_dir/'result.json')==first
    assert not state.exists() and not (registry/'active.json').exists()
    assert len(log.read_text().splitlines())==3
    actual=next(x for x in result['gates'] if x['id']=='pytest')['result']['receipt']['actual']
    assert actual['summary']['covered']==1
    assert actual['material']['prerequisite/build/artifacts/large']==expected
    assert 'prerequisite/build/artifacts/small' not in actual['material']
    assert a.collect(store,apply=True)['retained_objects']==2
    assert session.execute(root,request_path,pin,'mixed-cas')==result
    assert len(streamed)==2 and len(log.read_text().splitlines())==3
    missing=store/'artifact-cas-v1'/guest.sha(b'secret'); missing.unlink()
    with pytest.raises(OSError): session.execute(root,request_path,pin,'mixed-cas')
    assert len(log.read_text().splitlines())==3


def test_campaign_staging_exact_directory_roster_and_modes(tmp_path):
    root=q.private(tmp_path/'graph-inputs',create=True)
    directory=q.private(root/'nested',create=True)
    path=directory/'file'; path.write_bytes(b'bytes'); path.chmod(0o400)
    expected={'nested/file':guest.sha(b'bytes')}
    native._check_material(root,expected)
    extra=q.private(root/'extra',create=True)
    with pytest.raises(e.InputRefusal,match='NATIVE_GRAPH_MATERIAL_CHANGED'):
        native._check_material(root,expected)
    extra.rmdir()
    for candidate, bad, good in [(directory,0o755,0o700),(path,0o600,0o400)]:
        candidate.chmod(bad)
        with pytest.raises(e.InputRefusal,match='NATIVE_GRAPH_MATERIAL_CHANGED'):
            native._check_material(root,expected)
        candidate.chmod(good)
    native._check_material(root,expected)


def test_cas_maximum_roster_selective_native_staging(tmp_path):
    """Large, wide manifests remain bounded even when most files aren't selected."""
    import io
    from test_qre41_native_artifact_tree import archive
    store=q.private(tmp_path/'store',create=True)
    payload=b'x'*(30*1024**2)
    rows=[('large',b'0',payload)]+[(f'f{i:04}',b'0',b'same') for i in range(a.CAS_MAX_ENTRIES-1)]
    raw=archive(rows)
    assert len(raw)<a.CAS_MAX_ARCHIVE
    with q.lock(store): manifest=a.ingest(store,io.BytesIO(raw),len(raw))
    assert len(manifest['entries'])==a.CAS_MAX_ENTRIES
    assert len(list((store/'artifact-cas-v1').iterdir()))==2
    proof={'output':e.canonical(manifest).hex(),'artifact_tree':manifest,'material_sha256':'0'*64,'receipt_sha256':'1'*64}
    slots=native.materials({'build':proof},store=store,review={'artifact_projection':{'build':['large']}})
    assert type(slots['prerequisite/build/artifacts/large']) is a.ObjectRef
    oci._stage(tmp_path/'stage',slots)
    assert a.staged_digest(tmp_path/'stage/prerequisite/build/artifacts/large')==(guest.sha(payload),len(payload))
    assert len(list((tmp_path/'stage/prerequisite/build/artifacts').iterdir()))==1
    overflow=archive(rows+[('overflow',b'0',b'x')])
    with q.lock(store), pytest.raises(e.InputRefusal,match='ARTIFACT_TREE_INVALID_PATH_OR_ROSTER'):
        a.ingest(store,io.BytesIO(overflow),len(overflow))


def test_live_cas_oci_opt_in(scenario, native_runtime):
    """Real Docker path; require the separately reviewed local image, never pull."""
    import json
    import os
    import subprocess
    from test_qre41_native_build_isolation import initialize, make
    image=os.environ.get('DEVTOOL_QRE41_OCI_IMAGE'); image_id=os.environ.get('DEVTOOL_QRE41_OCI_IMAGE_ID')
    if not image or not image_id or not shutil.which('docker'):
        pytest.skip('real reviewed OCI image and local Docker engine not supplied')
    root,store,_,template,node=initialize(scenario)
    (root/'check.py').write_text('from devtool import read_text, emit\ndef qualify():\n    assert read_text("prerequisite/oci/output") == "cas-verified"\n    emit("ok")\n    return 0\n')
    base=commit(root,'live CAS OCI test')
    chain=toolchain({'/bin/sh':'/bin/sh','/usr/bin/cat':'/usr/bin/cat','/usr/bin/tar':'/usr/bin/tar'})
    review,_,request=make(root,store,base,template,node,native_runtime,chain,['/bin/sh','-c','/usr/bin/cat /deps/data > /tmp/file && printf secret > /tmp/hidden && /usr/bin/tar --format=ustar -cf - -C /tmp file hidden'])
    data=b'actual-cas'*600000; review['execution']['external']['data']=guest.sha(data)
    review['execution']['artifact_output']=a.CAS_FORMAT
    req=request(); contracts=req['graph_review']['gates']; reviews=req['reviews']
    inspected=json.loads(subprocess.check_output(['docker','image','inspect',image_id]))[0]
    common={k:template[k] for k in ('repository','repository_id')}
    reviews['oci']={'schema':native.REVIEW,**common,'gate':'oci','paths':['input.c'],'requires':['build'],
                    'adapter':'oci','preflight':None,'artifact_projection':{'build':['file']},
                    'execution':{'schema':oci.SCHEMA,'image':image,'image_id':image_id,'paths':['input.c'],
                                 'external':{},'environment':dict(x.split('=',1) for x in inspected['Config']['Env']),
                                 'argv':['/bin/sh','-c',f'test ! -e /deps/prerequisite/build/artifacts/hidden && test "$(sha256sum /deps/prerequisite/build/artifacts/file | cut -d \' \' -f 1)" = {guest.sha(data)} && ! touch /deps/new && printf cas-verified'], 'runtime':'fresh-only'}}
    contracts.insert(1,{**contracts[0],'id':'oci','requires':['build']})
    contracts[-1]['requires']=['oci']; reviews['check']['requires']=['oci']
    plan=graph.plan(root,base,base,contracts,contracts)
    policy={**req['graph_review'],'previous_gates':contracts,'gates':contracts,'reviews':{k:e.digest(v) for k,v in reviews.items()},'plan_sha256':plan['plan_sha256']}
    result=graph.execute_local_graph(root,store,plan,base,base,contracts,contracts,policy,e.digest(policy),reviews,node=node,external={'build':{'data':data}})
    assert result['local_coverage_complete'],str(result)[:16000]
