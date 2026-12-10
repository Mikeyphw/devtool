"""Cross-layer completion ownership, including the legacy compatibility boundary."""
from pathlib import Path
import json
import os
import subprocess
import sys
from unittest.mock import Mock

import pytest

from devtool import notification_broker as broker
from devtool.android_live_hud import terminal_ownership

RUN = '1' * 32
EVENT = broker.event_id(RUN, 'apply-completion')
RESERVATION = '2' * 32
JAVA = Path('android/devtool-live-hud/app/src/main/java/io/github/mikeceead/devtoolhud')


@pytest.mark.parametrize('mode,status,submit,reserve,native,returned,expected,coord,actions,send_count', [
    ('auto','ready','unavailable','native-owned','submitted',None,'submitted','bound',['reserve'],1),
    ('auto','unavailable',None,'native-owned','unavailable','acknowledged','acknowledged','bound',['reserve','return'],1),
    ('auto','unavailable',None,'native-owned','unavailable','claimed-unknown','unknown','bound',['reserve','return'],1),
    ('auto','unavailable',None,'native-owned','unknown',None,'unknown','bound',['reserve'],1),
    ('auto','unavailable',None,'native-owned','failed',None,'failed','bound',['reserve'],1),
    ('auto','unknown',None,'unavailable','submitted',None,'submitted','unverified',['reserve'],1),
    ('auto','unknown',None,'unknown','submitted',None,'unknown','unverified',['reserve'],0),
    ('auto','ready','unavailable','claimed-unknown','submitted',None,'unknown','unverified',['reserve'],0),
    ('auto','ready','unavailable','acknowledged','submitted',None,'acknowledged','bound',['reserve'],0),
    ('on',None,None,'acknowledged','submitted',None,'acknowledged','bound',['reserve'],0),
    ('on',None,None,'native-owned','submitted',None,'submitted','bound',['reserve'],1),
    ('on',None,None,'unavailable','submitted',None,'submitted','unverified',['reserve'],1),
    ('on',None,'acknowledged','unavailable','unavailable',None,'acknowledged','unverified',['reserve'],1),
])
def test_apply_fallback_negotiates_ownership(tmp_path, monkeypatch, mode,status,submit,reserve,native,returned,expected,coord,actions,send_count):
    original = Mock(side_effect=lambda action,*args,**kw: status if action == 'status' else submit)
    owner = Mock(side_effect=lambda action,*args,**kw: reserve if action == 'reserve' else returned)
    monkeypatch.setattr('devtool.android_live_hud.terminal_alert', original)
    monkeypatch.setattr('devtool.android_live_hud.terminal_ownership', owner)
    send = Mock(return_value=broker.Outcome(native, 'termux-toast'))
    opts = dict(android=True, root=tmp_path/'state', channels={'toasts':send},
                env={'DEVTOOL_TOASTS':mode}, android_text={'text':'done'})
    row = broker.dispatch(RUN,'apply-completion',**opts)['channels']['toasts']
    assert row['state'] == expected and row['coordination'] == coord
    assert [call.args[0] for call in owner.call_args_list] == actions
    for call in owner.call_args_list:
        assert call.args[1:4] == (RUN,EVENT,'toasts')
    if len(actions)==2:
        assert owner.call_args_list[0].args[4] == owner.call_args_list[1].args[4]
    repeat = broker.dispatch(RUN,'apply-completion',**opts)['channels']['toasts']
    assert repeat['state']=='duplicate' and repeat['prior']['coordination']==coord
    assert send.call_count==send_count and owner.call_count==len(actions)
    if mode=='on' and reserve!='unavailable':
        original.assert_not_called()


@pytest.mark.parametrize('event,mode,should_emit', [('detach','on',True), ('apply-completion','off',True), ('apply-completion','on',False)])
def test_unrelated_hud_and_policy_off_do_not_claim(tmp_path, monkeypatch,event,mode,should_emit):
    owner=Mock(side_effect=AssertionError('ownership is apply completion only'))
    monkeypatch.setattr('devtool.android_live_hud.terminal_ownership',owner)
    sender=Mock(return_value=broker.Outcome('submitted','termux-toast'))
    broker.dispatch(RUN,event,android=True,channels={'toasts':sender},root=tmp_path/'state',
                    env={'DEVTOOL_TOASTS':mode},should_emit=should_emit,android_text={'text':'done'})
    owner.assert_not_called()
    assert sender.call_count==int(event=='detach')


