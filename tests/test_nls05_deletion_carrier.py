"""NLS05 author-side admission checks; common native behavior is independently tested."""
from dataclasses import replace

import pytest

from devtool import launcher_v4_carrier_author as a, launcher_v4_package as p
from devtool.launcher_v4_author import author
from devtool.launcher_v4_install import build
from tests.test_tlo_m45_carrier_author import assets, runtime, reference  # noqa: F401
from tests.test_nls02_native_deletion import candidate


def test_exact_deletion_common_pair(tmp_path, assets):
    standard, old, auth, _, _, _, _, runtime = assets
    (tmp_path/'delete').mkdir()
    source, config, _, _ = candidate(tmp_path/'delete', runtime, 10, True)
    data = author(source, runtime, config)
    new = build(runtime)
    with pytest.raises(ValueError, match='separate common admission'):
        a._package(data, new, auth, runtime)
    admitted = replace(auth, delete_shared_sha256=p.sha(new), delete_shared_size=len(new))
    package, manifest = a._package(data, new, admitted, runtime)
    assert manifest['deletion_contract'] == p.DELETE_CONTRACT
    assert len(manifest['inventory']) == 111
    for invalid in (replace(admitted, delete_shared_size=len(new)+1), replace(admitted, delete_shared_sha256='f'*64)):
        with pytest.raises(ValueError, match='separate common admission'):
            a._package(data, new, invalid, runtime)
    with pytest.raises(ValueError, match='separate common admission'):
        a._package(data, old, admitted, runtime)
    with pytest.raises(ValueError, match='unreviewed shared Launcher'):
        a._package(standard, new, admitted, runtime)
    assert a._package(standard, old, admitted, runtime)[1].get('deletion_contract') is None
    # Independently bind exact bootstrap code; a mutation cannot be hidden by
    # recalculating the member pins in the inner binding.
    import io, zipfile
    with zipfile.ZipFile(io.BytesIO(admitted.builder)) as z:
        code = z.read('ordenator/native_carrier.py').replace(admitted.shared_sha256.encode(), admitted.delete_shared_sha256.encode())
    files = {'__main__.py':code,'launcher.pyz':new,'payload.zip':data}
    binding = {'schema':a.INNER_SCHEMA,'entry':package.current,'source':manifest['source'],
               'runtime':{'commit':manifest['devtool']['source_sha'],'tree':manifest['devtool']['source_tree']},
               'post_tree':package.entry()['post_tree'],'members':{n:a._pin(v) for n,v in files.items()}}
    files['binding.json']=p.canonical(binding)
    a._inner(p.archive_bytes(files), data, new, admitted, package, manifest)
    files['__main__.py']+=b'\n# altered'
    binding['members']['__main__.py']=a._pin(files['__main__.py']);files['binding.json']=p.canonical(binding)
    with pytest.raises(ValueError, match='bootstrap differs'):
        a._inner(p.archive_bytes(files), data, new, admitted, package, manifest)


@pytest.mark.parametrize('fault',[None,'status','builder','foundation','shared','protocol','size'])
def test_common_admission_evidence_pins(assets, fault):
    _, _, auth, _, baseline, showcase, _, runtime = assets
    shared = build(runtime)
    (showcase/'deletion.pyz').write_bytes(shared)
    proof = {'schema':'agent.ordenator.deletion-compatibility.v1','status':'PASS','standard_protocol_unchanged':True,
             'shared':a._pin(shared),'builder':a._pin(auth.builder),'foundation':a._pin(auth.foundation)}
    if fault=='status':proof['status']='PENDING'
    if fault in ('builder','foundation','shared'):proof[fault]['sha256']='0'*64
    raw=p.canonical(proof);(showcase/'deletion-proof.json').write_bytes(raw)
    doc=p.strict_json(baseline.read_bytes());doc['deletion_compatibility']={
        'protocol':'unknown' if fault=='protocol' else p.DELETE_CONTRACT,'standard_protocol_unchanged':True,
        'shared_file':{'file':'deletion.pyz',**a._pin(shared)},'qualification':{'file':'deletion-proof.json',**a._pin(raw)}}
    if fault=='size':doc['deletion_compatibility']['shared_file']['size']+=1
    baseline.write_bytes(p.canonical(doc))
    if fault:
        with pytest.raises(ValueError):a.authority(baseline,p.sha(baseline.read_bytes()),showcase)
    else:
        assert a.authority(baseline,p.sha(baseline.read_bytes()),showcase).delete_shared_sha256==p.sha(shared)
