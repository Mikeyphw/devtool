"""Practical A3.12: compare actual mixed outputs without native reuse claims."""
from copy import deepcopy

import pytest

from devtool import qualification_artifact_tree as artifacts
from devtool import qualification_effective_inputs as e
from devtool import qualification_guest_gate as guest
from devtool import qualification_graph_session as session
from devtool import qualification_selective_invalidation as graph
from devtool import local_source_qualification as q
from test_qre41_guest_gate import scenario, runtime, options, commit  # noqa: F401
from test_qre41_native_build_isolation import native_runtime, initialize, make, toolchain  # noqa: F401


def _row(gid, data, *, state='EXECUTED_PASS', material='a'*64, receipt='b'*64,
         origin='c'*64, tree=None, reason=None):
    passed = state in ('EXECUTED_PASS', 'RETAINED_PASS')
    proof = {'output':data.hex(), 'material_sha256':material, 'receipt_sha256':receipt,
             'origin_sha256':origin} if passed else None
    if tree is not None:
        proof['artifact_tree'] = tree
    return {'id':gid, 'qualification_credit':passed, 'direct_evidence':proof,
            'result':{'state':state,'reason':reason,'receipt':None}}


def _report(left, right, gates):
    source = dict(source='a'*40, source_tree='b'*40, plan_sha256='c'*64, graph_review_sha256='d'*64)
    def side(rows):
        return {**source,'gates':rows,'local_coverage_complete':all(r['qualification_credit'] for r in rows)}
    return graph._comparison_report(side(left), side(right), gates, {'sha256':'e'*64})


MIXED = [{'id':'build','profile':'native','requires':[]},
         {'id':'consumer','profile':'deterministic-guest','requires':['build']},
         {'id':'isolated','profile':'deterministic-guest','requires':[]}]


def test_observed_agreement_does_not_admit_native_equivalence():
    a = [_row('build',b'artifact'), _row('consumer',b'ok'), _row('isolated',b'fixed',state='RETAINED_PASS')]
    b = [_row('build',b'artifact',receipt='f'*64), _row('consumer',b'ok',material='d'*64), _row('isolated',b'fixed')]
    result = _report(a,b,MIXED)
    assert result['local_coverage_complete'] and result['observed_outputs_agree']
    assert not result['closed_equivalence_verified'] and not result['skip_authorized']
    assert [r['state'] for r in result['comparison']] == ['NATIVE_EQUIVALENCE_UNPROVEN']*2+['MATCH']
    assert result['comparison'][1]['observed_output']['material_match'] is False
    assert result['revoked_optimized_origins'] == result['revoked_independent_origins'] == []


@pytest.mark.parametrize('gid', ['build','consumer'])
def test_mixed_output_mismatch_blocks_comparison_without_revoking_fresh_origins(gid):
    a = [_row(g['id'],b'old') for g in MIXED]; b = deepcopy(a)
    next(r for r in b if r['id']==gid)['direct_evidence']['output'] = b'new'.hex()
    result = _report(a,b,MIXED)
    assert not result['local_coverage_complete'] and not result['observed_outputs_agree']
    row = next(r for r in result['comparison'] if r['id']==gid)
    assert row['state']=='MISMATCH' and not row['observed_output']['output_match']
    assert not result['revoked_optimized_origins'] and not result['revoked_independent_origins']


def test_artifact_manifest_difference_and_distinct_nonpass_reasons():
    a = [_row('build',b'manifest',tree={'mode':'100644'})]
    b = [_row('build',b'manifest',tree={'mode':'100755'})]
    assert _report(a,b,MIXED[:1])['comparison'][0]['state']=='MISMATCH'
    a = [_row('build',b'',state='REFUSED',reason='missing')]
    b = [_row('build',b'',state='REFUSED',reason='drift')]
    assert _report(a,b,MIXED[:1])['comparison'][0]['state']=='MISMATCH'
    assert _report(a,a,MIXED[:1])['comparison'][0]['state']=='BOTH_NONPASS'


def test_mixed_retention_refusal_and_duplicate_roster():
    a = [_row('build',b'same',state='RETAINED_PASS')]
    b = [_row('build',b'same')]
    with pytest.raises(e.InputRefusal,match='NATIVE_COMPARISON_RETAINED_EVIDENCE'):
        _report(a,b,MIXED[:1])
    with pytest.raises(e.InputRefusal,match='INDEPENDENT_COMPARISON_ROSTER_CHANGED'):
        _report(b+b,b,MIXED[:1])


