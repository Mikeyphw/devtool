"""Native historical ZIP reads and real Git ancestry; provider transport fixture."""
from copy import deepcopy
import json

import pytest

from devtool import qualification_history_adoption as adoption
from devtool import qualification_registry as registry
from devtool import source_reuse as s
from test_qre33_policy_transition import transition, make, rows  # noqa: F401
from test_eor13_source_reuse import SLUG, BRANCH
from test_qre12_qualification_composition import composed  # noqa: F401


@pytest.fixture
def history(transition, monkeypatch):
    f=transition
    store_path=f.tmp/'history-registry'; store_path.mkdir(mode=0o700)
    f.store=registry.Registry(store_path)
    f.common={k:v for k,v in f.selection.items() if k!='historical'}
    monkeypatch.setattr(f.api,'repository',lambda slug:f.api._get('/repos/'+slug),raising=False)
    exact=f.api.exact_workflow_runs
    f.intervening={}
    def inventory(slug,wid,sha,branch,*,event):
        if (wid,sha,event) in f.intervening:
            return deepcopy(f.intervening[wid,sha,event])
        if (sha,event) in ((f.head,'pull_request'),(f.target,'push'),(f.review_head,'push')):
            return exact(slug,wid,sha,branch,event=event)
        return []
    f.api.exact_workflow_runs=inventory
    f.ids={}
    for gid in ('unit','lint'):
        prior=f.prior[gid]
        origin={**f.common,'historical_base':f.base,'historical_source':f.tested,'gate_id':gid,
                'run_id':prior['run_id'],'run_attempt':1,'event':'pull_request',
                'head':f.head,'head_branch':'feature','pr_number':7}
        assert prior['mode']=='executed'
        f.ids[gid]=f.store.record('source-history',f.root,f.api,origin)['id']
    return f


def test_discover_and_reverify_without_reexecuting(history):
    f=history; before=f.store.path.read_bytes(); calls=list(f.calls)
    report=adoption.plan(f.root,f.api,f.store,f.common); gates=rows(report)
    assert report['historical_reused']==['lint','unit'], [(g['gate'],g['reason']) for g in report['gates']]
    assert report['fresh_required']==['integration']
    assert gates['unit']['adoption']['anchor']==f.target
    assert gates['unit']['adoption']['observation_ids']==[f.ids['unit']]
    assert gates['unit']['historical_evidence']['native_receipt']==f.prior['unit']
    assert not report['skip_authorized'] and not report['qualification_conferred']
    assert f.calls==calls and f.store.path.read_bytes()==before
    assert report['plan_sha256']==s.graph_hash({k:v for k,v in report.items() if k!='plan_sha256'})


def test_later_failure_or_retry_blocks_reuse(history):
    f=history
    old=f.api.rows[f.api.ids[42,'push']]
    for conclusion,attempt in [('failure',1),('success',2)]:
        run={**old,'id':901,'head_sha':f.review_base,'conclusion':conclusion,'run_attempt':attempt}
        f.api.rows[901]=run; f.intervening[42,f.review_base,'push']=[run]
        report=adoption.plan(f.root,f.api,f.store,f.common)
        assert rows(report)['unit']['reason']=='EXECUTION_NOT_SUCCESSFUL'
        assert report['historical_reused']==['lint']


def test_revoked_prerequisite_blocks_dependent(history):
    f=history; f.store.revoke(99,'observation_id',f.ids['lint'],'EVIDENCE_REVOKED')
    report=adoption.plan(f.root,f.api,f.store,f.common); gates=rows(report)
    assert gates['lint']['reason']=='EVIDENCE_REVOKED'
    assert gates['unit']['reason']=='PREREQUISITE_FAILED'
    assert not report['historical_reused']


def test_missing_archive_and_changed_bytes_fall_back(history):
    f=history
    obs=f.store.search(99,{'observation_id':f.ids['unit']})['records'][0]['observation']
    aid=obs['native_receipt']['native_evidence']['artifact_id']
    saved=f.api.artifacts.pop(aid)
    assert rows(adoption.plan(f.root,f.api,f.store,f.common))['unit']['decision']=='FRESH_REQUIRED'
    f.api.artifacts[aid]=saved
    saved[2].write_bytes(b'not the original archive')
    assert rows(adoption.plan(f.root,f.api,f.store,f.common))['unit']['decision']=='FRESH_REQUIRED'


