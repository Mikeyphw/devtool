"""Batch D data and executable protocol qualification."""
import io
import json
from pathlib import Path
import stat
import subprocess
import sys
import zipfile
import pytest
from devtool import launcher_v4_package as p, launcher_v4_install as installer, launcher_v4 as ui
from devtool import launcher_v4_native as native
ROOT=Path(__file__).resolve().parents[1]
def git(root,*args):
    return subprocess.check_output(['git','-C',str(root),*args],text=True).strip()
def manifest(source='a'*40,tree='b'*40,blob='c'*40,runtime=None):
    return {'schema':'devtool.launcher-contract.v3','name':'fixture-v4','source':{'repository':'Mikeyphw/fixture','branch':'feature/data','source_sha':source,'source_tree':tree},'devtool':runtime or {'repository':'Mikeyphw/devtool','source_sha':'d'*40,'source_tree':'e'*40,'schema_blob':'f'*40,'module_blob':'1'*40,'runtime_compatibility':{'major':3,'minimum':'3.2.0'},'bootstrap_profile':'native-terminal-v1'},'plan':{'schema_version':1,'changes':[{'path':'value.txt','action':'modify'}],'delivery_validation_mode':'full','validation':{'required':True,'rollback_on_failure':True,'restore':False,'build':False,'test':False,'tests':[{'id':'content','runner':'command','command':['python3','-c',"assert open('value.txt').read() == 'new\\n'"]}]}},'inventory':[{'path':'value.txt','action':'modify','source_blob_sha':blob,'payload_sha256':p.sha(b'new\n')}],'delivery':{'base':'main','commit_message':'fixture','pr_title':'fixture','pr_body':''},'limitations':dict.fromkeys(('release_qualified','device_qualified','auto_merge_permitted','local_gradle_permitted'),False),'artifact_metadata':[]}
def members(m=None,post='2'*40):
    return {'launcher.json':p.canonical({'project':'Fixture','repository':'Mikeyphw/fixture'}),'roadmap.json':p.canonical({'id':'fixture','revision':'1','milestones':[{'id':'M1','title':'Initial'}]}),'registry.json':p.canonical({'current':'one','entries':[{'id':'one','predecessor':None,'milestone':'M1','post_tree':post}]}),'payloads/one/manifest.json':p.canonical(m or manifest()),'payloads/one/files/value.txt':b'new\n'}
def loaded(m=None):
    raw=p.build_data(members(m));return p.load_bytes(raw,p.sha(raw))
def test_deterministic():
    raw=p.build_data(members());assert raw==p.build_data(members());assert p.load_bytes(raw,p.sha(raw)).summary()['current']=='one'
@pytest.mark.parametrize('field',['command','runtime','env','approve_remote','state_root'])
def test_no_orchestration(field):
    m=members();m['launcher.json']=p.canonical({'project':'Fixture','repository':'Mikeyphw/fixture',field:'evil'})
    with pytest.raises(ValueError):p.build_data(m)
@pytest.mark.parametrize('path',['../x','/x','a/../x','a/.git/config','a\\x','a//x','a/./x'])
def test_bad_path(path):
    with pytest.raises(ValueError):p.archive_bytes({path:b'x'})
@pytest.mark.parametrize('mode',[stat.S_IFLNK|0o777,stat.S_IFREG|0o755,stat.S_IFIFO|0o600])
def test_unsafe_member(mode):
    stream=io.BytesIO()
    with zipfile.ZipFile(stream,'w') as z:
        i=zipfile.ZipInfo('x');i.create_system=3;i.external_attr=mode<<16;z.writestr(i,b'x')
    with pytest.raises(ValueError):p.zip_members(stream.getvalue())
@pytest.mark.parametrize('names',[('x','X'),('x','x/y')])
def test_collision(names):
    with pytest.raises(ValueError):p.zip_members(p.archive_bytes(dict.fromkeys(names,b'x')))
@pytest.mark.parametrize('raw',[b'{"a":1,"a":2}',b'{"a":NaN}',b'[]',b'{'])
def test_json(raw):
    with pytest.raises(ValueError):p.strict_json(raw)
