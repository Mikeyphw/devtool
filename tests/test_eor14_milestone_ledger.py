from __future__ import annotations

import copy
import json
from pathlib import Path
import subprocess

import pytest

from devtool import milestone_ledger as m


def git(root, *args):
    return subprocess.check_output(['git', '-C', str(root), *args], stderr=subprocess.DEVNULL).decode().strip()


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, 'init', '-q')
    git(tmp_path, 'config', 'user.email', 'fixture@example.invalid')
    git(tmp_path, 'config', 'user.name', 'Fixture')
    (tmp_path/'docs').mkdir()
    (tmp_path/'tests').mkdir()
    (tmp_path/m.IMPROVEMENTS).write_text('Historical evidence\n')
    (tmp_path/'tests/test_a.py').write_text('def test_a(): assert True\n')
    git(tmp_path, 'add', '.')
    git(tmp_path, 'commit', '-qm', 'initial')
    return tmp_path


def row(repo, name='EOR14', next_id='EOR15'):
    return {'milestone':name, 'base':git(repo, 'rev-parse', 'HEAD'), 'scope':'Source inventory only',
            'issues':[{'id':'DT-01','state':'OPEN','reason':'Native acceptance pending','next':'Observe exact result'}],
            'no_new_defects':True, 'regression':[{'path':'tests/test_a.py', 'sha256':m.digest((repo/'tests/test_a.py').read_bytes()),'scope':'Source test, not acceptance'}],
            'roadmap':[{'id':x, 'name':x+' name', 'implementation':'SOURCE_COMPLETE' if x==name else 'PLANNED','acceptance':'PENDING','dependency':'Independent gates'} for x in ('EOR14','EOR15')],
            'next':next_id, 'improvements':{'state':'DEFERRED','reason':'Explicit follow-up'}}


def write(repo, records):
    (repo/m.LEDGER).write_text(json.dumps({'schema':m.SCHEMA,'records':records}))


def enroll(repo):
    first=row(repo)
    write(repo,[first]); git(repo,'add',m.LEDGER); git(repo,'commit','-qm','enroll')
    return first


def test_unenrolled(repo):
    assert m.check(repo) is None


def test_first_enrollment_read_only(repo):
    write(repo,[row(repo)])
    before=git(repo,'status','--porcelain')
    observed=m.check(repo,commit_paths=[m.LEDGER])
    assert observed['source_complete']==1 and observed['total']==2
    assert observed['acceptance_verified'] is False
    assert observed['new_milestones']==['EOR14']
    assert git(repo,'status','--porcelain')==before


def test_append(repo):
    first=enroll(repo); second=row(repo,'EOR15',None)
    write(repo,[first,second]); assert m.check(repo)['new_milestones']==['EOR15']


@pytest.mark.parametrize('fault', ['removed','unchanged','rewrite','missing_issue','missing_roadmap','renamed_roadmap','wrong_base','duplicate','evidence_drift','acceptance','excluded','missing_scope','missing_disposition','duplicate_key'])
def test_refuses(repo,fault):
    first=enroll(repo); second=row(repo,'EOR15',None)
    rows=[copy.deepcopy(first),second]
    if fault=='removed':
        (repo/m.LEDGER).unlink()
    elif fault=='unchanged':
        pass
    else:
        if fault=='rewrite': rows[0]['scope']='Rewritten'
        if fault=='missing_issue': second['issues']=[]
        if fault=='missing_roadmap': second['roadmap'].pop(0)
        if fault=='renamed_roadmap': second['roadmap'][0]['name']='Renamed'
        if fault=='wrong_base': second['base']='0'*40
        if fault=='duplicate': second['milestone']='EOR14'
        if fault=='evidence_drift': second['regression'][0]['sha256']='0'*64
        if fault=='acceptance': second['roadmap'][0]['acceptance']='ACCEPTED'
        if fault=='missing_scope': second['scope']=''
        if fault=='missing_disposition': second['improvements']['state']=''
        write(repo,rows)
        if fault=='duplicate_key':
            path=repo/m.LEDGER; path.write_text(path.read_text().replace('"schema":','"schema":"bad","schema":',1))
    with pytest.raises(m.LedgerError):
        m.check(repo,commit_paths=['tests/test_a.py'] if fault=='excluded' else None)


def test_improvements_append(repo):
    first=row(repo); first['improvements']['state']='UPDATED'; write(repo,[first])
    with pytest.raises(m.LedgerError): m.check(repo)
    with (repo/m.IMPROVEMENTS).open('a') as stream: stream.write('New disposition\n')
    assert m.check(repo,commit_paths=[m.LEDGER,m.IMPROVEMENTS])['record_count']==1
    with pytest.raises(m.LedgerError): m.check(repo,commit_paths=[m.LEDGER])


def test_no_uncommitted_evidence(repo):
    (repo/'tests/test_a.py').write_text('new source')
    write(repo,[row(repo)])
    with pytest.raises(m.LedgerError): m.check(repo,commit_paths=[m.LEDGER])


def test_symlink_and_fifo(repo):
    (repo/m.LEDGER).symlink_to(repo/m.IMPROVEMENTS)
    with pytest.raises(OSError): m.check(repo)
    (repo/m.LEDGER).unlink()
    import os
    os.mkfifo(repo/m.LEDGER)
    with pytest.raises(m.LedgerError): m.check(repo)