def test_discovery_does_not_create_missing_registry(transition):
    f=transition; directory=f.tmp/'empty-registry'; directory.mkdir(mode=0o700)
    store=registry.Registry(directory)
    report=adoption.plan(f.root,f.api,store,{k:v for k,v in f.selection.items() if k!='historical'})
    assert not store.path.exists() and not report['historical_reused']


def test_new_current_failure_beats_registered_history(history):
    f=history; old=f.api.rows[f.api.ids[42,'push']]
    run={**old,'id':902,'head_sha':f.review_head,'conclusion':'failure'}
    f.api.rows[902]=run; f.current_runs[42]=[run]
    assert rows(adoption.plan(f.root,f.api,f.store,f.common))['unit']['reason']=='EXECUTION_NOT_SUCCESSFUL'


def test_plan_history_cli_requires_pinned_selection(history,monkeypatch,capsys):
    f=history; monkeypatch.setattr(registry.merge,'_client',lambda _:f.api)
    path=f.tmp/'adoption.json';path.write_text(json.dumps(f.common))
    args=['--registry',str(f.store.directory),'plan-history','--repo',str(f.root),'--selection',str(path),'--selection-sha256']
    assert registry.main(args+['0'*64])==2
    assert registry.main(args+[s.digest(path.read_bytes())])==0
    assert json.loads(capsys.readouterr().out)['historical_reused']==['lint','unit']


def test_existing_composition_records_are_discoverable(composed, tmp_path):
    from test_qre12_qualification_composition import SID
    f=composed; path=tmp_path/'old-registry';path.mkdir(mode=0o700)
    store=registry.Registry(path)
    record=store.record('composition',f.root,f.api,{'id':SID,'selection':f.selection},ci_root=f.ci_root)
    common={'repository':SLUG,'repository_id':99}
    unit,reason=adoption._discover(store,common,'unit',[f.target])
    assert reason=='DISCOVERED' and unit['locator'][:2]==(f.tested,'pull_request')
    assert unit['observations']==[record['id']]
    lint,reason=adoption._discover(store,common,'lint',[f.target])
    assert reason=='DISCOVERED' and lint['locator'][:2]==(f.target,'push')
    assert adoption._discover(store,{**common,'repository_id':100},'unit',[f.target])[0] is None
    assert adoption._discover(store,common,'unit',[f.base])[0] is None


def test_conflicting_duplicate_receipts_require_reconciliation(history,monkeypatch):
    f=history; real=f.store.search
    def conflict(*args,**kwargs):
        result=real(*args,**kwargs)
        if args[1]=={'gate':'unit'}:
            duplicate=deepcopy(result['records'][0]);duplicate['id']='f'*64
            duplicate['observation']['native_receipt']['native_evidence']['artifact_sha256']='0'*64
            result['records'].append(duplicate)
        return result
    monkeypatch.setattr(f.store,'search',conflict)
    report=adoption.plan(f.root,f.api,f.store,f.common)
    assert rows(report)['unit']['reason']=='EVIDENCE_AMBIGUOUS'
    assert report['historical_reused']==['lint']


def test_superseded_old_root_not_selected_from_unrelated_branch(history):
    f=history
    candidate,reason=adoption._discover(f.store,f.common,'unit',[f.review_base])
    assert candidate is None and reason=='NO_ELIGIBLE_ORIGINAL'


def test_registry_revocation_during_other_lane_readback(history,monkeypatch):
    f=history; original=adoption._intervening
    count=0
    def observe(*args,**kwargs):
        nonlocal count
        value=original(*args,**kwargs)
        if args[4]['id']=='lint':
            count+=1
            if count==2:
                f.store.revoke(99,'observation_id',f.ids['unit'],'EVIDENCE_REVOKED')
        return value
    monkeypatch.setattr(adoption,'_intervening',observe)
    report=adoption.plan(f.root,f.api,f.store,f.common)
    assert 'unit' not in report['historical_reused']
