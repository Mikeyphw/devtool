"""M40: native authority and terminal restoration across actual prompts/output."""
from __future__ import annotations

from io import StringIO
import json
import os
from pathlib import Path
import sys
import zipfile

import pytest
from rich.console import Console

from devtool.m6_live import OverlayLiveProjection
from devtool.overlay_observation import _ACTIVE, native_confirm, overlay_output, overlay_output_activity, overlay_recovery_result
from tests.test_tlo_m39_overlay_lifecycle import git

ROOT=Path(__file__).resolve().parents[1]


def test_native_prompt_returns_exact_policy_decision_and_interrupt():
    view=OverlayLiveProjection(source={},enabled=True,console=Console(file=StringIO(),width=80,height=25))
    calls=[]
    def ask(prompt,**kw):
        calls.append((prompt,kw));assert view._prompt_depth==1;return kw['default']
    token=_ACTIVE.set(view)
    try:
        assert native_confirm(ask,'safe prompt',default=False) is False
        assert native_confirm(ask,'safe prompt',default=True) is True
        def interrupted(*a,**k):raise KeyboardInterrupt
        with pytest.raises(KeyboardInterrupt):native_confirm(interrupted,'native prompt')
        assert [r['status'] for r in view.stages]==['declined','accepted','interrupted']
        assert view.stages[-1]['exit_code']==130
        assert view._prompt_depth==0 and calls==[('safe prompt',{'default':False}),('safe prompt',{'default':True})]
        assert not view._active_tokens
    finally:_ACTIVE.reset(token);view.close()


@pytest.mark.parametrize('code,state',[(1,'failure'),(124,'timed_out'),(130,'interrupted'),(143,'interrupted'),(0,'unverified')])
def test_native_exit_projection_does_not_invent_success(code,state):
    view=OverlayLiveProjection(source={},enabled=True,console=Console(file=StringIO(),width=80,height=25))
    t=view.begin('validation','native')
    view.end(t,error=SystemExit(code));view.abort(SystemExit(code))
    assert view.stages[0]['status']==state and view.stages[0]['exit_code']==code
    assert view.data['native_exit']==code and view.data['completion_status']==state
    view.close()


def test_output_bounded_stream_redaction_and_actual_recovery_receipt(monkeypatch):
    view=OverlayLiveProjection(source={},enabled=True,console=Console(file=StringIO(),width=80,height=25))
    token=_ACTIVE.set(view)
    try:
        overlay_output_activity();before=view._last_output_at
        overlay_output('Devtool heartbeat');assert view._last_output_at==before
        for text in ('\x1b[31m-----BEGIN PRIVATE KEY-----','body-should-not-leak','-----END PRIVATE KEY-----','TOKEN=ghp_abcdefghijklmnopqrstuvwxyz1234567890'):
            overlay_output(text)
        assert 'body-should-not-leak' not in '\n'.join(view._output) and 'ghp_' not in '\n'.join(view._output)
        for i in range(500):overlay_output('line-'+str(i))
        assert len(view._output)==400 and view._output[-1]=='line-499' and view._last_output_at==before
        overlay_recovery_result({'action':'recover','session_id':'session-1','revision':12,'state':'rollback-failed','data':{'rollback':{'returncode':7,'output':'private-body'},'recovered_phases':['a']}},5)
        assert view.data['validation_state']=='rollback-failed' and view.data['rollback_state']=='native rollback returned 7'
        assert view.data['recovery_result']=='recovery-required' and 'replay' in view.data['recovery_guidance']
        assert 'private-body' not in str(view.data)
    finally:_ACTIVE.reset(token);view.close()


