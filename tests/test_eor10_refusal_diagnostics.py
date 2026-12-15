"""Forward refusal classification: exact native guards, private projection, no replay."""
import json
from types import SimpleNamespace

import pytest

from devtool import (launcher_v4 as ui, launcher_v4_native as native,
                     launcher_v4_package as package, launcher_v4_recovery as recovery,
                     native_interruption, native_refusal as diag)
from tests.test_launcher_v4_declarative import members


@pytest.mark.parametrize('scenario,code', [
    ('repository','RECOVERY_REPOSITORY_OR_BRANCH_MISMATCH'),
    ('preimage','RECOVERY_PREIMAGE_MISMATCH'),
    ('multiple','RECOVERY_MULTIPLE_UNRESOLVED_RUNS'),
    ('unbound','RECOVERY_UNBOUND_TRANSACTION'),
    ('foreign','RECOVERY_RUN_OWNERSHIP_UNPROVEN'),
])
def test_real_recovery_guard_survives_native_receipt(tmp_path, monkeypatch, capsys, scenario, code):
    source={'repository':'Mikeyphw/devtool','branch':'feature/test','source_sha':'a'*40,'source_tree':'b'*40}
    current=dict(source)
    pending=[]; overlay={'active_transactions':[]}
    if scenario=='repository': current['branch']='private-secret'
    if scenario=='preimage': current['source_tree']='c'*40
    if scenario=='multiple': pending.extend([{},{}])
    if scenario=='unbound': overlay['active_transactions']=[{}]
    if scenario=='foreign': pending.append({'run_id':'r','owner':'dead','relations':[]})
    monkeypatch.setattr(recovery,'identity',lambda *a,**kw:current)
    monkeypatch.setattr(recovery,'_inspect',lambda *a: (overlay,pending))
    monkeypatch.setattr(recovery,'_catalog',lambda *a:SimpleNamespace(runs={'r':{'command_id':'other','repo_root':str(tmp_path)}}))
    def no_mutation(*a,**kw): pytest.fail('must refuse before recovery or scaffold discovery')
    monkeypatch.setattr(recovery,'recover',no_mutation)
    monkeypatch.setattr(recovery,'_scaffold_for_run',no_mutation)
    monkeypatch.setattr(native,'execute',lambda *a:recovery.recover_package(tmp_path,{'source':source},{},'d'*40))
    raw=package.build_data(members(),protocol=package.PROJECT_SCHEMA)
    archive=tmp_path/'data.zip'; archive.write_bytes(raw)
    result=tmp_path/'result.json'
    args=['diagnose','--package',str(archive),'--sha256',package.sha(raw),'--repo',str(tmp_path),'--runtime',str(tmp_path/'runtime'),'--runtime-commit','1'*40,'--runtime-tree','2'*40]
    rc=native.main([*args,'--result',str(result)])
    receipt=ui._read_result(result,ui.parser().parse_args(args),rc)
    assert rc==2 and receipt['ok'] is False
    assert receipt['data']['diagnostic']==diag.describe(code)
    assert receipt['data']['refusal_code']==code
    assert diag.result_diagnostic(receipt)['replay_authorized'] is False
    assert code in capsys.readouterr().err and 'private-secret' not in result.read_text()


def test_live_owner_refused_at_native_origin(tmp_path,monkeypatch):
    monkeypatch.setattr(native_interruption,'overlay_recovery_plan',lambda *a:{'read_only':True,'life':{'catalog':'read_only'}})
    monkeypatch.setattr(native_interruption,'_catalog',lambda *a:SimpleNamespace(runs={'r':{'status':'running'}}))
    monkeypatch.setattr(native_interruption,'plan',lambda *a,**kw:{'owner':'live'})
    with pytest.raises(RuntimeError) as err: native_interruption._inspect(tmp_path)
    assert diag.typed_projection(err.value)==diag.describe('RECOVERY_RUN_OWNER_LIVE_OR_UNPROVEN')


@pytest.mark.parametrize('field,value',[('code','secret'),('causes',['secret']),('remediation','token'),('replay_authorized',True),('stage',{}),('terminality','success'),('required_approval','remote'),('unknown','private')])
def test_projection_rejects_untrusted_fields(field,value):
    record=diag.describe('RECOVERY_PREIMAGE_MISMATCH'); record[field]=value
    assert diag.verified_projection(record) is None


def test_safe_cause_chain_and_unknown_code():
    try:
        try: raise diag.NativeStateRefusal('secret',code='RECOVERY_PREIMAGE_MISMATCH')
        except RuntimeError as exc: raise package.PackageError('another secret',code='RECOVERY_RECONCILIATION_INCOMPLETE') from exc
    except package.PackageError as exc:
        details=package.refusal_details(exc,'test')
    assert details['diagnostic']['causes']==['RECOVERY_PREIMAGE_MISMATCH']
    assert 'secret' not in json.dumps(details)
    assert diag.describe('arbitrary secret') is None
    with pytest.raises(ValueError): diag.NativeValueRefusal('private',code='arbitrary secret')


