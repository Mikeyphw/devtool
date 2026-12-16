"""Join real canonical Android receipt models to fixture hosted APK inspection."""
from pathlib import Path
from types import SimpleNamespace
import json

import pytest

from devtool import qualification_android_receipt as adapter
from devtool import qualification_effective_inputs as e
from devtool import local_source_qualification as q
from devtool.android import instrumentation as inst
from devtool.android.device_ops import DeviceOperationResult
from devtool.android.devices import AndroidDevice
from devtool.android.execution_snapshot import (
    DeviceLease, build_artifact_pair, build_android_execution_snapshot, _stable,
)


def saved(path, value):
    path.write_bytes(q.canonical(value))
    return q.file_hash(path)[0]


@pytest.fixture
def recorded(tmp_path, monkeypatch):
    root=tmp_path/'recorded-apks'; root.mkdir()
    app=root/'app.apk'; test=root/'test.apk'
    app.write_bytes(b'fixture app APK bytes'); test.write_bytes(b'fixture test APK bytes')
    env=SimpleNamespace(environment_id='env',component_identities={'sdk':'sdk'},path_provenance={})
    pair=build_artifact_pair(repo_root=root,module='app',variant_identity='debug',environment=env,
        app={'path':str(app),'producer_task':':app:assembleDebug'},
        test={'path':str(test),'producer_task':':app:assembleDebugAndroidTest'},config_identity='debug')
    device=AndroidDevice(serial='physical-1',state='device',transport_id='1',connection_type='usb',
                         api_level='36',abi='arm64-v8a',boot_completed='1')
    fresh=_stable({'attempt':'local-attempt','serial':device.serial,'transport_id':device.transport_id,
                   'boot_completed':device.boot_completed,'api':device.api_level,'abi':device.abi,
                   'connection_type':device.connection_type})
    lease=DeviceLease(lease_id=_stable({'attempt':'local-attempt','requirements_id':'requirements','transport_id':'transport',
        'serial':device.serial,'transport_serial':device.transport_id,'freshness':fresh}),attempt_id='local-attempt',
        requirements_id='requirements',transport_id='transport',serial=device.serial,transport_serial=device.transport_id,
        api_level=device.api_level,abi=device.abi,connection_type=device.connection_type,model='',
        boot_completed=device.boot_completed,freshness_id=fresh,device=device.as_dict())
    intent=inst.instrumentation_intent(inst.InstrumentationRequest(root,policy='required',classes=['demo.Test']))
    runner='demo.app.test/androidx.test.runner.AndroidJUnitRunner'
    argv=inst.AndroidInstrumentationOrchestrator._command_for_intent(intent,runner)
    plan=inst.resolve_instrumentation_plan(intent,environment_id=env.environment_id,artifact_pair_id=pair.pair_id,
        device_lease_id=lease.lease_id,destination_id='local',runner=runner,target_package='demo.app',
        test_package='demo.app.test',command=argv)
    snapshot=build_android_execution_snapshot(target='app',action='instrumentation',environment=env,
        artifact_pair=pair,device_lease=lease,config_identity=plan.plan_id).as_dict()
    output='INSTRUMENTATION_STATUS: numtests=1\nINSTRUMENTATION_STATUS_CODE: 1\nINSTRUMENTATION_STATUS_CODE: 0\nINSTRUMENTATION_CODE: -1\n'
    execution=DeviceOperationResult('shell','passed',device.serial,stdout=output,metadata={'argv':argv}).as_dict()
    installs=[DeviceOperationResult('install','passed',device.serial,metadata={'apk':str(p)}).as_dict() for p in (app,test)]
    fields=dict(intent_id=intent.intent_id,plan_id=plan.plan_id,status='passed',failure_kind='',device_lease_id=lease.lease_id,
        artifact_pair_id=pair.pair_id,destination_id='local',install_results=installs,execution_result=execution,evidence={},
        cleanup_results=[],cleanup_authority={},snapshot_id=snapshot['snapshot_id'],snapshot_attachment_id='attachment',
        advanced_plan_id='',advanced_child_id='')
    receipt=inst.InstrumentationExecutionReceipt(receipt_id=inst._stable(fields),**fields).as_dict()
    report=inst.InstrumentationResult(status='passed',intent_id=intent.intent_id,plan_id=plan.plan_id,receipt_id=receipt['receipt_id'],
        artifact_pair_id=pair.pair_id,device_lease_id=lease.lease_id,execution_snapshot_id=snapshot['snapshot_id'],
        execution_snapshot_attachment_id='attachment',
        runner=runner,target_package='demo.app',test_package='demo.app.test',device_serial=device.serial,
        app_apk=str(app),test_apk=str(test),**inst._parse_counts(output)).as_dict()
    cfg={'scope':'device','run_id':55,'attempt':2,'workflow':'android.yml','argv':argv,'expected_count':1,
         'reader_sha256':q.file_hash(Path(adapter.__file__))[0],
         'app':{'artifact_id':100,'member':'app.apk','package':'demo.app','signer_sha256':'a'*64},
         'test':{'artifact_id':101,'member':'test.apk','package':'demo.app.test','signer_sha256':'a'*64}}
    values={'report':report,'receipt':receipt,'snapshot':snapshot}
    def refresh():
        for name,value in values.items():
            path=tmp_path/(name+'.json'); cfg[name]=str(path); cfg[name+'_sha256']=saved(path,value)
    refresh()
    review={'repository':'owner/project','source':'a'*40,'source_tree':'b'*40,'android_instrumentation':cfg}
    metadata={i:{'id':i,'expired':False,'workflow_run':{'id':55,'head_sha':review['source'],'run_attempt':2}} for i in (100,101)}
    client=SimpleNamespace(get_artifact=lambda slug,identity:metadata[identity])
    calls=[]
    def collect(client_,slug,root_,**kwargs):
        assert client_ is client and slug==review['repository'] and root_.is_dir()
        assert not kwargs['download'] and not kwargs['materialize']
        assert kwargs['expected_source_sha']==review['source'] and kwargs['expected_run_attempt']==cfg['attempt']
        calls.append(kwargs)
        role='app' if kwargs['apk_role']=='application' else 'test'
        row=cfg[role]; member=getattr(pair,role)
        return {'repository':slug,'run_id':55,'artifact_id':row['artifact_id'],'remote_head_sha':review['source'],
                'remote_attempt':cfg['attempt'],'workflow':cfg['workflow'],'archive_verified':True,
                'android':{'member':row['member'],'sha256':member.sha256,'size':member.size,'package':row['package'],
                           'signer_sha256':row['signer_sha256'],'signature_verified':True,'manifest_verified':True,
                           'instrumentation_target_package':'demo.app','instrumentation_runner':runner.split('/',1)[1]}}
    monkeypatch.setattr(adapter.actions_android,'android_collect',collect)
    return SimpleNamespace(root=root,review=review,cfg=cfg,values=values,refresh=refresh,client=client,
                           metadata=metadata,calls=calls,app=app,test=test)


