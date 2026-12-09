"""EOR09: bounded classified coverage and safe pre-native refusal receipts."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from devtool import launcher_v4 as ui, launcher_v4_package as p
from tests.test_launcher_v4_shared import members, executables  # noqa: F401


def rows(t):
    return [json.loads(line) for line in t.path.read_text().splitlines()]


def test_post_budget_native_stages(tmp_path, capsys):
    t = ui.Transcript(tmp_path, 'apply', 'a'*64, tty=False)
    begin = b'LAUNCHER_NATIVE_BEGIN stage=native-validate-overlay\n'
    end = b'LAUNCHER_NATIVE_END stage=native-validate-overlay rc=7\n'
    payload = (b'x'*4095+b'\n')*520 + begin + end
    code = 'import sys;sys.stdout.buffer.write((b"x"*4095+b"\\n")*520+bytes.fromhex(sys.argv[1]));sys.exit(7)'
    with ui.NativeSignals(tty=False) as signals:
        rc = ui._relay_capture([sys.executable, '-c', code, (begin+end).hex()], cwd=tmp_path,
                               env=dict(os.environ), transcript=t, signals=signals)
    result = {'exit_code': rc, 'native_result_verified': True}
    t.close(result)
    data = rows(t)
    assert rc == 7 and result['transcript_coverage']['status'] == 'complete'
    assert result['transcript_coverage']['omitted_chunk_digests'] > 0
    assert [r['phase'] for r in data if r['event']=='native-stage'] == ['BEGIN','END']
    assert next(r for r in data if r['event']=='native-stream-total') == {
        'event':'native-stream-total','bytes':len(payload),'sha256':hashlib.sha256(payload).hexdigest()}
    assert data[-1]['exit_code'] == 7
    assert 'x'*4095 not in t.path.read_text()
    capsys.readouterr()


def test_oversized_line_and_unverified_result(tmp_path, capsys):
    t = ui.Transcript(tmp_path, 'apply', 'a'*64, tty=False)
    code = 'print("z"*200000);print("LAUNCHER_NATIVE_BEGIN stage=native-push");print("LAUNCHER_NATIVE_END stage=native-push rc=0")'
    with ui.NativeSignals(tty=False) as signals:
        rc = ui._relay_capture([sys.executable,'-c',code],cwd=tmp_path,env=dict(os.environ),transcript=t,signals=signals)
    result = {'exit_code':rc or 2,'native_result_verified':False}
    t.close(result)
    c = result['transcript_coverage']
    assert c['status']=='degraded' and c['oversized_lines']==1 and c['stage_records']==2
    assert set(c['reasons'])=={'oversized-lines-omitted','native-result-unverified'}
    assert rows(t)[-1]['exit_code']==2
    capsys.readouterr()


def test_stage_cap_malformed_and_unpaired(tmp_path, monkeypatch):
    monkeypatch.setattr(ui,'TRANSCRIPT_STAGE_ROWS',1)
    t=ui.Transcript(tmp_path,'apply','a'*64,tty=False)
    t.captured(b'LAUNCHER_NATIVE_BEGIN stage=native-push\n')
    t.captured(b'LAUNCHER_NATIVE_END stage=native-push rc=0\n')
    t.captured(b'LAUNCHER_NATIVE_BEGIN stage=private-secret\n')
    t.captured(b'LAUNCHER_NATIVE_END stage=native-push rc=secret\n')
    result={'exit_code':0};t.close(result)
    c=result['transcript_coverage']
    assert c['stage_records']==1 and c['omitted_stage_records']==1 and c['unrecognized_markers']==2
    assert c['unpaired_markers']==1 and c['status']=='degraded'
    assert 'private-secret' not in t.path.read_text() and 'rc=secret' not in t.path.read_text()


def test_tty_boundary_preserves_exit(tmp_path):
    t=ui.Transcript(tmp_path,'apply','a'*64,tty=True)
    with ui.NativeSignals(tty=True) as signals:
        rc=ui._relay_tty([sys.executable,'-c','raise SystemExit(9)'],cwd=tmp_path,env=dict(os.environ),signals=signals,transcript=t)
    result={'exit_code':rc,'native_result_verified':True};t.close(result)
    assert result['transcript_coverage']['reasons']==['native-terminal-not-captured']
    assert rows(t)[-1]=={'event':'finish','exit_code':9,'native_result_verified':True}


@pytest.mark.parametrize('failure',['event','fsync'])
def test_write_failure_preserves_exit(tmp_path,monkeypatch,failure):
    t=ui.Transcript(tmp_path,'apply','a'*64,tty=False)
    def fail(*args):
        raise OSError(28,'no space')
    if failure=='event':
        monkeypatch.setattr(t.stream,'write',fail)
        t.event('launcher-stage',stage='native-dispatch',phase='BEGIN')
    else:
        monkeypatch.setattr(os,'fsync',fail)
    result={'exit_code':7,'native_result_verified':True}
    ui._close_transcript(t,result)
    assert result['exit_code']==7 and result['transcript_incomplete']
    assert 'transcript-write-failed' in result['transcript_coverage']['reasons']
    assert not t.path.with_suffix('.receipt.json').exists()


@pytest.mark.parametrize('failure,stage,verified',[
    ('missing','package-validation',False),('wrong-hash','package-validation',False),
    ('authorization','authorization',True),('runtime','runtime-preflight',True)])
def test_executable_early_refusal(tmp_path,executables,failure,stage,verified):  # noqa: F811
    raw=p.build_data(members());archive=tmp_path/'data.zip'
    if failure!='missing': archive.write_bytes(raw)
    target=tmp_path/'target';runtime=tmp_path/'runtime';state=tmp_path/'state'
    argv=[sys.executable,'-I','-B',str(executables[0]),'apply','--package',str(archive),
          '--sha256', 'f'*64 if failure=='wrong-hash' else p.sha(raw),'--repo',str(target),'--runtime',str(runtime),
          '--runtime-commit','a'*40,'--runtime-tree','b'*40,'--json']
    if failure=='runtime': argv.append('--approve-apply')
    proc=subprocess.run(argv,env=dict(os.environ,XDG_STATE_HOME=str(state)),capture_output=True,text=True,timeout=30)
    result=json.loads(proc.stdout)
    assert proc.returncode==result['exit_code']==2 and not result['native_result_verified']
    c=result['transcript_coverage'];assert not c['native_started'] and c['package_verified']==verified
    log=Path(result['transcript']);data=[json.loads(line) for line in log.read_text().splitlines()]
    assert {'event':'launcher-stage','stage':stage,'phase':'REFUSED'} in data
    assert data[0]['execution_identity']==result['execution_identity'] and data[-1]['exit_code']==2
    assert not target.exists() and not runtime.exists() and not log.stat().st_mode&0o077
    assert json.loads(log.with_suffix('.receipt.json').read_text())==result


def test_unsafe_state_overlap_no_write(tmp_path,executables):  # noqa: F811
    raw=p.build_data(members());archive=tmp_path/'data.zip';archive.write_bytes(raw)
    target=tmp_path/'target';runtime=tmp_path/'runtime'
    proc=subprocess.run([sys.executable,'-I','-B',str(executables[0]),'apply','--package',str(archive),
                        '--sha256',p.sha(raw),'--repo',str(target),'--runtime',str(runtime),
                        '--runtime-commit','a'*40,'--runtime-tree','b'*40,'--json'],
                        env=dict(os.environ,XDG_STATE_HOME=str(target/'state')),capture_output=True,text=True,timeout=30)
    result=json.loads(proc.stdout)
    assert proc.returncode==2 and result['transcript_coverage']['status']=='unavailable'
    assert not target.exists() and not runtime.exists()


def test_preflight_interrupt_durable(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv('XDG_STATE_HOME',str(tmp_path/'state'))
    def interrupt(*args):
        raise KeyboardInterrupt()
    monkeypatch.setattr(p,'pinned_read',interrupt)
    rc=ui.main(['apply','--package',str(tmp_path/'package.zip'),'--sha256','a'*64,
                '--repo',str(tmp_path/'target'),'--runtime',str(tmp_path/'runtime'),
                '--runtime-commit','a'*40,'--runtime-tree','b'*40,'--json'])
    result=json.loads(capsys.readouterr().out)
    assert rc==result['exit_code']==130 and not result['transcript_coverage']['native_started']
    events=[json.loads(line) for line in Path(result['transcript']).read_text().splitlines()]
    assert {'event':'launcher-stage','stage':'package-validation','phase':'INTERRUPTED'} in events
    assert events[-1]['exit_code']==130


@pytest.mark.parametrize('fail_at',[2,3])
def test_receipt_publication_failure_not_discoverable(tmp_path,monkeypatch,fail_at):
    t=ui.Transcript(tmp_path,'apply','a'*64,tty=False)
    real=os.fsync;calls=0
    def fail(fd):
        nonlocal calls
        calls+=1
        if calls==fail_at: raise OSError(28,'no space')
        return real(fd)
    monkeypatch.setattr(os,'fsync',fail)
    result={'exit_code':7,'native_result_verified':True}
    ui._close_transcript(t,result)
    assert result['exit_code']==7 and result['transcript_incomplete']
    assert not t.path.with_suffix('.receipt.json').exists()
    assert not list(t.root.glob('.receipt-*'))


@pytest.mark.parametrize('native_exit,expected',[(0,2),(7,7)])
def test_missing_native_result_route(tmp_path,monkeypatch,capsys,native_exit,expected):
    # Fault injection at attestation/boot only: actual Launcher dispatches a
    # real child and runs the normal missing-machine-result refusal path.
    from types import SimpleNamespace
    raw=p.build_data(members());archive=tmp_path/'data.zip';archive.write_bytes(raw)
    target=tmp_path/'target';target.mkdir();runtime=tmp_path/'runtime';runtime.mkdir()
    monkeypatch.setenv('XDG_STATE_HOME',str(tmp_path/'state'))
    monkeypatch.setattr(ui,'_regular_root',lambda path,label:path)
    monkeypatch.setattr(ui,'attest_runtime',lambda *args,**kwargs:SimpleNamespace(commit='a'*40,tree='b'*40))
    monkeypatch.setattr(ui,'runtime_inventory',lambda *args,**kwargs:{'devtool/launcher_v4_native.py':None,'devtool/launcher_v4_package.py':None})
    monkeypatch.setattr(ui,'NATIVE_BOOT',f'raise SystemExit({native_exit})')
    rc=ui.main(['apply','--package',str(archive),'--sha256',p.sha(raw),
                '--repo',str(target),'--runtime',str(runtime),'--runtime-commit','a'*40,
                '--runtime-tree','b'*40,'--approve-apply','--json'])
    result=json.loads(capsys.readouterr().out)
    assert rc==expected==result['exit_code'] and result['process_exit']==native_exit
    assert result['refusal_code']=='NATIVE_RESULT_UNVERIFIED' and not result['native_result_verified']
    assert result['transcript_coverage']['reasons']==['native-result-unverified']
    events=[json.loads(line) for line in Path(result['transcript']).read_text().splitlines()]
    assert {'event':'launcher-stage','stage':'native-readback','phase':'REFUSED'} in events
    assert events[-1]['exit_code']==expected
