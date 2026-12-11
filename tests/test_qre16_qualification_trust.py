"""QRE16 deny-only trust: native boundaries and durable index."""
from concurrent.futures import ThreadPoolExecutor
import json

import pytest

from devtool import qualification_trust as t, qualification_registry as reg
from devtool import source_reuse as s, ci24_shard_reuse as shards
from test_eor13_source_reuse import fixture, IMAGE_ID, git, commit  # noqa: F401
from test_qre12_qualification_composition import composed  # noqa: F401
from test_qre07_release_reuse import scenario  # noqa: F401
from tests.test_qre08_ci24_shard_reuse import setup  # noqa: F401
from tests.test_ci24_receiver import xml
from test_qre13_qualification_registry import fixture_value, stub


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv('DEVTOOL_XDG_DIR',str(tmp_path/'trust-state'))
    monkeypatch.setenv('XDG_STATE_HOME',str(tmp_path/'legacy-state'))


def deny(value, kind='digest', reason='PROVENANCE_REVOKED', repo=99):
    return t.deny(repo,{'kind':kind,'value':value,'reason':reason})


def refused(reason, function, *args, **kw):
    with pytest.raises(s.ReuseInvalidation) as e:
        function(*args,**kw)
    assert e.value.reason == reason


def test_exact_attempt_repository_and_idempotent_owner_rules():
    first=deny('101:1','run_attempt'); second=deny('101:1','run_attempt')
    assert first['inserted'] and not second['inserted'] and first['id']==second['id']
    assert not first['qualification_conferred'] and not first['dispatch_authorized']
    refused('EVIDENCE_REVOKED',t.guard,99,{'run_id':101,'run_attempt':1})
    t.guard(99,{'run_id':101,'run_attempt':2});t.guard(100,{'run_id':101,'run_attempt':1})
    with pytest.raises(ValueError):deny('101:01','run_attempt')


def test_concurrent_denials():
    with ThreadPoolExecutor(max_workers=4) as pool:
        rows=list(pool.map(lambda _:deny('a'*64),range(8)))
    assert sum(r['inserted'] for r in rows)==1
    assert len(t.local_rules(99))==1


@pytest.mark.parametrize('fault',['tamper','unknown','link'])
def test_unverifiable_local_journal_fails_closed(fault,tmp_path):
    item=t._roots()[0]/(deny('a'*64)['id']+'.json')
    if fault=='tamper': item.write_bytes(b'{}')
    elif fault=='unknown': (item.parent/'interrupted.tmp').write_text('partial')
    else:
        original=tmp_path/'external'; original.write_bytes(item.read_bytes());item.unlink();item.symlink_to(original)
    refused('TRUST_UNVERIFIABLE',t.guard,99,'b'*64)


def test_prior_base_review_and_canonical_policy(tmp_path):
    root=tmp_path/'git';root.mkdir();git(root,'init','-b','main');git(root,'config','user.name','fixture');git(root,'config','user.email','fixture@example.invalid')
    p=root/t.POLICY;p.parent.mkdir();rows=[{'kind':'digest','value':'e'*64,'reason':'DEPENDENCY_COMPROMISED'}]
    value={'schema':t.SCHEMA,'repository_id':99,'denials':rows};p.write_bytes(t.canonical(value));base=commit(root,'review')
    (root/'source').write_text('feature');head=commit(root,'feature')
    review=t.reviewed_source(root,base,head,99);assert review.denials==tuple(rows)
    refused('EVIDENCE_REVOKED',t.guard,99,'e'*64,reviewed=review)
    p.write_bytes(t.canonical({**value,'denials':[]}));changed=commit(root,'unreviewed removal')
    refused('POLICY_CHANGED',t.reviewed_source,root,base,changed,99)
    with pytest.raises(ValueError):t.policy(t.canonical({**value,'denials':rows*2}),99)


def test_revoked_original_executes_fresh(fixture):
    f=fixture;first=f.host('pull_request');proof=f.tmp/'pull_request'/'source-reuse.json';before=proof.read_bytes()
    deny('101:1','run_attempt','UNTRUSTED_PR')
    result=f.host('push');assert result['mode']=='executed' and 'original' not in result
    assert f.calls==[f.tested,f.target] and f.observe()['qualified']
    assert proof.read_bytes()==before and json.loads(before)==first


def test_revocation_after_reuse_preserves_historical_bytes(fixture):
    f=fixture;f.host('pull_request');f.host('push');p=f.tmp/'push'/'source-reuse.json';before=p.read_bytes()
    assert f.observe()['qualified'];deny('101:1','run_attempt')
    outcome=f.observe();assert not outcome['qualified'] and outcome['invalidation']['gates'][0]['reason']=='EVIDENCE_REVOKED'
    assert p.read_bytes()==before and f.calls==[f.tested]


def test_vulnerable_environment_never_executes_fresh(fixture):
    f=fixture;deny(IMAGE_ID.removeprefix('sha256:'),reason='ENVIRONMENT_VULNERABLE')
    refused('EVIDENCE_REVOKED',f.host,'pull_request');assert not f.calls
    assert not (f.tmp/'pull_request'/'source-reuse.json').exists()


def test_composition_denial_blocks_dependent_not_independent(composed):
    f=composed;result=f.compose();assert result['composition_qualified']
    unit=f.selection['gates']['unit'];deny(f"{unit['run_id']}:{unit['run_attempt']}",'run_attempt','UNTRUSTED_PR')
    result=f.compose();assert not result['composition_qualified'] and result['ci24']['satisfied']
    rows={x['gate']:x for x in result['source_evidence']}
    assert rows['unit']['reason']=='EVIDENCE_REVOKED' and rows['integration']['state']=='EXACT_COMMIT_QUALIFIED'
    assert not result['merge_authorized'] and not result['release_qualified'] and not result['device_qualified']
    assert not next(x for x in result['source_obligations']['gates'] if x['gate']=='lint')['satisfied']


