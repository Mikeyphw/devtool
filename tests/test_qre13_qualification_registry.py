"""Native receipt indexing with genuine source/CI fixture verifiers and SQLite."""
from copy import deepcopy
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
import json
import sqlite3
import subprocess
import sys

import pytest

from devtool import qualification_registry as r
from devtool import qualification_composition as c
from test_qre12_qualification_composition import composed, SID  # noqa: F401
from test_qre07_release_reuse import scenario, RUN, AID  # noqa: F401


@pytest.fixture
def registry(tmp_path):
    p=tmp_path/'private-registry';p.mkdir(mode=0o700)
    return r.Registry(p)


def record_composition(registry, f):
    return registry.record('composition',f.root,f.api,{'id':SID,'selection':f.selection},ci_root=f.ci_root)


def test_real_composition_registry_and_revocation(registry,composed):
    f=composed; first=record_composition(registry,f)
    assert first['inserted'] and not first['qualification_conferred']
    second=record_composition(registry,f); assert first['id']==second['id'] and not second['inserted']
    result=registry.search(99,{'source_sha':f.target}); row=result['records'][0]
    assert row['id']==first['id'] and row['status']=='REVERIFY_REQUIRED'
    assert row['observation']['native_receipt']['composition_qualified']
    assert row['observation']['native_receipt_sha256']==r.digest(r.canonical(row['observation']['native_receipt']))
    assert len(row['observation']['artifact_observations'])==28
    assert registry.search(99,{'workflow_conclusion':'failure'})['records']
    assert not registry.search(100)['records']
    archive=row['observation']['artifact_observations'][0]['archive_sha256']
    assert registry.revoke(99,'archive_sha256',archive,'EVIDENCE_REVOKED')['inserted']
    assert not registry.revoke(99,'archive_sha256',archive,'EVIDENCE_REVOKED')['inserted']
    assert registry.search(99)['records'][0]['status']=='REVOKED'
    assert not record_composition(registry,f)['qualification_conferred']
    assert registry.search(99)['records'][0]['status']=='REVOKED'


def test_native_ci24_registry(registry,composed):
    f=composed
    result=registry.record('ci24',f.ci_root,f.api,{'run_id':77,'run_attempt':2})
    row=registry.search(99,{'run_id':'77','run_attempt':'2'})['records'][0]
    assert row['id']==result['id'] and row['observation']['native_receipt']['canonical_receipt']['verification']['complete']
    assert len(row['observation']['artifact_observations'])==25
    with pytest.raises(r.RegistryError):
        registry.record('ci24',f.ci_root,f.api,{'run_id':77,'run_attempt':1})


def test_native_release_registry(registry,scenario):
    f=scenario();prep=f.prepare();f.signed_archive(prep)
    result=registry.record('release',f.root,f.api,{'policy':str(f.policy_file),'run_id':RUN,'run_attempt':1,'artifact_id':AID})
    row=registry.search(99,{'artifact_id':str(AID)})['records'][0]
    assert row['id']==result['id'] and row['observation']['native_receipt']['qualified_release']
    assert row['observation']['native_receipt']['published'] is False
    assert row['status']=='REVERIFY_REQUIRED'


def test_missing_gate_remains_unqualified(registry,composed):
    f=composed; del f.selection['gates']['unit']
    result=record_composition(registry,f)
    assert result['native_decision']=='FRESH_VALIDATION_REQUIRED'
    row=registry.search(99,{'fresh_required':'unit'})['records'][0]
    assert not row['observation']['native_receipt']['composition_qualified']


def test_live_artifact_drift_refuses_publication(registry,composed,monkeypatch):
    f=composed; real=c.compose
    def drift(*a,**k):
        value=real(*a,**k)
        f.ci_catalog[0]['digest']='sha256:'+'f'*64
        return value
    monkeypatch.setattr(c,'compose',drift)
    with pytest.raises(r.RegistryError):record_composition(registry,f)
    assert not registry.search(99)['records']