@pytest.mark.parametrize('mutate',[lambda m:m['limitations'].update(auto_merge_permitted=True),lambda m:m['plan']['validation'].update(rollback_on_failure=False),lambda m:m['plan'].update(delivery_validation_mode='static'),lambda m:m['inventory'][0].update(payload_sha256='0'*64),lambda m:m['source'].update(branch='main')])
def test_policy(mutate):
    m=manifest();mutate(m)
    with pytest.raises(ValueError):loaded(m)
def test_tamper():
    raw=p.build_data(members())
    with pytest.raises(ValueError):p.load_bytes(raw,'0'*64)
    m=members();m['__main__.py']=b'raise Exception()'
    with pytest.raises(ValueError):p.build_data(m)
    m=p.zip_members(raw);m['payloads/one/files/value.txt']=b'tampered';bad=p.archive_bytes(m)
    with pytest.raises(ValueError):p.load_bytes(bad,p.sha(bad))
def successor(old,historical=None):
    m={k:v for k,v in old.members.items() if k!='manifest.json'};m['registry.json']=p.canonical({'current':'two','entries':[*old.entries,{'id':'two','predecessor':'one','milestone':'M1','post_tree':'3'*40}]});m['payloads/two/manifest.json']=p.canonical(manifest(tree=old.entries[-1]['post_tree']));m['payloads/two/files/value.txt']=b'new\n'
    if historical is not None:m['payloads/one/manifest.json']=p.canonical(historical)
    raw=p.build_data(m,predecessor=old.digest);return p.load_bytes(raw,p.sha(raw))
def test_history():
    old=loaded();new=successor(old);p.verify_transition(old,new);assert new.summary('one')['historical']
    changed=manifest();changed['delivery']['pr_title']='changed'
    with pytest.raises(ValueError):p.verify_transition(old,successor(old,changed))
@pytest.fixture
def executables(tmp_path):
    raw=installer.build(ROOT);one=tmp_path/'one.pyz';one.write_bytes(raw);assert installer.build(ROOT)==raw
    m=p.zip_members(raw);m['devtool/launcher_v4.py']+=b'\n# alternate fixture\n';meta=p.strict_json(m['launcher-build.json']);meta['members']['devtool/launcher_v4.py']=p.sha(m['devtool/launcher_v4.py']);m['launcher-build.json']=p.canonical(meta);two=tmp_path/'two.pyz';two.write_bytes(p.archive_bytes(m));return one,two
def install(root,artifact,expected=None):
    return installer.install(root,artifact=artifact,digest=p.sha(artifact.read_bytes()),expected_current=expected,approved=True)
def test_install(tmp_path,executables):
    one,two=executables;root=tmp_path/'installation';a=p.sha(one.read_bytes());b=p.sha(two.read_bytes());assert install(root,one)['current']==a;assert install(root,two,a)['previous']==a
    assert installer.install(root,expected_current=b,approved=True,operation='rollback')['current']==a
    with pytest.raises(ValueError):installer.install(root,expected_current=a,approved=True,operation='cleanup',digest=b)
    assert installer.inspect(root)['active']==a
@pytest.mark.parametrize('after',[False,True])
def test_install_interruption(tmp_path,executables,monkeypatch,after):
    one,two=executables;root=tmp_path/'installation';a=p.sha(one.read_bytes());b=p.sha(two.read_bytes());install(root,one);real=installer._atomic
    def fail(path,data):
        if path.name=='current.pyz':
            if after:real(path,data)
            raise OSError('injected switch fault')
        real(path,data)
    with monkeypatch.context() as mp:
        mp.setattr(installer,'_atomic',fail)
        with pytest.raises(OSError):install(root,two,a)
    assert installer.inspect(root)['pending']['new']==b
    result=installer.install(root,expected_current=a,approved=True,operation='recover');assert result['current']==(b if after else a) and result['pending'] is None
@pytest.mark.parametrize('extra',[[],['--entry','unknown']])
def test_executable_json(tmp_path,executables,extra):
    one,_=executables;raw=p.build_data(members());archive=tmp_path/'data.zip';archive.write_bytes(raw)
    run=subprocess.run([sys.executable,'-I','-B',str(one),'inspect','--package',str(archive),'--sha256',p.sha(raw),'--json',*extra],capture_output=True,text=True)
    assert len(run.stdout.splitlines())==1;assert json.loads(run.stdout)['exit_code']==run.returncode;assert run.returncode==(2 if extra else 0)
