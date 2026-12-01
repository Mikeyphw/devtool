"""Real killed RUN and historyless rollback recovery regressions."""
from __future__ import annotations

import json
import os
from pathlib import Path
import select
import subprocess
import sys
import zipfile

import pytest

from devtool.artifacts import load_history
from devtool.core_runtime import private_run_root
from devtool.native_interruption import recover
from devtool.run_recovery import plan
from devtool.run_store import RunCatalog
from devtool.transactions import rollback_transaction, transaction_root

RID = 'a' * 32


def git(root, *args):
    return subprocess.check_output(['git', '-C', str(root), *args], text=True).strip()


@pytest.fixture
def interrupted(tmp_path, monkeypatch, request):
    repo = tmp_path/'repo'
    repo.mkdir()
    git(repo, 'init', '-q')
    git(repo, 'config', 'user.name', 'Test')
    git(repo, 'config', 'user.email', 'test@example.invalid')
    (repo/'tracked.txt').write_text('before\n')
    git(repo, 'add', '.')
    git(repo, 'commit', '-qm', 'base')
    head = git(repo, 'rev-parse', 'HEAD')
    monkeypatch.setenv('DEVTOOL_XDG_DIR', str(tmp_path/'state'))
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path/'xdg-state'))
    monkeypatch.setenv('XDG_DATA_HOME', str(tmp_path/'xdg-data'))
    monkeypatch.setenv('DEVTOOL_TRANSACTION_ISOLATION', 'worktree')
    overlay = tmp_path/'overlay.zip'
    with zipfile.ZipFile(overlay, 'w') as z:
        z.writestr('tracked.txt', 'after\n')
        z.writestr('added.txt', 'added\n')
    code = '''import argparse,os,sys,time,json,subprocess
from pathlib import Path
from devtool.cli import _register_cli_run_instance,_mark_cli_run_dispatched
from devtool.single_run import SingleRunLock
from devtool.transactions import create_apply_transaction,mark_transaction_validated,record_transaction_git_commit
from devtool.transaction_worktree import transaction_execution_root
repo=Path(sys.argv[1]); rid=sys.argv[3]
a=argparse.Namespace(repo=str(repo),command="apply")
_register_cli_run_instance(a,["apply"],rid); _mark_cli_run_dispatched(a,rid)
os.environ["DEVTOOL_RUN_ID"]=rid
with SingleRunLock(repo,run_id=rid):
 tx=create_apply_transaction(repo,Path(sys.argv[2]),artifact_type="overlay",preview={"changes":[{"kind":"modify","path":"tracked.txt"},{"kind":"add","path":"added.txt"}],"counts":{"modify":1,"add":1}})
 if sys.argv[4] == "publication":
  w=transaction_execution_root(tx)
  (w/"tracked.txt").write_text("after\\n"); (w/"added.txt").write_text("added\\n")
  subprocess.run(["git","-C",str(w),"add","."],check=True)
  subprocess.run(["git","-C",str(w),"commit","-qm","validated result"],check=True)
  result=subprocess.check_output(["git","-C",str(w),"rev-parse","HEAD"],text=True).strip()
  mark_transaction_validated(tx["path"],session_id="test-sealed",commit_pending=True)
  record_transaction_git_commit(tx["path"],result,commit_mode="new")
 else: result=""
 print(json.dumps({"id":tx["transaction_id"],"path":tx["path"],"commit":result}),flush=True)
 time.sleep(120)
'''
    child = subprocess.Popen([sys.executable, '-u', '-B', '-c', code, str(repo), str(overlay), RID, getattr(request, "param", "rollback")],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert select.select([child.stdout], [], [], 30)[0], 'transaction startup timed out'
        line = child.stdout.readline()
        assert line, child.stderr.read()
        tx = json.loads(line)
        yield repo, head, tx, child
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=10)
        child.stdout.close()
        child.stderr.close()


def test_auto_rollback_and_reconcile_exactly_once(interrupted):
    repo, head, tx, child = interrupted
    with pytest.raises(RuntimeError, match='owner'):
        recover(repo, approved=True)
    child.kill(); child.wait(timeout=10)
    assert recover(repo)['action'] == 'rollback'
    assert load_history(repo) == []
    result = recover(repo, approved=True)
    assert result['ready'] and result['mutation_performed'] and not result['replay_authorized']
    assert [x['action'] for x in result['actions']] == ['rollback', 'reconcile']
    assert result['actions'][1]['effect']['effect'] == 'verified-rollback'
    assert result['actions'][1]['effect']['history_id'] is None
    assert git(repo, 'rev-parse', 'HEAD') == head
    assert git(repo, 'status', '--porcelain') == ''
    assert load_history(repo) == []
    row = RunCatalog.open(private_run_root(repo), create=False).runs[RID]
    assert row['status'] == 'interrupted' and 'exit_code' not in row
    assert row['native_recovery']['original_run']['status'] == 'running'
    assert recover(repo, approved=True)['actions'] == []
    assert (transaction_root(repo)/'history'/(tx['id']+'.json')).is_file()