@pytest.mark.parametrize('accept',[False,True])
def test_real_native_apply_confirmation_pty(tmp_path,accept):
    import pexpect
    repo=tmp_path/'repo';repo.mkdir();git(repo,'init','-q');git(repo,'config','user.name','Fixture');git(repo,'config','user.email','fixture@example.invalid')
    (repo/'file.txt').write_text('old\n');(repo/'.gitignore').write_text('.devtool/\n');(repo/'.devtool.toml').write_text('[project]\nkind="generic"\nrestore_command="true"\nbuild_command="true"\ntest_command=\'bash -c "echo M40_NATIVE_OUTPUT; sleep 0.2"\'\n')
    git(repo,'add','-A');git(repo,'commit','-qm','base');before=git(repo,'rev-parse','HEAD')
    archive=tmp_path/'overlay.zip'
    with zipfile.ZipFile(archive,'w') as z:z.writestr('file.txt','new\n')
    receipt=tmp_path/'view.json';code=r'''
import json,sys,termios,signal
from pathlib import Path
from devtool.m6_live import OverlayLiveProjection
from devtool.live_controller import ForegroundLiveController
from devtool.cli import main
fd=sys.stdin.fileno();before=termios.tcgetattr(fd);handlers={s:signal.getsignal(s) for s in (signal.SIGTERM,signal.SIGHUP,signal.SIGINT)}
views=[];orig=OverlayLiveProjection.__init__
def capture(self,*a,**k):orig(self,*a,**k);views.append(self)
OverlayLiveProjection.__init__=capture
try:rc=main(sys.argv[2:])
except SystemExit as exc:rc=exc.code if type(exc.code) is int else 1
assert termios.tcgetattr(fd)==before and ForegroundLiveController._active is None
assert all(signal.getsignal(s)==v for s,v in handlers.items())
v=views[0]
Path(sys.argv[1]).write_text(json.dumps({'rc':rc,'data':v.data,'rows':list(v.stages),'output':list(v._output),'broken':v._broken},default=str));print('M40_TTY_RESTORED',flush=True);raise SystemExit(rc)
'''
    env={**os.environ,'PYTHONPATH':str(ROOT),'PYTHONDONTWRITEBYTECODE':'1','HOME':str(tmp_path),'DEVTOOL_XDG_DIR':str(tmp_path/'xdg'),'TERM':'xterm-256color'}
    for k in ('CI','NO_COLOR','CLICOLOR','COLUMNS','LINES','DEVTOOL_EXECUTION_PRESENTATION','DEVTOOL_JOB_UI'):env.pop(k,None)
    args=['-B','-c',code,str(receipt),'--repo',str(repo),'--no-clipboard','apply-overlay',str(archive),'--interactive','--keep-artifact','--validate','--test-profile','full','--rollback-on-failure','--commit','m40 fixture','--signing','off']
    child=pexpect.spawn(sys.executable,args,env=env,cwd=str(repo),encoding='utf-8',timeout=40,dimensions=(30,100));log=StringIO();child.logfile_read=log
    try:
        child.expect('Apply this artifact\\?');child.sendline('y' if accept else 'n')
        # Native commit/dirty-worktree prompts retain their normal decision path.
        while True:
            index=child.expect([pexpect.EOF,r'\[[yY]/[nN]\]',r'\[[nN]/[yY]\]'])
            if index==0:break
            child.sendline('y' if accept else 'n')
        child.close()
        assert receipt.exists(),log.getvalue()[-8000:]
        data=json.loads(receipt.read_text());assert not data['broken'],log.getvalue()[-8000:]
        prompts=[r for r in data['rows'] if r['stage_key'][0]=='prompt'];assert prompts and prompts[0]['status']==('accepted' if accept else 'declined')
        assert child.exitstatus==data['rc'] and 'M40_TTY_RESTORED' in log.getvalue()
        if accept:
            assert data['rc']==0 and git(repo,'rev-parse','HEAD')!=before and (repo/'file.txt').read_text()=='new\n'
        else:
            assert data['rc']!=0 and git(repo,'rev-parse','HEAD')==before and (repo/'file.txt').read_text()=='old\n'
            assert data['data']['completion_status']=='cancelled'
        assert 'M6_PRESENTATION_WARNING' not in log.getvalue()
    finally:
        if child.isalive():child.close(force=True)