def fixture_value(repo=99, marker='a', expires=None):
    # Storage-only fault tests use a separately stubbed observation boundary.
    native={'schema':'test-native','source_sha':'a'*40,'source_tree':'b'*40,
            'run_id':8,'run_attempt':1,'original':{'run_id':7,'shard':2,'sha256':marker*64}}
    return {'schema':r.SCHEMA,'kind':'composition','repository':'owner/repo','repository_id':repo,
            'source_sha':'a'*40,'source_tree':'b'*40,'native_decision':'NATIVE_QUALIFIED',
            'selector':{'id':'a'*32},'native_receipt':native,'native_receipt_sha256':r.digest(r.canonical(native)),
            'artifact_observations':[{'artifact_id':1,'archive_sha256':marker*64,'expires_at':expires,
                                      'availability':'OBSERVED_AVAILABLE'}],'qualification_conferred':False}


def stub(monkeypatch, value):
    monkeypatch.setattr(r,'observe',lambda *a,**k: deepcopy(value))


def test_concurrent_idempotence(registry,tmp_path,monkeypatch):
    stub(monkeypatch,fixture_value()); root=tmp_path/'checkout';root.mkdir()
    def write(_):return registry.record('composition',root,None,{})
    with ThreadPoolExecutor(max_workers=8) as pool: results=list(pool.map(write,range(20)))
    assert sum(x['inserted'] for x in results)==1
    assert len({x['id'] for x in results})==1
    assert len(registry.search(99)['records'])==1


def test_atomic_failure_and_interrupted_transaction(registry,tmp_path,monkeypatch):
    stub(monkeypatch,fixture_value()); root=tmp_path/'checkout';root.mkdir()
    def fault(_):raise RuntimeError('injected index failure')
    real=r.facets;monkeypatch.setattr(r,'facets',fault)
    with pytest.raises(RuntimeError):registry.record('composition',root,None,{})
    monkeypatch.setattr(r,'facets',real)
    assert not registry.search(99)['records']
    # Abrupt real process exit with an uncommitted SQLite write. No replay.
    proc=subprocess.run([sys.executable,'-c',"import sqlite3,os,sys; d=sqlite3.connect(sys.argv[1]); d.execute('BEGIN IMMEDIATE'); d.execute('INSERT INTO observations VALUES (?,?,?)',('bad',b'bad','bad')); os._exit(31)",str(registry.path)])
    assert proc.returncode==31 and not registry.search(99)['records']
    assert registry.record('composition',root,None,{})['inserted']


@pytest.mark.parametrize('fault',['raw','facet','revocation','schema'])
def test_corruption_fail_closed(registry,tmp_path,monkeypatch,fault):
    stub(monkeypatch,fixture_value());root=tmp_path/'checkout';root.mkdir();result=registry.record('composition',root,None,{})
    with closing(sqlite3.connect(registry.path)) as db, db:
        if fault=='raw':db.execute('UPDATE observations SET raw=?',(b'{}',))
        elif fault=='facet':db.execute('DELETE FROM facets')
        elif fault=='revocation':db.execute('INSERT INTO revocations VALUES (?,?)',('a'*64,b'{}'))
        else:db.execute('PRAGMA user_version=77')
    with pytest.raises(r.RegistryError):registry.search(99)
    assert result['id']


def test_expiry_and_cross_record_origin_revocation(registry,tmp_path,monkeypatch):
    root=tmp_path/'checkout';root.mkdir();old=fixture_value(expires=(datetime.now(timezone.utc)-timedelta(seconds=1)).isoformat())
    stub(monkeypatch,old);registry.record('composition',root,None,{})
    new=fixture_value();new['native_receipt']['source_sha']='c'*40;new['native_receipt_sha256']=r.digest(r.canonical(new['native_receipt']))
    stub(monkeypatch,new);registry.record('composition',root,None,{})
    assert {x['status'] for x in registry.search(99)['records']}=={'EXPIRED','REVERIFY_REQUIRED'}
    registry.revoke(99,'archive_sha256','a'*64,'EVIDENCE_CORRUPT')
    assert {x['status'] for x in registry.search(99)['records']}=={'REVOKED'}