@pytest.mark.parametrize('code,approval',[('APPLY_APPROVAL_REQUIRED','apply'),('REMOTE_APPROVAL_REQUIRED','remote'),('RECOVERY_APPROVAL_REQUIRED','recovery'),('PREPARATION_APPROVAL_REQUIRED','prepare-and-apply')])
def test_separate_approval_descriptive_only(code,approval):
    d=diag.describe(code)
    assert d['required_approval']==approval and d['replay_authorized'] is False
    assert d['retryability']=='explicit-approval-required'


def test_result_binding_and_signal():
    d=diag.describe('RECOVERY_PREIMAGE_MISMATCH')
    child={'schema':'devtool.launcher-native.v1','action':'apply','package_sha256':'a'*64,'exit_code':2,'data':{'diagnostic':d}}
    result={'action':'apply','package_sha256':'a'*64,'exit_code':2,'native_result_verified':True,'native':child}
    assert diag.result_diagnostic(result)==d
    assert diag.result_diagnostic({**result,'package_sha256':'b'*64}) is None
    assert diag.result_diagnostic({**result,'exit_code':0}) is None
    assert diag.result_diagnostic({**result,'exit_code':True}) is None
    interrupted={**result,'exit_code':130,'signal_received':2,**diag.fields('NATIVE_EXECUTION_INTERRUPTED')}
    assert diag.result_diagnostic(interrupted)['code']=='NATIVE_EXECUTION_INTERRUPTED'
    assert child['exit_code']==2


def test_provider_typed_code_preserves_exception_class():
    from devtool.github_actions import GitHubActionsError
    exc=GitHubActionsError('private message',code='CI24_PROVIDER_ACCESS_DENIED')
    assert isinstance(exc,RuntimeError)
    assert diag.typed_projection(exc)==diag.describe('CI24_PROVIDER_ACCESS_DENIED')


def test_delivery_policy_origin_and_direct_interface(tmp_path,monkeypatch,capsys):
    from devtool import delivery_ci_policy, native_interfaces, native_repository, native_runtime_preflight
    with pytest.raises(delivery_ci_policy.DeliveryCIPolicyError) as failure:
        delivery_ci_policy.load_policy(tmp_path,expected_repository='Mikeyphw/devtool',expected_base='main')
    code=diag.typed_projection(failure.value)['code']
    assert code.startswith('CI_POLICY_')
    monkeypatch.setattr(native_runtime_preflight,'_regular_root',lambda *args:tmp_path)
    monkeypatch.setattr(native_runtime_preflight,'_safe_git_root',lambda *args:None)
    monkeypatch.setattr(native_repository,'identity',lambda *args,**kw:{'repository':'Mikeyphw/devtool','source_sha':'a'*40})
    assert native_interfaces.main(['--repo',str(tmp_path),'policy'])==0
    receipt=json.loads(capsys.readouterr().out)
    assert receipt['data']['required_ci']['status']=='UNVERIFIED'
    assert receipt['data']['required_ci']['diagnostic']['code']==code
    assert receipt['data']['required_ci']['release_qualified'] is False


def test_receipt_and_log_index_use_same_code(tmp_path,monkeypatch):
    from devtool import log_commands
    monkeypatch.setenv('XDG_STATE_HOME',str(tmp_path))
    t=ui.Transcript(tmp_path/'devtool'/'launcher-v4','apply','a'*64,tty=False)
    result={'schema':'devtool.launcher-result.v1','action':'apply','package_sha256':'a'*64,'exit_code':2,'native_result_verified':False,'transcript':str(t.path),**diag.fields('RECOVERY_PREIMAGE_MISMATCH')}
    t.close(result)
    events=[json.loads(x) for x in t.path.read_text().splitlines()]
    assert any(e.get('event')=='diagnostic' and e['code']=='RECOVERY_PREIMAGE_MISMATCH' for e in events)
    diagnostics=[]
    references=[r.reference for r in log_commands.list_log_entries(diagnostics=diagnostics) if r.path in (t.path,t.path.with_suffix('.receipt.json'))]
    assert len(references)==2, diagnostics
    assert {r.diagnostic_code for r in references}=={'RECOVERY_PREIMAGE_MISMATCH'}


def test_forward_guard_inventory():
    import ast
    from pathlib import Path
    modules=('launcher_v4','launcher_v4_package','launcher_v4_native','launcher_v4_lifecycle','launcher_v4_lifecycle_graph','launcher_v4_merge','launcher_v4_install','launcher_v4_plan','launcher_v4_recovery','native_repository','native_runtime_preflight','native_source_identity','native_interruption','native_merge_delivery','delivery_session','delivery_ci_policy','native_validation_plan')
    checked=0
    for module in modules:
        path=Path(__file__).resolve().parents[1]/'devtool'/(module+'.py')
        for call in ast.walk(ast.parse(path.read_text())):
            if not isinstance(call,ast.Call) or ast.unparse(call.func) not in ('require','package.require','p.require','_refuse','NativeValueRefusal','NativeStateRefusal','DeliverySessionError','DeliveryCIPolicyError'):
                continue
            assert any(k.arg=='code' for k in call.keywords),(module,call.lineno)
            for k in call.keywords:
                if k.arg=='code' and isinstance(k.value,ast.Constant):
                    assert k.value.value in diag.SPECS,(module,call.lineno,k.value.value)
                    checked+=1
    assert checked>=600