def test_manual_rollback_adopt_without_second_rollback(interrupted):
    repo, _, tx, child = interrupted
    child.kill(); child.wait(timeout=10)
    assert rollback_transaction(Path(tx['path'])).returncode == 0
    p = plan(repo, RID)
    assert p['retirement_eligible'] and p['native_effect']['effect'] == 'verified-rollback'
    result = recover(repo, approved=True)
    assert [x['action'] for x in result['actions']] == ['reconcile']


@pytest.mark.parametrize('change', ['receipt', 'foreign', 'file', 'index', 'missing-checkpoint', 'added'])
def test_rollback_proof_refuses_changed_evidence(interrupted, change):
    repo, _, tx, child = interrupted
    child.kill(); child.wait(timeout=10)
    assert rollback_transaction(Path(tx['path'])).returncode == 0
    summary = transaction_root(repo)/'history'/(tx['id']+'.json')
    data = json.loads(summary.read_text())
    if change == 'receipt':
        data['rollback_receipt']['verified'] = False
    elif change == 'foreign':
        data['origin_run_id'] = 'b'*32
    elif change == 'file':
        (repo/'tracked.txt').write_text('owner edit')
    elif change == 'index':
        (repo/'tracked.txt').write_text('owner edit'); git(repo, 'add', 'tracked.txt')
        (repo/'tracked.txt').write_text('before\n')
    elif change == 'missing-checkpoint':
        data['affected_paths'][0]['verified'] = False
    elif change == 'added':
        (repo/'added.txt').write_text('unexpected')
    summary.write_text(json.dumps(data))
    assert not plan(repo, RID)['retirement_eligible']
    with pytest.raises(RuntimeError, match='unproven'):
        recover(repo, approved=True)
    assert RunCatalog.open(private_run_root(repo),create=False).runs[RID]['status'] == 'running'


@pytest.mark.parametrize('interrupted', ['publication'], indirect=True)
def test_auto_resume_sealed_commit_no_history_invented(interrupted):
    repo, head, tx, child = interrupted
    child.kill(); child.wait(timeout=10)
    assert git(repo, 'rev-parse', 'HEAD') == head
    assert recover(repo)['action'] == 'resume-publication'
    with pytest.raises(RuntimeError, match='outside reviewed postimage'):
        recover(repo, approved=True, result_tree='f'*40)
    assert git(repo, 'rev-parse', 'HEAD') == head
    out = recover(repo, approved=True, result_tree=git(repo, 'rev-parse', tx['commit']+'^{tree}'))
    assert [x['action'] for x in out['actions']] == ['resume-publication', 'reconcile']
    assert out['ready'] and out['actions'][1]['effect']['commit'] == tx['commit']
    assert out['actions'][1]['effect']['validation_status'] is None
    assert load_history(repo) == []
    assert git(repo, 'rev-parse', 'HEAD') == tx['commit']
    assert recover(repo, approved=True)['actions'] == []


def test_unreadable_history_does_not_become_absence(interrupted):
    from devtool.artifacts import operation_history_entries_dir
    repo, _, tx, child = interrupted
    child.kill(); child.wait(timeout=10)
    assert rollback_transaction(Path(tx['path'])).returncode == 0
    path=operation_history_entries_dir(repo)/'broken.json'
    path.parent.mkdir(parents=True,exist_ok=True);path.write_text('{broken')
    assert not plan(repo,RID)['retirement_eligible']


def test_manifest_scope_binds_semantics_not_transport():
    from devtool.native_interruption import manifest_scope
    source={'repository':{'remote':'https://github.com/Mikeyphw/devtool.git','branch':'feature/test'},'base_commit':'a'*40}
    other={**source,'repository':{**source['repository'],'remote':'git@github.com:Mikeyphw/devtool.git'}}
    assert manifest_scope(source)==manifest_scope(other)
    other['base_commit']='b'*40
    assert manifest_scope(source)!=manifest_scope(other)


def test_markerless_killed_transaction_recovered_without_replay(interrupted):
    repo,head,tx,child=interrupted
    child.kill();child.wait(timeout=10)
    root=transaction_root(repo)
    (root/'active.json').unlink()
    (root/'active'/(tx['id']+'.json')).unlink()
    assert recover(repo)['action']=='rollback'
    result=recover(repo,approved=True)
    assert [x['action'] for x in result['actions']]==['rollback','reconcile']
    assert git(repo,'rev-parse','HEAD')==head
    assert recover(repo,approved=True)['actions']==[]
