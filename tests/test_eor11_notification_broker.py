"""Broker qualification with real process contention and transport failures."""
import json
import os
import subprocess
import sys
from unittest.mock import Mock

import pytest

from devtool import notification_broker as b
from devtool.apply_notifications import ApplyNotification, post_apply_notification

KEY = 'a' * 32
ENV = {'DEVTOOL_NOTIFICATIONS': 'on', 'DEVTOOL_TOASTS': 'on'}


def emit(root, callback, *, key=KEY, env=ENV, semantic=True):
    return b.dispatch(key, 'completion', android=True, channels={'toasts': callback}, root=root,
                      env=env, should_emit=semantic)['channels']['toasts']


def test_disabled_policy_does_not_probe_or_dispatch(tmp_path, monkeypatch):
    probe = Mock(side_effect=AssertionError('probe forbidden'))
    monkeypatch.setattr(b.controls, 'companion_installed', probe)
    sender = Mock()
    assert emit(tmp_path/'state', sender, semantic=False)['state'] == 'semantic-policy-off'
    assert emit(tmp_path/'state', sender, env={'DEVTOOL_TOASTS':'off'})['state'] == 'global-policy-off'
    probe.assert_not_called()
    sender.assert_not_called()
    assert not (tmp_path/'state').exists()


def test_independent_channels_and_distinct_invocations(tmp_path):
    send = Mock(return_value=b.Outcome('submitted', 'termux-toast'))
    notif = Mock(return_value=b.Outcome('failed', 'termux-notification'))
    root = tmp_path/'state'
    first = b.dispatch(KEY,'completion',android=True,root=root,env=ENV,channels={'notifications':notif,'toasts':send})
    assert first['channels']['notifications']['state'] == 'failed'
    assert first['channels']['toasts']['state'] == 'submitted'
    assert emit(root,send)['state'] == 'duplicate'
    assert emit(root,send,key='b'*32)['state'] == 'submitted'
    assert send.call_count == 2 and notif.call_count == 1
    assert len(list(root.iterdir())) == 3
    for record in root.glob('*/result.json'):
        assert record.stat().st_mode & 0o077 == 0
        assert record.parent.stat().st_mode & 0o077 == 0
        assert set(json.loads(record.read_text())) == {'schema','channel','event_id','state','backend'}


def test_concurrent_process_claim(tmp_path):
    code = '''import sys, time
from pathlib import Path
from devtool import notification_broker as b
root, log = map(Path,sys.argv[1:])
def send():
    with log.open('a') as f: f.write('sent\\n')
    time.sleep(.15)
    return b.Outcome('submitted','termux-toast')
print(b.dispatch('a'*32,'completion',android=True,channels={'toasts':send},root=root,env={'DEVTOOL_TOASTS':'on'}))
'''
    root, log = tmp_path/'state', tmp_path/'calls'
    procs = [subprocess.Popen([sys.executable,'-c',code,str(root),str(log)],stdout=subprocess.PIPE,stderr=subprocess.PIPE) for _ in range(6)]
    for proc in procs:
        out,err=proc.communicate(timeout=15)
        assert proc.returncode == 0, (out,err)
    assert log.read_text() == 'sent\n'
    assert emit(root,Mock())['state'] == 'duplicate'


def test_process_death_after_claim_never_replays(tmp_path):
    code = '''import os,sys
from pathlib import Path
from devtool import notification_broker as b
b.dispatch('a'*32,'completion',android=True,channels={'toasts':lambda:os._exit(7)},root=Path(sys.argv[1]),env={'DEVTOOL_TOASTS':'on'})'''
    root=tmp_path/'state'
    assert subprocess.run([sys.executable,'-c',code,str(root)],timeout=10).returncode == 7
    sender=Mock()
    assert emit(root,sender)['state']=='in-flight-or-unknown'
    sender.assert_not_called()


def test_publication_failure_is_not_replayed(tmp_path,monkeypatch):
    monkeypatch.setattr(b,'_publish',Mock(side_effect=OSError('disk failure')))
    send=Mock(return_value=b.Outcome('submitted','termux-toast'))
    assert emit(tmp_path/'state',send)=={'state':'submitted','backend':'termux-toast','recorded':False}
    assert emit(tmp_path/'state',send)['state']=='in-flight-or-unknown'
    send.assert_called_once()


@pytest.mark.parametrize('kind',['symlink','public','claim-symlink'])
def test_unsafe_state_fails_closed(tmp_path,kind):
    root=tmp_path/'state'; target=tmp_path/'target';target.mkdir(mode=0o700)
    if kind=='symlink': root.symlink_to(target)
    else:
        root.mkdir(mode=0o700)
        if kind=='public': root.chmod(0o755)
        else: (root/(b.event_id(KEY,'completion')+'-toasts')).symlink_to(target)
    send=Mock()
    assert emit(root,send)['state']=='state-unavailable'
    send.assert_not_called()
    assert not list(target.iterdir())


@pytest.mark.parametrize('content',[b'{}',b'x'*2000,b'\xff',b'{"state":"submitted","state":"failed"}'])
def test_bad_receipt_never_replayed(tmp_path,content):
    root=tmp_path/'state';root.mkdir(mode=0o700)
    directory=root/(b.event_id(KEY,'completion')+'-toasts');directory.mkdir(mode=0o700)
    member=directory/'result.json';member.write_bytes(content);member.chmod(0o600)
    sender=Mock()
    assert emit(root,sender)['state']=='in-flight-or-unknown'
    sender.assert_not_called()


