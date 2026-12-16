"""Real controller SIGKILL boundaries and process-tree cleanup; OCI fixture only."""
import json
import os
from pathlib import Path
import signal
import sys

import pytest

from devtool import local_source_qualification as q
from devtool import qualification_effective_inputs as e
from devtool import qualification_guest_gate as guest
from devtool import qualification_graph_session as session
from devtool import qualification_selective_invalidation as graph
from devtool import qualification_runtime_envelope as oci
from test_qre41_crash_recovery import child, wait_for, pytestmark  # noqa: F401
from test_qre41_guest_gate import scenario, runtime, options, graph_fixture, git, commit  # noqa: F401
from test_qre41_runtime_envelope import inspect_fixture


@pytest.mark.parametrize('boundary', ['producer-before', 'producer-after', 'graph-before', 'graph-after'])
def test_actual_guest_output_publication_sigkill(scenario, boundary, monkeypatch):
    monkeypatch.setattr(guest, 'MAX_ATTEMPTS', 1)
    root, store, base, contracts, policies, _ = graph_fixture(scenario)
    review = scenario[3]
    plan = graph.plan(root, base, base, contracts, contracts)
    policy = {'schema': graph.GRAPH_REVIEW, 'repository':review['repository'],
              'repository_id':review['repository_id'], 'previous_gates':contracts, 'gates':contracts,
              'reviews':{k:e.digest(v) for k,v in policies.items()}, 'retired_gates':{},
              'integration_gates':[], 'plan_sha256':plan['plan_sha256']}
    request = {'schema':session.SCHEMA, 'base':base, 'target':base, 'store':str(store),
               'node':str(scenario[4]), 'plan':plan, 'graph_review':policy, 'graph_pin':e.digest(policy),
               'reviews':policies, 'external':{}, 'lanes':[], 'fresh':False}
    request_path = root.parent/'request.json'; request_path.write_bytes(q.canonical(request))
    pin = guest.sha(request_path.read_bytes())
    producer = store/e.digest({k:policies['a'][k] for k in ('repository','repository_id','gate')})/'attempt-000001'
    graph_dir = store/e.digest({'repository':review['repository'],'repository_id':review['repository_id'],
                               'gate':'$graph'})/'attempt-000001'
    victim = (producer if boundary.startswith('producer') else graph_dir)/'result.json'
    code = '''from devtool import qualification_graph_session as session, local_source_qualification as q, qualification_guest_gate as guest
from pathlib import Path
import os,signal,sys
guest.MAX_ATTEMPTS=1
rename=q.rename_noreplace
victim=Path(sys.argv[4]); after=sys.argv[5]=='True'
def die(src,dst):
    if Path(dst)==victim:
        if after: rename(src,dst)
        os.kill(os.getpid(),signal.SIGKILL)
    return rename(src,dst)
q.rename_noreplace=die
session.execute(Path(sys.argv[1]),Path(sys.argv[2]),sys.argv[3],'crash-output')
'''
    proc = child(code, root, request_path, pin, victim, boundary.endswith('after'))
    try:
        assert proc.wait(timeout=120) == -signal.SIGKILL
        assert (victim.parent/'intent.json').is_file()
        if boundary.endswith('after'):
            assert victim.is_file() and victim.stat().st_nlink == 1
            original = q.read(victim)
        else:
            assert not victim.exists()
            staged = list(victim.parent.glob('.publish-result.json-*'))
            assert len(staged) == 1
            original = q.read(staged[0])
            history,_ = guest._history(victim.parent.parent)
            assert history[-1][1] is None
        if boundary.startswith('graph'):
            producer_original = q.read(producer/'result.json')
        result = session.execute(root, request_path, pin, 'crash-output')
        assert result['local_coverage_complete'] and not result['hosted_qualified']
        assert result['gates'][0]['direct_evidence']['output'] == '41'
        assert result['gates'][1]['qualification_credit']
        assert q.read(victim) == original
        assert not list(victim.parent.glob('.publish-result.json-*'))
        assert not (victim.parent.parent/'attempt-000002').exists()
        if boundary.startswith('graph'):
            assert q.read(producer/'result.json') == producer_original
        assert session.execute(root, request_path, pin, 'crash-output') == result
    finally:
        if proc.poll() is None: proc.kill(); proc.wait()