def test_private_transcript(tmp_path,monkeypatch):
    monkeypatch.setenv('FIXTURE_TOKEN','secret-fixture-value');assert 'secret-fixture-value' not in ui.redact('secret-fixture-value',ui._secrets())
    t=ui.Transcript(tmp_path,'apply','a'*64,tty=False);t.captured(b'unknown-unstructured-secret\n');t.close({'exit_code':3,'token':'secret-fixture-value'});assert not t.path.stat().st_mode&0o077;assert 'unknown-unstructured-secret' not in t.path.read_text() and 'secret-fixture-value' not in t.path.with_suffix('.receipt.json').read_text()
def test_postimage(tmp_path):
    root=tmp_path/'repo';root.mkdir();git(root,'init','-b','main');git(root,'config','user.email','test@example.invalid');git(root,'config','user.name','Fixture');(root/'value.txt').write_bytes(b'old\n');git(root,'add','.');git(root,'commit','-m','base');source=git(root,'rev-parse','HEAD');tree=git(root,'rev-parse','HEAD^{tree}');blob=git(root,'rev-parse','HEAD:value.txt');(root/'value.txt').write_bytes(b'new\n');git(root,'add','.');post=git(root,'write-tree');git(root,'reset','--hard',source)
    before=git(root,'status','--porcelain');m=manifest(source,tree,blob);native.prove_post_tree(root,m,{'value.txt':b'new\n'},post)
    with pytest.raises(ValueError):native.prove_post_tree(root,m,{'value.txt':b'new\n'},'0'*40)
    assert git(root,'status','--porcelain')==before and git(root,'rev-parse','HEAD')==source

def test_stable_installed_bootstrap(tmp_path,executables):
    one,two=executables;root=tmp_path/'installation';a=p.sha(one.read_bytes());install(root,one)
    run=subprocess.run([sys.executable,'-I','-B',str(root/'launch.py'),'--version'],capture_output=True,text=True)
    assert run.returncode==0 and run.stdout.strip()==p.VERSION
    assert installer.inspect(root)['executable']==str(root/'launch.py')
    with (root/'install.lock').open('rb') as lock:
        import fcntl
        fcntl.flock(lock,fcntl.LOCK_SH)
        with pytest.raises(BlockingIOError):install(root,two,a)
    assert installer.inspect(root)['active']==a
    install(root,two,a)
    run=subprocess.run([sys.executable,'-I','-B',str(root/'launch.py'),'--version'],capture_output=True,text=True)
    assert run.returncode==0 and run.stdout.strip()==p.VERSION

def test_native_approval_and_historical_guard(monkeypatch,tmp_path):
    old=loaded();new=successor(old); parser=ui.parser()
    common=['--package',str(tmp_path/'x'),'--sha256',new.digest,'--repo',str(tmp_path/'repo'),'--runtime',str(tmp_path/'runtime'),'--runtime-commit','a'*40,'--runtime-tree','b'*40]
    for extra in ([],['--approve-apply','--entry','one'],['--approve-apply'],['--approve-apply','--approve-transition','--ci24']):
        args=parser.parse_args(['apply',*common,*extra])
        with pytest.raises(ValueError):ui._authorize(args,new)
    raw=p.build_data(members());prior=tmp_path/'predecessor.zip';prior.write_bytes(raw)
    args=parser.parse_args(['apply',*common,'--approve-apply','--approve-transition','--predecessor',str(prior)])
    assert ui._authorize(args,new)[1]==raw

def test_native_delivery_watch_delegates(monkeypatch,tmp_path):
    from argparse import Namespace
    calls=[]
    monkeypatch.setattr(native.v3,'required_ci_preflight',lambda *a: {'policy':'exact'})
    monkeypatch.setattr(native.v3,'observe_delivery_ci',lambda *a,**k:calls.append(('required',a,k)) or 0)
    monkeypatch.setattr(native,'_ci24',lambda *a:calls.append(('ci24',a)) or (3,{'ci_verified':False}))
    args=Namespace(checks=2,interval=1,ci24=True,ci24_checks=2)
    rc,data=native._watch(tmp_path,tmp_path,manifest(),'a'*32,args)
    assert rc==3 and [x[0] for x in calls]==['required','ci24'] and data['required_ci_exit']==0 and data['ci24_exit']==3

