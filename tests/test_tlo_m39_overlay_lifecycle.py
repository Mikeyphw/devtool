"""M39: real native apply routes with read-only lifecycle observation."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import zipfile
from io import StringIO

import pytest
from rich.console import Console

from devtool.m6_live import OverlayLiveProjection
from devtool.models import OperationResult
from devtool.overlay_observation import _ACTIVE, overlay_boundary

ROOT = Path(__file__).resolve().parents[1]


def git(root, *args):
    return subprocess.check_output(['git','-C',str(root),*args], text=True).strip()


def test_boundary_preserves_exact_native_result_exception_and_attempts():
    view = OverlayLiveProjection(source={'run_id':'fixture'},enabled=True,
                                 console=Console(file=StringIO(),width=80,height=24))
    result = OperationResult('test',[],7,0.0,'native failure',[])
    seen=[]
    @overlay_boundary('validation','actual native call')
    def native(fail=False):
        seen.append(fail)
        if fail:
            raise ValueError('native error')
        return result
    token = _ACTIVE.set(view)
    try:
        assert native() is result
        with pytest.raises(ValueError, match='native error'):
            native(True)
        assert seen == [False,True]
        assert len(view.stages)==2
        assert [row['status'] for row in view.stages]==['failure','failure']
        assert view.stages[0]['exit_code']==7
        assert view.stages[1]['exception_type']=='ValueError'
        assert view.stages[0]['id']!=view.stages[1]['id']
        assert not view._active_tokens
    finally:
        _ACTIVE.reset(token)
        view.close()


def test_native_results_not_replaced_on_presentation_failure(monkeypatch):
    view=OverlayLiveProjection(source={},enabled=True)
    calls=[]
    @overlay_boundary('transaction','native call')
    def native():
        calls.append(1)
        return 43
    def broken(*args,**kwargs):
        raise RuntimeError('UI failed')
    monkeypatch.setattr(view,'begin',broken)
    token=_ACTIVE.set(view)
    try:
        assert native()==43 and calls==[1] and view._broken
    finally:
        _ACTIVE.reset(token)
        view.close()


def test_progress_stable_attempts_and_unknown_completion():
    view=OverlayLiveProjection(source={},enabled=True,console=Console(file=StringIO(),width=40,height=18))
    outer=view.begin('artifact','apply')
    extract=view.begin('artifact','extract verified plan')
    view.tick(completed=3,total=8)
    view.tick(completed=10,total=8)
    assert view.stages[-1]['completed']==3
    view._render()
    view.key('k'); selection=view._selected_id
    view.end(extract,native_value={'applied':3})
    view._render()
    assert view._selected_id==selection
    assert view.stages[-1]['status']=='returned' and view.stages[-1]['completed']==3
    view.end(outer,results=[OperationResult('apply',[],0,0.0,'',[])])
    view.finish_results([OperationResult('apply',[],0,0.0,'',[])])
    assert view.data['completion_status']=='APPLY_RETURNED_COMMIT_SESSION_UNVERIFIED'
    assert view.data['native_exit']==0


@pytest.mark.parametrize('fail',[False,True])
def test_native_cli_actual_apply_commit_and_rollback_pty(tmp_path,fail):
    import pexpect
    repo=tmp_path/'repo';repo.mkdir()
    git(repo,'init','-q');git(repo,'config','user.name','M39 Fixture');git(repo,'config','user.email','fixture@example.invalid')
    (repo/'file.txt').write_text('old\n')
    (repo/'.gitignore').write_text('.devtool/\n')
    (repo/'.devtool.toml').write_text('[project]\nkind="generic"\nrestore_command="true"\nbuild_command="true"\ntest_command=\'bash -c "echo M39_VALIDATION; sleep 0.3; exit '+('9' if fail else '0')+'"\'\n')
    git(repo,'add','-A');git(repo,'commit','-qm','base');before=git(repo,'rev-parse','HEAD')
    archive=tmp_path/'overlay.zip'
    with zipfile.ZipFile(archive,'w') as zf:
        zf.writestr('file.txt','new\n');zf.writestr('added.txt','added\n')
    # Observe the actual production renderer without mocking native execution.
    code=r'''
import json,sys,termios,signal
from pathlib import Path
from devtool.m6_live import OverlayLiveProjection
from devtool.live_controller import ForegroundLiveController
from devtool.cli import main
fd=sys.stdin.fileno();before=termios.tcgetattr(fd)
handlers={s:signal.getsignal(s) for s in (signal.SIGTERM,signal.SIGHUP,signal.SIGINT)}
views=[]
orig=OverlayLiveProjection.__init__
def capture(self,*args,**kwargs):
    orig(self,*args,**kwargs);views.append(self)
OverlayLiveProjection.__init__=capture
rc=main(sys.argv[2:])
assert termios.tcgetattr(fd)==before
assert ForegroundLiveController._active is None
assert all(signal.getsignal(s)==v for s,v in handlers.items())
assert len(views)==1
view=views[0]
Path(sys.argv[1]).write_text(json.dumps({'rc':rc,'rows':list(view.stages),'completion':view.data['completion_status'],'broken':view._broken,'opened':view._opened},default=str))
print('M39_TTY_RESTORED',flush=True)
raise SystemExit(rc)
'''
    receipt=tmp_path/'projection.json'
    env={**os.environ,'PYTHONPATH':str(ROOT),'PYTHONDONTWRITEBYTECODE':'1','HOME':str(tmp_path),'DEVTOOL_XDG_DIR':str(tmp_path/'xdg'),'TERM':'xterm-256color'}
    for k in ('CI','NO_COLOR','CLICOLOR','COLUMNS','LINES','DEVTOOL_EXECUTION_PRESENTATION','DEVTOOL_JOB_UI'):env.pop(k,None)
    args=['-B','-c',code,str(receipt),'--repo',str(repo),'--yes','--no-clipboard','apply-overlay',str(archive),'--keep-artifact','--validate','--test-profile','full','--rollback-on-failure','--commit','m39 fixture','--signing','off']
    child=pexpect.spawn(sys.executable,args,env=env,cwd=str(repo),encoding='utf-8',timeout=45,dimensions=(30,100))
    log=StringIO();child.logfile_read=log
    try:
        child.expect(pexpect.EOF)
        child.close()
        assert receipt.exists(),log.getvalue()[-10000:]
        evidence=json.loads(receipt.read_text());rows=evidence['rows'];names=[r['name'] for r in rows]
        assert evidence['opened'] and not evidence['broken'],log.getvalue()[-8000:]
        assert 'M39_TTY_RESTORED' in log.getvalue()
        assert 'artifact · extract verified plan' in names and any('validation ·' in n for n in names)
        assert len({r['id'] for r in rows})==len(rows)
        if fail:
            assert evidence['rc']!=0 and child.exitstatus==evidence['rc']
            assert 'transaction · rollback' in names
            assert git(repo,'rev-parse','HEAD')==before
            assert (repo/'file.txt').read_text()=='old\n' and not (repo/'added.txt').exists()
        else:
            assert evidence['rc']==child.exitstatus==0
            assert 'commit · native Git operation' in names
            assert 'transaction · complete and publish result' in names
            assert git(repo,'rev-parse','HEAD')!=before
            assert git(repo,'show','HEAD:file.txt')=='new'
        assert 'M6_PRESENTATION_WARNING' not in log.getvalue()
    finally:
        if child.isalive():child.close(force=True)


@pytest.mark.parametrize('matching',[True,False])
def test_real_native_adoption_binding_and_reuse(tmp_path,monkeypatch,matching):
    from tests.test_native_delivery_continuity_m3 import fixture
    from devtool.native_delivery_continuity import adopt_after_apply
    repo,archive,state,receipt,_,results=fixture(tmp_path,monkeypatch)
    view=OverlayLiveProjection(source={'artifact_sha256':receipt['sha256'] if matching else '0'*64},enabled=True)
    token=_ACTIVE.set(view)
    try:
        one=adopt_after_apply(repo,archive,receipt['manifest'],results,state_root=state)
        two=adopt_after_apply(repo,archive,receipt['manifest'],results,state_root=state)
        assert two['id']==one['id'] and two['reused'] is True
        assert git(repo,'rev-parse','HEAD')==receipt['commit_hash']
        assert len(list(state.glob('*.json')))==1
        assert view.data.get('_committed_binding')==((receipt['commit_hash'],one['id']) if matching else None)
        assert [r['status'] for r in view.stages]==(['success','success'] if matching else ['returned','returned'])
    finally:
        _ACTIVE.reset(token)
        view.close()