@pytest.mark.parametrize('variant,expected', [('bound','native-owned'),('legacy-zero','unavailable'),('legacy-rejected','unavailable'),('forged','unknown'),('wrong-channel','unknown'),('bad-exit','unknown')])
def test_real_reservation_broadcast(tmp_path,monkeypatch,variant,expected):
    am=tmp_path/'am'
    am.write_text('#!'+sys.executable+'\n'+'''import sys,os
args=sys.argv
get=lambda k: args[args.index(k)+1]
assert get('-a').endswith('.ALERT_RESERVE')
assert get('reservation_id')=='2'*32
assert 'title' not in args and 'toast' not in args
nonce,event,channel=get('nonce'),get('event_id'),get('channel')
variant=os.environ['VARIANT']
if variant=='forged': nonce='0'*32
if variant=='wrong-channel': channel='notifications'
line=f'Broadcast completed: result=208, data="alert-v1:{nonce}:{event}:{channel}:native-owned"'
if variant=='legacy-zero': line='Broadcast completed: result=0'
if variant=='legacy-rejected': line='Broadcast completed: result=202, data="unknown-action"'
print(line)
if variant=='bad-exit': sys.exit(2)
''')
    am.chmod(0o700)
    monkeypatch.setenv('DEVTOOL_ANDROID_AM',str(am))
    monkeypatch.setenv('DEVTOOL_ANDROID_HUD_TOKEN','secret-fixture')
    monkeypatch.setenv('DEVTOOL_ANDROID_HUD_COMPONENT','io.github.mikeceead.devtoolhud.debug/io.github.mikeceead.devtoolhud.BridgeReceiver')
    monkeypatch.setenv('VARIANT',variant)
    assert terminal_ownership('reserve',RUN,EVENT,'toasts',RESERVATION)==expected


def test_real_exact_return_uses_same_claim_and_payload(tmp_path,monkeypatch):
    am=tmp_path/'am'; am.write_text('#!'+sys.executable+'\n'+'''import sys
args=sys.argv
get=lambda k: args[args.index(k)+1]
assert get('-a').endswith('.ALERT_RETURN') and get('reservation_id')=='2'*32
assert get('toast')=='done'
print(f'Broadcast completed: result=100, data="alert-v1:{get("nonce")}:{get("event_id")}:{get("channel")}:acknowledged"')
''');am.chmod(0o700)
    monkeypatch.setenv('DEVTOOL_ANDROID_AM',str(am))
    monkeypatch.setenv('DEVTOOL_ANDROID_HUD_TOKEN','secret-fixture')
    monkeypatch.setenv('DEVTOOL_ANDROID_HUD_COMPONENT','io.github.mikeceead.devtoolhud.debug/io.github.mikeceead.devtoolhud.BridgeReceiver')
    assert terminal_ownership('return',RUN,EVENT,'toasts',RESERVATION,text='done')=='acknowledged'
    assert terminal_ownership('return',RUN,EVENT,'toasts','bad',text='done')=='unavailable'