def test_pr_observation_no_dispatch(monkeypatch,tmp_path):
    from argparse import Namespace
    from devtool import qualification_workflows
    calls=[];head='a'*40
    record={'head_sha':head,'head':'feature','repository':'Mikeyphw/devtool','source_binding':'matching','pr':{'number':12,'head_sha':head}}
    monkeypatch.setattr(native,'bound_session',lambda *a:record)
    monkeypatch.setattr(native,'identity',lambda *a,**k:{'source_sha':head,'branch':'feature','repository':'Mikeyphw/devtool'})
    receipt={'ci_verified':True,'state':'PASS_CI24_VERIFIED','qualification_scope':'exact-source','tested_source_sha':head,'source_sha':head,'pr_number':12,'repository':'Mikeyphw/devtool','event':'pull_request','run_id':42,'qualification_complete':True}
    monkeypatch.setattr(qualification_workflows,'ci24_track',lambda *a,**k:calls.append(k) or receipt)
    assert native._ci24(tmp_path,'b'*32,Namespace(ci24_checks=2,interval=1))[0]==0
    assert calls==[{'approved':False,'pr_number':12,'checks':2,'interval':1}]
    monkeypatch.setattr(native,'bound_session',lambda *a:{'head_sha':head,'pr':{'number':12,'head_sha':'c'*40}})
    with pytest.raises(ValueError):native._ci24(tmp_path,'b'*32,Namespace(ci24_checks=2,interval=1))
    assert len(calls)==1

def test_actual_native_exit_preserved(monkeypatch,tmp_path):
    raw=p.build_data(members());z=tmp_path/'data.zip';z.write_bytes(raw);result=tmp_path/'receipt.json'
    def refuse(*a):raise native.v3.NativeCommandRefused('fixture',7)
    monkeypatch.setattr(native,'execute',refuse)
    rc=native.main(['apply','--package',str(z),'--sha256',p.sha(raw),'--repo',str(tmp_path),'--runtime',str(tmp_path),'--runtime-commit','a'*40,'--runtime-tree','b'*40,'--result',str(result),'--approve-apply'])
    assert rc==7 and json.loads(result.read_text())['exit_code']==7

def test_narrow_portrait_output(tmp_path,executables):
    import errno,fcntl,os,pty,struct,termios
    one,_=executables;raw=p.build_data(members());path=tmp_path/'data.zip';path.write_bytes(raw)
    master,slave=pty.openpty()
    try:
        fcntl.ioctl(slave,termios.TIOCSWINSZ,struct.pack('HHHH',20,30,0,0))
        run=subprocess.run([sys.executable,'-I','-B',str(one),'inspect','--package',str(path),'--sha256',p.sha(raw)],stdout=subprocess.PIPE,stderr=slave,env=dict(os.environ,NO_COLOR='1'),check=False)
        os.close(slave);slave=-1;lines=b''
        while True:
            try:chunk=os.read(master,4096)
            except OSError as exc:
                if exc.errno==errno.EIO:break
                raise
            if not chunk:break
            lines+=chunk
        assert run.returncode==0 and json.loads(run.stdout)['exit_code']==0
        text=lines.decode();assert 'M1' in text and 'Initial' in text and all(len(line)<=30 for line in text.splitlines())
    finally:
        os.close(master)
        if slave>=0:os.close(slave)

