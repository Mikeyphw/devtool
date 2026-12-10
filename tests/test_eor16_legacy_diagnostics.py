"""Exact child diagnostics across real CLI and retained native result boundaries."""
from __future__ import annotations

import concurrent.futures
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from devtool import launcher_contract_v3 as legacy, launcher_v4_native as native
from devtool import launcher_v4_package as package, launcher_v4 as ui
from devtool import native_refusal as diag, native_refusal_transport as transport
from devtool.models import OperationResult
from tests.test_launcher_v4_declarative import members

ROOT = Path(__file__).resolve().parents[1]
CODE = 'DELIVERY_DELIVERY_STATE_DIRECTORY_IS_UNAVAILABLE'
ARGV = [sys.executable, '-B', '-m', 'devtool', '--host', '--no-clipboard', 'capabilities']


def git(repo, *args):
    return subprocess.check_output(['git', '-C', str(repo), *args], text=True).strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv('DEVTOOL_XDG_DIR', str(tmp_path/'state'))
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path/'xdg-state'))
    monkeypatch.setenv('XDG_DATA_HOME', str(tmp_path/'xdg-data'))
    root = tmp_path/'repo'; root.mkdir()
    git(root, 'init', '-qb', 'main')
    git(root, 'config', 'user.name', 'Fixture')
    git(root, 'config', 'user.email', 'fixture@example.invalid')
    git(root, 'commit', '--allow-empty', '-qm', 'base')
    git(root, 'remote', 'add', 'origin', 'git@github.com:Fixture/Project.git')
    return root


@pytest.mark.parametrize('mode', ['captured-json', 'captured-text', 'live', 'relay'])
def test_real_cli_failure_projection(repo, mode, monkeypatch, tmp_path):
    extra = ['--json'] if mode == 'captured-json' else []
    transcript = None
    if mode == 'relay':
        path = tmp_path/'private.log'
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        transcript = legacy._FailureTranscript(path, fd)
        monkeypatch.setattr(legacy, '_ACTIVE_TRANSCRIPT', transcript)
    before = git(repo, 'rev-parse', 'HEAD')
    try:
        with pytest.raises(legacy.NativeCommandRefused) as caught:
            legacy.native(repo, ROOT, 'delivery', 'session', 'status', '--id', 'a'*32, *extra,
                          stage='fixture-status', live=mode in ('live','relay'), timeout=45)
        exc = caught.value
        assert exc.returncode == 2 and exc.child_diagnostic == diag.describe(CODE)
        assert package.refusal_details(exc, 'native-child')['diagnostic'] == diag.describe(CODE, causes=['NATIVE_CHILD_FAILED'])
        assert git(repo, 'rev-parse', 'HEAD') == before
        assert not git(repo, 'status', '--porcelain')
    finally:
        if transcript is not None:
            transcript.close()


def test_missing_journal_is_distinct(repo):
    from devtool.delivery_session import _state_root
    _state_root().mkdir(parents=True, mode=0o700, exist_ok=True)
    with pytest.raises(legacy.NativeCommandRefused) as caught:
        legacy.native(repo, ROOT, 'delivery', 'session', 'status', '--id', 'a'*32, '--json', stage='status', timeout=45)
    assert caught.value.returncode == 2
    assert caught.value.child_diagnostic['code'] == 'DELIVERY_DELIVERY_JOURNAL_MISSING_OR_CORRUPTED'