def test_closed_disagreement_still_revokes_both_origins():
    a = [_row('isolated',b'old')]; b = [_row('isolated',b'new',origin='f'*64)]
    result = _report(a,b,MIXED[2:])
    assert result['comparison'][0]['state']=='MISMATCH'
    assert result['revoked_optimized_origins']==[{'gate':'isolated','origin_sha256':'c'*64}]
    assert result['revoked_independent_origins']==[{'gate':'isolated','origin_sha256':'f'*64}]


def _actual(scenario, native_runtime, tmp_path, *, divergent):
    root,store,_,template,node=initialize(scenario)
    if divergent:
        # Real clock input intentionally remains ambient for native builds.
        # Different executions must not be mistaken for equivalent output.
        argv=['/usr/bin/date','+%s%N']
        chain=toolchain({'/usr/bin/date':'/usr/bin/date'})
        source='from devtool import read_bytes, emit\ndef qualify():\n    assert len(read_bytes("prerequisite/build/output")) > 10\n    emit("ok")\n    return 0\n'
    else:
        argv=['/bin/sh','-c','printf payload > /tmp/result && /usr/bin/tar --format=ustar -cf - -C /tmp result']
        chain=toolchain({'/bin/sh':'/bin/sh','/usr/bin/tar':'/usr/bin/tar'})
        source='from devtool import read_bytes, emit\ndef qualify():\n    assert read_bytes("prerequisite/build/artifacts/result") == b"payload"\n    emit("ok")\n    return 0\n'
    (root/'check.py').write_text(source)
    base=commit(root,'mixed comparison inputs')
    review,_,request=make(root,store,base,template,node,native_runtime,chain,argv)
    if not divergent:
        review['execution']['artifact_output']=artifacts.CAS_FORMAT
    req=request(); policy=req['graph_review']; contracts=policy['gates']; reviews=req['reviews']
    contracts.append({'id':'isolated','paths':['inputs'],'requires':[],'resources':[],'profile':'deterministic-guest'})
    reviews['isolated']={**template,'gate':'isolated'}
    plan=graph.plan(root,base,base,contracts,contracts)
    policy.update(previous_gates=contracts,gates=contracts,plan_sha256=plan['plan_sha256'],reviews={k:e.digest(v) for k,v in reviews.items()})
    req.update(plan=plan,graph_pin=e.digest(policy))
    args=(plan,base,base,contracts,contracts,policy,req['graph_pin'],reviews)
    external={'build':{'data':b'data'}}
    # Warm the optimized lane. Its independent guest can be retained, but the
    # native producer and its dependent guest must both execute again.
    first=graph.execute_local_graph(root,store,*args,node=node,external=external)
    assert first['local_coverage_complete'],first
    independent=q.private(tmp_path/'independent',create=True)
    req['independent_store']=str(independent)
    path=tmp_path/'compare-request.json'; raw=q.canonical(req); path.write_bytes(raw)
    def compare():
        return session.execute(root,path,guest.sha(raw),'mixed-comparison')
    result=compare(); rows={r['id']:r for r in result['comparison']}
    assert rows['isolated']['optimized_state']=='RETAINED_PASS'
    assert rows['isolated']['independent_state']=='EXECUTED_PASS'
    assert rows['isolated']['state']=='MATCH'
    for gid in ('build','check'):
        assert rows[gid]['optimized_state']==rows[gid]['independent_state']=='EXECUTED_PASS'
    assert result['optimized']['local_coverage_complete'] and result['independent']['local_coverage_complete']
    assert not result['closed_equivalence_verified'] and not result['skip_authorized']
    assert not result['revoked_optimized_origins'] and not result['revoked_independent_origins']
    assert compare()==result
    assert len(guest._history(guest._scope(store,reviews['build']))[0])==2
    return result,rows


def test_actual_native_cas_mixed_comparison_and_resume(scenario,native_runtime,tmp_path):
    result,rows=_actual(scenario,native_runtime,tmp_path,divergent=False)
    assert result['local_coverage_complete'] and result['observed_outputs_agree']
    assert rows['build']['observed_output']['output_match']
    assert rows['check']['observed_output']['output_match']
    assert rows['build']['state']==rows['check']['state']=='NATIVE_EQUIVALENCE_UNPROVEN'


def test_actual_native_ambient_output_disagreement(scenario,native_runtime,tmp_path):
    result,rows=_actual(scenario,native_runtime,tmp_path,divergent=True)
    assert not result['local_coverage_complete'] and not result['observed_outputs_agree']
    assert rows['build']['state']=='MISMATCH'
    assert rows['check']['observed_output']['output_match']