@pytest.mark.parametrize("enrolled", [False, True])
def test_real_native_package_apply_resume_and_replay(tmp_path,executables,enrolled):
    """An isolated actual native commit, not a mocked successful receipt."""
    import os,shutil
    from devtool.launcher_contract_v3 import LAUNCHER_CONTRACT_VERSION
    # Copy tracked Python runtime bytes into an independent reviewed fixture.
    # Native precommit validation may precede indexing reviewed additions.
    runtime=tmp_path/'runtime';runtime.mkdir();git(runtime,'init','-b','main');git(runtime,'config','user.email','test@example.invalid');git(runtime,'config','user.name','Fixture');git(runtime,'remote','add','origin','https://github.com/Mikeyphw/devtool.git')
    names=set(git(ROOT,'ls-files','devtool').splitlines())|{'devtool/'+n+'.py' for n in ('launcher_v4','launcher_v4_package','launcher_v4_install','launcher_v4_native',
                    'launcher_v4_author','launcher_v4_recovery','launcher_v4_migrate','launcher_v4_lifecycle','launcher_v4_lifecycle_graph',
                    'launcher_v4_plan','ci24_profiles','ci24_hooklab')}
    for name in sorted(names):
        path=runtime/name;path.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(ROOT/name,path)
    git(runtime,'add','.');git(runtime,'commit','-m','Disposable runtime fixture')
    commit=git(runtime,'rev-parse','HEAD');rtree=git(runtime,'rev-parse','HEAD^{tree}');rt={'repository':'Mikeyphw/devtool','source_sha':commit,'source_tree':rtree,'schema_blob':git(runtime,'rev-parse','HEAD:devtool/core_cli_schema.json'),'module_blob':git(runtime,'rev-parse','HEAD:devtool/launcher_contract_v3.py'),'runtime_compatibility':{'major':3,'minimum':LAUNCHER_CONTRACT_VERSION},'bootstrap_profile':'native-terminal-v1'}
    target=tmp_path/'fixture';target.mkdir();git(target,'init','-b','main');git(target,'config','user.email','test@example.invalid');git(target,'config','user.name','Fixture');git(target,'remote','add','origin','https://github.com/Mikeyphw/fixture.git');(target/'value.txt').write_text('old\n');git(target,'add','.');git(target,'commit','-m','base');git(target,'switch','-c','feature/data');base=git(target,'rev-parse','HEAD');tree=git(target,'rev-parse','HEAD^{tree}');blob=git(target,'rev-parse','HEAD:value.txt');(target/'value.txt').write_text('new\n');git(target,'add','.');post=git(target,'write-tree');git(target,'reset','--hard',base)
    m=manifest(base,tree,blob,rt)
    package_members=members(m,post)
    if enrolled:
        from devtool import milestone_ledger as ml
        record={'milestone':'M1','base':base,'scope':'Source-only fixture',
                'issues':[],'no_new_defects':True,
                'regression':[{'path':'value.txt','sha256':p.sha(b'new\n'),'scope':'Content fixture'}],
                'roadmap':[{'id':'M1','name':'Initial','implementation':'SOURCE_COMPLETE',
                            'acceptance':'PENDING','dependency':'Independent gates'}],
                'next':None,'improvements':{'state':'DEFERRED','reason':'Explicit fixture deferral'}}
        ledger=p.canonical({'schema':ml.SCHEMA,'records':[record]})
        (target/'value.txt').write_bytes(b'new\n')
        (target/'docs').mkdir(exist_ok=True)
        (target/ml.LEDGER).write_bytes(ledger)
        git(target,'add','.');post=git(target,'write-tree');git(target,'reset','--hard',base)
        m['inventory'].append({'path':ml.LEDGER,'action':'add','source_blob_sha':'','payload_sha256':p.sha(ledger)})
        m['plan']['changes'].append({'path':ml.LEDGER,'action':'add'})
        package_members=members(m,post)
        package_members['payloads/one/files/'+ml.LEDGER]=ledger
    raw=p.build_data(package_members);data=tmp_path/'data.zip';data.write_bytes(raw);exe=executables[0]
    env=dict(os.environ,DEVTOOL_XDG_DIR=str(tmp_path/'native-state'),XDG_STATE_HOME=str(tmp_path/'state'),PATH=str(Path(sys.executable).parent)+os.pathsep+os.environ['PATH'])
    common=['--package',str(data),'--sha256',p.sha(raw),'--repo',str(target),'--runtime',str(runtime),'--runtime-commit',commit,'--runtime-tree',rtree,'--json']
    def run(action,*extra,expected=0):
        done=subprocess.run([sys.executable,'-I','-B',str(exe),action,*common,*extra],env=env,capture_output=True,text=True)
        assert done.returncode==expected,(done.stdout,done.stderr)
        result=json.loads(done.stdout);assert result['exit_code']==expected and result['native_result_verified']
        assert result['native_correlation_verified'] is True
        linked=result['native']['data']['execution_identity']
        assert linked['correlation_id']==result['execution_identity']['correlation_id']
        assert linked['runtime_commit']==commit and linked['runtime_tree']==rtree
        if 'transcript' in result:
            start=json.loads(Path(result['transcript']).read_text().splitlines()[0])
            assert start['execution_identity']==result['execution_identity']
        return result['native']['data']
    checked=run('check');assert checked['snapshot_only'];assert git(target,'rev-parse','HEAD')==base
    if enrolled:
        assert checked['milestone_ledger']['new_milestones']==['M1']
        assert checked['milestone_ledger']['acceptance_verified'] is False
        assert run('policy')['milestone_ledger']==checked['milestone_ledger']
    result=run('apply','--approve-apply');session=result['session'];sid=session['id'];head=git(target,'rev-parse','HEAD');assert head==session['head_sha'] and git(target,'rev-parse','HEAD^{tree}')==post and session['remote_verified'] is False
    if enrolled:
        assert ml.check(target,base=base,committed=True)['new_milestones']==['M1']
    assert run('status','--session-id',sid)['head_sha']==head
    assert run('resume','--session-id',sid)['operation_replayed'] is False
    artifact=session['overlay'];recover_args=['--approve-recovery','--recovery-artifact',artifact['path'],'--recovery-sha256',artifact['sha256']]
    adopted=run('adopt',*recover_args);assert adopted['session']['id']==sid and adopted['adopted'] is False
    recovered=run('recover',*recover_args);assert recovered['ready'] and recovered['replay_authorized'] is False
    run('apply','--approve-apply',expected=2);assert git(target,'rev-parse','HEAD')==head