def test_real_native_adapter_receipt_and_transcript(repo, tmp_path, monkeypatch, capsys):
    def run(*_):
        legacy.native(repo, ROOT, 'delivery','session','status','--id','a'*32,'--json',stage='status', timeout=45)
    monkeypatch.setattr(native, 'execute', run)
    raw = package.build_data(members(), protocol=package.PROJECT_SCHEMA)
    archive = tmp_path/'data.zip'; archive.write_bytes(raw)
    result = tmp_path/'result.json'
    args = ['diagnose','--package',str(archive),'--sha256',package.sha(raw),'--repo',str(repo),'--runtime',str(ROOT),'--runtime-commit','1'*40,'--runtime-tree','2'*40]
    rc = native.main([*args,'--result',str(result)])
    receipt = ui._read_result(result,ui.parser().parse_args(args),rc)
    expected = diag.describe(CODE, causes=['NATIVE_CHILD_FAILED'])
    assert rc == 2 and receipt['data']['refusal_code'] == CODE
    assert diag.result_diagnostic(receipt) == expected
    assert receipt['data']['recovery_required'] and not receipt['release_qualified']
    assert CODE in capsys.readouterr().err and str(tmp_path) not in result.read_text()
    log = ui.Transcript(tmp_path/'logs','diagnose',package.sha(raw),tty=False)
    log.close({'schema':'devtool.launcher-result.v1','action':'diagnose','package_sha256':package.sha(raw),'exit_code':rc,'native_result_verified':True,'native':receipt,'transcript':str(log.path)})
    assert any(row.get('event')=='diagnostic' and row.get('code')==CODE for row in map(json.loads,log.path.read_text().splitlines()))


def _write(offer, data):
    fd = os.open(offer.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd,'wb') as stream:
        stream.write(data if isinstance(data,bytes) else json.dumps(data).encode())


@pytest.mark.parametrize('defect', ['nonce','argv','parent','rc','unknown','extra','replay','duplicate','oversized','nonfinite','symlink','public','hardlink','fifo','missing','truncated'])
def test_private_receipt_rejects_malformed_or_unbound(defect, tmp_path):
    with transport.child_offer(ARGV,{},ROOT) as (_, offer):
        row = {**offer.binding(),'exit_code':2,'diagnostic':diag.describe(CODE)}
        if defect == 'nonce': row['nonce']='0'*64
        if defect == 'argv': row['argv_sha256']='0'*64
        if defect == 'parent': row['parent_pid']+=1
        if defect == 'rc': row['exit_code']=3
        if defect == 'unknown': row['diagnostic']['code']='private-token'
        if defect == 'extra': row['secret']='private-token'
        if defect == 'replay': row['diagnostic']['replay_authorized']=True
        if defect == 'symlink': offer.path.symlink_to(tmp_path/'unknown')
        elif defect == 'fifo': os.mkfifo(offer.path,0o600)
        elif defect == 'missing': pass
        elif defect == 'duplicate': _write(offer, json.dumps(row).encode()[:-1]+b',"exit_code":2}')
        elif defect == 'oversized': _write(offer,b'x'*(transport.LIMIT+1))
        elif defect == 'nonfinite': _write(offer,b'{"exit_code":NaN}')
        elif defect == 'truncated': _write(offer,b'{')
        else:
            _write(offer,row)
            if defect=='public': offer.path.chmod(0o644)
            if defect=='hardlink': os.link(offer.path,tmp_path/'other')
        assert offer.read(2) is None
    assert not offer.path.parent.exists()


def test_receipt_uses_actual_exit_and_refuses_signals():
    with transport.child_offer(ARGV,{},ROOT) as (_, offer):
        transport.Invocation(offer,diag.describe(CODE)).finish(7)
        assert offer.read(7)==diag.describe(CODE)
        for rc in (0,2,-9,True,256): assert offer.read(rc) is None
        # A second publication never replaces the original.
        transport.Invocation(offer,diag.describe('RECOVERY_PREIMAGE_MISMATCH')).finish(7)
        assert offer.read(7)==diag.describe(CODE)


def test_no_ambient_offer_for_untrusted_or_historical_child(tmp_path):
    for argv, runtime in [(ARGV,tmp_path),([sys.executable,'-c','pass'],ROOT),(ARGV,None)]:
        with transport.child_offer(argv,{transport.ENV:'forged'},runtime) as (env, offer):
            assert transport.ENV not in env and offer is None


