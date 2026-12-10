"""QW01 fail-closed source-bound wrappers; all remote and native effects mocked."""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import subprocess
from zipfile import ZipFile

import pytest

from devtool import qualification_workflows as q
from devtool.github_actions import GitHubActionsError

SHA = 'a'*40
SLUG = 'Mikeyphw/devtool'


def fixture_source(tmp_path, monkeypatch):
    root = tmp_path/'repo'
    root.mkdir()
    monkeypatch.setenv('XDG_STATE_HOME',str(tmp_path/'state'))
    monkeypatch.setattr(q,'_identity',lambda r:(SHA,'feature/source'))
    monkeypatch.setattr(q,'resolve_repository',lambda *a: SLUG)
    monkeypatch.setattr(q.tree_evidence,'tree',lambda r,sha:'f'*40)
    # This wrapper fixture intentionally models a synthetic source with no
    # committed provider declaration. All actual declaration/source validation
    # remains exercised by tests/test_ci24_profiles.py using real Git objects.
    real_tree_entries = q.ci24_profiles.tree_entries
    def fixture_tree_entries(repo, source, *paths):
        if repo == root and paths == (q.ci24_profiles.DECLARATION_PATH,):
            assert source == SHA
            return {}
        return real_tree_entries(repo, source, *paths)
    monkeypatch.setattr(q.ci24_profiles, 'tree_entries', fixture_tree_entries)
    monkeypatch.setattr(q.ci24_profiles,'bind',lambda *args:None)
    monkeypatch.setattr(q.ci24_profiles,'verify_devtool_roster',lambda *args:None)
    return root


class FakeApi:
    def __init__(self, sha=SHA):
        self.sha=sha
        self.job_count=24
        self.attempt=1
        self.remote_status='completed'
        self.remote_conclusion='success'
        self.artifact_missing=False
    def exact_workflow_runs(self, slug, workflow_id, source, branch):
        return []
    def get_run(self, slug, rid):
        return {'id':rid,'repository':{'full_name':slug},'head_sha':self.sha,'head_branch':'feature/source',
                'event':'workflow_dispatch','workflow_id':42,'run_attempt':self.attempt,
                'status':self.remote_status,'conclusion':self.remote_conclusion}
    def run_attempt_jobs(self, slug, rid, attempt):
        jobs = [dict(id=i, name=f'Python 3.13 / shard {i}/24',run_attempt=1,
                     conclusion='success',status='completed') for i in range(1,self.job_count+1)]
        jobs.append({'id': 999, 'name':'Summarize all 24 shards (fail closed)', 'run_attempt':1,
                     'status':'completed','conclusion':'success'})
        return jobs


def start(root, monkeypatch, api=None, run_id=1234):
    api=api or FakeApi()
    dispatched=[]
    def fake_dispatch(*a,**kw):
        if kw.get("execute"):
            dispatched.append(1)
        return {'pre_dispatch_sha':SHA,'workflow_id':42,'workflow_path':'.github/workflows/'+q.WORKFLOW,
                'request_id':'c'*32,'run_id':run_id}
    monkeypatch.setattr(q,'dispatch_workflow',fake_dispatch)
    result=q.ci24_start(root,client=api,slug=SLUG)
    return api, result, dispatched


def fake_artifacts(monkeypatch, tmp_path, sha=SHA):
    names=sorted(q.EXPECTED_ARTIFACTS)
    monkeypatch.setattr(q,'artifact_list',lambda client,slug,identity:{'artifacts':[
        {'name':name,'id':i+1,'digest':'sha256:'+'b'*64} for i,name in enumerate(names)]})
    content={'schema_version':1,'source_sha':sha,'status':'PASS','expected_shards':24,
             'present_shards':24,'total_modules':24,'covered_modules':24,
             'tests':24,'failures':0,'errors':0,'issues':[], 'failed_modules':[],
             'formal_release_qualified':False}
    archive=tmp_path/'summary.zip'
    with ZipFile(archive,'w') as z: z.writestr('summary.json',json.dumps(content))
    monkeypatch.setattr(q,'verify_download',lambda client,slug,rid,artifact,root:{
        'archive_verified':True,'sha256':'b'*64,'file':str(archive)})
    monkeypatch.setattr(q,'_ci24_verified_shard_receipt',lambda path,shard,source,slug: {
        'shard':shard, 'modules':[f'tests/test_{shard:02d}.py'],'tests':1,
        'inventory_count':24,'inventory_sha256':'c'*64})
    return archive


def test_config_commands_and_engine_contract():
    from devtool.config import load_project_config
    config=load_project_config(str(Path(__file__).resolve().parents[1]),None)
    for command in ('ci24-start','ci24-resume','g3r-remote-start','g3r-remote-resume','g3r-native','g3r-verify','qualify-status','qualify-seal'):
        assert config.wrapper.commands[command].workflow in config.targets['devtool'].workflows


def test_ci24_idempotent_dispatch_and_pass(tmp_path,monkeypatch):
    root=fixture_source(tmp_path,monkeypatch)
    api,started,requests=start(root,monkeypatch)
    assert requests == [1] and not started['ci_verified']
    with pytest.raises(GitHubActionsError,match='NEVER dispatch twice'):
        q.ci24_start(root,client=api,slug=SLUG)
    assert requests==[1]
    fake_artifacts(monkeypatch,tmp_path)
    result=q.ci24_resume(root,client=api,slug=SLUG)
    assert result['ci_verified'] and result['verification']['shards_verified']==24
    assert result['verification']['artifact_archives_verified'] == 25
    assert result['verification']['shard_archives_verified'] == 24
    assert result['run_correlated']
    assert q.qualify_status(root)['ci24']=='PASS_CI24_VERIFIED'
    assert q.qualify_status(root)['automated_milestone_verified'] is False


def test_ci24_204_requires_explicit_run_and_does_not_claim_correlation(tmp_path,monkeypatch):
    root=fixture_source(tmp_path,monkeypatch)
    api,started,_=start(root,monkeypatch,run_id=None)
    with pytest.raises(GitHubActionsError,match='uncorrelated'):
        q.ci24_resume(root,client=api,slug=SLUG)
    fake_artifacts(monkeypatch,tmp_path)
    result=q.ci24_resume(root,explicit_run_id=1234,client=api,slug=SLUG)
    assert result['ci_verified'] and not result['run_correlated']
    result=q.ci24_resume(root,client=api,slug=SLUG)
    assert result['ci_verified'] and not result['run_correlated']
    with pytest.raises(GitHubActionsError,match='contradicts'):
        q.ci24_resume(root,explicit_run_id=999,client=api,slug=SLUG)


@pytest.mark.parametrize('mode',('source','incomplete','rerun','run_failure','missing_shard','bad_summary'))
def test_ci24_fail_closed(tmp_path,monkeypatch,mode):
    root=fixture_source(tmp_path,monkeypatch)
    api,_,_=start(root,monkeypatch)
    fake_artifacts(monkeypatch,tmp_path)
    if mode=='source':api.sha='b'*40
    if mode=='incomplete':api.remote_status='in_progress';api.remote_conclusion=None
    if mode=='rerun':api.attempt=2
    if mode=='run_failure':api.remote_conclusion='failure'
    if mode=='missing_shard':api.job_count=23
    if mode=='bad_summary':
        arch=tmp_path/'summary.zip'
        with ZipFile(arch,'w') as z:z.writestr('summary.json',json.dumps({'status':'PASS','source_sha':SHA}))
    if mode=='incomplete':
        result=q.ci24_resume(root,client=api,slug=SLUG)
        assert result['state']=='WAITING_REMOTE' and not result['ci_verified']
    else:
        with pytest.raises(GitHubActionsError):q.ci24_resume(root,client=api,slug=SLUG)


