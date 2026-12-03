"""Real process and catalog regressions for the native reliability work."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from devtool.core_runtime import private_run_root
from devtool.process_identity import observe_process, process_start_token
from devtool.run_recovery import plan, reconcile
from devtool.run_store import RunCatalog, RunQuery
from devtool.single_run import SingleRunLock


def test_mixed_catalog_timestamps_and_invalid_exact_lookup(tmp_path):
    c = RunCatalog.open(tmp_path / "catalog")
    for rid, stamp in [("old", 1700000000), ("new", "2026-11-29T21:00:00+00:00"), ("bad", "malformed")]:
        c.add_run({"run_id": rid, "created_at": stamp})
    c.save()
    c = RunCatalog.open(c.root, create=False)
    assert [r["run"]["run_id"] for r in c.query(RunQuery())] == ["new", "old", "bad"]
    assert [r["run"]["run_id"] for r in c.query(RunQuery(since=1700000001))] == ["new"]
    assert c.query(RunQuery(run_id="bad"))[0]["run"]["created_at"] == "malformed"


def test_catalog_independent_updates_merge_conflicting_updates_refuse(tmp_path):
    root = tmp_path / "catalog"
    first = RunCatalog.open(root)
    second = RunCatalog.open(root)
    first.add_run({"run_id": "a", "status": "running"})
    second.add_run({"run_id": "b", "status": "running"})
    first.save()
    second.save()
    assert set(RunCatalog.open(root).runs) == {"a", "b"}
    first, second = RunCatalog.open(root), RunCatalog.open(root)
    first.add_run({"run_id": "a", "status": "succeeded"})
    second.add_run({"run_id": "a", "status": "failed"})
    first.save()
    with pytest.raises(ValueError, match="Concurrent RUN catalog change"):
        second.save()
    assert RunCatalog.open(root).runs["a"]["status"] == "succeeded"


def test_catalog_recovery_compare_and_swap_refuses_changed_inventory(tmp_path):
    root = tmp_path / "catalog"
    a, b = RunCatalog.open(root), RunCatalog.open(root)
    b.add_run({"run_id": "other"})
    b.save()
    a.add_run({"run_id": "retired"})
    with pytest.raises(ValueError, match="changed since recovery observation"):
        a.save(require_unchanged=True)
    assert set(RunCatalog.open(root).runs) == {"other"}


def test_proc_identity_spaces_parentheses_and_restricted_proc(monkeypatch):
    from devtool import process_identity as p
    text = "123 (name with ) parens) S " + " ".join(str(i) for i in range(4, 23))
    monkeypatch.setattr(Path, "read_text", lambda *a, **kw: text)
    assert process_start_token(123) == "22"
    monkeypatch.setattr(os, "kill", lambda *a: None)
    assert observe_process(123, "22") == "alive"
    assert observe_process(123, "21") == "dead"
    def denied(*a, **kw):
        raise PermissionError("procfs restricted")
    monkeypatch.setattr(Path, "read_text", denied)
    assert observe_process(123, "22") == "unknown"
    monkeypatch.setattr(os, "kill", denied)
    assert observe_process(123, "22") == "unknown"


def _child(code, args, env):
    return subprocess.Popen([sys.executable, "-u", "-c", code, *args], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def test_real_kill_before_dispatch_native_recovery(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    root = tmp_path / "state"
    monkeypatch.setenv("DEVTOOL_XDG_DIR", str(root))
    rid = "a" * 32
    child = _child('''import argparse, sys, time
from devtool.cli import _register_cli_run_instance
_register_cli_run_instance(argparse.Namespace(repo=sys.argv[1], command="apply"), ["apply"], sys.argv[2])
print("registered", flush=True)
time.sleep(120)
''', [str(repo), rid], dict(os.environ))
    try:
        assert child.stdout is not None
        assert child.stdout.readline().strip() == "registered"
        assert plan(repo, rid)["classification"] == "owner_live"
        child.kill()
        child.wait(timeout=10)
        review = plan(repo, rid)
        assert review["classification"] == "undispatched_owner_gone"
        with pytest.raises(RuntimeError):
            reconcile(repo, rid, expected_plan_sha256="0" * 64)
        done = reconcile(repo, rid, expected_plan_sha256=review["plan_sha256"])
        assert done["reconciled"] is True
        row = RunCatalog.open(private_run_root(repo), create=False).runs[rid]
        assert row["status"] == "interrupted"
        assert "exit_code" not in row
        assert row["native_recovery"]["original_run"]["status"] == "running"
        assert reconcile(repo, rid, expected_plan_sha256=review["plan_sha256"])["already_reconciled"]
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=10)


def test_legacy_run_never_terminalized_from_age_or_attachment_names(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setenv("DEVTOOL_XDG_DIR", str(tmp_path / "state"))
    catalog = RunCatalog.open(private_run_root(repo))
    rid = "b" * 32
    catalog.add_run({"run_id": rid, "status": "running", "command_id": "apply", "created_at": "2026-11-24T20:56:17+00:00"})
    catalog.save()
    p = plan(repo, rid)
    assert p["retirement_eligible"] is False
    with pytest.raises(RuntimeError):
        reconcile(repo, rid, expected_plan_sha256=p["plan_sha256"])
    assert RunCatalog.open(catalog.root).runs[rid]["status"] == "running"


@pytest.mark.skipif(os.name != "posix", reason="POSIX process locking test")
def test_competing_processes_across_binding_roots_and_independent_worktree(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=t@example.invalid", "commit", "--allow-empty", "-qm", "base"], check=True)
    other = tmp_path / "other"
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "--detach", str(other)], check=True)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "default-state"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "default-data"))
    monkeypatch.setenv("DEVTOOL_XDG_DIR", str(tmp_path / "binding-b"))
    child = _child('''import sys,time
from pathlib import Path
from devtool.single_run import SingleRunLock
with SingleRunLock(Path(sys.argv[1]),run_id="first"):
 print("locked",flush=True)
 time.sleep(120)
''', [str(repo)], {**os.environ, "DEVTOOL_XDG_DIR": str(tmp_path / "binding-a")})
    try:
        assert child.stdout is not None
        assert child.stdout.readline().strip() == "locked"
        with pytest.raises(BlockingIOError):
            SingleRunLock(repo, run_id="second").acquire()
        with pytest.raises(BlockingIOError):
            SingleRunLock(other, run_id="first").acquire()
        with SingleRunLock(other, run_id="independent"):
            pass
        child.kill()
        child.wait(timeout=10)
        with SingleRunLock(repo, run_id="third"):
            pass
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=10)


def _git(repo,*args):
    return subprocess.check_output(['git','-C',str(repo),*args],text=True).strip()


def _committed_repo(tmp_path):
    repo=tmp_path/'repo';repo.mkdir()
    _git(repo,'init','-q');_git(repo,'config','user.name','Test')
    _git(repo,'config','user.email','test@example.invalid')
    (repo/'tracked.txt').write_text('before\n')
    _git(repo,'add','tracked.txt');_git(repo,'commit','-qm','base')
    return repo


def test_real_kill_transaction_bootstrap_retains_reservation(tmp_path,monkeypatch):
    import zipfile
    from devtool.transactions import rollback_transaction
    from devtool.reservations import active_reservations
    repo=_committed_repo(tmp_path)
    monkeypatch.setenv('DEVTOOL_XDG_DIR',str(tmp_path/'state'))
    artifact=tmp_path/'overlay.zip'
    with zipfile.ZipFile(artifact,'w') as z:z.writestr('tracked.txt','after\n')
    child=_child('''import sys,time
from pathlib import Path
from devtool import transactions as t
from devtool.single_run import SingleRunLock
def stop(*a,**kw):
 print('bootstrap',flush=True);time.sleep(120)
t.establish_git_transaction_recovery=stop
with SingleRunLock(Path(sys.argv[1]),run_id='boot'):
 t.create_apply_transaction(Path(sys.argv[1]),Path(sys.argv[2]),artifact_type='overlay',preview={'changes':[{'kind':'modify','path':'tracked.txt'}],'counts':{'modify':1}})
''',[str(repo),str(artifact)],dict(os.environ))
    try:
        assert child.stdout.readline().strip()=='bootstrap'
        child.kill();child.wait(timeout=10)
        reservations=active_reservations(repo)
        txs=[r for r in reservations if r.source=='transaction']
        assert len(txs)==1 and txs[0].status=='initializing' and not txs[0].paths_known
        with pytest.raises(BlockingIOError):SingleRunLock(repo,run_id='next').acquire()
        path=Path(txs[0].metadata_path);before=path.read_bytes()
        result=rollback_transaction(path)
        assert result.returncode!=0 and path.read_bytes()==before
        assert (repo/'tracked.txt').read_text()=='before\n'
    finally:
        if child.poll() is None:child.kill();child.wait(timeout=10)


def test_real_kill_after_native_commit_before_run_receipt(tmp_path,monkeypatch):
    import zipfile
    repo=_committed_repo(tmp_path)
    monkeypatch.setenv('DEVTOOL_XDG_DIR',str(tmp_path/'state'))
    artifact=tmp_path/'overlay.zip'
    with zipfile.ZipFile(artifact,'w') as z:z.writestr('tracked.txt','after\n')
    child=_child('''import sys,time
from devtool import cli
def stop(args,rid,**kw):
 print('TERMINAL_BOUNDARY '+rid,flush=True);time.sleep(120)
cli._finalize_cli_run_instance=stop
raise SystemExit(cli.main(['-r',sys.argv[1],'--host','--no-clipboard','apply','overlay',sys.argv[2],'--commit','batch test']))
''',[str(repo),str(artifact)],{**os.environ,'DEVTOOL_NO_AUTO_HUD':'1','DEVTOOL_TEXTUAL_APPLY_HOST':'0','DEVTOOL_EXECUTION_PRESENTATION':'plain'})
    try:
        import select,time
        deadline=time.monotonic()+60; chunks=[]; pending=b''; rid=None
        # Read directly from the descriptor: TextIOWrapper.readline can
        # prefetch the marker while select sees an empty kernel pipe.
        while time.monotonic()<deadline:
            if not select.select([child.stdout],[],[],1)[0]:continue
            chunk=os.read(child.stdout.fileno(),65536)
            if not chunk:break
            chunks.append(chunk);pending+=chunk
            while b'\n' in pending:
                line,pending=pending.split(b'\n',1)
                if line.startswith(b'TERMINAL_BOUNDARY '):
                    rid=line.split()[1].decode('ascii');break
            if rid:break
        assert rid, b''.join(chunks).decode('utf-8','replace')
        child.kill();child.wait(timeout=10)
        assert (repo/'tracked.txt').read_text()=='after\n'
        p=plan(repo,rid)
        assert p['native_effect'] and p['native_effect']['effect']=='committed',p
        before=_git(repo,'rev-parse','HEAD')
        reconcile(repo,rid,expected_plan_sha256=p['plan_sha256'])
        row=RunCatalog.open(private_run_root(repo),create=False).runs[rid]
        assert row['status']=='interrupted' and row['native_recovery']['native_effect']['commit']==before
        assert 'exit_code' not in row and _git(repo,'rev-parse','HEAD')==before
    finally:
        if child.poll() is None:child.kill();child.wait(timeout=10)


def test_reviewed_policy_revisions_keep_original_and_refuse_source_drift(tmp_path,monkeypatch):
    from devtool.recovery import engine as rr, credentials as cr, safety
    from devtool.recovery import external_dependencies as ext
    repo=_committed_repo(tmp_path)
    (repo/'notes.md').write_text('historical expression secrets.OLD_TOKEN\n')
    (repo/'ci.py').write_text('# optional expression secrets.OPTIONAL_TOKEN\n')
    (repo/'copy.py').write_text((repo/'notes.md').read_text())
    _git(repo,'add','.');_git(repo,'commit','-qm','review')
    ref=_git(repo,'symbolic-ref','HEAD');commit=_git(repo,'rev-parse','HEAD')
    refs={ref:commit}
    session=tmp_path/'session';primary=session/'primary';primary.mkdir(parents=True)
    _git(repo,'bundle','create',str(primary/'source.bundle'),'--all')
    rr.write_json(primary/'source-refs.json',refs)
    rr.write_json(primary/'dependency-audit.json',{'scan_gaps':[],'referenced_secret_names':['OLD_TOKEN','OPTIONAL_TOKEN']})
    rr.write_json(primary/'configuration.json',{'secrets':{},'environments':{}})
    state={'schema':1,'repo':'owner/project','stage':'done-with-action-required','topology':'standalone',
           'original_repo_id':123,'created_new_id':456,'session_id':'session'}
    original={'schema':1,'repository':state['repo'],'credentials':[]}
    rr.write_json(session/'credential-policy.json',original)
    state['credential_policy_sha256']=rr.sha256(session/'credential-policy.json')
    rr.save_state(session,state)
    monkeypatch.setattr(rr,'get_new_repo',lambda st:{'id':456})
    monkeypatch.setattr(rr,'live_refs',lambda r:refs.copy())
    monkeypatch.setattr(rr,'verify_pair',lambda *a:None)
    monkeypatch.setattr(rr,'require_independent_backup',lambda *a:None)
    monkeypatch.setattr(cr,'_admin_observation',lambda *a:{'repository_id':456,'admin':True})
    monkeypatch.setattr(ext,'observe',lambda *a,**kw:{'declared_repository_ids':{'owner/project':456}})
    ctx=cr.revision_context(session,state,scan=True);locations=ctx.pop('source_contexts')
    assert {c['path'] for c in locations['OLD_TOKEN']}=={'copy.py','notes.md'}
    # Exercise the actual installed native dispatcher, not the legacy shim.
    from argparse import Namespace
    from devtool.recovery import native_cli
    from contextlib import redirect_stdout
    from io import StringIO
    capture=StringIO()
    args=Namespace(recovery_command='credentials',session=session,review_plan=True,
                   policy=None,record=False,apply_app=False,apply_pat=False,
                   ack_app_repair=None,ack_pat_provision=None)
    original_bytes=(session/'credential-policy.json').read_bytes()
    with redirect_stdout(capture):
        assert native_cli.run_native(args)==0
    plan=json.loads(capture.getvalue())
    assert plan['binding']==ctx and plan['contexts']==locations
    assert plan['unclassified']==['OLD_TOKEN','OPTIONAL_TOKEN']
    assert plan['remote_mutation_authorized'] is False
    assert (session/'credential-policy.json').read_bytes()==original_bytes
    assert not (session/'credential-policy-revision.json').exists()
    rows=[{'name':n,'classification':'owner-reviewed-optional','contexts_sha256':cr._review_digest(c)} for n,c in sorted(locations.items())]
    review={'schema':2,'binding':ctx,'credentials':[],'reviewed_source_only':rows}
    with pytest.raises(rr.Refused,match='explicit'):cr.bind_policy_revision(session,state,review)
    wrong={**review,'reviewed_source_only':[dict(rows[0],classification='historical-only'),rows[1]]}
    with pytest.raises(rr.Refused,match='executable'):cr.bind_policy_revision(session,state,wrong,approved=True)
    cr.bind_policy_revision(session,state,review,approved=True)
    assert rr.read_json(session/'credential-policy.json')==original
    effective,excluded,_,_=cr._effective_post_restore_policy(session,state,original)
    assert effective==original and excluded==rows
    refs[ref]='f'*40
    with pytest.raises(rr.Refused):cr._effective_post_restore_policy(session,state,original)