def test_unknown_text_cannot_impersonate_typed_code(monkeypatch):
    with transport.child_offer(ARGV,{},ROOT) as (env, offer):
        monkeypatch.setattr(os,'getppid',lambda:os.getpid())
        monkeypatch.setenv(transport.ENV,env[transport.ENV])
        with transport.invocation(ARGV[4:]) as state:
            assert transport.ENV not in os.environ
            transport.record_exception(RuntimeError('primary repository differs'))
            state.finish(2)
        assert offer.read(2)==diag.describe('UNCLASSIFIED_REFUSAL')


def test_nested_cause_and_scoped_operation_projection(monkeypatch):
    with transport.child_offer(ARGV,{},ROOT) as (env, offer):
        monkeypatch.setattr(os,'getppid',lambda:os.getpid())
        monkeypatch.setenv(transport.ENV,env[transport.ENV])
        with transport.invocation(ARGV[4:]) as state:
            try:
                try: raise diag.NativeStateRefusal('private-a',code='RECOVERY_PREIMAGE_MISMATCH')
                except RuntimeError as exc: raise diag.NativeStateRefusal('private-b',code='RECOVERY_RECONCILIATION_INCOMPLETE') from exc
            except RuntimeError as exc:
                transport.record_exception(exc)
            # No ambient capability is inherited by a nested ordinary CLI call.
            with transport.invocation(ARGV[4:]) as nested:
                assert nested is None
                transport.record_code('APPLY_APPROVAL_REQUIRED')
            state.finish(7)
        assert offer.read(7)==diag.describe('RECOVERY_RECONCILIATION_INCOMPLETE',causes=['RECOVERY_PREIMAGE_MISMATCH'])
        assert 'private-' not in offer.path.read_text()


def test_operation_failure_categories_and_no_rollback_cause(monkeypatch):
    with transport.child_offer(ARGV,{},ROOT) as (env, offer):
        monkeypatch.setattr(os,'getppid',lambda:os.getpid())
        monkeypatch.setenv(transport.ENV,env[transport.ENV])
        with transport.invocation(ARGV[4:]) as state:
            transport.record_operations([OperationResult('validate',[],1,0,'secret',[],failure_kind='test_failure'),OperationResult('apply-rollback',[],1,0,'secret',[],failure_kind='artifact_failure')],1)
            state.finish(1)
        assert offer.read(1)==diag.describe('NATIVE_LOCAL_TEST_NONPASSING')
        assert 'secret' not in offer.path.read_text()


def test_ambiguous_failure_and_publication_failure(monkeypatch):
    with transport.child_offer(ARGV,{},ROOT) as (env, offer):
        monkeypatch.setattr(os,'getppid',lambda:os.getpid())
        monkeypatch.setenv(transport.ENV,env[transport.ENV])
        with transport.invocation(ARGV[4:]) as state:
            transport.record_code(CODE);transport.record_code('APPLY_APPROVAL_REQUIRED')
            state.finish(2)
        assert offer.read(2)==diag.describe('NATIVE_CHILD_FAILED')
    with transport.child_offer(ARGV,{},ROOT) as (_, offer):
        state=transport.Invocation(offer,diag.describe(CODE))
        with monkeypatch.context() as patch:
            def fail(*args, **kwargs): raise OSError('no space')
            patch.setattr(os,'open',fail)
            state.finish(2)
        assert offer.read(2) is None


def test_concurrent_receipts_are_independent():
    def one(rc):
        with transport.child_offer(ARGV,{},ROOT) as (_, offer):
            transport.Invocation(offer,diag.describe(CODE)).finish(rc)
            return offer.nonce,offer.read(rc),offer.read(3 if rc==2 else 2)
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results=list(pool.map(one,[2,3,4,5]))
    assert len({row[0] for row in results})==4
    assert all(row[1]==diag.describe(CODE) and row[2] is None for row in results)