def test_ci24_missing_or_duplicate_artifact_fails(tmp_path,monkeypatch):
    root=fixture_source(tmp_path,monkeypatch)
    api,_,_=start(root,monkeypatch)
    monkeypatch.setattr(q,'artifact_list',lambda *x,**kw:{'artifacts':[{'name':'devtool-full-pytest-summary','digest':'sha256:'+'a'*64,'id':12}]})
    with pytest.raises(GitHubActionsError,match='artifact set'):
        q.ci24_resume(root,client=api,slug=SLUG)


def test_ci24_interrupted_dispatch_cannot_repeat(tmp_path,monkeypatch):
    root=fixture_source(tmp_path,monkeypatch)
    def fail(*a,**k):
        if k.get('execute'):
            raise OSError('read timeout after POST')
        return {'pre_dispatch_sha': SHA, 'workflow_id': 42,
                'workflow_path': '.github/workflows/' + q.WORKFLOW}
    monkeypatch.setattr(q,'dispatch_workflow',fail)
    with pytest.raises(GitHubActionsError,match='DO NOT RETRY'):
        q.ci24_start(root,client=FakeApi(),slug=SLUG)
    with pytest.raises(GitHubActionsError,match='NEVER dispatch twice'):
        q.ci24_start(root,client=FakeApi(),slug=SLUG)
    assert q.qualify_status(root)['ci24']=='DISPATCH_OUTCOME_UNKNOWN'


def test_native_verifier_rejects_stale_and_false_success(tmp_path,monkeypatch):
    root=fixture_source(tmp_path,monkeypatch)
    archive=tmp_path/'candidate.zip';archive.write_bytes(b'fixture')
    hosted_receipt={'run_id':101,'status':'PASS'}
    hosted_digest=hashlib.sha256((json.dumps(hosted_receipt,sort_keys=True,indent=2)+'\n').encode()).hexdigest()
    monkeypatch.setattr(q,'_g3r_live_evidence',lambda root:{'run_id':101,'receipt':hosted_receipt})
    def verdict(a,b,*,require_native):
        assert require_native
        return {'source_commit':SHA,'status':'PASS_CURRENT_SOURCE_AND_NATIVE_LANES',
                'passed_lanes':13,'required_lanes':13,
                'hosted_g1_receipt_sha256':hosted_digest,'hosted_g1_run_id':101}
    monkeypatch.setattr(q,'verify_native',verdict)
    result=q.g3r_verify(root,candidate=archive)
    assert result['passed_lanes']==13
    assert q.g3r_verify(root)['source_sha']==SHA
    monkeypatch.setattr(q,'verify_native',lambda *a,**k:{'source_commit':'0'*40,'status':'PASS_CURRENT_SOURCE_AND_NATIVE_LANES'})
    with pytest.raises(GitHubActionsError,match='failed'):q.g3r_verify(root)


def fake_fs03_report(root):
    checks = [{'id': name, 'status': 'pass'} for name in sorted(q.FS03_REQUIRED_CHECKS)]
    return {'schema_version': q.FINAL_SEAL_SCHEMA_VERSION,
            'gate_scope': 'repository_contracts_only', 'repo_root': str(root.resolve()),
            'formal_release_qualified': False, 'status': 'pass',
            'summary': {'checks': len(checks), 'passed': len(checks),
                        'failed': 0, 'compatibility_entries': 24},
            'checks': checks}


def test_qualification_seal_demands_independent_checks_and_non_release(tmp_path, monkeypatch):
    root = fixture_source(tmp_path, monkeypatch)
    monkeypatch.setattr(q, 'ci24_resume', lambda *a, **k: {'ci_verified': True, 'run_id': 42})
    monkeypatch.setattr(q, 'g3r_verify', lambda *a, **k: {'status': 'PASS_G3R_VERIFIED'})
    calls = []
    def audit(path, **kwargs):
        calls.append(path)
        return fake_fs03_report(path)
    monkeypatch.setattr(q, 'final_seal_report', audit)
    proof = q.qualify_seal(root)
    assert calls == [root]
    assert proof['fs03_evidence'] == {'status': 'PASS', 'checks': 16,
                                     'passed': 16, 'failed': 0, 'schema_version': 1}
    assert proof['automated_milestone_verified'] and proof['formal_release_qualified'] is False
    assert set(proof['open_real_substrate_obligations']) == set(q.G3R_REAL_SUBSTRATE_CARRY)
    monkeypatch.setattr(q, 'final_seal_report', lambda path, **kwargs: {**fake_fs03_report(path), 'status': 'fail'})
    with pytest.raises(GitHubActionsError, match='FS03'): q.qualify_seal(root)


@pytest.mark.parametrize('mode', ('missing', 'duplicate', 'failed', 'false_summary',
                                  'wrong_root', 'wrong_scope', 'release_flag',
                                  'wrong_schema', 'not_dict', 'exception'))
def test_fs03_wrapper_fails_closed_on_bad_audit(tmp_path, monkeypatch, mode):
    root = fixture_source(tmp_path, monkeypatch)
    report = fake_fs03_report(root)
    if mode == 'missing':
        report['checks'].pop()
        report['summary']['checks'] -= 1
        report['summary']['passed'] -= 1
    elif mode == 'duplicate':
        report['checks'][0]['id'] = report['checks'][1]['id']
    elif mode == 'failed':
        report['checks'][0]['status'] = 'fail'
    elif mode == 'false_summary':
        report['summary']['failed'] = 1
    elif mode == 'wrong_root':
        report['repo_root'] = '/some/other/repository'
    elif mode == 'wrong_scope':
        report['gate_scope'] = 'unverified_release'
    elif mode == 'release_flag':
        report['formal_release_qualified'] = True
    elif mode == 'wrong_schema':
        report['schema_version'] += 1
    elif mode == 'not_dict':
        report = None
    if mode == 'exception':
        def boom(path, **kwargs): raise OSError('audit failure')
        monkeypatch.setattr(q, 'final_seal_report', boom)
    else:
        monkeypatch.setattr(q, 'final_seal_report', lambda path, **kwargs: report)
    with pytest.raises(GitHubActionsError, match='FS03'):
        q._fs03_strict_in_process(root)


def test_fs03_wrapper_real_auditor_and_no_nested_cli(monkeypatch):
    # This tests actual FS03 behavior, not a mocked status flag; the nested CLI
    # never runs, so Termux frontend reentrancy cannot stall the wrapper.
    root = Path(__file__).resolve().parents[1]
    result = q._fs03_strict_in_process(root)
    assert result['status'] == 'PASS' and result['checks'] >= 16
    assert result['failed'] == 0


def test_ci24_preflight_remote_mismatch_never_dispatches_or_poison_receipt(tmp_path, monkeypatch):
    root = fixture_source(tmp_path, monkeypatch)
    posts = []
    def dispatch(*args, **kw):
        posts.append(kw.get('execute'))
        return {'pre_dispatch_sha': 'b'*40, 'workflow_id': 42,
                'workflow_path': '.github/workflows/' + q.WORKFLOW}
    monkeypatch.setattr(q, 'dispatch_workflow', dispatch)
    with pytest.raises(GitHubActionsError, match='preflight'):
        q.ci24_start(root, client=FakeApi(), slug=SLUG)
    assert posts == [False]  # No POST requested.
    assert not q._state_path(root, SHA, 'ci24').exists()