def test_composite_receipt_digest_revoked(composed):
    f=composed;result=f.compose();deny(s.graph_hash(result));refused('EVIDENCE_REVOKED',f.compose)


def test_shard_original_archive_revoked_selective_fresh(setup,tmp_path,monkeypatch):
    root,_,_,api,_,profile,identity,_,catalog,*_=setup
    deny(catalog[2]['digest'].removeprefix('sha256:'),repo=profile.policy['repository_id'])
    calls=[]
    def fresh(root,source,fingerprint,group,selected,row):
        calls.append(group);return {'unit-1.xml':xml(next(iter(group.values())))}
    monkeypatch.setattr(shards,'fresh',fresh)
    affected=shards.produce(root,api,profile,identity,3,tmp_path/'affected',[70]);unaffected=shards.produce(root,api,profile,identity,4,tmp_path/'unaffected',[70])
    assert affected['decision']=='FRESH_QUALIFIED' and affected['invalidation']['candidates']==[{'run_id':70,'reason':'EVIDENCE_REVOKED'}]
    assert unaffected['decision']=='REUSED_VERIFIED' and len(calls)==1


def test_release_denial_never_rewrites_signed_or_prepared_receipt(scenario):
    f=scenario();prep=f.prepare();f.signed_archive(prep);result=f.verify();assert result['qualified_release']
    p=f.destination/'app.apk';before=p.read_bytes();deny(result['signed_sha256'],reason='EVIDENCE_CORRUPT')
    refused('EVIDENCE_REVOKED',f.verify);assert p.read_bytes()==before


def test_transitive_registry_preserves_unrelated_siblings(tmp_path,monkeypatch):
    # Storage-only fixture: observe() stub is not native acceptance.
    folder=t._roots()[0].parent/'qualification-evidence';folder.mkdir(parents=True,mode=0o700);folder.chmod(0o700)
    registry=reg.Registry(folder);root=tmp_path/'source';root.mkdir()
    def row(a,b,marker):
        value=fixture_value(marker=marker);native={'gates':[{'gate':'unit','artifact_sha256':b,'original':{'archive_sha256':a}}]}
        value.update(native_receipt=native,native_receipt_sha256=s.graph_hash(native));return value
    a,b,c,d,e=(x*64 for x in 'abcde')
    ids=[]
    for original,out,marker in ((a,b,'f'),(b,c,'1'),(d,e,'2')):
        stub(monkeypatch,row(original,out,marker));ids.append(registry.record('composition',root,None,{})['id'])
    deny(a);refused('EVIDENCE_REVOKED',t.guard,99,c);t.guard(99,e)
    rows={r['id']:r for r in registry.search(99)['records']}
    assert [rows[i]['status'] for i in ids]==['REVOKED','REVOKED','REVERIFY_REQUIRED']
    assert all(r['observation']['native_receipt_sha256']==s.graph_hash(r['observation']['native_receipt']) for r in rows.values())


def test_registry_identity_aliases_and_per_shard_edges():
    a,b,c=(x*64 for x in 'abc');oid='d'*64;proof='e'*64
    native={'run_id':7,'run_attempt':2,'shard_provenance':{'1':{'origin':{'archive_sha256':a}},'2':{'origin':{'archive_sha256':c}}},'artifact_archive_sha256':{'ci24-v2-7-2-shard-1':b,'ci24-v2-7-2-shard-2':'f'*64}}
    observation={'native_receipt':native,'native_receipt_sha256':proof}
    rows=[{'kind':'digest','value':a,'reason':'PROVENANCE_REVOKED'}]
    denied=t.closure(rows,[(oid,observation)])
    assert {('digest',v) for v in (a,b,oid,proof)}<=denied and ('digest','f'*64) not in denied
    rows[0]['value']=oid;assert ('digest',proof) in t.closure(rows,[(oid,observation)])


def test_revoked_shard_environment_refuses_before_fresh(setup,tmp_path,monkeypatch):
    root,_,_,api,_,profile,identity,*_=setup
    deny('b'*64,reason='ENVIRONMENT_VULNERABLE',repo=profile.policy['repository_id'])
    monkeypatch.setattr(shards,'fresh',lambda *a,**kw:pytest.fail('revoked environment executed'))
    refused('EVIDENCE_REVOKED',shards.produce,root,api,profile,identity,3,tmp_path/'never',[70])
    assert not (tmp_path/'never').exists()


def test_reviewed_dependency_links_propagate_transitively():
    a,b,c,d=(x*64 for x in 'abcd')
    def observation(inp,out):
        return {'native_receipt':{'artifact_sha256':out},'native_receipt_sha256':s.graph_hash({'artifact_sha256':out}), 'trust_edges':[{'inputs':[inp],'outputs':[out]}]}
    rows=[{'kind':'digest','value':a,'reason':'DEPENDENCY_COMPROMISED'}]
    denied=t.closure(rows,[(d,observation(a,b)),('e'*64,observation(b,c))])
    assert ('digest',c) in denied


def test_native_registry_retains_reviewed_input_links(composed):
    f=composed; value=reg.observe('composition',f.root,f.api,{'id':'a'*32,'selection':f.selection},ci_root=f.ci_root)
    assert value['native_receipt']['composition_qualified'] and value['trust_edges']
    assert any('b'*64 in link['inputs'] for link in value['trust_edges'])
    assert not value['qualification_conferred']