# Compile and execute the actual production Java ownership controller against
# deliberately minimal in-memory platform doubles. No claim of Android display,
# OS permission or hosted Android compilation is made by this JVM test.
STUBS = {
    'android/content/Intent.java': '''package android.content; import java.util.*; public class Intent {
        private final Map<String,String> m=new HashMap<>(); public Intent putExtra(String k,String v){m.put(k,v);return this;}
        public String getStringExtra(String k){return m.get(k);} }''',
    'android/content/SharedPreferences.java': '''package android.content; import java.util.*; public class SharedPreferences {
        private final Map<String,Object> m=new HashMap<>(); public boolean fail=false;
        public String getString(String k,String d){return m.containsKey(k)?(String)m.get(k):d;}
        public Map<String,?> getAll(){return new HashMap<>(m);} public boolean contains(String k){return m.containsKey(k);}
        public Editor edit(){return new Editor();} public class Editor { private final Map<String,Object> staged=new HashMap<>();
        public Editor putString(String k,String v){staged.put(k,v);return this;} public Editor putBoolean(String k,boolean v){staged.put(k,v);return this;}
        public Editor remove(String k){staged.put(k,null);return this;} public boolean commit(){if(fail)return false;
        for(Map.Entry<String,Object> e:staged.entrySet()){if(e.getValue()==null)m.remove(e.getKey());else m.put(e.getKey(),e.getValue());}return true;} } }''',
    'android/content/Context.java': '''package android.content; import java.util.*; import android.app.*; public class Context {
        public static final int MODE_PRIVATE=0; public final NotificationManager manager=new NotificationManager();
        private final Map<String,SharedPreferences> p=new HashMap<>(); public Context getApplicationContext(){return this;}
        public SharedPreferences getSharedPreferences(String name,int flags){return p.computeIfAbsent(name,k->new SharedPreferences());}
        public <T>T getSystemService(Class<T> type){return type.cast(manager);} public String getString(int id){return "channel";} }''',
    'android/app/Notification.java': '''package android.app; import android.content.*; import java.util.*; public class Notification {
        public static final int FLAG_ONGOING_EVENT=2,VISIBILITY_PRIVATE=0; public int flags=0; public final Extras extras=new Extras();
        private String channel; public String getChannelId(){return channel;} public static class Extras { private final Map<String,Object> m=new HashMap<>();
        public void putString(String k,String v){m.put(k,v);} public void putBoolean(String k,boolean v){m.put(k,v);}
        public String getString(String k){return (String)m.get(k);} public boolean getBoolean(String k,boolean d){return (Boolean)m.getOrDefault(k,d);} }
        public static class Builder { final Notification n=new Notification(); public Builder(Context c,String channel){n.channel=channel;}
        public Builder setSmallIcon(int v){return this;} public Builder setContentTitle(String v){return this;} public Builder setContentText(String v){return this;}
        public Builder setAutoCancel(boolean v){return this;} public Builder setOnlyAlertOnce(boolean v){return this;} public Builder setVisibility(int v){return this;}
        public Extras getExtras(){return n.extras;} public Notification build(){return n;} } }''',
    'android/app/NotificationChannel.java': '''package android.app; public class NotificationChannel { public final String id; public final int importance;
        public NotificationChannel(String i,String n,int v){id=i;importance=v;} public int getImportance(){return importance;} }''',
    'android/app/NotificationManager.java': '''package android.app; import java.util.*; import android.service.notification.*; public class NotificationManager {
        public static final int IMPORTANCE_NONE=0,IMPORTANCE_DEFAULT=3; public boolean enabled=true; public int calls=0; public boolean fail=false;
        public final Map<String,NotificationChannel> channels=new HashMap<>(); public final List<StatusBarNotification> active=new ArrayList<>();
        public boolean areNotificationsEnabled(){return enabled;} public NotificationChannel getNotificationChannel(String name){return channels.get(name);}
        public void createNotificationChannel(NotificationChannel c){channels.putIfAbsent(c.id,c);}
        public void notify(String tag,int id,Notification n){calls++;if(fail)throw new IllegalStateException();active.add(new StatusBarNotification(tag,id,n));}
        public StatusBarNotification[] getActiveNotifications(){return active.toArray(new StatusBarNotification[0]);} }''',
    'android/service/notification/StatusBarNotification.java': '''package android.service.notification; import android.app.*; public class StatusBarNotification {
        private final String tag; private final int id; private final Notification note; public StatusBarNotification(String t,int i,Notification n){tag=t;id=i;note=n;}
        public Notification getNotification(){return note;} public String getTag(){return tag;} public int getId(){return id;} }''',
    'android/widget/Toast.java': '''package android.widget; import android.content.*; public class Toast { public static final int LENGTH_SHORT=0;
        public static int calls=0; public static boolean fail=false; public static Toast makeText(Context c,String t,int n){return new Toast();}
        public void show(){calls++;if(fail)throw new IllegalStateException();} }''',
    'io/github/mikeceead/devtoolhud/Platform.java': '''package io.github.mikeceead.devtoolhud; import android.content.*;
        class R { static class string { static int channel_terminal_alerts_name=1; } static class drawable { static int ic_devtool_notification=2; } }
        class RunRecord { boolean terminal(){return true;} } class RunStore { static RunRecord find(Context c,String r){return new RunRecord();} }
        class NotificationController { static final String CHANNEL_ID="live"; static int notificationId(String r){return RunIdentity.notificationId(r);} }''',
}
JAVA_HARNESS = '''package io.github.mikeceead.devtoolhud;
import android.content.*; import android.app.*; import android.widget.Toast; import android.service.notification.*;
import java.util.concurrent.*; import java.util.concurrent.atomic.*;
public class OwnershipTest {
    static final String RUN="1".repeat(32), OTHER="3".repeat(32), RES="2".repeat(32), BAD="4".repeat(32);
    static void equal(Object a,Object b){if(!a.equals(b))throw new AssertionError(a+" != "+b);}
    static Intent req(String run,String channel,String res){return new Intent().putExtra("run_id",run).putExtra("event_id",BridgeProtocol.applyCompletion(run)).putExtra("channel",channel).putExtra("nonce",RUN).putExtra("reservation_id",res).putExtra("toast","done").putExtra("title","done");}
    static String send(Context c,Intent i,String action){return TerminalAlert.handle(c,i,action);}
    static SharedPreferences store(Context c){return c.getSharedPreferences("terminal_alerts_v1",0);}
    static String key(String run,String ch){return BridgeProtocol.applyCompletion(run)+":"+ch;}
    public static void main(String[] args)throws Exception{
        Context c=new Context(); Intent t=req(RUN,"toasts",RES), n=req(RUN,"notifications",RES);
        equal(BridgeProtocol.applyCompletion(RUN),args[0]);
        equal(TerminalOwnership.applyTask("Applying overlay bundle"),true);
        equal(TerminalOwnership.applyTask("test snapshot parser"),false);
        equal(TerminalOwnership.applyTask("Running tests"),false);
        equal(send(c,t,"STATUS"),"ready"); equal(store(c).contains(key(RUN,"toasts")),false);
        equal(send(c,t,"RESERVE"),"native-owned"); equal(send(c,t,"RESERVE"),"native-owned");
        equal(send(c,req(RUN,"toasts",BAD),"RESERVE"),"claimed-unknown");
        equal(send(c,req(RUN,"toasts",BAD),"RETURN"),"claimed-unknown");
        TerminalAlert.hudToast(c,RUN,"legacy completion"); equal(Toast.calls,0);
        equal(send(c,t,"RETURN"),"acknowledged"); equal(Toast.calls,1);
        TerminalAlert.hudToast(c,RUN,"repeat"); equal(Toast.calls,1);
        equal(send(c,t,"STATUS"),"acknowledged");
        equal(send(c,n,"RESERVE"),"native-owned");
        AtomicInteger posted=new AtomicInteger(),retired=new AtomicInteger();
        TerminalAlert.hudNotification(c,RUN,posted::incrementAndGet,retired::incrementAndGet);
        equal(posted.get(),0); equal(retired.get(),1);
        // Native helper missing and app disabled: only the exact reservation is cleared.
        c.manager.enabled=false; equal(send(c,n,"RETURN"),"unavailable"); equal(store(c).contains(key(RUN,"notifications")),false);
        TerminalAlert.hudNotification(c,RUN,posted::incrementAndGet,retired::incrementAndGet); equal(posted.get(),0);
        c.manager.enabled=true; TerminalAlert.hudNotification(c,RUN,posted::incrementAndGet,retired::incrementAndGet);
        equal(posted.get(),1); TerminalAlert.hudNotification(c,RUN,posted::incrementAndGet,retired::incrementAndGet); equal(posted.get(),1);
        equal(send(c,n,"RESERVE"),"acknowledged");
        TerminalAlert.hudToast(c,OTHER,"separate run"); equal(Toast.calls,2);
        // Legacy pre-send marker: unknown, not positive evidence; no replay.
        Context legacy=new Context(); legacy.getSharedPreferences("bridge_toasts",0).edit().putBoolean(RUN+":failed:7",true).commit();
        equal(send(legacy,t,"STATUS"),"claimed-unknown"); TerminalAlert.hudToast(legacy,RUN,"new sequence"); equal(Toast.calls,2);
        equal(send(legacy,req(OTHER,"toasts",RES),"STATUS"),"ready");
        // Actual legacy active untagged terminal notification, with exact identity.
        Notification old=new Notification.Builder(legacy,"live").build(); old.extras.putString("devtool.run_id",RUN);
        legacy.manager.active.add(new StatusBarNotification(null,RunIdentity.notificationId(RUN),old));
        equal(send(legacy,n,"STATUS"),"acknowledged"); TerminalAlert.hudNotification(legacy,RUN,posted::incrementAndGet,retired::incrementAndGet);
        legacy.manager.active.clear(); TerminalAlert.hudNotification(legacy,RUN,posted::incrementAndGet,retired::incrementAndGet); equal(posted.get(),1);
        // A running legacy notification is not terminal evidence.
        Context running=new Context(); old.flags=Notification.FLAG_ONGOING_EVENT; running.manager.active.add(new StatusBarNotification(null,RunIdentity.notificationId(RUN),old));
        equal(send(running,n,"STATUS"),"ready");
        // Failed durable reservation and failed submission never cause an extra send.
        Context failed=new Context(); store(failed).fail=true; equal(send(failed,t,"RESERVE"),"claimed-unknown"); equal(Toast.calls,2);
        store(failed).fail=false; Toast.fail=true; equal(send(failed,t,"SUBMIT"),"claimed-unknown"); equal(Toast.calls,3);
        Toast.fail=false; TerminalAlert.hudToast(failed,RUN,"no replay"); equal(Toast.calls,3);
        // Concurrent old HUD and native ownership: exactly one winner, independent channels.
        Context race=new Context(); CountDownLatch start=new CountDownLatch(1); AtomicReference<String> owner=new AtomicReference<>(); AtomicInteger calls=new AtomicInteger();
        Thread a=new Thread(()->{try{start.await(); owner.set(send(race,n,"RESERVE"));}catch(Exception e){throw new RuntimeException(e);}});
        Thread b=new Thread(()->{try{start.await();TerminalAlert.hudNotification(race,RUN,calls::incrementAndGet,()->{});}catch(Exception e){throw new RuntimeException(e);}});
        a.start();b.start();start.countDown();a.join();b.join(); equal(calls.get()+ ("native-owned".equals(owner.get())?1:0),1);
        equal(send(race,t,"STATUS"),"ready");
        System.out.println("PASS actual Java ownership controller, platform doubles");
    }
}
'''