@pytest.mark.parametrize('kill_controller', [True, False])
def test_subreaper_stops_double_fork_setsid(tmp_path, kill_controller):
    from devtool.process_identity import observe_process
    directory = q.private(tmp_path/'lease', create=True)
    escaped = '''import os,sys,time
from pathlib import Path
if os.fork(): os._exit(0)
os.setsid()
if os.fork(): os._exit(0)
pid=os.getpid()
start=Path(f'/proc/{pid}/stat').read_text().rpartition(')')[2].split()[19]
Path(sys.argv[1]).write_text(f'{pid} {start}')
time.sleep(120)
'''
    workload = '''import subprocess,sys,time
from pathlib import Path
subprocess.Popen([sys.executable,'-c',sys.argv[2],sys.argv[1]],start_new_session=True).wait()
while not Path(sys.argv[1]).exists(): time.sleep(.01)
if sys.argv[3]=='True': time.sleep(120)
'''
    controller = '''from devtool import local_source_qualification as q, qualification_worker_guard as guard
from pathlib import Path
import os,subprocess,sys
root=Path(sys.argv[1])
with q.lock(root) as fd:
    r,w=os.pipe()
    proc=subprocess.Popen([sys.executable,'-I','-B',guard.__file__,str(fd),str(r),'',sys.executable,'-c',sys.argv[2],str(root/'pid'),sys.argv[3],sys.argv[4]],pass_fds=(fd,r),start_new_session=True)
    os.close(r)
    sys.exit(proc.wait())
'''
    proc = child(controller, directory, workload, escaped, kill_controller)
    try:
        wait_for(lambda: (directory/'pid').is_file() and len((directory/'pid').read_text().split())==2, timeout=15)
        pid, token = (directory/'pid').read_text().split(); pid=int(pid)
        if kill_controller:
            assert observe_process(pid, token) != 'dead'
            with pytest.raises(q.Refusal,match='CAMPAIGN_BUSY'):
                with q.lock(directory): pass
            proc.kill()
        assert proc.wait(timeout=15) == (-signal.SIGKILL if kill_controller else 0)
        def released():
            try:
                with q.lock(directory): return True
            except q.Refusal: return False
        wait_for(released, timeout=15)
        assert not Path(f'/proc/{pid}').exists() or observe_process(pid, token)=='dead'
    finally:
        if proc.poll() is None: proc.kill(); proc.wait()