def test_canonical_recorded_receipt_source_join(recorded):
    r=recorded
    result=adapter.verify(r.root,r.review,r.client)
    assert result['gate']==adapter.GATE and result['source_sha']==r.review['source']
    assert result['test_count']==1 and result['recorded_execution_only'] and not result['fresh_device_execution']
    assert len(r.calls)==2 and r.calls[1]['expected_target_package']=='demo.app'


@pytest.mark.parametrize('mutation,reason',[
    ('emulator','SCOPE_CHANGED'),('wrong-command','COMMAND_CHANGED'),('wrong-count','INCOMPLETE'),
    ('changed-apk','APK_CHANGED'),('wrong-source','SOURCE_CHANGED'),('wrong-attempt','SOURCE_CHANGED'),
    ('expired','SOURCE_CHANGED'),('missing-attempt','ATTEMPT_UNBOUND'),('tampered-receipt','IDENTITY'),
    ('wrong-member','APK_CHANGED'),
])
def test_source_join_refusals(recorded,monkeypatch,mutation,reason):
    r=recorded
    if mutation=='emulator': r.cfg['scope']='emulator'
    elif mutation=='wrong-command': r.cfg['argv']=[*r.cfg['argv'][:-1],'-e','size','small',r.cfg['argv'][-1]]
    elif mutation=='wrong-count': r.cfg['expected_count']=2
    elif mutation=='changed-apk': r.app.write_bytes(b'changed')
    elif mutation=='wrong-source': r.metadata[100]['workflow_run']['head_sha']='c'*40
    elif mutation=='wrong-attempt': r.metadata[100]['workflow_run']['run_attempt']=1
    elif mutation=='expired': r.metadata[100]['expired']=True
    elif mutation=='missing-attempt':
        r.metadata[100]['workflow_run'].pop('run_attempt')
        monkeypatch.setattr(adapter.actions_artifacts,'verify_download',lambda *args:{'embedded_build_receipt':{'receipt_integrity_verified':False}})
    elif mutation=='tampered-receipt':
        r.values['receipt']['status']='failed'; r.refresh()
    elif mutation=='wrong-member':
        original=adapter.actions_android.android_collect
        def altered(*args,**kwargs):
            result=original(*args,**kwargs); result['android']['sha256']='f'*64; return result
        monkeypatch.setattr(adapter.actions_android,'android_collect',altered)
    with pytest.raises(e.InputRefusal,match=reason):
        adapter.verify(r.root,r.review,r.client)


def test_rerun_embedded_attempt_fallback(recorded,monkeypatch):
    r=recorded
    r.metadata[100]['workflow_run'].pop('run_attempt')
    monkeypatch.setattr(adapter.actions_artifacts,'verify_download',lambda *args:{'embedded_build_receipt':{
        'receipt_integrity_verified':True,'apk_member':'app.apk','apk_sha256':q.file_hash(r.app)[0]}})
    assert adapter.verify(r.root,r.review,r.client)['recorded_execution_only']


from test_qre41_guest_gate import scenario, runtime, options  # noqa: F401

def test_composite_entry_records_only_exact_device_scope(recorded,scenario,tmp_path,monkeypatch):
    from test_qre43_composite_admission import build, save
    from devtool import qualification_composite_admission as admission
    r=recorded
    root,gp,rp,_,review,_=build(scenario,tmp_path,('python',),fresh=True)
    r.review.update(repository=review['repository'],source=review['source'],source_tree=review['source_tree'])
    for row in r.metadata.values(): row['workflow_run']['head_sha']=review['source']
    review['android_instrumentation']=r.cfg
    review['requirements'] += [{'id':'recorded-device','gates':[{'scope':'device','gate':adapter.GATE}]},
                               {'id':'emulator-separate','gates':[{'scope':'emulator','gate':adapter.GATE}]}]
    r.client._get=lambda path:{}
    monkeypatch.setattr(admission.hosted.s,'repository_matches',lambda data,identity:True)
    monkeypatch.setattr(admission.hosted.s,'commit_identity',lambda *args:(review['source_tree'],))
    result=admission.execute(root,rp,save(rp,review),gp,'recorded-android',client=r.client)
    states={(row['scope'],row['gate']):row['state'] for row in result['gates']}
    assert states[('device',adapter.GATE)]=='REVIEWED_SOURCE_BOUND_INSTRUMENTATION'
    assert states[('emulator',adapter.GATE)]=='PENDING_EXTERNAL'
    assert not result['reviewed_coverage_complete'] and not result['merge_authorized']