def test_actual_java_ownership_controller(tmp_path):
    sources=[]
    for name,contents in STUBS.items():
        path=tmp_path/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_text(contents);sources.append(str(path))
    harness=tmp_path/'OwnershipTest.java';harness.write_text(JAVA_HARNESS);sources.append(str(harness))
    sources.extend(str(JAVA/name) for name in ('TerminalAlert.java','TerminalOwnership.java','BridgeProtocol.java','RunIdentity.java'))
    subprocess.run(['javac','-d',str(tmp_path),*sources],check=True,timeout=30)
    subprocess.run(['java','-cp',str(tmp_path),'io.github.mikeceead.devtoolhud.OwnershipTest',EVENT],check=True,timeout=15)


def test_receivers_and_hud_route_to_same_controller():
    receiver=(JAVA/'BridgeReceiver.java').read_text()
    assert receiver.index('BridgeSecrets.accepts') < receiver.index('TerminalAlert.handle')
    assert receiver.index('RunStore.update(context, update)') < receiver.index('controller.post(update)')
    assert 'TerminalAlert.hudToast(context, update.runId' in receiver
    assert 'showToast(context, intent.getStringExtra("toast"))' in receiver  # independent explicit toast
    controller=(JAVA/'NotificationController.java').read_text()
    assert 'update.isTerminal() && update.isApplyOperation()' in controller
    assert 'TerminalAlert.hudNotification(context, update.runId' in controller
    assert 'postUncoordinated(update)' in controller
    manifest=Path('android/devtool-live-hud/app/src/main/AndroidManifest.xml').read_text()
    assert '${applicationId}.ALERT_RESERVE' in manifest and '${applicationId}.ALERT_RETURN' in manifest
    assert 'android:process=' not in manifest


