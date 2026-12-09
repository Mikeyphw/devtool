"""EOR12: exact event binding, bounded fallback and executable transport fixtures."""
from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock

import pytest

from devtool import notification_broker as b
from devtool.android_live_hud import terminal_alert
from devtool.apply_notifications import ApplyNotification, post_apply_notification

RUN = 'a' * 32
EVENT = b.event_id(RUN, 'apply-completion')


@pytest.mark.parametrize('status,reply,native,expected,actions,native_calls', [
    ('acknowledged', None, 'submitted', 'acknowledged', ['status'], 0),
    ('ready', 'acknowledged', 'submitted', 'acknowledged', ['status', 'submit'], 0),
    ('ready', 'unavailable', 'submitted', 'submitted', ['status', 'submit'], 1),
    ('ready', 'unavailable', 'unavailable', 'unavailable', ['status', 'submit'], 1),
    ('ready', 'unknown', 'submitted', 'unknown', ['status', 'submit'], 0),
    ('claimed-unknown', None, 'submitted', 'unknown', ['status'], 0),
    ('unknown', None, 'submitted', 'submitted', ['status'], 1),
    ('unavailable', None, 'submitted', 'submitted', ['status'], 1),
    ('unavailable', 'acknowledged', 'unavailable', 'acknowledged', ['status', 'submit'], 1),
    ('unavailable', None, 'failed', 'failed', ['status'], 1),
    ('unavailable', None, 'unknown', 'unknown', ['status'], 1),
])
def test_auto_fallback_is_bounded(tmp_path, monkeypatch, status, reply, native, expected, actions, native_calls):
    def companion(action, invocation, event, channel, **kw):
        assert (invocation, event, channel) == (RUN, EVENT, 'toasts')
        return status if action == 'status' else reply
    bridge = Mock(side_effect=companion)
    sender = Mock(return_value=b.Outcome(native, 'termux-toast'))
    monkeypatch.setattr('devtool.android_live_hud.terminal_alert', bridge)
    opts = dict(android=True, channels={'toasts': sender}, root=tmp_path/'state',
                env={'DEVTOOL_TOASTS': 'auto'}, android_text={'text':'completed'})
    assert b.dispatch(RUN, 'apply-completion', **opts)['channels']['toasts']['state'] == expected
    assert b.dispatch(RUN, 'apply-completion', **opts)['channels']['toasts']['state'] == 'duplicate'
    assert [c.args[0] for c in bridge.call_args_list] == actions
    assert sender.call_count == native_calls


@pytest.mark.parametrize('mode,expected', [('off','global-policy-off'),('on','submitted')])
def test_explicit_policy_never_probes(tmp_path, monkeypatch, mode, expected):
    bridge = Mock(side_effect=AssertionError('unexpected probe'))
    monkeypatch.setattr('devtool.android_live_hud.terminal_alert', bridge)
    sender = Mock(return_value=b.Outcome('submitted','termux-toast'))
    row = b.dispatch(RUN, 'apply-completion', android=True, channels={'toasts':sender}, root=tmp_path/'state',
                     env={'DEVTOOL_TOASTS':mode}, android_text={'text':'done'})
    assert row['channels']['toasts']['state']==expected
    bridge.assert_not_called()
    assert sender.call_count == int(mode=='on')


def test_full_event_tags_are_independent(tmp_path, monkeypatch):
    import devtool.apply_notifications as a
    calls=[]
    monkeypatch.setattr(a.shutil,'which',lambda _: '/helper')
    monkeypatch.setattr(b,'run_helper',lambda argv,**kw: calls.append(argv) or b.Outcome('submitted','termux-notification'))
    env={'XDG_STATE_HOME':str(tmp_path),'DEVTOOL_NOTIFICATIONS':'on','DEVTOOL_TOASTS':'off'}
    for run,event in [(RUN,'apply-completion'),('b'*32,'apply-completion'),(RUN,'detach'),(RUN,'apply-completion')]:
        post_apply_notification(ApplyNotification('Title','Body','Toast',invocation_id=run,event=event),android=True,env=env)
    tags=[args[args.index('--id')+1] for args in calls]
    assert len(tags)==len(set(tags))==3
    assert tags[0]=='devtool-'+EVENT and all(len(x)==72 for x in tags)