def test_m5_real_subprocess_retains_diagnostic(repo, monkeypatch):
    from devtool.native_delivery_m5 import _run
    command=[sys.executable,'-B','-m','devtool','--host','--repo',str(repo),'--no-clipboard','delivery','session','status','--id','a'*32]
    with transport.child_offer(ARGV,{},ROOT) as (env, offer):
        # Simulate parent invitation for this invocation; undo the parent PID
        # patch before the real subprocess launches.
        with monkeypatch.context() as patch:
            patch.setattr(os,'getppid',lambda:os.getpid());patch.setenv(transport.ENV,env[transport.ENV])
            with transport.invocation(ARGV[4:]) as state:
                patch.undo()
                rc,_=_run(command,repo=repo,timeout=45)
                state.finish(rc)
        assert rc==2 and offer.read(rc)==diag.describe(CODE)


def test_true_terminal_native_child(repo):
    script = '''from pathlib import Path
import sys
from devtool import launcher_contract_v3 as legacy
assert all(stream.isatty() for stream in (sys.stdin,sys.stdout,sys.stderr))
try:
 legacy.native(Path(sys.argv[1]), Path.cwd(), 'delivery','session','status','--id','a'*32,stage='tty',live=True,tty_live=True,timeout=45)
except legacy.NativeCommandRefused as exc:
 assert exc.returncode==2
 print('EOR16_TRUE_TERMINAL='+exc.child_diagnostic['code'],flush=True)
 raise SystemExit(exc.returncode)
raise SystemExit(99)
'''
    env = dict(os.environ,TERM='xterm-256color')
    for key in ('NO_COLOR','CLICOLOR','CI'):
        env.pop(key,None)
    # forkpty must be called in a fresh single-threaded driver, not after
    # pytest has started background threads in unrelated test fixtures.
    driver = """import pexpect,sys
child=pexpect.spawn(sys.executable,['-B','-c',sys.argv[1],sys.argv[2]],encoding='utf-8',timeout=60)
try:
 child.expect_exact('EOR16_TRUE_TERMINAL='+sys.argv[3])
 child.expect(pexpect.EOF)
 child.close()
 assert child.exitstatus==2
finally:
 if child.isalive():child.close(force=True)
"""
    cp=subprocess.run([sys.executable,'-B','-c',driver,script,str(repo),CODE],cwd=ROOT,env=env,capture_output=True,text=True,timeout=75)
    assert cp.returncode==0,cp.stdout+cp.stderr


def test_fsync_failure_does_not_publish_receipt(monkeypatch):
    with transport.child_offer(ARGV,{},ROOT) as (_, offer):
        state=transport.Invocation(offer,diag.describe(CODE))
        with monkeypatch.context() as patch:
            def fail(*args): raise OSError('disk unavailable')
            patch.setattr(os,'fsync',fail)
            state.finish(2)
        assert not offer.path.exists() and offer.read(2) is None
        assert not (offer.path.parent/'pending.json').exists()


def test_temp_creation_failure_does_not_block_native(monkeypatch):
    def fail(*args,**kwargs): raise OSError('temp unavailable')
    monkeypatch.setattr(transport.tempfile,'TemporaryDirectory',fail)
    with transport.child_offer(ARGV,{transport.ENV:'ambient'},ROOT) as (env,offer):
        assert offer is None and transport.ENV not in env


def test_declined_legacy_runtime_does_not_parse_child_text(tmp_path):
    # Real non-Devtool command has no offer, even if it emits a valid-looking
    # refusal record. Historical untyped output must not become proof.
    raw=json.dumps(diag.describe(CODE))
    with pytest.raises(legacy.NativeCommandRefused) as caught:
        legacy.exec_cmd([sys.executable,'-B','-c',f'import sys;print({raw!r});sys.exit(7)'],stage='unbound',cwd=tmp_path,devtool_root=tmp_path)
    assert caught.value.returncode==7 and caught.value.child_diagnostic is None
    assert package.refusal_details(caught.value,'native-child')['diagnostic']['code']=='UNCLASSIFIED_REFUSAL'


def test_success_child_does_not_publish(repo):
    with transport.child_offer([sys.executable,'-B','-m','devtool','--help'],os.environ,ROOT) as (env,offer):
        cp=subprocess.run([sys.executable,'-B','-m','devtool','--help'],cwd=ROOT,env=env,capture_output=True,timeout=45)
        assert cp.returncode==0 and not offer.path.exists()