def test_cli_current_committed_candidate(repo, capsys):
    base=git(repo,'rev-parse','HEAD'); write(repo,[row(repo)])
    git(repo,'add',m.LEDGER); git(repo,'commit','-qm','milestone')
    assert m.main(['--repo',str(repo),'--base',base])==0
    result=json.loads(capsys.readouterr().out)
    assert result['head']==git(repo,'rev-parse','HEAD') and result['acceptance_verified'] is False
    assert m.main(['--repo',str(repo),'--base',result['head']])==2


def test_native_commit_gate_uses_execution_root_and_blocks_before_commit():
    # Existing integration tests exercise _maybe_commit_after_apply in the
    # transaction worktree. Pin the gate ordering as an additional guard.
    import inspect
    from devtool.cli import _maybe_commit_after_apply
    src=inspect.getsource(inspect.unwrap(_maybe_commit_after_apply))
    assert src.index('check_milestone_ledger(commit_repo_root') < src.index('commit_results, commit_raw = _git_commit_policy_with_optional_log')
    assert src.index('phase="before_commit"') < src.index('check_milestone_ledger(commit_repo_root')


def native_args(repo, changes):
    from types import SimpleNamespace
    return SimpleNamespace(
        command='apply-overlay', commit='milestone commit', commit_mode='new',
        fixup_target='', allow_merge_amend=False, allow_published_rewrite=False,
        reset_author=False, signing='off', verbose=False, dry_run=False,
        validate=False, validate_only=False, target='', solution='', artifact='',
        ignore_checksum=False, _devtool_overlay_already_applied=False,
        _devtool_artifact_preview={'changes':[{'kind':'modify','path':p} for p in changes]},
        _devtool_artifact_manifest={'target':'devtool'}, _devtool_transaction_repo_root=str(repo),
        _devtool_run_id='fixture-run',
    )


def native_commit(repo, changes):
    from devtool.cli import _maybe_commit_after_apply
    from devtool.config import ProjectConfig
    from devtool.models import OperationResult
    return _maybe_commit_after_apply(ProjectConfig(repo_root=repo, kind='unknown'),
        native_args(repo, changes), [OperationResult('apply-overlay', [], 0, 0.0, 'ok', [])], '')[0]


def test_real_native_commit_and_retained_observation(repo):
    write(repo,[row(repo)])
    start=git(repo,'rev-parse','HEAD')
    results=native_commit(repo,[m.LEDGER])
    assert all(r.returncode==0 for r in results), [(r.name,r.output) for r in results]
    assert git(repo,'rev-parse','HEAD')!=start
    receipt=next(r.metadata['milestone_ledger'] for r in results if r.name=='milestone-ledger-commit')
    assert receipt['committed_inventory'] is True and receipt['acceptance_verified'] is False
    assert receipt['head']==git(repo,'rev-parse','HEAD')


def test_real_native_commit_refuses_missing_record(repo):
    enroll(repo); start=git(repo,'rev-parse','HEAD')
    (repo/'tests/test_a.py').write_text('def test_b(): assert True\n')
    results=native_commit(repo,['tests/test_a.py'])
    assert any(r.name=='milestone-ledger' and r.returncode==2 for r in results)
    assert not any(r.name=='git-commit' for r in results)
    assert git(repo,'rev-parse','HEAD')==start


def test_committed_audit_ignores_dirty_worktree(repo):
    base=git(repo,'rev-parse','HEAD'); write(repo,[row(repo)])
    git(repo,'add',m.LEDGER); git(repo,'commit','-qm','milestone')
    (repo/m.LEDGER).write_text('not json')
    assert m.check(repo,base=base,committed=True)['committed_inventory'] is True
    with pytest.raises(m.LedgerError): m.check(repo,base=base)


def test_package_preflight_uses_reviewed_bytes_not_ambient_tree(repo):
    from devtool.launcher_v4_package import PackageError
    start=git(repo,'rev-parse','HEAD')
    write(repo,[row(repo)])
    payload={m.LEDGER:(repo/m.LEDGER).read_bytes()}
    (repo/m.LEDGER).write_text('ambient invalid')
    manifest={'source':{'source_sha':start},'inventory':[]}
    assert m.review_package(repo,manifest,payload)['proposed_payload'] is True
    with pytest.raises(PackageError):
        m.review_package(repo,manifest,{m.LEDGER:b'bad'})
    assert (repo/m.LEDGER).read_text()=='ambient invalid'


def test_package_preflight_refuses_deleting_enrollment(repo):
    from devtool.launcher_v4_package import PackageError
    enroll(repo)
    manifest={'source':{'source_sha':git(repo,'rev-parse','HEAD')},'inventory':[{'action':'delete','path':m.LEDGER}]}
    with pytest.raises(PackageError):
        m.review_package(repo,manifest,{})


def test_commit_postimage_detects_filter_drift(repo, monkeypatch):
    # The native commit must retain the real git outcome, but not report the
    # ledger as qualified if the committed bytes differ from reviewed bytes.
    from devtool import cli
    write(repo,[row(repo)])
    original=cli._git_commit_policy_with_optional_log
    def drift(*args, **kwargs):
        data=json.loads((repo/m.LEDGER).read_text())
        data['records'][0]['scope']='Different but structurally valid scope'
        (repo/m.LEDGER).write_text(json.dumps(data))
        return original(*args, **kwargs)
    monkeypatch.setattr(cli,'_git_commit_policy_with_optional_log',drift)
    results=native_commit(repo,[m.LEDGER])
    assert any(r.name=='git-commit' and r.returncode==0 for r in results)
    assert any(r.name=='milestone-ledger-commit' and r.returncode==2 for r in results)