def test_private_path_and_pagination(registry,tmp_path,monkeypatch):
    root=tmp_path/'checkout';root.mkdir();public=tmp_path/'public';public.mkdir(mode=0o755)
    with pytest.raises(r.RegistryError):r.Registry(public)
    link=tmp_path/'link';link.symlink_to(registry.directory,target_is_directory=True)
    with pytest.raises(r.RegistryError):r.Registry(link)
    stub(monkeypatch,fixture_value());registry.record('composition',root,None,{})
    stub(monkeypatch,fixture_value(marker='b'));registry.record('composition',root,None,{})
    page=registry.search(99,limit=1);assert page['next_after']==page['records'][0]['id']
    next_page=registry.search(99,limit=1,after=page['next_after']);assert next_page['records'][0]['id']!=page['next_after'] and next_page['next_after'] is None


def test_cli_selector_pinned_and_no_import(registry,tmp_path,monkeypatch,capsys):
    root=tmp_path/'checkout';root.mkdir();selector=tmp_path/'selector.json';selector.write_text('{}')
    called=[];monkeypatch.setattr(r.merge,'_client',lambda _:None)
    monkeypatch.setattr(r,'observe',lambda *a,**k:called.append(1) or fixture_value())
    args=['--registry',str(registry.directory),'observe','--repo',str(root),'--kind','composition','--selector',str(selector),'--selector-sha256']
    assert r.main(args+['0'*64])==2 and not called
    assert r.main(args+[r.digest(selector.read_bytes())])==0 and called==[1]
    assert r.main(['--registry',str(registry.directory),'search','--repository-id','99'])==0
    assert json.loads(capsys.readouterr().out.splitlines()[-1])['qualification_conferred'] is False


def test_native_postmerge_registry(registry,scenario,monkeypatch):
    f=scenario()
    # The test provider fixture supplies the native session boundary. The
    # real postmerge gate, proof ZIP and original source verifier still run.
    from devtool import release_reuse as rr
    binding, proof, _, _, _, native=rr.qualification_context(f.root,f.api,rr.load_policy(f.root,str(f.policy_file)))
    def run(action,sid,root,**kw):
        assert action=='postmerge' and sid==SID and not kw['approved'] and not kw['durable']
        return {'schema':'devtool.delivery-pr-merge.v1',**binding,'merge':proof,**r.merge._postmerge(f.api,binding,proof,root)}
    monkeypatch.setattr(r.merge,'run',run)
    result=registry.record('postmerge',f.root,f.api,{'id':SID})
    row=registry.search(99)['records'][0]
    assert row['id']==result['id'] and row['observation']['native_receipt']['source_reuse']==native['source_reuse']
    assert row['status']=='REVERIFY_REQUIRED'


def test_canonical_state_default(tmp_path,monkeypatch,capsys):
    monkeypatch.setenv('DEVTOOL_XDG_DIR',str(tmp_path/'state'))
    assert r.main(['search','--repository-id','99'])==0
    assert (tmp_path/'state'/'qualification-evidence'/'qualification-evidence-v1.sqlite3').is_file()
    assert json.loads(capsys.readouterr().out)['records']==[]


def test_unexpected_sqlite_schema_refused(registry):
    assert not registry.search(99)['records']
    with closing(sqlite3.connect(registry.path)) as db, db:
        db.execute('CREATE TABLE unexpected (value TEXT)')
    with pytest.raises(r.RegistryError):registry.search(99)


def test_same_native_artifact_provenance_remains_distinct(registry,composed):
    f=composed; record_composition(registry,f)
    row=registry.search(99)['records'][0]['observation']
    original=next(e for e in row['native_receipt']['source_evidence'] if e['gate']=='unit')
    archive=next(a for a in row['artifact_observations'] if a['artifact_id']==original['artifact_id'])
    assert archive['source_sha']==f.head and original['tested_source_sha']==f.tested
    assert archive['source_sha']!=original['tested_source_sha']
    assert registry.search(99,{'source_sha':f.head})['records']
    assert registry.search(99,{'tested_source_sha':f.tested})['records']
