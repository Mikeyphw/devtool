"""M45 author adapter: real subprocess fixture, strict binding, no execution authority.

The synthetic authoring tool here is only for isolated adapter regressions.
Real canonical Showcase replay is qualified separately with the pinned Library
artifacts; these tests do not admit a production builder or candidate.
"""
from __future__ import annotations

from dataclasses import replace
from io import BytesIO
import json
from pathlib import Path
import stat
import subprocess
import zipfile

import pytest

from devtool import launcher_v4_carrier_author as a, launcher_v4_package as p
from devtool.launcher_v4_author import author
from devtool.launcher_v4_install import build
from tests.test_launcher_v4_declarative import reference, runtime, members, manifest, git  # noqa: F401

# The fixture builder implements just the observed canonical authoring CLI.
# It never runs a payload, installs an executable or mutates a Git checkout.
BUILDER = r'''
import hashlib,io,json,pathlib,stat,sys,zipfile
from pathlib import Path

def pin(b):return {'sha256':hashlib.sha256(b).hexdigest(),'size':len(b)}
def canon(x):return (json.dumps(x,sort_keys=True,separators=(',',':'))+'\n').encode()
def read(raw):
    with zipfile.ZipFile(io.BytesIO(raw)) as z:return {n:z.read(n) for n in z.namelist()}
def archive(m):
    f=io.BytesIO()
    with zipfile.ZipFile(f,'w') as z:
        for n,b in sorted(m.items()):
            i=zipfile.ZipInfo(n,(1980,1,1,0,0,0));i.create_system=3;i.external_attr=(stat.S_IFREG|0o644)<<16
            z.writestr(i,b,compress_type=zipfile.ZIP_DEFLATED,compresslevel=9)
    return f.getvalue()
args=dict(zip(sys.argv[2::2],sys.argv[3::2]));act=sys.argv[1]
get=lambda k:Path(args[k]).read_bytes()
if act=='create-inner':
    data=get('--data');shared=get('--shared');assert pin(data)['sha256']==args['--data-sha256']
    files=read(data);reg=json.loads(files['registry.json']);entry=reg['current'];m=json.loads(files['payloads/'+entry+'/manifest.json'])
    code=read(Path(sys.argv[0]).read_bytes())['ordenator/native_carrier.py']
    result={'__main__.py':code,'launcher.pyz':shared,'payload.zip':data}
    binding={'schema':'agent.native-implementation-carrier.v1','entry':entry,'source':m['source'],'runtime':{'commit':m['devtool']['source_sha'],'tree':m['devtool']['source_tree']},'post_tree':reg['entries'][0]['post_tree'],'members':{n:pin(b) for n,b in result.items()}}
    result['binding.json']=canon(binding);raw=archive(result)
elif act=='build':
    f=get('--foundation');inner=get('--inner');assert pin(f)['sha256']==args['--foundation-sha256'] and pin(inner)['sha256']==args['--inner-sha256']
    result=read(f);result['manifest.json']=canon({'reference':False});result['payload/native.pyz']=inner;raw=archive(result)
elif act=='verify':
    raw=get('--artifact');assert pin(raw)['sha256']==args['--artifact-sha256']
    print(json.dumps({'schema':'agent.ordenator.authoring-verification.v1','artifact_sha256':pin(raw)['sha256'],'inner_sha256':args['--inner-sha256'],'foundation_sha256':args['--foundation-sha256'],'structural_only':True}));sys.exit(0)
else:sys.exit(2)
with Path(args['--output']).open('xb') as f:f.write(raw)
print(json.dumps(pin(raw)))
'''


@pytest.fixture
def assets(tmp_path, reference, runtime):
    repo, config = reference
    data = author(repo, runtime, config)
    # Test-only source-built engine, not an admitted production engine.
    # Preserve the historical 4.4.3 fixture identity when the source version advances.
    # The test builder never executes this synthetic executable.
    raw = p.zip_members(build(runtime))
    raw['devtool/launcher_v4_package.py'] = raw['devtool/launcher_v4_package.py'].replace(
        ("VERSION = '"+p.VERSION+"'").encode(), b"VERSION = '4.4.3'", 1)
    meta=p.strict_json(raw['launcher-build.json']);meta['version']='4.4.3'
    meta['members']['devtool/launcher_v4_package.py']=p.sha(raw['devtool/launcher_v4_package.py'])
    raw['launcher-build.json']=p.canonical(meta);shared=p.archive_bytes(raw)
    builder = p.archive_bytes({'__main__.py': BUILDER.encode(), 'ordenator/native_carrier.py': b'print("fixture only")\n'})
    foundation = p.archive_bytes({'__main__.py': b'print("fixture only")\n', 'manifest.json': p.canonical({'reference': True}), 'payload/native.pyz': b'fixture'})
    showcase = tmp_path / 'showcase'; showcase.mkdir(mode=0o700)
    def put(name, raw):
        (showcase / name).write_bytes(raw)
        return {'file': name, 'sha256': p.sha(raw), 'size': len(raw)}
    baseline = {'schema': a.BASELINE_SCHEMA, 'version': '4.1.0', 'reference_only': True,
                'builder': put('builder.pyz', builder), 'foundation': put('foundation.pyz', foundation),
                'runner': put('runner.pyz', b'fixture runner'),
                'capacity_compatibility': {'shared_file': put('shared.pyz', shared)},
                'native_shared_sha256': p.sha(shared), 'historical_native_shared_sha256': '0'*64}
    root = tmp_path / 'private'; root.mkdir(mode=0o700)
    path = tmp_path / 'baseline.json'; path.write_bytes(p.canonical(baseline))
    auth = a.authority(path, p.sha(path.read_bytes()), showcase)
    return data, shared, auth, root, path, showcase, repo, runtime