@pytest.mark.parametrize('code,state',[('pass','submitted'),('raise SystemExit(4)','failed'),('import time; time.sleep(5)','unknown')])
def test_real_bounded_helpers(code,state):
    assert b.run_helper([sys.executable,'-c',code],backend='termux-toast',timeout=2.0).state==state


def test_missing_helper(tmp_path):
    assert b.run_helper([str(tmp_path/'absent')],backend='termux-toast').state=='unavailable'


@pytest.mark.parametrize('state,fallback',[('failed',False),('unavailable',True),('unknown',False),('submitted',False)])
def test_native_fallback_and_uncertainty(tmp_path,monkeypatch,state,fallback):
    monkeypatch.setenv('XDG_STATE_HOME',str(tmp_path))
    import devtool.apply_notifications as a
    monkeypatch.setattr(a,'_post_termux_toast',Mock(return_value=b.Outcome(state,'termux-toast')))
    bridge=Mock(return_value='acknowledged')
    monkeypatch.setattr('devtool.android_live_hud.terminal_alert',bridge)
    env={**os.environ,'DEVTOOL_NOTIFICATIONS':'off','DEVTOOL_TOASTS':'on'}
    note=ApplyNotification('Title','Body','Toast')
    row=post_apply_notification(note,android=True,env=env)
    assert row['channels']['toasts']['state']==('acknowledged' if fallback else state)
    assert bridge.called is fallback
    post_apply_notification(note,android=True,env=env)
    assert a._post_termux_toast.call_count==1


def test_exact_shared_build_preflight_alert(tmp_path):
    from pathlib import Path
    from devtool.launcher_v4_install import build, verify_build
    raw=build(Path.cwd())
    assert verify_build(raw)['schema']=='devtool.launcher-build.v1'
    archive=tmp_path/'shared.pyz';archive.write_bytes(raw)
    helper=tmp_path/'termux-toast'; calls=tmp_path/'calls'
    helper.write_text('#!/bin/sh\nprintf "%s\\n" "$@" >> "$TEST_CALLS"\n')
    helper.chmod(0o700)
    env={**os.environ,'HOME':str(tmp_path),'XDG_STATE_HOME':str(tmp_path/'state'),
         'TERMUX_VERSION':'test','PATH':str(tmp_path)+os.pathsep+os.environ['PATH'],
         'DEVTOOL_GLOBAL_CONFIG':str(tmp_path/'absent.toml'), 'DEVTOOL_TOASTS':'on',
         'DEVTOOL_NOTIFICATIONS':'off','TEST_CALLS':str(calls),'SECRET_TOKEN':'secret-fixture-credential'}
    env.pop('DEVTOOL_INSIDE_TERMUX_CHROOT',None)
    args=[sys.executable,'-I','-B',str(archive),'lifecycle','--package',str(tmp_path/'secret-fixture-credential.zip'),
          '--sha256','a'*64,'--repo',str(tmp_path/'repo'),'--runtime',str(tmp_path/'runtime'),
          '--runtime-commit','b'*40,'--runtime-tree','c'*40,'--notify','--json']
    for mode,expected in [('on','submitted'),('off','global-policy-off')]:
        proc=subprocess.run(args,env={**env,'DEVTOOL_TOASTS':mode},capture_output=True,text=True,timeout=20)
        assert proc.returncode==2,(proc.stdout,proc.stderr)
        result=json.loads(proc.stdout)
        assert result['notification']['channels']['toasts']['state']==expected
        assert result['notification_submitted'] is (mode=='on')
        assert not result['native_result_verified'] and not result['device_qualified']
        assert 'secret-fixture-credential' not in proc.stdout
    assert calls.read_text().count('Devtool lifecycle:')==1
    assert 'secret-fixture-credential' not in calls.read_text()
    transcripts=list((tmp_path/'state').rglob('*.jsonl'))
    assert any('"event":"notification"' in p.read_text() or '"event": "notification"' in p.read_text() for p in transcripts)


def test_completion_labels_distinguish_local_hosted_and_unknown(monkeypatch):
    from types import SimpleNamespace
    from devtool.launcher_v4 import _notification_text
    args=SimpleNamespace(action='lifecycle',approve_remote=False)
    row={'exit_code':0,'native_result_verified':True,'native':{'data':{'session':{'repository':'Owner/Repo','id':'b'*32},'remote_requested':False}}}
    text=_notification_text(args,row,{'correlation_id':KEY})
    assert all(x in text for x in ['Owner/Repo','session '+('b'*12),'run '+('a'*12),'local only','hosted CI not established'])
    assert 'release' not in text.lower()
    args.approve_remote=True
    row['native']['data']={'observation':{'required_ci_exit':0,'ci24_selected':True,'ci24':{'qualification_complete':True,'state':'PASS_CI24_VERIFIED','qualification_scope':'exact-source'}}}
    assert 'CI24 evidence verified' in _notification_text(args,row,None)
    row['native']['data']['observation']['ci24']['qualification_complete']=False
    assert 'CI24 not verified' in _notification_text(args,row,None)
    row['native_result_verified']=False
    assert 'result unverified' in _notification_text(args,row,None)
    row['native_result_verified']=True
    row['native']['data']={'session':{'repository':'Owner/secret-fixture','id':'b'*32}}
    monkeypatch.setenv('SECRET_TOKEN','secret-fixture')
    assert 'secret-fixture' not in _notification_text(args,row,None)
