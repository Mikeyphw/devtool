"""Private common authority successor acceptance; fixture is not publication."""
import hashlib,json
from pathlib import Path
import pytest
from devtool.launcher_v4_carrier_author import authority

def pin(path):
    data=path.read_bytes();return {'file':path.name,'sha256':hashlib.sha256(data).hexdigest(),'size':len(data)}
def write(p,d):
    p.write_text(json.dumps(d,sort_keys=True));return pin(p)
@pytest.fixture
def successor(tmp_path):
    # Minimal synthetic authority for portable source regressions. The real
    # retained predecessor and successor bytes are exercised independently.
    root=tmp_path/'authority';root.mkdir()
    def put(name, data):
        p=root/name;p.write_bytes(data);return pin(p)
    shared=put('shared.pyz',b'fixture capacity reader')
    old=root/'showcase-v4-baseline_cg.json'
    d={'schema':'agent.ordenator.showcase-baseline.v1','version':'4.1.0','reference_only':True,
       'runner_version':'4.1.5','approval_compatibility':{'outer_protocol_unchanged':True},
       'builder':put('old-builder.pyz',b'fixture builder'),
       'foundation':put('old-foundation.pyz',b'fixture foundation'),
       'runner':put('old-runner.pyz',b'fixture runner'),
       'capacity_compatibility':{'shared_file':shared},
       'native_shared_sha256':shared['sha256'],'historical_native_shared_sha256':'0'*64}
    from devtool.launcher_v4_carrier_author import BASELINE_SCHEMA
    d['schema']=BASELINE_SCHEMA;pre=write(old,d)
    for k in ('builder','foundation','runner'):
        d[k]=put(k+'.pyz',('new fixture '+k).encode())
    d['runner_version']='4.1.6';archive=root/'private-fixture-qualification.zip';archive.write_bytes(b'controlled test fixture only');ap=pin(archive);d['runner_qualification']=ap
    semantics='default-lifecycle-separate-merge-v1';review={'schema':'agent.ordenator.carrier-successor-qualification.v1','status':'PASS','protocol_major':1,'approval_semantics':semantics,'runner_version':'4.1.6','previous_baseline':pre,'assets':{k:{x:d[k][x] for x in ('sha256','size')} for k in ('builder','foundation','runner')},'qualification_archive':ap,'outer_protocol_unchanged':True,'historical_profiles_unchanged':True};rp=root/'private-fixture-review.json';d['qualification']=write(rp,review);d['successor_compatibility']={'schema':'agent.ordenator.carrier-successor.v1','protocol_major':1,'approval_semantics':semantics,'previous_baseline':pre,'qualification':d['qualification'],'qualification_archive':ap}
    return root,old,d,root/'successor.json',review,rp

def test_actual_predecessor_and_successor(successor):
    root,old,d,p,review,rp=successor;previous=authority(old,pin(old)['sha256'],root);new=authority(p,write(p,d)['sha256'],root);assert new.runner_sha256==d['runner']['sha256'];assert new.default_lifecycle_approvals and previous.default_lifecycle_approvals;assert new.shared_sha256==previous.shared_sha256 and new.delete_shared_sha256==previous.delete_shared_sha256 and new.merge_shared_sha256==previous.merge_shared_sha256
@pytest.mark.parametrize('fault',['version-only','protocol','approval','previous-pin','historical','review','archive','bytes','non-advance','receipt-profile'])
def test_refuse_unreviewed_successors(successor,fault):
    root,old,d,p,review,rp=successor
    if fault=='version-only':d.pop('successor_compatibility')
    elif fault=='protocol':d['successor_compatibility']['protocol_major']=2
    elif fault=='approval':d['successor_compatibility']['approval_semantics']='default-merge'
    elif fault=='previous-pin':d['successor_compatibility']['previous_baseline']['sha256']='0'*64
    elif fault=='historical':d['historical_native_shared_sha256']='1'*64
    elif fault=='review':rp.write_bytes(rp.read_bytes()+b' ')
    elif fault=='archive':(root/d['runner_qualification']['file']).write_bytes(b'tampered')
    elif fault=='bytes':(root/d['runner']['file']).write_bytes(b'tampered')
    elif fault=='non-advance':d['runner_version']='4.1.5'
    elif fault=='receipt-profile':
        review['historical_profiles_unchanged']=False;d['qualification']=write(rp,review);d['successor_compatibility']['qualification']=d['qualification']
    with pytest.raises(ValueError):authority(p,write(p,d)['sha256'],root)
