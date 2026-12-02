"""Real interrupted pre-transaction apply with retained cleanup evidence."""
from __future__ import annotations

import json
import os
from pathlib import Path
import select
import subprocess
import sys
from zipfile import ZipFile

import pytest

from devtool.core_runtime import private_run_root
from devtool.delivery_adoption import scaffold_overlay
from devtool.native_interruption import manifest_scope, recover
from devtool.run_recovery import _digest, plan, reconcile
from devtool.run_store import RunCatalog, RunRelation
from devtool.transactions import transaction_root

RID = 'a' * 32


def git(repo, *args):
    return subprocess.check_output(['git', '-C', str(repo), *args], text=True).strip()


@pytest.fixture
def interrupted(tmp_path, monkeypatch, request):
    variant = getattr(request, "param", "applied")
    repo = tmp_path/'repo'; repo.mkdir()
    git(repo, 'init', '-b', 'feature/test')
    git(repo, 'config', 'user.name', 'Test')
    git(repo, 'config', 'user.email', 'test@example.invalid')
    git(repo, 'remote', 'add', 'origin', 'https://github.com/example/consumer.git')
    (repo/'source.txt').write_text('before\n')
    git(repo, 'add', '.'); git(repo, 'commit', '-qm', 'base')
    head = git(repo, 'rev-parse', 'HEAD')
    tree = git(repo, 'rev-parse', 'HEAD^{tree}')
    monkeypatch.setenv('DEVTOOL_XDG_DIR', str(tmp_path/'state'))
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path/'xdg-state'))
    monkeypatch.setenv('XDG_DATA_HOME', str(tmp_path/'xdg-data'))
    store = tmp_path/'xdg-state/devtool/launchers'; store.mkdir(parents=True, mode=0o700)
    archive = store/('fixture-hf01-'+head[:12]+'-12345678.zip')
    payload = tmp_path/'payload'; payload.mkdir(); (payload/'source.txt').write_text('after\n')
    spec = tmp_path/'plan.json'; spec.write_text(json.dumps({'schema_version':1,'changes':[{'path':'source.txt','action':'modify'}]}))
    scaffold_overlay(repo,payload,spec,archive,expected_head=head)
    with ZipFile(archive) as z:
        scope = manifest_scope(json.loads(z.read('.devtool-artifact.json')))
    child_code = '''import argparse,os,sys,time,json
from pathlib import Path
from devtool.cli import _register_cli_run_instance,_mark_cli_run_dispatched
from devtool.cleanup_lifecycle import (GeneratedOutputDescriptor,CleanupScope,build_cleanup_ownership_view,compile_cleanup_plan,apply_cleanup_plan,persist_cleanup_receipt)
repo,archive,root=map(Path,sys.argv[1:4]); rid=sys.argv[4]; variant=sys.argv[5]
a=argparse.Namespace(repo=str(repo),command='apply')
argv=['--host','--repo',str(repo),'--no-clipboard','apply','overlay',str(archive),'--yes','--commit','fix: fixture','--commit-mode','new','--static-validate','--keep-artifact']
_register_cli_run_instance(a,argv,rid); _mark_cli_run_dispatched(a,rid)
os.environ['DEVTOOL_RUN_ID']=rid
for i in range(2):
 descriptors=[]
 for j in range(6 if variant != "applied" else i+1):
  path=root/f'cleanup-{i}-{j}';path.mkdir();(path/'cache').write_text('cached')
  keep=i==1 and (variant=='protected' or (variant=='mixed' and j%2==0))
  descriptors.append(GeneratedOutputDescriptor.create(path,owner='fixture',provider='python',category='cache',producer_id=f'fixture:{i}:{j}',lifecycle='disposable',rebuild_cost='low',scope=CleanupScope.USER_GLOBAL,published=keep))
 view=build_cleanup_ownership_view(repo,descriptors,policy_generation='fixture')
 plan=compile_cleanup_plan(view,scope=CleanupScope.USER_GLOBAL,include_user_global=True)
 receipt=apply_cleanup_plan(plan,ownership=view,confirm=True)
 assert receipt.status==('partial' if i==1 and variant!='applied' else 'applied'),receipt
 assert all((x.status=='applied' and x.postcondition=='absent' and not Path(x.path).exists()) or (x.status=='protected' and x.postcondition=='' and Path(x.path).exists()) for x in receipt.results),receipt
 persist_cleanup_receipt(repo,receipt,run_id=rid)
print('ready',flush=True);time.sleep(120)
'''
    child = subprocess.Popen([sys.executable,'-u','-B','-c',child_code,str(repo),str(archive),str(tmp_path),RID,variant],stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
    try:
        assert select.select([child.stdout],[],[],30)[0]
        assert child.stdout.readline().strip()=='ready',child.stderr.read()
        catalog=RunCatalog.open(private_run_root(repo),create=False); row=catalog.runs[RID]
        pins=[]
        for a in catalog.attachments.values():
            doc=json.loads(Path(a.path).read_bytes())
            pins.append({'attachment_id':a.attachment_id,'sha256':a.sha256,'receipt_id':doc['receipt_id'],'result_count':len(doc['results'])})
        proof={'schema':'devtool.preallocation-binding.v1','run_id':RID,'operation_id':row['operation_id'],'record_sha256':_digest(row),'repository':'example/consumer','branch':'feature/test','source_sha':head,'source_tree':tree,'launcher_name':'fixture-hf01','manifest_scope':scope,'commit_message':'fix: fixture','validation_mode':'static','cleanup':pins}
        yield repo,archive,proof,child
    finally:
        if child.poll() is None: child.kill()
        child.wait(timeout=10); child.stdout.close(); child.stderr.close()


def stop(child):
    child.kill(); child.wait(timeout=10)


def test_verified_killed_preallocation_run(interrupted):
    repo,archive,proof,child=interrupted
    with pytest.raises(RuntimeError,match='owner'): recover(repo,approved=True,preallocation=proof)
    stop(child)
    assert not plan(repo,RID)['retirement_eligible']
    before=RunCatalog.open(private_run_root(repo),create=False)
    attachments={a.attachment_id:(a,Path(a.path).read_bytes()) for a in before.attachments.values()}
    assert len(attachments)==2
    assert recover(repo,preallocation=proof)['mutation_performed'] is False
    review=plan(repo,RID,preallocation=proof)
    assert review['retirement_eligible'],review
    assert review['classification']=='verified_preallocation_interruption'
    assert review['native_effect'] is None
    result=recover(repo,approved=True,preallocation=proof)
    assert result['ready'] and not result['replay_authorized']
    assert result['actions'][0]['preallocation_proof']['cleanup_receipts']
    assert result['actions'][0]['effect'] is None
    after=RunCatalog.open(private_run_root(repo),create=False)
    row=after.runs[RID]
    assert row['status']=='interrupted' and 'exit_code' not in row
    assert row['dispatch_state']=='reconciled-preallocation'
    assert row['native_recovery']['original_run']==before.runs[RID]
    assert row['native_recovery']['native_effect'] is None
    assert row['native_recovery']['exit_code_known'] is False
    assert {a.attachment_id:(a,Path(a.path).read_bytes()) for a in after.attachments.values()}==attachments
    assert git(repo,'rev-parse','HEAD')==proof['source_sha'] and not git(repo,'status','--porcelain')
    assert not transaction_root(repo).exists()
    assert recover(repo,approved=True,preallocation=proof)['actions']==[]
    assert reconcile(repo,RID,expected_plan_sha256=review['plan_sha256'],preallocation=proof)['already_reconciled']


@pytest.mark.parametrize('mutation', ['missing-scaffold','manifest','operation','receipt','dirty','relation','history','changed-row'])
def test_contradictory_evidence_refuses(interrupted,mutation):
    repo,archive,proof,child=interrupted; stop(child)
    catalog=RunCatalog.open(private_run_root(repo),create=False)
    if mutation=='missing-scaffold': archive.rename(archive.with_suffix('.moved'))
    elif mutation=='manifest': proof['manifest_scope']='f'*64
    elif mutation=='operation': proof['operation_id']='f'*32
    elif mutation=='receipt':
        a=next(iter(catalog.attachments.values()));Path(a.path).write_text('{}')
    elif mutation=='dirty': (repo/'source.txt').write_text('dirty\n')
    elif mutation=='relation':
        catalog.add_run({'run_id':'b'*32,'status':'succeeded'});catalog.add_relation(RunRelation('',RID,'b'*32));catalog.save()
    elif mutation=='history':
        h=transaction_root(repo)/'history';h.mkdir(parents=True);(h/'20261130T000000Z-aaaaaaaaaaaa.json').write_text(json.dumps({'origin_run_id':RID}))
    elif mutation=='changed-row':
        row=dict(catalog.runs[RID]);row['extra']='changed';catalog.add_run(row);catalog.save()
    with pytest.raises(RuntimeError): recover(repo,approved=True,preallocation=proof)
    assert RunCatalog.open(private_run_root(repo),create=False).runs[RID]['status']=='running'
    assert git(repo,'rev-parse','HEAD')==proof['source_sha']


@pytest.mark.parametrize('interrupted', ['protected', 'mixed'], indirect=True)
def test_native_partial_cleanup_retirement_preserves_protected_resources(interrupted):
    repo, archive, proof, child = interrupted
    stop(child)
    before = RunCatalog.open(private_run_root(repo), create=False)
    receipts = {a.attachment_id: Path(a.path).read_bytes() for a in before.attachments.values()}
    partial = next(json.loads(raw) for raw in receipts.values() if json.loads(raw)['status'] == 'partial')
    protected = [Path(row['path']) for row in partial['results'] if row['status'] == 'protected']
    assert protected and all((path/'cache').read_bytes() == b'cached' for path in protected)
    assert not plan(repo, RID)['retirement_eligible']
    reviewed = plan(repo, RID, preallocation=proof)
    assert reviewed['retirement_eligible'], reviewed
    preview = recover(repo, preallocation=proof)
    assert not preview['mutation_performed']
    result = recover(repo, approved=True, preallocation=proof)
    assert result['ready'] and not result['replay_authorized']
    after = RunCatalog.open(private_run_root(repo), create=False)
    assert after.runs[RID]['native_recovery']['original_run'] == before.runs[RID]
    assert after.runs[RID]['status'] == 'interrupted' and 'exit_code' not in after.runs[RID]
    assert {a.attachment_id: Path(a.path).read_bytes() for a in after.attachments.values()} == receipts
    assert all((path/'cache').read_bytes() == b'cached' for path in protected)
    assert git(repo, 'rev-parse', 'HEAD') == proof['source_sha']
    assert recover(repo, approved=True, preallocation=proof)['actions'] == []


@pytest.mark.parametrize('interrupted', ['mixed'], indirect=True)
def test_partial_receipt_semantic_negative_controls(interrupted):
    from copy import deepcopy
    from devtool.cleanup_lifecycle import _digest as cleanup_digest
    from devtool.preallocation_recovery import _verified_partial_cleanup
    repo, archive, proof, child = interrupted
    stop(child)
    catalog = RunCatalog.open(private_run_root(repo), create=False)
    doc = next(d for a in catalog.attachments.values() if (d := json.loads(Path(a.path).read_bytes()))['status'] == 'partial')
    assert _verified_partial_cleanup(repo, doc, doc['results'])
    def check(mutate):
        d = deepcopy(doc)
        kept = next(r for r in d['results'] if r['status'] == 'protected')
        mutate(d, kept)
        d['receipt_id'] = 'cleanup-receipt:' + cleanup_digest({k: d[k] for k in ('plan_id','status','results','reclaimed_bytes')})[:32]
        assert not _verified_partial_cleanup(repo, d, d['results'])
    for status in ('failed', 'partial', 'planned', 'unknown'):
        check(lambda d, r: r.update(status=status))
    check(lambda d,r: r.update(reclaimed_bytes=1))
    check(lambda d,r: r.update(reclaimed_bytes=False))
    check(lambda d,r: r.update(postcondition='absent'))
    check(lambda d,r: r.update(reason=''))
    check(lambda d,r: r.update(action_id='opaque-provider'))
    check(lambda d,r: d.update(repository_id='foreign'))
    check(lambda d,r: d.update(reclaimed_bytes=d['reclaimed_bytes']+1))
    check(lambda d,r: d['tombstones'].clear())
    check(lambda d,r: d['tombstones'].append(dict(d['tombstones'][0],candidate_id=r['action_id'],resource_id=r['resource_id'],path=r['path'])))
    check(lambda d,r: d['results'].append(dict(r)))
    check(lambda d,r: d.update(status='applied'))
    altered = deepcopy(doc); altered['receipt_id'] = 'cleanup-receipt:' + '0'*32
    assert not _verified_partial_cleanup(repo, altered, altered['results'])
