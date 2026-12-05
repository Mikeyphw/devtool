"""The reviewed-merge carrier preserves Git objects and native session authority."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from devtool import launcher_v4_package as p, launcher_v4_merge as route
from devtool import native_merge_delivery as md, launcher_v4_native as native
from devtool import launcher_v4 as ui
from tests.test_native_merge_delivery import merge, git


def data(binding, bundle, **override):
    runtime = dict(repository='Mikeyphw/devtool', source_sha='1'*40, source_tree='2'*40,
                   module_blob='3'*40, schema_blob='4'*40,
                   runtime_compatibility={'major':3,'minimum':'3.2.1'})
    descriptor = dict(binding=binding, bundle_sha256=p.sha(bundle), devtool=runtime,
                      delivery=dict(base=binding['base_branch'],pr_title='Reviewed merge',pr_body='Exact reviewed Git ancestry.'))
    descriptor.update(override)
    return {'launcher.json':p.canonical(dict(project='Merge test',repository=binding['repository'])),
            'registry.json':p.canonical(dict(current='M16',entries=[dict(id='M16',predecessor=None,milestone='M16',post_tree=binding['merge_tree'])])),
            'roadmap.json':p.canonical(dict(id='Merge',revision='1',milestones=[dict(id='M16',title='Review upstream')])),
            'payloads/M16/reviewed-merge.json':p.canonical(descriptor),'payloads/M16/source.bundle':bundle}


@pytest.fixture
def carrier(merge,tmp_path):
    source,m=merge
    # Include real deletion and executable mode change in upstream history.
    git(source,'switch','upstream');(source/'root').unlink();(source/'upstream').chmod(0o755)
    git(source,'add','-A');git(source,'commit','-m','remove and chmod');up=git(source,'rev-parse','HEAD')
    git(source,'switch',m['branch']);git(source,'reset','--hard',m['base_commit']);git(source,'merge','--no-ff','-m','reviewed',up)
    m.update(upstream_commit=up,upstream_tree=git(source,'rev-parse',up+'^{tree}'),merge_commit=git(source,'rev-parse','HEAD'),merge_tree=git(source,'rev-parse','HEAD^{tree}'))
    bundle=tmp_path/'source.bundle';git(source,'bundle','create',str(bundle),'refs/heads/'+m['branch'],'^'+m['base_commit'])
    raw=p.build_data(data(m,bundle.read_bytes()),protocol=p.MERGE_SCHEMA)
    pkg=p.load_bytes(raw,p.sha(raw));path=tmp_path/'data.zip';path.write_bytes(raw)
    primary=tmp_path/'primary';subprocess.run(['git','clone','--no-local','--single-branch','--branch','main',str(source),str(primary)],check=True,capture_output=True)
    git(primary,'remote','set-url','origin','https://github.com/example/fork.git')
    runtime=tmp_path/'runtime';runtime.mkdir()
    return SimpleNamespace(source=source,m=m,bundle=bundle,raw=raw,pkg=pkg,path=path,primary=primary,dest=tmp_path/'candidate',runtime=runtime)


def args(c,action,*flags):
    return native.parser().parse_args([action,'--package',str(c.path),'--sha256',c.pkg.digest,'--repo',str(c.dest),'--runtime',str(c.runtime),
         '--runtime-commit','1'*40,'--runtime-tree','2'*40,'--result',str(c.dest.parent/'result.json'),*flags])


@pytest.fixture
def attested(carrier,monkeypatch):
    c=carrier;actual=route._git
    monkeypatch.setattr(route,'attest_runtime',lambda *a,**kw:SimpleNamespace(commit='1'*40,tree='2'*40))
    def git_pin(root,*a,**kw):
        if root==c.runtime:
            return {'1'*40+'^{tree}':'2'*40,'1'*40+':devtool/launcher_contract_v3.py':'3'*40,'1'*40+':devtool/core_cli_schema.json':'4'*40}[a[-1]]
        return actual(root,*a,**kw)
    monkeypatch.setattr(route,'_git',git_pin)
    return c


def test_distinct_protocol_and_strict_inventory(carrier):
    c=carrier;assert c.pkg.merge()[0]['binding']==c.m
    assert c.pkg.summary()['post_tree']==c.m['merge_tree']
    assert p.build_data(data(c.m,c.bundle.read_bytes()),protocol=p.MERGE_SCHEMA)==c.raw
    with pytest.raises(p.PackageError,match='overlay'):c.pkg.native()
    with pytest.raises(p.PackageError,match='standalone'):p.build_data(data(c.m,c.bundle.read_bytes()),protocol=p.MERGE_SCHEMA,predecessor='a'*64)
    bad=data(c.m,c.bundle.read_bytes());bad['unreviewed.py']=b'pass'
    with pytest.raises(p.PackageError,match='extraneous'):p.build_data(bad,protocol=p.MERGE_SCHEMA)
    with pytest.raises(p.PackageError,match='digest'):p.build_data(data(c.m,c.bundle.read_bytes(),bundle_sha256='0'*64),protocol=p.MERGE_SCHEMA)
    with pytest.raises(p.PackageError,match='archive SHA'):p.load_bytes(c.raw,'0'*64)


def test_preflight_is_read_only_and_requires_approvals(attested):
    c=attested;before=git(c.primary,'show-ref');flags=['--primary',str(c.primary)]
    rc,result=route.execute_merge(args(c,'diagnose',*flags),c.pkg)
    assert rc==0 and result['snapshot_only'] and not c.dest.exists()
    assert git(c.primary,'show-ref')==before
    assert subprocess.run(['git','-C',str(c.primary),'cat-file','-e',c.m['merge_commit']],capture_output=True).returncode!=0
    for options in ([],['--approve-apply'],['--approve-prepare']):
        with pytest.raises(ValueError,match='approv|preparation'):route.execute_merge(args(c,'lifecycle',*flags,*options),c.pkg)
        assert not c.dest.exists()
    assert git(c.primary,'show-ref')==before


def test_admission_and_continuation_preserve_exact_history(attested):
    c=attested;flags=['--primary',str(c.primary),'--approve-prepare','--approve-apply']
    rc,first=route.execute_merge(args(c,'lifecycle',*flags),c.pkg)
    assert rc==0 and first['operation']=='admitted-reviewed-merge'
    sid=first['session']['id'];assert first['session']['reviewed_merge']==c.m
    assert git(c.dest,'rev-list','--parents','-n','1','HEAD').split()==[c.m[k] for k in ('merge_commit','base_commit','upstream_commit')]
    assert not (c.dest/'root').exists() and git(c.dest,'ls-tree','HEAD','upstream').startswith('100755 ')
    rc,again=route.execute_merge(args(c,'lifecycle'),c.pkg)
    assert rc==0 and again['operation']=='continued' and again['session']['id']==sid and not again['operation_replayed']
    assert route.execute_merge(args(c,'status','--session-id',sid),c.pkg)[1]['head_sha']==c.m['merge_commit']
    for action in ('apply','adopt','recover'):
        with pytest.raises(ValueError,match='overlay'):route.execute_merge(args(c,action),c.pkg)
    (c.dest/'fork').write_text('dirty')
    with pytest.raises((ValueError,RuntimeError),match='DIRTY'):route.execute_merge(args(c,'lifecycle'),c.pkg)


def test_stale_base_refuses_before_mutation(attested):
    c=attested;git(c.primary,'config','user.email','test@example.invalid');git(c.primary,'config','user.name','Test')
    (c.primary/'new').write_text('advanced');git(c.primary,'add','new');git(c.primary,'commit','-m','advanced')
    with pytest.raises(ValueError,match='advanced'):route.execute_merge(args(c,'lifecycle','--primary',str(c.primary),'--approve-prepare','--approve-apply'),c.pkg)
    assert not c.dest.exists()


def test_pinned_bundle_graph_proof_refuses_wrong_parent(carrier):
    c=carrier;m=dict(c.m,upstream_commit=c.m['base_commit'],upstream_tree=c.m['base_tree'],base_commit=c.m['upstream_commit'],base_tree=c.m['upstream_tree'])
    with pytest.raises((ValueError,RuntimeError),match='parent'):
        with md.reviewed_bundle_objects(c.source,m,c.bundle,p.sha(c.bundle.read_bytes())):pass