def fixture_engine(tmp_path, *, delay=0, graph_output=False, build_clang=None, cas_input=None):
    review, _, row = inspect_fixture(tmp_path/'unused')
    if graph_output or build_clang: review['paths']=['b']
    if cas_input:
        review['paths']=['input.c']
        review['argv']=['/bin/sh','-c','test -f /deps/prerequisite/build/artifacts/large']
        row['Config']['Cmd']=['/devtool-control/check.sh',*review['argv']]
    if build_clang:
        review['argv']=['/bin/sh','-c','clang --target=wasm32 -nostdlib -O1 -Wl,--no-entry '
                        '-Wl,--export=qualify -Wl,--strip-all -Wl,--initial-memory=131072 -Wl,--max-memory=131072 '
                        '/src/b/program.c -o /tmp/module.wasm && cat /tmp/module.wasm']
        row['Config']['Cmd']=['/devtool-control/check.sh',*review['argv']]
    state = tmp_path/'engine-state.json'; log = tmp_path/'engine-events'
    # Exercise real guarded subprocess calls and a durable external engine
    # state, without claiming an actual Docker daemon/kernel qualification.
    script = tmp_path/'docker-fixture'
    script.write_text(f'#!{sys.executable}\n' + f'''import json,sys,hashlib,time,subprocess,tempfile
from pathlib import Path
state=Path({str(state)!r}); log=Path({str(log)!r}); args=sys.argv[1:]
review={review!r}; row={row!r}
def event(text):
    with log.open('a') as out: out.write(text+'\\n')
if args[:2]==['container','ls']:
    if state.exists(): print(json.loads(state.read_text())['Id'])
elif args[:2]==['image','inspect']:
    print(json.dumps([{{'Id':review['image_id'],'RepoDigests':[review['image']],'Os':'linux','Architecture':'amd64','Config':{{}}}}]))
elif args[0]=='create':
    assert not state.exists()
    if {delay!r}:
        event('create-enter'); time.sleep({delay!r})
    token=args[args.index('--label')+1].split('=',1)[1]
    row['Id']=hashlib.sha256(token.encode()).hexdigest(); row['Config']['Labels']={{{oci.OWNER_LABEL!r}:token}}
    row['Mounts']=[]
    for i,arg in enumerate(args):
        if arg=='--mount':
            fields=dict(x.split('=',1) for x in args[i+1].split(',') if '=' in x)
            row['Mounts'].append({{'Destination':fields['target'],'Source':fields['source'],'Type':'bind','RW':False,'Propagation':'rprivate'}})
    state.write_text(json.dumps(row)); event('create '+row['Id']); print(row['Id'])
elif args[:2]==['container','inspect']:
    row=json.loads(state.read_text()); assert row['Id']==args[2]; print(json.dumps([row]))
elif args[:2]==['start','--attach']:
    row=json.loads(state.read_text()); assert row['Id']==args[2]
    row['State']={{'Running':False,'Status':'exited','ExitCode':0}}; state.write_text(json.dumps(row))
    output=row['Id'].encode()
    if {graph_output!r}:
        deps=next(Path(m['Source']) for m in row['Mounts'] if m['Destination']=='/deps')
        output=(deps/'prerequisite/a/output').read_bytes()
        assert output==b'A'
        assert set(json.loads((deps/'prerequisite/a/identity').read_text()))=={{'material_sha256','receipt_sha256'}}
    if {bool(cas_input)!r}:
        deps=next(Path(m['Source']) for m in row['Mounts'] if m['Destination']=='/deps')
        artifact=deps/'prerequisite/build/artifacts/large'
        digest=hashlib.sha256()
        with artifact.open('rb') as stream:
            for chunk in iter(lambda:stream.read(65536),b''): digest.update(chunk)
        assert digest.hexdigest()=={cas_input!r} and artifact.stat().st_nlink==1
        assert not (artifact.parent/'small').exists()
        summary=json.loads((deps/'prerequisite/pytest/output').read_text())
        assert summary['covered']==1 and summary['status']=='COMPLETE_LOCAL_EVIDENCE'
        output=b'cas-verified'
    if {bool(build_clang)!r}:
        src=next(Path(m['Source']) for m in row['Mounts'] if m['Destination']=='/src')
        with tempfile.TemporaryDirectory() as scratch:
            target=Path(scratch)/'module.wasm'
            subprocess.run([{build_clang!r},'--target=wasm32','-nostdlib','-O1','-Wl,--no-entry',
                            '-Wl,--export=qualify','-Wl,--strip-all','-Wl,--initial-memory=131072','-Wl,--max-memory=131072',
                            str(src/'b/program.c'),'-o',str(target)],check=True)
            output=target.read_bytes()
    event('start '+row['Id']); sys.stdout.buffer.write({oci.MARKER!r}+output)
elif args[:2]==['rm','-f']:
    row=json.loads(state.read_text()); assert row['Id']==args[2]
    event('rm '+row['Id']); state.unlink()
else: raise AssertionError(args)
''')
    script.chmod(0o700)
    return review, script, state, log