@pytest.mark.parametrize('variant,expected', [('valid','acknowledged'),('ready','ready'),('claimed','claimed-unknown'),('legacy','unknown'),('nonce','unknown'),('event','unknown'),('channel','unknown'),('duplicate','unknown'),('rejected','unavailable'),('bad-exit','unknown')])
def test_real_am_protocol(tmp_path, monkeypatch, variant, expected):
    helper=tmp_path/'am'
    helper.write_text('#!'+sys.executable+'\n'+'''import sys,os
args=sys.argv
get=lambda k: args[args.index(k)+1]
nonce,event,channel=get('nonce'),get('event_id'),get('channel')
variant=os.environ['TEST_VARIANT']
code,state=100,'acknowledged'
if variant=='nonce': nonce='0'*32
if variant=='event': event='0'*64
if variant=='channel': channel='notifications'
if variant=='ready': code,state=207,'ready'
if variant=='claimed': code,state=206,'claimed-unknown'
line=f'Broadcast completed: result={code}, data="alert-v1:{nonce}:{event}:{channel}:{state}"'
if variant=='legacy': line='Broadcast completed: result=0'
if variant=='rejected': line='Broadcast completed: result=202, data="unknown-action"'
print(line)
if variant=='duplicate': print(line)
if variant=='bad-exit': sys.exit(2)
''')
    helper.chmod(0o700)
    monkeypatch.setenv('DEVTOOL_ANDROID_AM',str(helper))
    monkeypatch.setenv('DEVTOOL_ANDROID_HUD_TOKEN','secret-fixture')
    monkeypatch.setenv('DEVTOOL_ANDROID_HUD_COMPONENT','io.github.mikeceead.devtoolhud.debug/io.github.mikeceead.devtoolhud.BridgeReceiver')
    monkeypatch.setenv('TEST_VARIANT',variant)
    assert terminal_alert('status',RUN,EVENT,'toasts')==expected
    if variant=='ready': assert terminal_alert('submit',RUN,EVENT,'toasts',text='done')=='unknown'


def test_missing_pairing_and_timeout_are_not_acknowledgement(tmp_path, monkeypatch):
    monkeypatch.delenv('DEVTOOL_ANDROID_HUD_TOKEN',raising=False)
    monkeypatch.setenv('DEVTOOL_ANDROID_HUD_TOKEN_FILE',str(tmp_path/'missing'))
    monkeypatch.setenv('DEVTOOL_ANDROID_AM','am')
    sender=Mock(side_effect=subprocess.TimeoutExpired('am',3))
    monkeypatch.setattr('devtool.android_live_hud.subprocess.run',sender)
    assert terminal_alert('submit',RUN,EVENT,'toasts')=='unavailable'
    sender.assert_not_called()
    monkeypatch.setenv('DEVTOOL_ANDROID_HUD_TOKEN','secret-fixture')
    assert terminal_alert('submit',RUN,EVENT,'toasts')=='unknown'
    sender.assert_called_once()
    assert sender.call_args.kwargs['timeout']==3
    assert 'su' not in sender.call_args.args[0]


def test_pure_java_bridge_protocol_matches_python_digest(tmp_path):
    import shutil
    if not shutil.which('javac') or not shutil.which('java'):
        pytest.skip('JDK unavailable; hosted JVM gate remains independent')
    source=Path('android/devtool-live-hud/app/src/main/java/io/github/mikeceead/devtoolhud/BridgeProtocol.java')
    runner=tmp_path/'Test.java'
    runner.write_text('''package io.github.mikeceead.devtoolhud;
public class Test { public static void main(String[] args) {
    if (!BridgeProtocol.isApplyCompletion(args[0], args[1])) throw new AssertionError("apply mismatch");
    if (BridgeProtocol.isApplyCompletion(args[0], args[2])) throw new AssertionError("other event accepted");
    if (!BridgeProtocol.isExpectedAction("example.debug", "example.debug.ALERT_STATUS")) throw new AssertionError("status");
    if (!BridgeProtocol.isExpectedAction("example.debug", "example.debug.ALERT_SUBMIT")) throw new AssertionError("submit");
    if (BridgeProtocol.isExpectedAction("example.debug", "example.ALERT_SUBMIT")) throw new AssertionError("foreign package");
    if (RunIdentity.notificationId("Aa") != RunIdentity.notificationId("BB")) throw new AssertionError("collision fixture");
    if (RunIdentity.notificationTag("Aa").equals(RunIdentity.notificationTag("BB"))) throw new AssertionError("tag collision");
}}''')
    subprocess.run(['javac','-d',str(tmp_path),str(source),str(source.with_name('RunIdentity.java')),str(runner)],check=True,timeout=20)
    subprocess.run(['java','-cp',str(tmp_path),'io.github.mikeceead.devtoolhud.Test',RUN,EVENT,b.event_id(RUN,'detach')],check=True,timeout=10)