# Allow a cold import on a constrained Android host. A deadline is a failure
# boundary, not a mandatory sleep, and early child exits retain diagnostics.
SIGNAL_STARTUP_TIMEOUT = 45.0
SIGNAL_EXIT_TIMEOUT = 15.0
SIGNAL_CHILD = """import pathlib,sys,time
ready,release,complete=map(pathlib.Path,sys.argv[1:])
ready.touch()
deadline=time.monotonic()+90
while not release.exists():
    if time.monotonic()>=deadline: raise SystemExit('fixture release timed out')
    time.sleep(.02)
complete.touch()
"""


def wait_signal_marker(process, marker, *, timeout=SIGNAL_STARTUP_TIMEOUT):
    import time
    deadline=time.monotonic()+timeout
    while not marker.exists():
        if process.poll() is not None:
            out,err=process.communicate()
            pytest.fail(f'fixture exited before {marker.name}: rc={process.returncode}, stdout={out!r}, stderr={err!r}')
        if time.monotonic()>=deadline:
            pytest.fail(f'fixture startup/handshake timed out waiting for {marker.name} after {timeout}s (pid={process.pid})')
        time.sleep(.02)


def signal_fixture(script, *args):
    import os
    # Match native isolated bootstrap: load exact tracked source, independent
    # of ambient PYTHONPATH, installed editable packages and user site hooks.
    bootstrap='import sys;sys.path.insert(0,sys.argv.pop(1));\n'+script
    env={k:v for k,v in os.environ.items() if not k.startswith('PYTHON')}
    return subprocess.Popen([sys.executable,'-I','-B','-c',bootstrap,str(ROOT),*map(str,args)],cwd=ROOT,env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)


def finish_signal_fixture(process, release):
    # A failed assertion must not leave a sleeping native fixture or open
    # pipes. Release only this disposable child; never kill a foreign group.
    release.touch()
    try:
        process.communicate(timeout=SIGNAL_EXIT_TIMEOUT)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate()


def test_signal_fixture_early_exit_reports_diagnostics(tmp_path):
    process=signal_fixture("import sys;print('fixture import failed',file=sys.stderr);raise SystemExit(7)")
    try:
        with pytest.raises(pytest.fail.Exception,match='rc=7.*fixture import failed'):
            wait_signal_marker(process,tmp_path/'missing')
    finally:
        finish_signal_fixture(process,tmp_path/'release')