@pytest.mark.parametrize('after', [False, True])
def test_standalone_oci_sigkill_recovers_owned_reservation(tmp_path, monkeypatch, after):
    root=tmp_path/'repo'; root.mkdir(); git(root,'init','-q','-b','main')
    git(root,'config','user.name','Fixture'); git(root,'config','user.email','fixture@example.invalid')
    (root/'inputs').mkdir(); (root/'inputs/data').write_text('data'); target=commit(root,'source')
    review, script, state, log = fixture_engine(tmp_path)
    journal=tmp_path/'oci-store'; registry=q.private(tmp_path/'registry',create=True)
    review_path=tmp_path/'review.json'; review_path.write_bytes(q.canonical(review))
    code = '''from devtool import qualification_runtime_envelope as oci, local_source_qualification as q, qualification_effective_inputs as e
from pathlib import Path
import os,signal,sys
root,review,script,journal=map(Path,sys.argv[1:5]); target=sys.argv[5]; after=sys.argv[6]=='True'
review=q.load(review); oci.shutil.which=lambda name:str(script)
oci._engine_registry=lambda:Path(sys.argv[7])
rename=q.rename_noreplace
def die(src,dst):
    if Path(dst).name=='container.json':
        if after: rename(src,dst)
        os.kill(os.getpid(),signal.SIGKILL)
    return rename(src,dst)
q.rename_noreplace=die
oci.execute(root,target,review,e.digest(review),journal_root=journal)
'''
    proc=child(code,root,review_path,script,journal,target,after,registry)
    try:
        assert proc.wait(timeout=45)==-signal.SIGKILL
        owned=json.loads(state.read_text()); cid=owned['Id']
        assert log.read_text().splitlines()==['create '+cid]
        run=next(journal.glob('*/run-000001')); assert (run/'container.json').exists()==after
        monkeypatch.setattr(oci.shutil,'which',lambda name:str(script))
        monkeypatch.setattr(oci,'_engine_registry',lambda:registry)
        # Ownership mismatch must never trigger rm, even with a valid name.
        foreign=json.loads(state.read_text()); foreign['Config']['Labels'][oci.OWNER_LABEL]='f'*32
        state.write_text(json.dumps(foreign))
        with pytest.raises(q.Refusal,match='OCI_RECOVERY_PENDING:OCI_RECOVERY_FOREIGN_RESERVATION'):
            oci.execute(root,target,review,e.digest(review),journal_root=journal)
        assert log.read_text().splitlines()==['create '+cid]
        state.write_text(json.dumps(owned))
        result=oci.execute(root,target,review,e.digest(review),journal_root=journal,_capture_output=True)
        assert result['qualification_passed'] and not result['historical_reuse_authorized']
        new_cid=bytes.fromhex(result['output']).decode(); assert new_cid!=cid
        assert log.read_text().splitlines()==['create '+cid,'rm '+cid,'create '+new_cid,'start '+new_cid,'rm '+new_cid]
        assert not state.exists() and not list(run.glob('.publish-container.json-*'))
        assert not (registry/'active.json').exists()
        assert not (run/'stage').exists()
    finally:
        if proc.poll() is None: proc.kill(); proc.wait()


def test_create_driver_survives_controller_death_and_fences_other_journal(tmp_path, monkeypatch):
    root=tmp_path/'repo'; root.mkdir(); git(root,'init','-q','-b','main')
    git(root,'config','user.name','Fixture'); git(root,'config','user.email','fixture@example.invalid')
    (root/'inputs').mkdir(); (root/'inputs/data').write_text('data'); target=commit(root,'source')
    review, script, state, log = fixture_engine(tmp_path, delay=3)
    journal=tmp_path/'oci-store'; registry=q.private(tmp_path/'registry',create=True)
    review_path=tmp_path/'review.json'; review_path.write_bytes(q.canonical(review))
    code = '''from devtool import qualification_runtime_envelope as oci, local_source_qualification as q, qualification_effective_inputs as e
from pathlib import Path
import sys
root,review,script,journal,registry=map(Path,sys.argv[1:6]); target=sys.argv[6]
review=q.load(review); oci.shutil.which=lambda name:str(script)
oci._engine_registry=lambda:registry
oci.execute(root,target,review,e.digest(review),journal_root=journal)
'''
    proc=child(code,root,review_path,script,journal,registry,target)
    try:
        wait_for(lambda: log.exists() and 'create-enter' in log.read_text(),proc)
        proc.kill(); assert proc.wait(timeout=15)==-signal.SIGKILL
        monkeypatch.setattr(oci.shutil,'which',lambda name:str(script))
        monkeypatch.setattr(oci,'_engine_registry',lambda:registry)
        with pytest.raises(q.Refusal,match='CAMPAIGN_BUSY'):
            with q.lock(registry): pass
        def released():
            try:
                with q.lock(registry): return True
            except q.Refusal: return False
        wait_for(released,timeout=30)
        run=next(journal.glob('*/run-000001'))
        owned=json.loads(state.read_text()); cid=owned['Id']
        assert q.load(run/'create-outcome.json')['id']==cid
        assert not (run/'container.json').exists()
        # A different journal must not adopt or supersede this attempt.
        with pytest.raises(q.Refusal,match='RESUME_ORIGINAL_OCI_JOURNAL'):
            oci.execute(root,target,review,e.digest(review),journal_root=tmp_path/'other-store')
        assert log.read_text().splitlines()==['create-enter','create '+cid]
        result=oci.execute(root,target,review,e.digest(review),journal_root=journal,_capture_output=True)
        assert result['qualification_passed'] and not result['historical_reuse_authorized']
        new_cid=bytes.fromhex(result['output']).decode(); assert new_cid!=cid
        assert log.read_text().splitlines()==['create-enter','create '+cid,'rm '+cid,'create-enter','create '+new_cid,'start '+new_cid,'rm '+new_cid]
        assert not (registry/'active.json').exists()
        assert not state.exists()
    finally:
        if proc.poll() is None: proc.kill(); proc.wait()