def test_chroot_parent_claim_and_channels(tmp_path, monkeypatch):
    from devtool.termux_chroot_runner import _post_chroot_apply_notification
    import devtool.apply_notifications as a
    monkeypatch.setenv('XDG_STATE_HOME',str(tmp_path))
    monkeypatch.setenv('DEVTOOL_GLOBAL_CONFIG',str(tmp_path/'missing.toml'))
    env={'XDG_STATE_HOME':str(tmp_path),'DEVTOOL_NOTIFICATIONS':'on','DEVTOOL_TOASTS':'off'}
    sender=Mock(return_value=b.Outcome('submitted','termux-notification'))
    monkeypatch.setattr(a,'_post_termux_notification',sender)
    first=_post_chroot_apply_notification(['apply-overlay','artifact.zip'],0,'',env,invocation_id=RUN)
    second=_post_chroot_apply_notification(['apply-overlay','artifact.zip'],0,'',env,invocation_id=RUN)
    assert first['channels']['notifications']['state']=='submitted'
    assert first['channels']['toasts']['state']=='global-policy-off'
    assert second['channels']['notifications']['state']=='duplicate'
    sender.assert_called_once()


def test_exact_shared_launcher_auto_ack_and_native_fallback(tmp_path):
    import json
    import os
    from devtool.launcher_v4_install import build, verify_build
    raw=build(Path.cwd())
    assert verify_build(raw)['schema']=='devtool.launcher-build.v1'
    archive=tmp_path/'launcher.pyz';archive.write_bytes(raw)
    am=tmp_path/'am';helper=tmp_path/'termux-toast';calls=tmp_path/'calls'
    am.write_text('#!'+sys.executable+'\n'+'''import os,sys
args=sys.argv
get=lambda k: args[args.index(k)+1]
nonce,event,channel=get('nonce'),get('event_id'),get('channel')
with open(os.environ['CALLS'],'a') as f: f.write('probe\\n')
if os.environ['VARIANT']=='owned':
    print(f'Broadcast completed: result=100, data="alert-v1:{nonce}:{event}:{channel}:acknowledged"')
else:
    print('Broadcast completed: result=0')
''')
    helper.write_text('#!/bin/sh\nprintf "native\\n" >> "$CALLS"\n')
    am.chmod(0o700);helper.chmod(0o700)
    env={**os.environ,'HOME':str(tmp_path),'XDG_STATE_HOME':str(tmp_path/'state'),
         'TERMUX_VERSION':'test','PATH':str(tmp_path)+os.pathsep+os.environ['PATH'],
         'DEVTOOL_GLOBAL_CONFIG':str(tmp_path/'absent.toml'),'DEVTOOL_TOASTS':'auto',
         'DEVTOOL_NOTIFICATIONS':'off','DEVTOOL_ANDROID_AM':str(am),
         'DEVTOOL_ANDROID_HUD_TOKEN':'secret-fixture','CALLS':str(calls),
         'DEVTOOL_ANDROID_HUD_COMPONENT':'io.github.mikeceead.devtoolhud.debug/io.github.mikeceead.devtoolhud.BridgeReceiver'}
    env.pop('DEVTOOL_INSIDE_TERMUX_CHROOT',None)
    args=[sys.executable,'-I','-B',str(archive),'lifecycle','--package',str(tmp_path/'absent.zip'),
          '--sha256','a'*64,'--repo',str(tmp_path/'repo'),'--runtime',str(tmp_path/'runtime'),
          '--runtime-commit','b'*40,'--runtime-tree','c'*40,'--notify','--json']
    for variant,expected in [('owned','acknowledged'),('legacy','submitted')]:
        proc=subprocess.run(args,env={**env,'VARIANT':variant},capture_output=True,text=True,timeout=20)
        assert proc.returncode==2,(proc.stdout,proc.stderr)
        result=json.loads(proc.stdout)
        assert result['notification']['channels']['toasts']['state']==expected
        assert result['notification_submitted'] is True
        assert not result['native_result_verified'] and not result['device_qualified']
        assert 'secret-fixture' not in proc.stdout
    assert calls.read_text().splitlines()==['probe','probe','native']