@pytest.mark.parametrize('signal_name',['SIGTERM','SIGINT','SIGHUP'])
def test_captured_native_signal_forwarded_and_finalized(tmp_path,signal_name):
    """Real child group, actual signal exit and no post-signal child mutation."""
    import signal
    signum=getattr(signal,signal_name);ready=tmp_path/'ready';late=tmp_path/'late';release=tmp_path/'release'
    script='''import os,sys,json
from pathlib import Path
from devtool.launcher_v4 import NativeSignals,Transcript,_relay_capture
root=Path(sys.argv[1]);log=Transcript(root,'apply','a'*64,tty=False)
with NativeSignals(tty=False) as signals:
 rc=_relay_capture([sys.executable,'-I','-B','-c',sys.argv[2],*sys.argv[3:]],cwd=root,env=dict(os.environ),transcript=log,signals=signals)
result={'exit_code':128+signals.received,'process_exit':rc,'signal_received':signals.received,'native_result_verified':False}
log.close(result);print(json.dumps(result));raise SystemExit(result['exit_code'])
'''
    process=signal_fixture(script,tmp_path,SIGNAL_CHILD,ready,release,late)
    try:
        wait_signal_marker(process,ready)
        process.send_signal(signum);out,err=process.communicate(timeout=SIGNAL_EXIT_TIMEOUT)
        assert process.returncode==128+signum,(out,err)
        result=json.loads(out);assert result['process_exit']==-signum and result['signal_received']==signum
        receipt=next((tmp_path/'logs').glob('*.receipt.json'));assert json.loads(receipt.read_text())==result
        transcript=next((tmp_path/'logs').glob('*.jsonl'));assert json.loads(transcript.read_text().splitlines()[-1])['exit_code']==128+signum
        assert not late.exists()
    finally:
        finish_signal_fixture(process,release)


def test_terminal_parent_only_signal_keeps_native_child_owned(tmp_path):
    import signal
    ready=tmp_path/'ready';complete=tmp_path/'complete';release=tmp_path/'release';observed=tmp_path/'observed'
    script='''import os,sys,json
from pathlib import Path
from devtool.launcher_v4 import NativeSignals,_relay_tty
# Observe the actual signal handler before allowing the child to finish.
class ObservedSignals(NativeSignals):
 def _signal(self,signum,frame):
  super()._signal(signum,frame)
  Path(sys.argv[5]).touch()
with ObservedSignals(tty=True) as signals:
 rc=_relay_tty([sys.executable,'-I','-B','-c',sys.argv[1],*sys.argv[2:5]],cwd=Path.cwd(),env=dict(os.environ),signals=signals)
print(json.dumps({'child_exit':rc,'received':signals.received,'forwarded':signals.forwarded}));raise SystemExit(128+signals.received)
'''
    process=signal_fixture(script,SIGNAL_CHILD,ready,release,complete,observed)
    try:
        wait_signal_marker(process,ready)
        process.send_signal(signal.SIGTERM)
        wait_signal_marker(process,observed,timeout=SIGNAL_EXIT_TIMEOUT)
        assert process.poll() is None and not complete.exists()
        release.touch();out,err=process.communicate(timeout=SIGNAL_EXIT_TIMEOUT)
        assert process.returncode==143 and complete.exists(),(out,err)
        assert json.loads(out)=={'child_exit':0,'received':15,'forwarded':False}
    finally:
        finish_signal_fixture(process,release)


def test_signal_fixture_slow_startup(tmp_path):
    # Exercise the prior 1–2s startup failure window on a deterministic
    # delayed subprocess. This regression is exercised in hosted CI24 too.
    marker=tmp_path/'ready';release=tmp_path/'release'
    process=signal_fixture('import pathlib,sys,time;time.sleep(2.2);pathlib.Path(sys.argv[1]).touch()',marker)
    try:
        wait_signal_marker(process,marker)
        assert process.wait(timeout=SIGNAL_EXIT_TIMEOUT)==0
    finally:
        finish_signal_fixture(process,release)


def test_captured_large_output_and_final_bytes(tmp_path,capsys,monkeypatch):
    import os,hashlib
    secret='fixture-secret-value-0123456789';monkeypatch.setenv('EXAMPLE_TOKEN',secret)
    line=b'x'*(3*1024*1024)+secret.encode()+b'\n'; tail=b'LAUNCHER_NATIVE_END stage=fixture rc=7\n'+secret.encode()+b' final'
    code='import sys;sys.stdout.buffer.write(b"x"*(3*1024*1024)+sys.argv[1].encode()+b"\\nLAUNCHER_NATIVE_END stage=fixture rc=7\\n"+sys.argv[1].encode()+b" final");sys.stdout.flush();sys.exit(7)'
    tr=ui.Transcript(tmp_path,'apply','a'*64,tty=False)
    with ui.NativeSignals(tty=False) as signals:
        rc=ui._relay_capture([sys.executable,'-c',code,secret],cwd=tmp_path,env=dict(os.environ),transcript=tr,signals=signals)
    tr.close({'exit_code':rc,'native_result_verified':False});output=capsys.readouterr().err
    assert rc==7 and '[oversized native output line omitted]' in output and 'rc=7' in output and '[REDACTED] final' in output and secret not in output
    rows=[json.loads(x) for x in tr.path.read_text().splitlines()];total=next(x for x in rows if x['event']=='native-stream-total')
    assert total['bytes']==len(line+tail) and total['sha256']==hashlib.sha256(line+tail).hexdigest()
    assert secret not in tr.path.read_text() and rows[-1]['exit_code']==7