def test_real_builder_process_reproducible_and_private(assets):
    data, shared, auth, scratch, path, showcase, repo, runtime = assets
    before = {x.name:x.read_bytes() for x in showcase.iterdir()}
    inner = a.build_inner(data, shared, auth, runtime, scratch)
    assert inner == a.build_inner(data, shared, auth, runtime, scratch)
    outer = a.build_outer(inner, p.sha(inner), auth, runtime, scratch)
    assert a._member_bytes(outer)['payload/native.pyz'] == inner
    assert outer == a.build_outer(inner, p.sha(inner), auth, runtime, scratch)
    assert before == {x.name:x.read_bytes() for x in showcase.iterdir()}
    assert list(scratch.iterdir()) == [] and not git(repo,'status','--porcelain')
    assert not git(runtime,'status','--porcelain')


def test_wrong_authority_refuses_before_subprocess(assets, monkeypatch):
    data, shared, auth, root, path, showcase, _, runtime = assets
    monkeypatch.setattr(a, '_invoke', lambda *args: pytest.fail('must refuse before executable'))
    with pytest.raises(ValueError):a.authority(path,'f'*64,showcase)
    (showcase/'builder.pyz').write_bytes(b'tampered')
    with pytest.raises(ValueError):a.authority(path,p.sha(path.read_bytes()),showcase)
    with pytest.raises(ValueError):a.build_inner(data, b'unknown engine', auth, runtime, root)
    with pytest.raises(ValueError):a.build_inner(b'not ZIP', shared, auth, runtime, root)


def test_runtime_pin_and_dirty_refused(assets, monkeypatch):
    data, shared, auth, root, _, _, _, runtime = assets
    monkeypatch.setattr(a, '_invoke', lambda *args: pytest.fail('must refuse before executable'))
    original = a.attest_runtime
    with monkeypatch.context() as mp:
        mp.setattr(a,'attest_runtime',lambda *args:replace(original(*args),tree='a'*40))
        with pytest.raises(ValueError,match='runtime differs'):a.build_inner(data,shared,auth,runtime,root)
    marker=runtime/'dirty-marker'
    try:
        marker.write_text('dirty')
        with pytest.raises(ValueError):a.build_inner(data,shared,auth,runtime,root)
    finally:marker.unlink()


@pytest.mark.parametrize('variant',['extra','digest','code','shared','post_tree','runtime','payload'])
def test_tampered_inner_refused(assets, monkeypatch, variant):
    data, shared, auth, root, _, _, _, runtime = assets
    inner=a.build_inner(data,shared,auth,runtime,root)
    entries=a._member_bytes(inner);binding=p.strict_json(entries['binding.json'])
    if variant=='extra':entries['extra']=b'x'
    elif variant=='code':entries['__main__.py']=b'evil'
    elif variant=='shared':entries['launcher.pyz']=b'evil'
    elif variant=='payload':entries['payload.zip']=b'evil'
    elif variant=='post_tree':binding['post_tree']='0'*40
    elif variant=='runtime':binding['runtime']['tree']='0'*40
    entries['binding.json']=p.canonical(binding)
    raw=p.archive_bytes(entries)
    monkeypatch.setattr(a, '_invoke', lambda *args: pytest.fail('must refuse before executable'))
    with pytest.raises(ValueError):a.build_outer(raw,'f'*64 if variant=='digest' else p.sha(raw),auth,runtime,root)


@pytest.mark.parametrize('variant',['duplicate','symlink','traversal','oversize'])
def test_unsafe_archive_member(variant):
    out=BytesIO()
    with zipfile.ZipFile(out,'w') as z:
        def add(name, mode=stat.S_IFREG|0o644):
            i=zipfile.ZipInfo(name);i.external_attr=mode<<16;z.writestr(i,b'x')
        if variant=='duplicate':add('x');add('X')
        elif variant=='symlink':add('x',stat.S_IFLNK|0o777)
        elif variant=='traversal':add('../x')
        elif variant=='oversize':
            for i in range(33):add(str(i))
    with pytest.raises(ValueError):a._member_bytes(out.getvalue())


def test_determinism_and_tool_failure_cleanup(assets, monkeypatch):
    *_, root, path, showcase, repo, runtime = assets
    auth=assets[2]
    seen=[]
    def nondeterministic(directory,builder):
        seen.append(directory)
        assert builder.read_bytes()==auth.builder
        return directory.name.encode()
    with pytest.raises(ValueError,match='deterministic'):a._twice(root,auth,nondeterministic)
    assert len(set(seen))==2 and all(not x.exists() for x in seen)
    def broken(directory,builder):raise subprocess.TimeoutExpired(['fixture'], 1)
    with pytest.raises(subprocess.TimeoutExpired):a._twice(root,auth,broken)
    assert not list(root.iterdir())


def test_cli_private_output_no_overwrite(assets, capsys):
    data, shared, auth, root, path, showcase, _, runtime=assets
    d=root/'data.zip';d.write_bytes(data);out=root/'inner.pyz'
    args=['--baseline',str(path),'--baseline-sha256',p.sha(path.read_bytes()),'--showcase',str(showcase),'--runtime',str(runtime),'--scratch',str(root),'--output',str(out),'inner','--data',str(d),'--data-sha256',p.sha(data),'--shared',str(showcase/'shared.pyz'),'--shared-sha256',p.sha(shared)]
    assert a.main(args)==0
    result=json.loads(capsys.readouterr().out)
    assert result['structural_only'] is True and result['qualified'] is False and result['published'] is False
    before=out.read_bytes();assert result['sha256']==p.sha(before)
    assert a.main(args)==2 and out.read_bytes()==before
