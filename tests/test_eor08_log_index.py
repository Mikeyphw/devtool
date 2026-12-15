"""EOR08: real producer records, bounded read-only cross-layer discovery."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from devtool import cli, execution_identity as identity, launcher_v4, log_commands, log_index, logstore
from devtool.core.events.bus import EventBus
from devtool.native_lifecycle_events import LifecycleObservation
from devtool.xdg import state_home
from tests.test_tlo_m33_lifecycle_plan import plan

DIGEST = 'a' * 64
OUTER = 'b' * 64
RUNNER = 'c' * 64
JOB = 'd' * 32
SESSION = 'e' * 32
HISTORY = 'f' * 32
TX = '20261209T010203Z-0123456789ab'


def private_file(path, data):
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    path.parent.chmod(0o700)
    path.write_bytes(data if isinstance(data, bytes) else json.dumps(data).encode())
    path.chmod(0o600)
    return path


def producer(ident=None, *, legacy=False):
    root = state_home()/'devtool'/'launcher-v4'
    t = launcher_v4.Transcript(root, 'lifecycle', DIGEST, tty=True, identity=ident)
    result = {'schema':'devtool.launcher-result.v1','action':'lifecycle','package_sha256':DIGEST,
              'exit_code':0,'native_result_verified':True,'transcript':str(t.path),
              'native':{'schema':'devtool.launcher-native.v1','action':'lifecycle','package_sha256':DIGEST,
                        'exit_code':0,'data':{'session':{'id':SESSION,'native_apply':{'history_id':HISTORY,'transaction_id':TX}},
                                             'observation':{'ci24':{'run_id':12345,'run_attempt':2,'workflow_id':765,'repository_id':42}}}}}
    if not legacy:
        result['execution_identity'] = ident
        result['native_correlation_verified'] = True
        result['native']['data']['execution_identity'] = ident
    t.close(result)
    return t.path, result


def carrier(result):
    return private_file(state_home()/'ordenator'/'reports'/OUTER/'result-test.json',
                        {'schema':'agent.ordenator.result.v1','artifact_sha256':OUTER,'inner_sha256':DIGEST,
                         'native_durable_receipt_verified':True,'native_result_verified':True,'native':result})


def snapshot():
    issues = []
    rows = log_commands.list_log_entries(diagnostics=issues)
    return {r.path:r.reference for r in rows}, issues


def test_actual_launcher_native_lifecycle_and_carrier_records(tmp_path,monkeypatch):
    ident = identity.fresh(DIGEST, launcher=True)
    transcript, result = producer(ident)
    report = carrier(result)
    native_dir = state_home()/'devtool'/'launcher-native'/'logs'
    native_log = native_dir/'20261209-010203-123456.log'
    # The production native header is written by the existing logstore.
    from types import SimpleNamespace
    run = '1'*32
    monkeypatch.setenv("DEVTOOL_RUN_ID",run)
    args = SimpleNamespace(command='delivery', repo=str(tmp_path), _devtool_run_id=run, _devtool_execution_identity=ident)
    logstore.write_log(cli._run_log_start_text(args, None), native_log)
    with identity.native_scope(DIGEST):
        obs = LifecycleObservation(plan(tmp_path), bus=EventBus())
        obs.execution_identity = ident
        obs.directory = native_dir.parent/'execution'/obs.run_id
        from devtool.core.execution_subscribers import ExecutionProjectionSubscriber
        obs.subscriber = ExecutionProjectionSubscriber(store=obs.bus.execution_store, run_id=obs.run_id,
                                                        directory=obs.directory, history_directory=native_dir.parent/'history')
        with obs:
            obs.observed('startup'); obs.finish(0)
    paths = [transcript, transcript.with_suffix('.receipt.json'), report, native_log,
             obs.directory/'execution-events.jsonl', native_dir.parent/'history'/obs.run_id/'execution.json']
    before = {p:p.read_bytes() for p in paths}
    rows, issues = snapshot()
    assert not issues, issues
    assert set(paths) <= rows.keys()
    assert all(rows[p].correlation_id == ident['correlation_id'] for p in paths)
    assert rows[report].related_paths == (transcript.with_suffix('.receipt.json'), transcript)
    assert dict(rows[report].identities)['session_id'] == SESSION
    assert dict(rows[report].identities)['transaction_id'] == TX
    assert dict(rows[report].identities)['provider_attempt'] == '2'
    assert dict(rows[native_log].identities)['run_id'] == run
    assert all(p.read_bytes() == data for p,data in before.items())
    assert log_commands.resolve_log_path('latest') == native_log


def test_legacy_carrier_is_linked_by_exact_receipt_not_package(monkeypatch):
    transcript, result = producer(legacy=True)
    report = carrier(result)
    another, _ = producer(identity.fresh(DIGEST, launcher=True))
    rows, issues = snapshot()
    assert not issues
    assert rows[report].state == 'launcher-receipt-linked'
    assert rows[report].correlation_id == ''
    assert dict(rows[report].identities)['session_id'] == SESSION
    assert another not in rows[report].related_paths
    doc = json.loads(report.read_bytes())
    doc['native']['transcript'] = str(another)
    report.write_text(json.dumps(doc))
    assert snapshot()[0][report].state == 'launcher-receipt-unlinked'


@pytest.mark.parametrize('fault',['wrong-package','wrong-action','wrong-correlation','missing-transcript','malformed'])
def test_dangling_or_conflicting_launcher_receipts(fault):
    t, result = producer(identity.fresh(DIGEST, launcher=True))
    receipt = t.with_suffix('.receipt.json')
    if fault == 'wrong-package': result['package_sha256'] = OUTER
    elif fault == 'wrong-action': result['action'] = 'apply'
    elif fault == 'wrong-correlation': result['execution_identity'] = identity.fresh(DIGEST, launcher=True)
    elif fault == 'missing-transcript': t.unlink()
    receipt.write_text('not json' if fault == 'malformed' else json.dumps(result))
    rows, issues = snapshot()
    assert issues
    assert rows[receipt].state in ('binding-mismatch','transcript-missing')
    assert not rows[receipt].correlation_id
    assert not rows[receipt].selectable


@pytest.mark.parametrize('generation',['legacy','current','missing','bad-digest','ambiguous'])
def test_tmux_exact_completion_without_argv_projection(generation):
    directory = state_home()/'ordenator'/'tmux'/JOB
    job = private_file(directory/'job.json', {'schema':'agent.ordenator.tmux-job.v1','id':JOB,'runner_sha256':RUNNER,
                                            'argv':['run','--token','DO_NOT_PROJECT_SECRET'],'socket':'/secret/socket'})
    receipt = {'schema':'agent.ordenator.tmux-result.v1','id':JOB,'runner_sha256':RUNNER,
               'job_sha256':hashlib.sha256(job.read_bytes()).hexdigest(),'exit_code':7}
    if generation == 'bad-digest': receipt['job_sha256'] = OUTER
    if generation in ('legacy','ambiguous'): private_file(directory/'result.json', receipt)
    if generation in ('current','bad-digest','ambiguous'): private_file(directory/'completion'/'receipt.json', receipt)
    rows, issues = snapshot()
    assert rows[job].state == ('completion-recorded' if generation in ('legacy','current') else
                               'completion-unconfirmed' if generation=='missing' else 'binding-mismatch')
    assert dict(rows[job].identities)['carrier_job_id'] == JOB
    assert not rows[job].selectable
    assert bool(issues) == (generation in ('bad-digest','ambiguous'))
    assert 'DO_NOT_PROJECT_SECRET' not in repr(rows)
    assert '/secret/socket' not in repr(rows)


def test_runner_projected_legacy_ids_and_successor_identity():
    _, result = producer(legacy=True)
    outer = {'schema':'agent.ordenator.result.v1','native':result}
    path = private_file(state_home()/'ordenator'/'runner-results'/'result-a.json',
                        {'schema':'agent.ordenator.runner-output.v1','artifact_sha256':OUTER,'result':outer})
    rows,_=snapshot()
    assert rows[path].state == 'receipt-unlinked'
    assert dict(rows[path].identities)['session_id'] == SESSION
    ident=identity.carrier_identity(DIGEST,OUTER,job_id=JOB)
    doc=json.loads(path.read_bytes());doc['execution_identity']=ident
    path.write_text(json.dumps(doc))
    rows,_=snapshot(); assert rows[path].correlation_id==ident['correlation_id']
    assert dict(rows[path].identities)['carrier_job_id']==JOB
    doc['result']['execution_identity']=identity.fresh(DIGEST)
    path.write_text(json.dumps(doc))
    assert path not in snapshot()[0]


@pytest.mark.parametrize('fault',['symlink','hardlink','mode','fifo','duplicate','oversize','nonfinite'])
def test_private_index_rejects_unsafe_records(tmp_path,monkeypatch,fault):
    root=state_home()/'ordenator'/'runner-results'
    root.mkdir(parents=True,mode=0o700)
    path=root/'result-secret.json'
    secret=tmp_path/'secret';secret.write_text('DO_NOT_READ')
    if fault=='symlink': path.symlink_to(secret)
    elif fault=='hardlink': os.link(secret,path)
    elif fault=='fifo': os.mkfifo(path)
    elif fault=='mode': private_file(path, {'schema':'agent.ordenator.runner-output.v1'}).chmod(0o644)
    elif fault=='duplicate': private_file(path,b'{"schema":"a","schema":"agent.ordenator.runner-output.v1"}')
    elif fault=='oversize':
        monkeypatch.setattr(log_index,'MAX_RECORD',128)
        private_file(path,b'x'*129)
    else: private_file(path,b'{"schema":"agent.ordenator.runner-output.v1","x":NaN}')
    rows,issues=snapshot()
    assert path not in rows
    if fault!='fifo': assert issues
    assert secret.read_text()=='DO_NOT_READ'


def test_state_override_and_explicit_cross_layer_opt_in(monkeypatch,tmp_path):
    home=state_home();t,_=producer(identity.fresh(DIGEST, launcher=True))
    isolated=tmp_path/'isolated';monkeypatch.setenv('DEVTOOL_XDG_DIR',str(isolated))
    assert t not in snapshot()[0] and not isolated.exists()
    monkeypatch.setenv('DEVTOOL_LOG_INDEX_STATE_HOME',str(home))
    assert t in snapshot()[0]
    monkeypatch.setenv('DEVTOOL_LOG_INDEX_STATE_HOME','relative')
    rows,issues=snapshot();assert t not in rows and 'invalid-index-state-home' in issues


def test_relative_standard_xdg_does_not_scan_cwd(monkeypatch,tmp_path):
    monkeypatch.chdir(tmp_path)
    home=tmp_path/'home';home.mkdir(exist_ok=True)
    monkeypatch.setenv('HOME',str(home))
    monkeypatch.setenv('XDG_STATE_HOME','relative')
    assert state_home()==home/'.local/state'
    stray=private_file(tmp_path/'relative/ordenator/runner-results/result-a.json',{'schema':'agent.ordenator.runner-output.v1'})
    assert stray not in snapshot()[0]
    assert not (home/'.local/state').exists()


def test_log_override_refresh_and_correlation_selector(monkeypatch,tmp_path):
    ident=identity.fresh(DIGEST,launcher=True);t,_=producer(ident)
    override=tmp_path/'other-logs';override.mkdir()
    monkeypatch.setenv('DEVTOOL_LOG_DIR',str(override))
    log=override/'20261209-010203-123456.log';log.write_text('legacy')
    assert {t,log} <= snapshot()[0].keys()
    assert log_commands.resolve_log_path('correlation:'+ident['correlation_id'],use_fzf=False)==t
    assert log_commands.resolve_log_path('correlation:'+('0'*32),use_fzf=False) is None
    t.unlink();assert t not in snapshot()[0]
    assert log_commands.resolve_log_path('correlation:'+ident['correlation_id'],use_fzf=False) is None


def test_search_only_ancestors_preserve_private_launcher_index(monkeypatch):
    # Reproduce Android's searchable but unreadable system-owned ancestors,
    # even under a privileged Linux CI runner. Final directories and records
    # must still be opened for reading with no-follow descriptors.
    if not hasattr(os, 'O_PATH'):
        pytest.skip('host lacks Linux search descriptors')
    t, _ = producer(legacy=True)
    ancestor = state_home().parent
    ancestor_info = ancestor.stat()
    stamp = (ancestor_info.st_dev, ancestor_info.st_ino)
    original = os.open
    observed = []

    def search_only(path, flags, *args, **kwargs):
        # Check the target relative to the original pinned parent.
        try:
            info = os.stat(path, dir_fd=kwargs.get('dir_fd'), follow_symlinks=False)
        except OSError:
            return original(path, flags, *args, **kwargs)
        if (info.st_dev, info.st_ino) == stamp:
            observed.append(flags)
            if not flags & os.O_PATH:
                raise PermissionError('search-only ancestor')
        return original(path, flags, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, 'open', search_only)
        rows, issues = snapshot()
    assert observed and all(flags & os.O_PATH for flags in observed)
    assert {t, t.with_suffix('.receipt.json')} <= rows.keys(), issues


def test_search_descriptor_refuses_symlink_ancestor(tmp_path):
    root = tmp_path / 'real'
    root.mkdir()
    child = root / 'child'
    child.mkdir()
    alias = tmp_path / 'alias'
    alias.symlink_to(root, target_is_directory=True)
    with pytest.raises(OSError):
        with log_index._directory(alias / 'child'):
            pytest.fail('no-follow walk accepted a symlink ancestor')


def test_substituted_directory_and_partial_budget(monkeypatch,tmp_path):
    foreign=tmp_path/'foreign';foreign.mkdir(mode=0o700)
    target=private_file(foreign/'result-a.json',{'schema':'agent.ordenator.runner-output.v1'})
    root=state_home()/'ordenator';root.mkdir(parents=True)
    (root/'runner-results').symlink_to(foreign,target_is_directory=True)
    rows,issues=snapshot();assert target not in rows and issues
    (root/'runner-results').unlink()
    for n in range(3): private_file(root/'runner-results'/f'result-{n}.json',{'schema':'agent.ordenator.runner-output.v1'})
    monkeypatch.setattr(log_index,'MAX_SCAN',1)
    rows,issues=snapshot();assert 'directory-scan-limit' in issues
    assert len(rows)<=1


def test_native_header_does_not_extract_identity_from_stdout(tmp_path):
    path=logstore.configured_log_dir()/'20261209-010203-123456.log';path.parent.mkdir(parents=True)
    path.write_text('arbitrary stdout\nDevtool run id: '+SESSION+'\nDevtool correlation id: '+JOB+'\n')
    assert not snapshot()[0][path].correlation_id


def test_active_launcher_native_root_and_ambiguous_fallback(tmp_path,monkeypatch):
    from devtool.single_run import SingleRunLock
    root=state_home()/'devtool'/'launcher-native';log=root/'logs'/'live.log';log.parent.mkdir(parents=True);log.write_text('live')
    repo=tmp_path/'repo';repo.mkdir()
    with monkeypatch.context() as patch:
        patch.setenv('DEVTOOL_XDG_DIR',str(root));lock=SingleRunLock(repo,command='test',run_id=SESSION,log_path=str(log)).acquire()
    try:
        assert log_commands.choose_active_log(use_fzf=False)==log
    finally:
        lock.release()
    a=tmp_path/'a'/'same.log';b=tmp_path/'b'/'same.log'
    for p in (a,b): p.parent.mkdir();p.write_text('different')
    assert log_commands._accessible_log_path(tmp_path/'missing'/'same.log',[a,b]) is None


def test_launcher_records_keep_inferred_android_storage_off_hot_path(monkeypatch,tmp_path):
    t,_=producer(identity.fresh(DIGEST,launcher=True))
    slow=tmp_path/'slow'
    monkeypatch.setattr(log_commands,'_partition_state_roots',lambda roots: ([],[slow]))
    original=log_commands._log_paths_in_dir
    def guarded(directory, diagnostics=None):
        assert directory!=slow/'logs'
        return original(directory,diagnostics)
    monkeypatch.setattr(log_commands,'_log_paths_in_dir',guarded)
    assert t in snapshot()[0]


def test_cli_listing_projects_metadata_not_raw_job(tmp_path,capsys):
    t,_=producer(identity.fresh(DIGEST,launcher=True))
    private_file(state_home()/'ordenator'/'tmux'/JOB/'job.json',{'schema':'agent.ordenator.tmux-job.v1','id':JOB,
                                                            'runner_sha256':RUNNER,'argv':['SECRET_DO_NOT_PRINT']})
    assert cli.main(['logs','list','--limit','100'])==0
    out=capsys.readouterr().out
    assert 'launcher/transcript' in out and 'ordenator/tmux-job' in out
    assert str(t) in out and 'SECRET_DO_NOT_PRINT' not in out


def test_unique_relocated_log_requires_exact_run_header(tmp_path):
    target=tmp_path/'same.log';target.write_text('other output')
    original=tmp_path/'old'/'same.log'
    assert log_commands._accessible_log_path(original,[target],run_id=SESSION) is None
    target.write_text('--- devtool run start ---\nDevtool run id: '+SESSION+'\nDevtool status: running')
    assert log_commands._accessible_log_path(original,[target],run_id=SESSION)==target
    assert log_commands._accessible_log_path(original,[target],run_id=JOB) is None


def test_new_native_sibling_does_not_discover_symlinked_logs(tmp_path):
    root=state_home()/'devtool'/'launcher-native';root.mkdir(parents=True)
    foreign=tmp_path/'foreign';foreign.mkdir()
    (foreign/'secret.log').write_text('SECRET')
    (root/'logs').symlink_to(foreign,target_is_directory=True)
    rows,issues=snapshot()
    assert not rows and 'unsafe-native-log-directory' in issues