@pytest.mark.parametrize('count',[48,60,256,257])
def test_shared_capacity_boundary(tmp_path,count):
    from devtool import launcher_contract_v3 as v3
    m=manifest()
    payload={f'capacity/file{i:03}.txt':b'new\n' for i in range(count)}
    m['inventory']=[{'path':name,'action':'add','source_blob_sha':'','payload_sha256':p.sha(raw)} for name,raw in payload.items()]
    m['plan']['changes']=[{'path':name,'action':'add'} for name in payload]
    data=members(m);del data['payloads/one/files/value.txt']
    data.update({'payloads/one/files/'+name:raw for name,raw in payload.items()})
    if count>256:
        with pytest.raises(ValueError,match='native file count limit'):p.build_data(data)
        with pytest.raises(v3.Refused,match='INVENTORY_INVALID'):v3.verify_manifest(m)
        return
    v3.verify_manifest(m)
    raw=p.build_data(data);package=tmp_path/'data.zip';package.write_bytes(raw)
    shared=tmp_path/'launcher.pyz';shared.write_bytes(installer.build(ROOT))
    result=subprocess.run([sys.executable,'-I','-B',str(shared),'inspect','--package',str(package),'--sha256',p.sha(raw),'--json'],capture_output=True,text=True,timeout=20)
    assert result.returncode==0,(result.stdout,result.stderr)
    assert p.load_bytes(raw,p.sha(raw)).native()[0]['inventory']==m['inventory']


def test_expanded_inventory_requires_capable_runtime():
    p.require_inventory_runtime("VERSION = '4.4.0'",48)
    p.require_inventory_runtime("VERSION = '4.4.2'",256)
    with pytest.raises(ValueError):p.require_inventory_runtime("VERSION = '4.4.1'",60)
    with pytest.raises(ValueError):p.require_inventory_runtime('',60)


@pytest.mark.parametrize('extra',[0,1])
def test_shared_payload_budget(tmp_path,extra):
    m=manifest()
    payload={f'capacity/file{i}.bin':b'x'*size for i,size in enumerate([5*1024*1024]*3+[1024*1024+extra])}
    m['inventory']=[{'path':name,'action':'add','source_blob_sha':'','payload_sha256':p.sha(raw)} for name,raw in payload.items()]
    m['plan']['changes']=[{'path':name,'action':'add'} for name in payload]
    data=members(m);del data['payloads/one/files/value.txt']
    data.update({'payloads/one/files/'+name:raw for name,raw in payload.items()})
    if extra:
        with pytest.raises(ValueError,match='native payload inventory/size mismatch'):p.build_data(data)
        return
    raw=p.build_data(data);package=tmp_path/'data.zip';package.write_bytes(raw)
    shared=tmp_path/'launcher.pyz';shared.write_bytes(installer.build(ROOT))
    result=subprocess.run([sys.executable,'-I','-B',str(shared),'inspect','--package',str(package),'--sha256',p.sha(raw),'--json'],capture_output=True,text=True,timeout=30)
    assert result.returncode==0,(result.stdout,result.stderr)
    assert sum(map(len,p.load_bytes(raw,p.sha(raw)).native()[1].values()))==16*1024*1024

def test_expanded_payload_requires_capable_runtime():
    p.require_inventory_runtime("VERSION = '4.4.2'",48,6*1024*1024)
    p.require_inventory_runtime("VERSION = '4.4.3'",256,16*1024*1024)
    with pytest.raises(ValueError):p.require_inventory_runtime("VERSION = '4.4.2'",4,6*1024*1024+1)