def test_shared_build_embeds_exact_ownership_protocol():
    from devtool.launcher_v4_install import build, verify_build
    from zipfile import ZipFile
    from io import BytesIO
    raw=build(Path.cwd());assert raw==build(Path.cwd());verify_build(raw)
    with ZipFile(BytesIO(raw)) as archive:
        for name in ('android_live_hud','notification_broker'):
            path='devtool/'+name+'.py'
            assert archive.read(path)==Path(path).read_bytes()


@pytest.mark.parametrize('response,expected', [
    ('Broadcast completed: result=202, data="unknown-action"','unknown'),
    ('Broadcast completed: result=201, data="invalid-token"','unknown'),
    ('Broadcast completed: result=204, data="unsupported-protocol"','unknown'),
    ('Broadcast completed: result=0','unknown'),
])
def test_return_cannot_infer_release_from_legacy_response(monkeypatch,response,expected):
    monkeypatch.setenv('DEVTOOL_ANDROID_AM','am')
    monkeypatch.setenv('DEVTOOL_ANDROID_HUD_TOKEN','secret-fixture')
    monkeypatch.setenv('DEVTOOL_ANDROID_HUD_COMPONENT','io.github.mikeceead.devtoolhud/io.github.mikeceead.devtoolhud.BridgeReceiver')
    monkeypatch.setattr('devtool.android_live_hud.subprocess.run',lambda argv,**kw: subprocess.CompletedProcess(argv,0,response,''))
    assert terminal_ownership('return',RUN,EVENT,'toasts',RESERVATION,text='done')==expected