def test_uncertain_create_absence_is_not_recovery(tmp_path):
    journal=q.private(tmp_path/'journal',create=True)
    binding={'fixture':'exact'}
    run,record=oci._engine_intent(journal,[],binding)
    q.publish(run/'create-started.json',{'token':record['token']})
    q.publish(run/'create-outcome.json',{'token':record['token'],'exit_code':None,'id':None})
    calls=[]
    def command(*args):
        calls.append(args)
        assert args[:2]==('container','ls')
        return b''
    # Even at the retry limit, the journal is readable for cleanup/recovery.
    records=oci._engine_records(journal,binding,limit=1)
    review,_,_=inspect_fixture(tmp_path/'unused')
    with pytest.raises(e.InputRefusal,match='OCI_CREATE_OUTCOME_UNCERTAIN'):
        oci._cleanup_owned(command,records,review)
    assert len(calls)==1
    assert oci._create_state(run,record)==(None,True)


def test_create_journal_null_is_not_absence(tmp_path):
    journal=q.private(tmp_path/'journal',create=True)
    run,record=oci._engine_intent(journal,[],{})
    q.publish(run/'create-started.json',None)
    with pytest.raises(e.InputRefusal,match='OCI_CREATE_JOURNAL_CHANGED'):
        oci._create_state(run,record)


def test_oci_graph_output_crash_reexecutes_native_and_preserves_guest(scenario, monkeypatch):
    from devtool import qualification_native_gate as native
    root,store,base,contracts,policies,_=graph_fixture(scenario)
    review, script, state, log=fixture_engine(root.parent,graph_output=True)
    registry=q.private(root.parent/'registry',create=True)
    contracts[1]={**contracts[1],'profile':'native'}
    contracts[2]={**contracts[2],'requires':['b']}
    common={k:policies['a'][k] for k in ('repository','repository_id')}
    policies['b']={'schema':native.REVIEW,**common,'gate':'b','paths':['b'],'requires':['a'],
                   'adapter':'oci','execution':review,'preflight':None}
    policies['c']={**policies['c'],'requires':['b'],'module':'consumer.wasm'}
    plan=graph.plan(root,base,base,contracts,contracts)
    policy={'schema':graph.GRAPH_REVIEW,**common,'previous_gates':contracts,'gates':contracts,
            'reviews':{k:e.digest(v) for k,v in policies.items()},'retired_gates':{},
            'integration_gates':[],'plan_sha256':plan['plan_sha256']}
    request={'schema':session.SCHEMA,'base':base,'target':base,'store':str(store),
             'node':str(scenario[4]),'plan':plan,'graph_review':policy,'graph_pin':e.digest(policy),
             'reviews':policies,'external':{},'lanes':[],'fresh':False}
    path=root.parent/'request.json'; path.write_bytes(q.canonical(request)); pin=guest.sha(path.read_bytes())
    producer=store/e.digest({**common,'gate':'a'})/'attempt-000001/result.json'
    victim=store/e.digest({**common,'gate':'b'})/'attempt-000001/result.json'
    code='''from devtool import qualification_graph_session as session, local_source_qualification as q, qualification_runtime_envelope as oci
from pathlib import Path
import os,signal,sys
root,path=map(Path,sys.argv[1:3]); pin=sys.argv[3]; victim,script,registry=map(Path,sys.argv[4:7])
original=q.rename_noreplace
oci.shutil.which=lambda name:str(script)
oci._engine_registry=lambda:registry
def die(src,dst):
    if Path(dst)==victim: os.kill(os.getpid(),signal.SIGKILL)
    return original(src,dst)
q.rename_noreplace=die
session.execute(root,path,pin,'oci-output-crash')
'''
    proc=child(code,root,path,pin,victim,script,registry)
    try:
        assert proc.wait(timeout=120)==-signal.SIGKILL
        assert producer.is_file() and not victim.exists()
        assert not state.exists() and not (registry/'active.json').exists()
        original=q.read(producer)
        first=log.read_text().splitlines(); cid=first[0].split()[1]
        assert first==['create '+cid,'start '+cid,'rm '+cid]
        monkeypatch.setattr(oci.shutil,'which',lambda name:str(script))
        monkeypatch.setattr(oci,'_engine_registry',lambda:registry)
        result=session.execute(root,path,pin,'oci-output-crash')
        assert result['local_coverage_complete'] and not result['hosted_qualified']
        assert q.read(producer)==original
        assert result['gates'][1]['direct_evidence']['output']=='41'
        assert result['gates'][2]['qualification_credit']
        assert not result['gates'][1]['result']['receipt']['historical_reuse_authorized']
        events=log.read_text().splitlines(); new_cid=events[3].split()[1]
        assert new_cid!=cid and events==first+['create '+new_cid,'start '+new_cid,'rm '+new_cid]
        assert not list(victim.parent.glob('.publish-result.json-*'))
        assert (victim.parent/'oci-journal/run-000002/container.json').exists()
        assert (victim.parent/'oci-journal/run-000001/execution.json').is_file()
        assert result['gates'][1]['result']['execution_proof']['sequence']==2
        assert session.execute(root,path,pin,'oci-output-crash')==result
    finally:
        if proc.poll() is None: proc.kill(); proc.wait()


