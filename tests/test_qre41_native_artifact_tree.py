"""Actual isolated Make build, multi-file propagation and archive refusal."""
from copy import deepcopy
import io
import subprocess
import sys
import tarfile

import pytest

from devtool import qualification_artifact_tree as artifacts
from devtool import qualification_effective_inputs as e
from devtool import qualification_guest_gate as guest
from devtool import qualification_native_gate as native
from devtool import qualification_selective_invalidation as graph
from devtool import local_source_qualification as q
from test_qre41_native_build_isolation import (native_runtime, compiler, scenario, toolchain, make, initialize, commit, states)
from test_qre41_native_build_extended import linking_chain, policy
from test_qre41_guest_gate import runtime, options  # noqa: F401


def archive(rows, format=tarfile.USTAR_FORMAT):
    output=io.BytesIO()
    with tarfile.open(fileobj=output,mode='w',format=format) as stream:
        for name,kind,data in rows:
            item=tarfile.TarInfo(name);item.type=kind
            if kind==tarfile.REGTYPE: item.size=len(data)
            elif kind in (tarfile.SYMTYPE,tarfile.LNKTYPE): item.linkname=data.decode()
            stream.addfile(item,io.BytesIO(data) if kind==tarfile.REGTYPE else None)
    return output.getvalue()


@pytest.mark.parametrize('rows', [
    [('../escape',b'0',b'x')], [('/absolute',b'0',b'x')],
    [('.git/config',b'0',b'x')], [('a',b'2',b'/host')], [('a',b'1',b'b')],
    [('a',b'6',b'')], [('a',b'3',b'')], [('a',b'0',b'x'),('a',b'0',b'y')],
    [('a',b'0',b'x'),('a/b',b'0',b'y')], [('a/b',b'0',b'y')],
    [('a/b',b'0',b'x'),('a',b'0',b'y')], [('empty',b'5',b'')],
])
def test_archive_rejects_unsafe_roster(rows):
    with pytest.raises(e.InputRefusal,match='ARTIFACT_TREE|INVALID_INPUT_PATH'):
        artifacts.decode(archive(rows))


def test_archive_rejects_noncanonical_and_tampered_stream():
    raw=archive([('obj',b'5',b''),('obj/a',b'0',b'abc')])
    manifest,files=artifacts.decode(raw)
    assert files=={'obj/a':b'abc'}
    assert manifest['entries'][0]['kind']=='directory'
    proof={'material_sha256':'0'*64,'receipt_sha256':'1'*64,'output':raw.hex(),'artifact_tree':manifest}
    assert artifacts.slots('build',proof)['prerequisite/build/artifacts/obj/a']==b'abc'
    with pytest.raises(e.InputRefusal,match='EVIDENCE_CHANGED'):
        artifacts.slots('build',{**proof,'artifact_tree':{}})
    bad=bytearray(raw);bad[-1]=1
    for data in (bytes(bad),raw[:1024],raw+b'\0'*artifacts.MAX_ARCHIVE,archive([('x'*110,b'0',b'x')],tarfile.GNU_FORMAT)):
        with pytest.raises(e.InputRefusal): artifacts.decode(data)