def test_ci24_second_preflight_source_drift_is_safe_and_auditable(tmp_path, monkeypatch):
    root = fixture_source(tmp_path, monkeypatch)
    calls = []
    def dispatch(*args, **kw):
        calls.append(kw['execute'])
        if kw['execute'] and len(calls) == 2:
            raise q.GitHubDispatchPreflightError('source drift before POST')
        return {'pre_dispatch_sha': SHA, 'workflow_id': 42,
                'workflow_path': '.github/workflows/' + q.WORKFLOW,
                'request_id': 'e'*32, 'run_id': 1234}
    monkeypatch.setattr(q,'dispatch_workflow',dispatch)
    with pytest.raises(GitHubActionsError, match='no POST attempted'):
        q.ci24_start(root, client=FakeApi(), slug=SLUG)
    record = q._load(root, SHA, 'ci24')
    assert record['state'] == 'PREFLIGHT_REJECTED' and record['request_id'] is None
    result = q.ci24_start(root, client=FakeApi(), slug=SLUG)
    assert result['state'] == 'DISPATCHED_UNOBSERVED'
    assert q._load(root, SHA, 'ci24')['preflight_failures']
    assert calls == [False, True, False, True]


def test_remote_waiting_is_successful_observation_not_successful_qualification(tmp_path, monkeypatch, capsys):
    root = fixture_source(tmp_path, monkeypatch)
    monkeypatch.setattr(q, '_root', lambda: root)
    monkeypatch.setattr(q, 'ci24_resume', lambda *a, **kw: {
        'state':'WAITING_REMOTE', 'ci_verified':False, 'source_sha':SHA,
        'observation_completed':True, 'qualification_complete':False,
        'verification':{'status':'WAITING_REMOTE','complete':False}})
    assert q.main(['ci24-resume', '--repo', str(root)]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data['state'] == 'WAITING_REMOTE'
    assert data['observation_completed'] is True
    assert data['ci_verified'] is False and data['qualification_complete'] is False


def test_seal_stage_progress_and_timing_are_real_and_not_cached(tmp_path, monkeypatch, capsys):
    root = fixture_source(tmp_path, monkeypatch)
    monkeypatch.setattr(q, 'ci24_resume', lambda *a, **kw: {'ci_verified':True, 'run_id':42})
    monkeypatch.setattr(q, 'g3r_verify', lambda *a, **kw: {'status':'PASS_G3R_VERIFIED'})
    monkeypatch.setattr(q, 'final_seal_report', lambda root, **kwargs: fake_fs03_report(root))
    result=q.qualify_seal(root)
    elapsed=result['stage_durations_seconds']
    assert set(elapsed)=={'ci24','g3r','fs03','total'}
    assert all(type(x) is float and x >= 0 for x in elapsed.values())
    err=capsys.readouterr().err
    for stage in ('ci24','g3r','fs03'):
        assert f'[QUALIFICATION] {stage}: starting' in err
        assert f'[QUALIFICATION] {stage}: complete' in err
    assert result['formal_release_qualified'] is False


def test_seal_failed_stage_reports_blocked_and_cannot_claim_pass(tmp_path, monkeypatch, capsys):
    root=fixture_source(tmp_path,monkeypatch)
    monkeypatch.setattr(q, 'ci24_resume', lambda *a, **kw: {'ci_verified':True, 'run_id':42})
    def broken(*a, **kw): raise RuntimeError('tampered native evidence')
    monkeypatch.setattr(q, 'g3r_verify', broken)
    with pytest.raises(RuntimeError, match='tampered native evidence'):
        q.qualify_seal(root)
    err=capsys.readouterr().err
    assert '[QUALIFICATION] g3r: blocked' in err
    assert '[QUALIFICATION] fs03: starting' not in err

class CountingRunApi(FakeApi):
    def __init__(self):
        super().__init__()
        self.remote_gets = 0
        self.flip_after = None

    def get_run(self, slug, rid):
        self.remote_gets += 1
        obj = super().get_run(slug, rid)
        if self.flip_after is not None and self.remote_gets >= self.flip_after:
            obj['run_attempt'] = 2
        return obj


def test_ci24_run_snapshot_reuses_identity_inside_artifact_checks(tmp_path, monkeypatch):
    """One observed run is reused, but the remote is freshly checked at seal end."""
    root = fixture_source(tmp_path, monkeypatch)
    api, _, _ = start(root, monkeypatch, api=CountingRunApi())
    archive = fake_artifacts(monkeypatch, tmp_path)
    assert archive.is_file()
    original_list = q.artifact_list
    original_verify = q.verify_download
    captured = []

    def check_list(client, slug, run_id):
        for _ in range(5):
            observed = client.get_run(slug, run_id)
            assert observed['head_sha'] == SHA and observed['run_attempt'] == 1
        captured.append(client)
        return original_list(client, slug, run_id)

    def check_verify(client, slug, run_id, artifact_id, path):
        assert client is captured[0]
        for _ in range(5):
            assert client.get_run(slug, run_id)['workflow_id'] == 42
        return original_verify(client, slug, run_id, artifact_id, path)

    monkeypatch.setattr(q, 'artifact_list', check_list)
    monkeypatch.setattr(q, 'verify_download', check_verify)
    result = q.ci24_resume(root, client=api, slug=SLUG)
    assert result['ci_verified'] is True
    # The remote is read twice, not once (unsafe caching) or 12+ times (slow).
    assert api.remote_gets == 2


def test_ci24_snapshot_fails_closed_on_final_remote_attempt_change(tmp_path, monkeypatch):
    root = fixture_source(tmp_path, monkeypatch)
    api, _, _ = start(root, monkeypatch, api=CountingRunApi())
    fake_artifacts(monkeypatch, tmp_path)
    api.flip_after = 2
    with pytest.raises(GitHubActionsError, match='changed during verification'):
        q.ci24_resume(root, client=api, slug=SLUG)
    assert q._load(root, SHA, 'ci24')['state'] == 'DISPATCHED_UNOBSERVED'


def test_ci24_run_snapshot_is_scoped_and_not_mutable():
    original = {'id': 123, 'head_sha': SHA, 'repository': {'full_name': SLUG}}
    client = q._RunScopedClient(FakeApi(), SLUG, 123, original)
    original['head_sha'] = 'b' * 40
    result = client.get_run(SLUG, 123)
    assert result['head_sha'] == SHA
    result['repository']['full_name'] = 'other/repo'
    assert client.get_run(SLUG, 123)['repository']['full_name'] == SLUG
    with pytest.raises(GitHubActionsError, match='scope mismatch'):
        client.get_run(SLUG, 124)
    with pytest.raises(GitHubActionsError, match='scope mismatch'):
        client.get_run('different/repo', 123)


def test_fs03_progress_emits_one_receipt_per_actual_check(capsys):
    root = Path(__file__).resolve().parents[1]
    result = q._fs03_strict_in_process(root)
    lines = [line for line in capsys.readouterr().err.splitlines()
             if line.startswith('[QUALIFICATION] fs03.')]
    assert result['passed'] == len(lines) == len(q.FS03_REQUIRED_CHECKS)
    assert all(': complete (' in line and line.endswith('s)') for line in lines)


def test_fs03_callback_exception_blocks_not_silently_passes(tmp_path, monkeypatch):
    root = fixture_source(tmp_path, monkeypatch)
    def broken(_root, *, on_check):
        on_check('config.canonical')
        raise OSError('simulated filesystem stall/error')
    monkeypatch.setattr(q, 'final_seal_report', broken)
    with pytest.raises(GitHubActionsError, match='FS03.*failed to execute'):
        q._fs03_strict_in_process(root)


def test_ci24_latest_failure_is_distinct_from_previous_waiting_and_no_redispatch(tmp_path, monkeypatch):
    root=fixture_source(tmp_path,monkeypatch)
    api,_,requests=start(root,monkeypatch)
    api.remote_status='in_progress'; api.remote_conclusion=None
    pending=q.ci24_resume(root,client=api,slug=SLUG)
    old=q.qualify_status(root)
    assert pending['state']=='WAITING_REMOTE'
    assert old['ci24_last_observation']['status']=='PENDING'
    api.remote_status='completed'; api.remote_conclusion='failure'
    with pytest.raises(GitHubActionsError,match='24-shard run failed'):
        q.ci24_resume(root,client=api,slug=SLUG)
    now=q.qualify_status(root)
    assert now['ci24']=='WAITING_REMOTE' and now['ci24_last_recorded_only'] is True
    assert now['ci24_run_id']==1234
    assert now['ci24_last_observation']=={'id':now['ci24_last_observation']['id'],
        'status':'FAILED','error_code':'CI24_REMOTE_RUN_FAILURE','run_id':1234}
    assert old['ci24_last_observation']['id']!=now['ci24_last_observation']['id']
    with pytest.raises(GitHubActionsError,match='NEVER dispatch twice'):
        q.ci24_start(root,client=api,slug=SLUG)
    assert requests==[1]


def test_ci24_transport_failure_is_sanitized_and_recovery_clears_failure(tmp_path,monkeypatch):
    root=fixture_source(tmp_path,monkeypatch)
    api,_,requests=start(root,monkeypatch)
    original=api.get_run
    def failed(*a,**kw): raise TimeoutError('secret fixture must not persist')
    monkeypatch.setattr(api,'get_run',failed)
    with pytest.raises(TimeoutError):q.ci24_resume(root,client=api,slug=SLUG)
    receipt=q._load(root,SHA,'ci24')
    assert receipt['last_observation']['error_code']=='CI24_OBSERVATION_TIMEOUT'
    assert 'secret fixture' not in json.dumps(receipt)
    monkeypatch.setattr(api,'get_run',original)
    fake_artifacts(monkeypatch,tmp_path)
    result=q.ci24_resume(root,client=api,slug=SLUG)
    assert result['state']=='PASS_CI24_VERIFIED'
    latest=q.qualify_status(root)['ci24_last_observation']
    assert latest['status']=='VERIFIED' and latest['error_code'] is None
    assert latest['id']!=receipt['last_observation']['id'] and requests==[1]


def test_ci24_conflicting_explicit_run_never_rebinds_dispatch(tmp_path,monkeypatch):
    root=fixture_source(tmp_path,monkeypatch)
    api,_,_=start(root,monkeypatch)
    with pytest.raises(GitHubActionsError,match='contradicts'):
        q.ci24_resume(root,explicit_run_id=999,client=api,slug=SLUG)
    state=q.qualify_status(root)
    assert state['ci24_run_id']==1234
    assert state['ci24_last_observation']['error_code']=='CI24_RUN_ID_CONFLICT'
    assert state['ci24_last_observation']['run_id']==1234


def test_ci24_failed_receipt_write_preserves_original_native_exception(tmp_path,monkeypatch,capsys):
    root=fixture_source(tmp_path,monkeypatch)
    api,_,_=start(root,monkeypatch)
    api.remote_conclusion='failure'
    def disk_failure(*a,**kw):raise OSError('fixture disk failure')
    monkeypatch.setattr(q,'_save',disk_failure)
    with pytest.raises(GitHubActionsError,match='24-shard run failed'):
        q.ci24_resume(root,client=api,slug=SLUG)
    assert 'CI24_OBSERVATION_FAILURE_RECEIPT_WRITE_FAILED' in capsys.readouterr().err


def test_ci24_gateway_exhaustion_preserves_dispatch_and_verification(tmp_path,monkeypatch):
    from devtool.github_actions import GitHubGatewayReadUnavailable
    root=fixture_source(tmp_path,monkeypatch)
    api,_,requests=start(root,monkeypatch)
    api.remote_status='in_progress'; api.remote_conclusion=None
    q.ci24_resume(root,client=api,slug=SLUG)
    prior=q._load(root,SHA,'ci24')
    original=api.get_run
    def unavailable(*a,**kw):raise GitHubGatewayReadUnavailable(503)
    monkeypatch.setattr(api,'get_run',unavailable)
    with pytest.raises(GitHubGatewayReadUnavailable):q.ci24_resume(root,client=api,slug=SLUG)
    observed=q._load(root,SHA,'ci24')
    assert observed['last_observation']['error_code']=='CI24_PROVIDER_GATEWAY_UNAVAILABLE'
    for key in ('state','verification','run_id','source_sha'):
        assert observed[key]==prior[key]
    monkeypatch.setattr(api,'get_run',original)
    again=q.ci24_resume(root,client=api,slug=SLUG)
    assert again['state']=='WAITING_REMOTE' and requests==[1]


def test_ci24_cli_explicit_app_operation_scope(tmp_path,monkeypatch,capsys):
    from devtool import github_app
    root = fixture_source(tmp_path, monkeypatch)
    api, _, _ = start(root, monkeypatch)
    calls=[];client=object()
    monkeypatch.setattr(q,'resolve_repository',lambda *a:SLUG)
    monkeypatch.setattr(github_app,'make_app_client',lambda slug,capability:calls.append((slug,capability)) or client)
    monkeypatch.setattr(q,'ci24_start',lambda root,**kw: {'client_bound':kw['client'] is client})
    monkeypatch.setattr(q,'ci24_resume',lambda root,**kw: {'client_bound':kw['client'] is client})
    for op in ('ci24-start','ci24-resume'):
        assert q.main([op,'--repo',str(root),'--auth','app'])==0
        assert json.loads(capsys.readouterr().out)['client_bound'] is True
    assert calls==[(SLUG,'actions_dispatch'),(SLUG,'actions_read')]
    assert q.main(['qualify-seal','--repo',str(tmp_path),'--auth','app'])==2
    assert len(calls)==2

def test_existing_unjournaled_ci24_run_never_dispatches(tmp_path,monkeypatch):
    root=fixture_source(tmp_path,monkeypatch)
    api=FakeApi();monkeypatch.setattr(api,'exact_workflow_runs',lambda *a:[{'id':1234}])
    def dispatch(*a,**kw):
        assert kw['execute'] is False
        return {'pre_dispatch_sha':SHA,'workflow_id':42,'workflow_path':'.github/workflows/'+q.WORKFLOW}
    monkeypatch.setattr(q,'dispatch_workflow',dispatch)
    with pytest.raises(GitHubActionsError,match='never redispatch'):
        q.ci24_start(root,client=api,slug=SLUG)
    assert not q._state_path(root,SHA,'ci24').exists()


def test_native_ci24_track_adopts_without_dispatch(tmp_path,monkeypatch):
    root=fixture_source(tmp_path,monkeypatch)
    with pytest.raises(GitHubActionsError,match='approval'):
        q.ci24_track(root,approved=False,checks=1)
    api,_,requests=start(root,monkeypatch,run_id=None)
    assert q.ci24_track(root,approved=True,checks=1)['qualification_status']=='pending-explicit-run-id'
    fake_artifacts(monkeypatch,tmp_path)
    monkeypatch.setattr(q,'_client',lambda _: (api,SLUG))
    assert q.ci24_track(root,approved=False,explicit_run_id=1234,checks=1)['ci_verified']
    assert requests==[1]


def test_ci24_track_app_resumes_with_only_read_scope(tmp_path, monkeypatch, capsys):
    from devtool import github_app
    root = fixture_source(tmp_path, monkeypatch)
    api, _, requests = start(root, monkeypatch)
    fake_artifacts(monkeypatch, tmp_path)
    calls = []
    monkeypatch.setattr(q, 'resolve_repository', lambda *a: SLUG)
    monkeypatch.setattr(github_app, 'make_app_client',
                        lambda slug, capability: calls.append((slug, capability)) or api)
    assert q.main(['ci24-track', '--repo', str(root), '--auth', 'app', '--checks', '1']) == 0
    assert json.loads(capsys.readouterr().out)['ci_verified'] is True
    assert calls == [(SLUG, 'actions_read')]
    assert requests == [1]


def test_ci24_track_app_fresh_dispatch_requires_distinct_scope(tmp_path, monkeypatch):
    from devtool import github_app
    root = fixture_source(tmp_path, monkeypatch)
    api = FakeApi()
    fake_artifacts(monkeypatch, tmp_path)
    calls = []
    posts = []
    monkeypatch.setattr(q, 'resolve_repository', lambda *a: SLUG)
    monkeypatch.setattr(github_app, 'make_app_client',
                        lambda slug, capability: calls.append((slug, capability)) or api)
    def dispatch(*a, **kw):
        if kw['execute']:
            posts.append(1)
        return {'pre_dispatch_sha': SHA, 'workflow_id': 42,
                'workflow_path': '.github/workflows/' + q.WORKFLOW,
                'request_id': 'c'*32, 'run_id': 1234}
    monkeypatch.setattr(q, 'dispatch_workflow', dispatch)
    with pytest.raises(GitHubActionsError, match='approval'):
        q.ci24_track(root, approved=False, auth='app', checks=1)
    assert calls == [] and posts == []
    assert q.ci24_track(root, approved=True, auth='app', checks=1)['ci_verified']
    assert calls == [(SLUG, 'actions_dispatch'), (SLUG, 'actions_read')]
    assert posts == [1]


class PrApi(FakeApi):
    def __init__(self):
        super().__init__()
        self.pr_sha = SHA
        self.rows = [1234]
        self.pr_number = 9
    def _get(self, path):
        assert path.endswith('/pulls/9')
        return {'number':9, 'state':'open',
                'head': {'sha':self.pr_sha, 'ref':'feature/source', 'repo':{'full_name':SLUG}},
                'base': {'ref':'main', 'repo':{'full_name':SLUG}}}
    def workflow(self, slug, workflow):
        return {'id':42, 'path':'.github/workflows/'+q.WORKFLOW, 'state':'active'}
    def exact_workflow_runs(self, slug, workflow_id, source, branch, *, event):
        assert event == 'pull_request'
        return [self.get_run(slug, rid) for rid in self.rows]
    def get_run(self, slug, rid):
        return {**super().get_run(slug, rid), 'event':'pull_request',
                'path':'.github/workflows/'+q.WORKFLOW,
                'pull_requests':[{'number':self.pr_number,
                    'head':{'sha':self.sha, 'ref':'feature/source'}, 'base':{'ref':'main'}}]}


def test_pred_hf02_adopt_automatic_pr_run(tmp_path, monkeypatch):
    root = fixture_source(tmp_path, monkeypatch)
    api = PrApi()
    monkeypatch.setattr(q, '_client', lambda _: (api, SLUG))
    monkeypatch.setattr(q, 'dispatch_workflow', lambda *a, **k: pytest.fail('PR adoption may not dispatch'))
    fake_artifacts(monkeypatch, tmp_path)
    api.rows = []
    pending = q.ci24_track(root, approved=False, pr_number=9, checks=1)
    assert pending['qualification_status'] == 'pending-pr-run' and pending['run_id'] is None
    api.rows = [1234]
    result = q.ci24_track(root, approved=False, pr_number=9, checks=1)
    assert result['ci_verified'] and result['verification']['artifact_archives_verified'] == 25
    assert result['request_id'] is None and result['run_correlated']
    assert q.ci24_track(root, approved=False, pr_number=9, checks=1)['ci_verified']
    api.pr_sha = 'b'*40
    with pytest.raises(GitHubActionsError, match='PR source'):
        q.ci24_track(root, approved=False, pr_number=9, checks=1)


@pytest.mark.parametrize('flaw', ['duplicate', 'wrong-pr', 'wrong-sha', 'stale-pr'])
def test_pred_hf02_pr_run_refuses_conflicts(tmp_path, monkeypatch, flaw):
    root = fixture_source(tmp_path, monkeypatch)
    api = PrApi()
    if flaw == 'duplicate': api.rows = [1234, 1235]
    if flaw == 'wrong-pr': api.pr_number = 10
    if flaw == 'wrong-sha': api.sha = 'b'*40
    if flaw == 'stale-pr': api.pr_sha = 'b'*40
    with pytest.raises(GitHubActionsError):
        q.ci24_adopt_pr(root, pr_number=9, client=api, slug=SLUG)
    assert not q._state_path(root, SHA, 'ci24').exists()


def test_pred_hf02_pr_adoption_never_grants_dispatch(tmp_path, monkeypatch):
    root = fixture_source(tmp_path, monkeypatch)
    with pytest.raises(GitHubActionsError, match='cannot grant dispatch'):
        q.ci24_track(root, approved=True, pr_number=9, checks=1)


def test_pred_hf02_automatic_pr_manual_dispatch_refusal(tmp_path, monkeypatch):
    root = fixture_source(tmp_path, monkeypatch)
    wf = root/'.github/workflows'/q.WORKFLOW
    wf.parent.mkdir(parents=True)
    wf.write_text('on:\n  pull_request:\n  workflow_dispatch:\n')
    monkeypatch.setattr(q, 'dispatch_workflow', lambda *a, **k: pytest.fail('dispatch forbidden'))
    with pytest.raises(GitHubActionsError, match='automatic PR source'):
        q.ci24_start(root, client=PrApi(), slug=SLUG)
    assert not q._state_path(root, SHA, 'ci24').exists()


def test_pred_hf02_pr_app_resume_has_read_only_scope(tmp_path, monkeypatch, capsys):
    from devtool import github_app
    root = fixture_source(tmp_path, monkeypatch)
    api = PrApi()
    fake_artifacts(monkeypatch, tmp_path)
    q.ci24_adopt_pr(root, pr_number=9, client=api, slug=SLUG)
    calls=[]
    monkeypatch.setattr(q, 'resolve_repository', lambda *a: SLUG)
    monkeypatch.setattr(github_app, 'make_app_client', lambda slug, capability: calls.append(capability) or api)
    assert q.main(['ci24-resume', '--repo', str(root), '--auth', 'app']) == 0
    assert json.loads(capsys.readouterr().out)['ci_verified']
    assert calls == ['checks_evidence']


def test_pred_hf02_ci_runner_pr_checkout_not_merge(tmp_path, monkeypatch):
    import runpy
    mod = runpy.run_path(str(Path(__file__).resolve().parents[1]/'tools/actions_full_pytest_ci.py'))
    monkeypatch.setenv('GITHUB_EVENT_NAME','pull_request')
    monkeypatch.setenv('GITHUB_SHA','b'*40)
    event=tmp_path/'event.json';event.write_text(json.dumps({'pull_request':{'head':{'sha':SHA}}}))
    monkeypatch.setenv('GITHUB_EVENT_PATH',str(event))
    assert mod['expected_source']() == SHA
    event.write_text('{}')
    with pytest.raises(SystemExit, match='invalid PR event source'):
        mod['expected_source']()
    monkeypatch.setenv('GITHUB_EVENT_NAME','workflow_dispatch')
    assert mod['expected_source']() == 'b'*40


def test_pred_hf02_consolidated_ci_preserves_manual_inventory():
    import re, runpy
    root = Path(__file__).resolve().parents[1]
    folder = root/'.github/workflows'
    ci24 = (folder/q.WORKFLOW).read_text()
    mod = runpy.run_path(str(root/'tools/actions_full_pytest_ci.py'))
    modules = set(mod['modules'](root))
    for name in ('devtool-launcher-v3', 'devtool-rm15-regression-source-gate',
                 'devtool-delivery-s6', 'devtool-delivery-s7', 'devtool-delivery-s7-p02',
                 'devtool-ga-source-acceptance', 'devtool-m8-event-automation'):
        source = (folder/(name+'.yml')).read_text()
        assert '  workflow_dispatch:' in source and '  pull_request:' not in source
        assert set(re.findall(r'tests/test_[a-zA-Z0-9_]+\.py', source)) <= modules
    from tests.w3_native_validate import TESTS as w3
    from tests.w4_native_validate import TESTS as w4
    assert set(w3)|set(w4) <= modules
    for pattern in re.findall(r"-p '([^']+)'", (folder/'devtool-launcher-v3.yml').read_text()):
        assert 'tests/'+pattern in modules
    assert any(x.startswith('tests/test_m8_') for x in modules)
    assert ci24.count('ref: ${{ github.event.pull_request.head.sha || github.sha }}') == 2
    assert 'needs.pytest.result' in ci24 and 'name: Summarize all 24 shards (fail closed)' in ci24
    for command in ('core surfaces --check share/core-generated', 'generate_complete_feature_guides.py --check',
                    'keytool -help', 'python -B -m devtool.delivery_adoption --help',
                    'python -B -m devtool.launcher_contract_v3 build --help'):
        assert command in ci24
    policy = json.loads((root/'config/delivery-required-ci.json').read_text())
    assert {'name':'Devtool Full Python Regression (24 Shards)','workflow_id':383977915} in policy['required_workflows']
    assert len(policy['required_workflows']) == 7


class HistoricalPrApi(PrApi):
    """GitHub API shapes from merged PR readback (the list omits merged flag)."""
    def __init__(self):
        super().__init__()
        self.merged = True
        self.embedded = []
        self.pr = {'id': 123, 'number': 9, 'state': 'closed', 'merged': True,
                   'created_at': '2026-12-02T00:12:59Z',
                   'merged_at': '2026-12-02T00:20:01Z', 'merge_commit_sha': 'd'*40,
                   'head': {'sha': SHA, 'ref': 'feature/source', 'repo': {'full_name': SLUG, 'id': 88}},
                   'base': {'sha': 'c'*40, 'ref': 'main', 'repo': {'full_name': SLUG, 'id': 88}}}
        self.associations = None
        self.association_reads = 0
        self.created = '2026-12-02T00:13:03Z'
        self.repository_id = 88

    def _get(self, path):
        assert path == f'/repos/{SLUG}/pulls/9'
        if not self.merged:
            return {**self.pr, 'state': 'open', 'merged': False}
        return self.pr

    def commit_pull_requests(self, slug, source):
        assert (slug, source) == (SLUG, SHA)
        self.association_reads += 1
        if self.associations is not None:
            return self.associations
        return [{k: v for k, v in self.pr.items() if k != 'merged'}]

    def get_run(self, slug, rid):
        raw = super().get_run(slug, rid)
        return {**raw, 'repository': {'full_name': SLUG, 'id': 88},
                'head_repository': {'full_name': SLUG, 'id': self.repository_id},
                'created_at': self.created, 'pull_requests': self.embedded}


def test_ci24_historical_pr_readback_reuses_saved_run(tmp_path, monkeypatch):
    root = fixture_source(tmp_path, monkeypatch)
    api = HistoricalPrApi()
    api.merged = False
    api.embedded = PrApi().get_run(SLUG, 1234)['pull_requests']
    monkeypatch.setattr(q, '_client', lambda _: (api, SLUG))
    monkeypatch.setattr(q, 'dispatch_workflow', lambda *a, **k: pytest.fail('historical observation may not dispatch'))
    fake_artifacts(monkeypatch, tmp_path)
    first = q.ci24_track(root, approved=False, pr_number=9, checks=1)
    assert first['ci_verified'] and first['run_id'] == 1234 and api.association_reads == 0
    api.merged = True
    api.embedded = []
    api.rows = []  # Saved receipt wins; no rediscovery or new run.
    result = q.ci24_track(root, approved=False, pr_number=9, checks=1)
    assert result['ci_verified'] and result['run_id'] == 1234
    assert result['verification']['artifact_archives_verified'] == 25
    assert api.association_reads == 2
    assert result['verification']['pr_provenance']['method'] == 'unique-merged-commit-association'
    assert result['verification']['pr_provenance']['merge_commit_sha'] == 'd'*40
    assert result['formal_release_qualified'] is False
    assert q._load(root, SHA, 'ci24')['last_observation']['status'] == 'VERIFIED'


def test_ci24_historical_pr_can_adopt_unique_run_without_dispatch(tmp_path, monkeypatch):
    root = fixture_source(tmp_path, monkeypatch)
    api = HistoricalPrApi()
    monkeypatch.setattr(q, '_client', lambda _: (api, SLUG))
    monkeypatch.setattr(q, 'dispatch_workflow', lambda *a, **k: pytest.fail('historical observation may not dispatch'))
    fake_artifacts(monkeypatch, tmp_path)
    result = q.ci24_track(root, approved=False, pr_number=9, checks=1)
    assert result['ci_verified'] and result['run_correlated']
    assert result['request_id'] is None and api.association_reads == 4
    assert result['verification']['run_attempt'] == 1


@pytest.mark.parametrize('flaw', [
    'closed-unmerged', 'empty-open', 'missing-merge', 'wrong-head', 'foreign-base',
    'foreign-run', 'wrong-attempt', 'boolean-attempt', 'late-run', 'early-run',
    'bad-timestamp', 'missing-association', 'ambiguous-association', 'wrong-pr',
    'wrong-id', 'wrong-merge', 'wrong-associated-base', 'foreign-associated-repo',
    'contradictory-embedded', 'duplicate-embedded', 'malformed-embedded',
])
def test_ci24_historical_pr_refuses_bad_provenance(tmp_path, monkeypatch, flaw):
    import copy
    root = fixture_source(tmp_path, monkeypatch)
    api = HistoricalPrApi()
    a = copy.deepcopy(api.pr)
    if flaw == 'closed-unmerged': api.pr['merged'] = False
    elif flaw == 'empty-open': api.merged = False
    elif flaw == 'missing-merge': api.pr['merge_commit_sha'] = None
    elif flaw == 'wrong-head': api.pr['head']['sha'] = 'b'*40
    elif flaw == 'foreign-base': api.pr['base']['repo']['full_name'] = 'Other/repo'
    elif flaw == 'foreign-run': api.repository_id = 99
    elif flaw == 'wrong-attempt': api.attempt = 2
    elif flaw == 'boolean-attempt': api.attempt = True
    elif flaw == 'late-run': api.created = '2026-12-02T00:21:03Z'
    elif flaw == 'early-run': api.created = '2026-12-02T00:11:03Z'
    elif flaw == 'bad-timestamp': api.created = 'yesterday'
    elif flaw == 'missing-association': api.associations = []
    elif flaw == 'ambiguous-association': api.associations = [a, a]
    elif flaw == 'wrong-pr': a['number'] = 10; api.associations = [a]
    elif flaw == 'wrong-id': a['id'] = 321; api.associations = [a]
    elif flaw == 'wrong-merge': a['merge_commit_sha'] = 'e'*40; api.associations = [a]
    elif flaw == 'wrong-associated-base': a['base']['sha'] = 'e'*40; api.associations = [a]
    elif flaw == 'foreign-associated-repo': a['head']['repo']['id'] = 99; api.associations = [a]
    elif flaw == 'contradictory-embedded': api.embedded = [{'number': 10}]
    elif flaw == 'duplicate-embedded': api.embedded = [{}, {}]
    elif flaw == 'malformed-embedded': api.embedded = None
    monkeypatch.setattr(q, 'dispatch_workflow', lambda *a, **k: pytest.fail('historical observation may not dispatch'))
    with pytest.raises(GitHubActionsError):
        q.ci24_adopt_pr(root, pr_number=9, client=api, slug=SLUG)
    assert not q._state_path(root, SHA, 'ci24').exists()
    if flaw in ('contradictory-embedded', 'duplicate-embedded', 'malformed-embedded'):
        assert api.association_reads == 0


def test_ci24_historical_pr_final_readback_detects_association_drift(tmp_path, monkeypatch):
    root = fixture_source(tmp_path, monkeypatch)
    api = HistoricalPrApi()
    fake_artifacts(monkeypatch, tmp_path)
    q.ci24_adopt_pr(root, pr_number=9, client=api, slug=SLUG)
    prior = q.ci24_resume(root, client=api, slug=SLUG)
    assert prior['ci_verified']
    original = api.commit_pull_requests
    def drift(slug, source):
        result = original(slug, source)
        if api.association_reads == 6:
            return []
        return result
    api.commit_pull_requests = drift
    with pytest.raises(GitHubActionsError, match='not unique'):
        q.ci24_resume(root, client=api, slug=SLUG)
    record = q._load(root, SHA, 'ci24')
    assert record['run_id'] == 1234 and record['verification'] == prior['verification']
    assert record['last_observation']['status'] == 'FAILED'


def test_ci24_historical_merged_embedded_pr_stays_supported(tmp_path, monkeypatch):
    root = fixture_source(tmp_path, monkeypatch)
    api = HistoricalPrApi()
    api.embedded = PrApi().get_run(SLUG, 1234)['pull_requests']
    fake_artifacts(monkeypatch, tmp_path)
    q.ci24_adopt_pr(root, pr_number=9, client=api, slug=SLUG)
    result = q.ci24_resume(root, client=api, slug=SLUG)
    assert result['ci_verified'] and api.association_reads == 0
    assert result['verification']['pr_provenance']['method'] == 'embedded-pr'


def test_ci24_historical_pr_valid_but_changed_merge_refused(tmp_path, monkeypatch):
    root = fixture_source(tmp_path, monkeypatch)
    api = HistoricalPrApi()
    fake_artifacts(monkeypatch, tmp_path)
    q.ci24_adopt_pr(root, pr_number=9, client=api, slug=SLUG)
    original = api.commit_pull_requests
    def changed(slug, source):
        return original(slug, source)
    api.commit_pull_requests = changed
    original_get = api._get
    def get(path):
        if api.association_reads == 3:
            api.pr['merge_commit_sha'] = 'e'*40
        return original_get(path)
    api._get = get
    with pytest.raises(GitHubActionsError, match='provenance changed during verification'):
        q.ci24_resume(root, client=api, slug=SLUG)
    assert q._load(root, SHA, 'ci24')['last_observation']['error_code'] == 'CI24_PR_PROVENANCE_CHANGED'


@pytest.fixture
def exact_handoff(tmp_path, monkeypatch):
    """Real committed policy, Git source, and canonical delivery session.

    Only GitHub transport/artifact download is substituted; no remote writes.
    """
    from devtool.delivery_session import start, record_pr_observation, record_ci_observation
    from devtool.delivery_ci_policy import load_policy
    root = tmp_path / 'handoff-repo'
    root.mkdir()
    monkeypatch.setenv('DEVTOOL_XDG_DIR', str(tmp_path / 'native-state'))
    def git(*args):
        return subprocess.check_output(['git', '-C', str(root), *args], text=True).strip()
    git('init', '-b', 'feature/source')
    git('config', 'user.name', 'CI24 test')
    git('config', 'user.email', 'test@example.invalid')
    git('remote', 'add', 'origin', 'https://github.com/Mikeyphw/devtool.git')
    policy_path = root / 'config/delivery-required-ci.json'
    policy_path.parent.mkdir()
    policy_path.write_text(json.dumps({'schema_version': 1, 'repository': SLUG,
        'base_branch': 'main', 'event': 'pull_request', 'release_qualification': 'separate',
        'required_workflows': [{'name': 'CI24', 'workflow_id': 42}]}))
    git('add', '.'); git('commit', '-m', 'reviewed policy fixture')
    head = git('rev-parse', 'HEAD')
    policy = load_policy(root, expected_repository=SLUG, expected_base='main')
    session = start(root)
    sid = session['id']
    record_pr_observation(sid, {'number': 9, 'head': 'feature/source', 'base': 'main',
        'head_sha': head, 'url': 'https://github.com/Mikeyphw/devtool/pull/9'})
    ci = {'state': 'REQUIRED_CHECKS_PASSED', 'checks_qualified': True,
        'source_sha': head, 'policy_sha256': policy.sha256, 'required': ['CI24'],
        'release_qualified': False,
        'registration': {'event': 'pull_request', 'run_count': 1,
            'started_at': '2026-12-08T00:00:00Z', 'deadline_at': '2026-12-08T01:00:00Z'},
        'branch_rules': {'protection_checked': True, 'ruleset_checked': True,
            'required_status_contexts_verified': True, 'release_qualified': False},
        'runs': [{'name': 'CI24', 'id': 1234, 'attempt': 1, 'workflow_id': 42,
            'head_sha': head, 'event': 'pull_request', 'status': 'completed', 'conclusion': 'success',
            'url': 'https://github.com/Mikeyphw/devtool/actions/runs/1234'}],
        'exact_run_evidence': {'verified': True, 'release_qualified': False,
            'evidence_scope': 'per-run-GET-and-exact-attempt-jobs',
            'runs': [{'name': 'CI24', 'run_id': 1234, 'attempt': 1, 'workflow_id': 42,
                'source_sha': head, 'event': 'pull_request', 'source_bound': True,
                'jobs_scope': 'exact-run-attempt', 'jobs_success': 25, 'release_qualified': False}]}}
    record_ci_observation(sid, ci)
    api = PrApi()
    api.sha = api.pr_sha = head
    monkeypatch.setattr(q, '_client', lambda _: (api, SLUG))
    monkeypatch.setattr(q.ci24_profiles, 'bind', lambda *a: None)
    monkeypatch.setattr(q.ci24_profiles, 'verify_devtool_roster', lambda *a: None)
    monkeypatch.setattr(q, 'dispatch_workflow', lambda *a, **k: pytest.fail('unexpected dispatch'))
    fake_artifacts(monkeypatch, tmp_path, sha=head)
    return root, sid, ci, api, policy


def test_eor03_native_watch_exact_handoff(exact_handoff, monkeypatch):
    from argparse import Namespace
    from devtool import launcher_v4_native as native
    root, sid, ci, api, policy = exact_handoff
    monkeypatch.setattr(api, 'exact_workflow_runs', lambda *a, **k: pytest.fail('redundant run search'))
    monkeypatch.setattr(native.v3, 'required_ci_preflight', lambda *a: policy.receipt())
    monkeypatch.setattr(native, '_observe_required_ci', lambda *a: 0)
    original_download = q.verify_download
    downloads = []
    def download(*a, **k):
        downloads.append(a[3]); return original_download(*a, **k)
    monkeypatch.setattr(q, 'verify_download', download)
    rc, result = native._watch(root, root, {}, sid, Namespace(checks=1, ci24=True, ci24_checks=1, interval=1))
    assert rc == 0
    receipt = result['ci24']
    assert receipt['run_id'] == 1234 and receipt['required_ci_handoff']['session_id'] == sid
    assert receipt['required_ci_handoff']['run_attempt'] == 1
    assert receipt['verification']['artifact_archives_verified'] == 25 and len(downloads) == 25
    assert receipt['formal_release_qualified'] is False
    assert q._load(root, ci['source_sha'], 'ci24')['required_ci_handoff'] == receipt['required_ci_handoff']
    assert native._ci24(root, sid, Namespace(ci24_checks=1, interval=1))[0] == 0
    assert len(downloads) == 50  # resume independently verifies all artifact bytes again


@pytest.mark.parametrize('fault', ['attempt', 'run', 'source', 'event', 'policy', 'duplicate', 'unverified', 'wrong-pr'])
def test_eor03_refuses_invalid_required_ci(exact_handoff, monkeypatch, fault):
    from devtool.delivery_session import record_ci_observation
    root, sid, ci, api, policy = exact_handoff
    exact = ci['exact_run_evidence']['runs'][0]
    if fault == 'attempt': api.attempt = 2
    elif fault == 'run': exact['run_id'] = 999
    elif fault == 'source': exact['source_sha'] = 'b' * 40
    elif fault == 'event': exact['event'] = 'workflow_dispatch'
    elif fault == 'policy': ci['policy_sha256'] = 'f' * 64
    elif fault == 'duplicate': ci['exact_run_evidence']['runs'].append(dict(exact))
    elif fault == 'unverified': ci['exact_run_evidence']['verified'] = False
    elif fault == 'wrong-pr': api.pr_number = 10
    record_ci_observation(sid, ci)
    monkeypatch.setattr(api, 'exact_workflow_runs', lambda *a, **k: pytest.fail('no fallback on contradictory handoff'))
    monkeypatch.setattr(q, 'verify_download', lambda *a, **k: pytest.fail('must refuse before archive read'))
    expected = {'attempt': 'attempt conflict', 'run': 'unbound exact-run',
        'source': 'run/attempt/source mismatch', 'event': 'run/attempt/source mismatch',
        'policy': 'policy digest', 'duplicate': 'ambiguous run evidence',
        'unverified': 'independently verified exact-run', 'wrong-pr': 'PR run provenance mismatch'}
    with pytest.raises((GitHubActionsError, RuntimeError, ValueError), match=expected[fault]):
        q.ci24_track(root, approved=False, pr_number=9, required_ci_session_id=sid, checks=1)
    assert not q._state_path(root, ci['source_sha'], 'ci24').exists()


@pytest.mark.parametrize('saved_run', [999, 1234])
def test_eor03_existing_receipt_conflict_and_matching_upgrade(exact_handoff, monkeypatch, saved_run):
    root, sid, ci, api, policy = exact_handoff
    api.rows = [saved_run]
    q.ci24_adopt_pr(root, pr_number=9, client=api, slug=SLUG)
    path = q._state_path(root, ci['source_sha'], 'ci24')
    saved = path.read_bytes()
    if saved_run != 1234:
        with pytest.raises(GitHubActionsError, match='no rebind'):
            q.ci24_adopt_pr(root, pr_number=9, required_ci_session_id=sid, client=api, slug=SLUG)
        assert path.read_bytes() == saved
    else:
        monkeypatch.setattr(api, 'exact_workflow_runs', lambda *a, **k: pytest.fail('redundant run search'))
        result = q.ci24_track(root, approved=False, pr_number=9, required_ci_session_id=sid, checks=1)
        assert result['ci_verified'] and result['required_ci_handoff']['run_id'] == saved_run


def test_eor03_late_attempt_and_session_drift(exact_handoff, monkeypatch):
    from devtool.delivery_session import record_ci_observation
    root, sid, ci, api, policy = exact_handoff
    q.ci24_adopt_pr(root, pr_number=9, required_ci_session_id=sid, client=api, slug=SLUG)
    api.attempt = 2
    with pytest.raises(GitHubActionsError, match='attempt conflict'):
        q.ci24_resume(root, client=api, slug=SLUG)
    record = q._load(root, ci['source_sha'], 'ci24')
    assert record['run_id'] == 1234 and record['last_observation']['error_code'] == 'CI24_HANDOFF_ATTEMPT_CONFLICT'
    api.attempt = 1
    ci.update(state='CHECKS_RUNNING', checks_qualified=False)
    record_ci_observation(sid, ci)
    with pytest.raises(GitHubActionsError, match='current verified observation'):
        q.ci24_resume(root, client=api, slug=SLUG)


def test_eor03_independent_artifact_validation_remains_required(exact_handoff, monkeypatch):
    root, sid, ci, api, policy = exact_handoff
    monkeypatch.setattr(q, 'artifact_list', lambda *a: {'artifacts': []})
    with pytest.raises(GitHubActionsError, match='artifact set'):
        q.ci24_track(root, approved=False, pr_number=9, required_ci_session_id=sid, checks=1)
    record = q._load(root, ci['source_sha'], 'ci24')
    assert record['state'] == 'PR_RUN_ADOPTED' and 'verification' not in record



def test_eor03_workflow_outside_required_ci_retains_normal_observation(exact_handoff, monkeypatch):
    root, sid, ci, api, policy = exact_handoff
    workflow = api.workflow
    get_run = api.get_run
    monkeypatch.setattr(api, 'workflow', lambda *a: {**workflow(*a), 'id': 43})
    monkeypatch.setattr(api, 'get_run', lambda *a: {**get_run(*a), 'workflow_id': 43})
    result = q.ci24_track(root, approved=False, pr_number=9, required_ci_session_id=sid, checks=1)
    assert result['ci_verified'] and result['workflow_id'] == 43
    assert 'required_ci_handoff' not in result


def test_eor03_session_drift_during_artifact_verification(exact_handoff, monkeypatch):
    from devtool.delivery_session import record_ci_observation
    root, sid, ci, api, policy = exact_handoff
    download = q.verify_download
    def change_session(*args, **kwargs):
        ci.update(state='CHECKS_RUNNING', checks_qualified=False)
        record_ci_observation(sid, ci)
        return download(*args, **kwargs)
    monkeypatch.setattr(q, 'verify_download', change_session)
    with pytest.raises(GitHubActionsError, match='current verified observation'):
        q.ci24_track(root, approved=False, pr_number=9, required_ci_session_id=sid, checks=1)
    record = q._load(root, ci['source_sha'], 'ci24')
    assert record['state'] == 'PR_RUN_ADOPTED' and 'verification' not in record