def test_final_standalone_guest_attempt_recovers_at_limit(scenario, monkeypatch):
    root, store, base, review, node = scenario
    monkeypatch.setattr(guest, 'MAX_ATTEMPTS', 1)
    scope = guest._scope(store, review)
    victim = scope/'attempt-000001'/'result.json'
    review_path = root.parent/'standalone-review.json'
    review_path.write_bytes(q.canonical(review))
    code = '''from devtool import qualification_guest_gate as guest, local_source_qualification as q, qualification_effective_inputs as e
from pathlib import Path
import os,signal,sys
root,store,review,node,victim=map(Path,sys.argv[1:6]); base=sys.argv[6]
guest.MAX_ATTEMPTS=1
review=q.load(review); rename=q.rename_noreplace
def die(src,dst):
    if Path(dst)==victim: os.kill(os.getpid(),signal.SIGKILL)
    return rename(src,dst)
q.rename_noreplace=die
guest.run(root,base,store,review,e.digest(review),node=node)
'''
    proc = child(code, root, store, review_path, node, victim, base)
    try:
        assert proc.wait(timeout=120) == -signal.SIGKILL
        intent = q.read(victim.parent/'intent.json')
        staged = list(victim.parent.glob('.publish-result.json-*'))
        assert len(staged)==1 and not victim.exists()
        original = q.read(staged[0])
        # A different commit cannot complete the final admitted attempt.
        (root/'notes').write_text('changed'); different = commit(root,'different')
        with pytest.raises(guest.vm.DeterministicRefusal, match='ATTEMPT_LIMIT'):
            guest.run(root,different,store,review,e.digest(review),node=node)
        assert not victim.exists()
        result = guest.run(root,base,store,review,e.digest(review),node=node)
        assert result['state']=='EXECUTED_PASS' and result['sequence']==1
        assert q.read(victim)==original and q.read(victim.parent/'intent.json')==intent
        assert not list(victim.parent.glob('.publish-result.json-*'))
        assert len(guest._history(scope)[0])==1
        with pytest.raises(guest.vm.DeterministicRefusal, match='ATTEMPT_LIMIT'):
            guest.run(root,base,store,review,e.digest(review),node=node)
        guest.revoke(store,review,e.digest(review),result['sha256'])
        assert (scope/('revoked-'+result['sha256']+'.json')).is_file()
    finally:
        if proc.poll() is None: proc.kill(); proc.wait()