def test_real_make_multi_artifact_link_and_guest(scenario,native_runtime,linking_chain):
    root,store,_,template,node=initialize(scenario)
    (root/'input.c').write_text('''#ifdef MAIN
extern int answer(void); extern int puts(const char *);
int main(void) { if(answer()!=42)return 1; puts("tree-linked");return 0; }
#else
int answer(void) { return 42; }
#endif
''')
    (root/'Makefile').write_text('''all: /tmp/out/obj/main.o /tmp/out/obj/answer.o
/tmp/out/obj/main.o: /src/input.c
\t/usr/bin/gcc -nostdinc -DMAIN -c $< -o $@
/tmp/out/obj/answer.o: /src/input.c
\t/usr/bin/gcc -nostdinc -c $< -o $@
''')
    (root/'check.py').write_text('''from devtool import read_text, read_bytes, emit
def qualify():
    assert read_text("prerequisite/link/output") == "tree-linked\\n"
    assert read_bytes("prerequisite/build/artifacts/obj/main.o")[0] == 127
    assert read_bytes("prerequisite/build/artifacts/obj/answer.o")[0] == 127
    assert read_text("prerequisite/build/artifacts/meta/version") == "42"
    emit("multiple artifacts verified")
    return 0
''')
    base=commit(root,'parallel Make artifact tree')
    chain={**linking_chain,**toolchain({f'/usr/bin/{name}':f'/usr/bin/{name}' for name in ('make','tar','mkdir')})}
    argv=['/bin/sh','-c','/usr/bin/mkdir -p /tmp/out/obj /tmp/out/meta && /usr/bin/make -j2 --jobserver-style=pipe -f /src/Makefile >&2 && printf 42 > /tmp/out/meta/version && /usr/bin/tar --format=ustar -cf - -C /tmp/out obj meta']
    review,_,request=make(root,store,base,template,node,native_runtime,chain,argv)
    req=request(); contracts=req['graph_review']['gates']; reviews=req['reviews']
    contracts[0]['paths']=['input.c','Makefile'];review['paths']=['input.c','Makefile'];review['execution']['paths']=review['paths']
    review['execution']['artifact_output']=artifacts.FORMAT
    payload=b'0123456789abcdef'*5120
    review['execution']['external']['data']=guest.sha(payload)
    review['execution']['argv'][2]=review['execution']['argv'][2].replace(' && /usr/bin/tar', ' && /usr/bin/cat /deps/data > /tmp/out/meta/payload && /usr/bin/tar')
    link=deepcopy(review);link.update(gate='link',requires=['build']);link['execution'].pop('artifact_output')
    link['execution']['argv']=['/bin/sh','-c','/usr/bin/gcc -fno-use-linker-plugin -no-pie /deps/prerequisite/build/artifacts/obj/main.o /deps/prerequisite/build/artifacts/obj/answer.o -o /tmp/test && /tmp/test']
    link['execution']['execution_policy']=policy(executable=True)
    link['execution']['external']['data']=guest.sha(b'data')
    contracts.insert(1,{**contracts[0],'id':'link','requires':['build']});reviews['link']=link
    contracts[-1]['requires']=['build','link'];reviews['check']['requires']=['build','link']
    plan=graph.plan(root,base,base,contracts,contracts)
    rp={**req['graph_review'],'previous_gates':contracts,'gates':contracts,'reviews':{k:e.digest(v) for k,v in reviews.items()},'plan_sha256':plan['plan_sha256']}
    def run(resume_id='tree'):
        return graph.execute_local_graph(root,store,plan,base,base,contracts,contracts,rp,e.digest(rp),reviews,node=node,
                                         external={'build':{'data':payload},'link':{'data':b'data'}},resume_id=resume_id)
    result=run();assert result['local_coverage_complete'],result
    assert states(result)=={'build':'EXECUTED_PASS','link':'EXECUTED_PASS','check':'EXECUTED_PASS'}
    proof=result['gates'][0]['direct_evidence'];manifest,files=artifacts.decode(bytes.fromhex(proof['output']))
    assert manifest==proof['artifact_tree'] and set(files)=={'obj/main.o','obj/answer.o','meta/version','meta/payload'}
    assert files['meta/payload']==payload and len(bytes.fromhex(proof['output']))>65536
    stage=guest._scope(store,link)/'attempt-000001/namespace-journal/run-000001/rootfs/deps/prerequisite/build'
    for name,data in files.items():
        assert (stage/'artifacts'/name).read_bytes()==data
        assert (stage/'artifacts'/name).stat().st_mode & 0o777==0o444
    assert q.load(stage/'artifact-manifest')==manifest
    assert run()==result
    # Independent native execution never grants retention, even when actual
    # object bytes are identical. Its downstream consumers execute again.
    second=run('fresh-tree');assert second['local_coverage_complete'],second
    assert states(second)==states(result)
    assert second['gates'][0]['direct_evidence']['origin_sha256']!=proof['origin_sha256']


def test_malformed_native_archive_cannot_credit_success(scenario,native_runtime,compiler):
    root,store,base,template,node=initialize(scenario)
    review,run,_=make(root,store,base,template,node,native_runtime,compiler,['/bin/sh','-c','printf not-an-archive'],consumer=False)
    review['execution']['artifact_output']=artifacts.FORMAT
    result=run();assert not result['local_coverage_complete'],result
    assert states(result)=={'build':'REFUSED'}
    assert 'ARTIFACT_TREE_SIZE' in result['gates'][0]['result']['reason']


def test_artifact_tree_sigkill_before_graph_credit(scenario,native_runtime,compiler,tmp_path):
    root,store,_,template,node=initialize(scenario)
    (root/'check.py').write_text('from devtool import read_text, emit\ndef qualify():\n    assert read_text("prerequisite/build/artifacts/file") == "artifact"\n    emit("resumed")\n    return 0\n')
    base=commit(root,'artifact receipt recovery')
    chain={**compiler,**toolchain({'/usr/bin/tar':'/usr/bin/tar'})}
    argv=['/bin/sh','-c','printf artifact > /tmp/file && /usr/bin/tar --format=ustar -cf - -C /tmp file']
    review,run,request=make(root,store,base,template,node,native_runtime,chain,argv)
    review['execution']['artifact_output']=artifacts.FORMAT
    raw=q.canonical(request()); path=tmp_path/'request.json';path.write_bytes(raw)
    script="""import os,signal,sys
from devtool import qualification_graph_session as session
from devtool import qualification_native_build as build
old=build.execute
def interrupt(*args,**kwargs):
    old(*args,**kwargs)
    os.kill(os.getpid(),signal.SIGKILL)
build.execute=interrupt
session.execute(*sys.argv[1:])
"""
    proc=subprocess.run([sys.executable,'-B','-c',script,str(root),str(path),guest.sha(raw),'artifact-crash'],capture_output=True,timeout=90)
    assert proc.returncode==-9,proc.stderr.decode(errors='replace')
    journal=guest._scope(store,review)/'attempt-000001/namespace-journal'
    prior=q.read(journal/'run-000001/execution.json')
    assert not (journal.parent/'result.json').exists()
    result=run(resume_id='artifact-crash');assert result['local_coverage_complete'],result
    assert q.read(journal/'run-000001/execution.json')==prior
    assert (journal/'run-000002/execution.json').is_file()
    assert run(resume_id='artifact-crash')==result
