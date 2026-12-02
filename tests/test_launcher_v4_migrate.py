"""Migration preserves the original native validation and exact source."""
from __future__ import annotations
import copy
import subprocess
import pytest
from devtool import launcher_contract_v3 as v3, launcher_v4_package as p
from devtool.launcher_v4_migrate import convert
from devtool.launcher_v4_native import verify_profile_source


def git(repo,*args):
    return subprocess.check_output(['git','-C',str(repo),*args],text=True).strip()


def profile(key='iceravenx-b05-v1'):
    return {'schema':p.RECIPE_SCHEMA,'recipe':key,'dependencies':[],
            'local_pytest':[],'hosted_pytest':[],'hosted_provider':'none'}


@pytest.fixture
def source(tmp_path):
    repo=tmp_path/'source';repo.mkdir();git(repo,'init','-b','main')
    git(repo,'config','user.email','fixture@example.invalid');git(repo,'config','user.name','Fixture')
    git(repo,'remote','add','origin','https://github.com/Mikeyphw/IceravenX.git')
    (repo/'tests').mkdir();(repo/'tools').mkdir()
    (repo/'tests/test_fixture.py').write_text('import unittest\nclass TestFixture(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n')
    (repo/'tests/__init__.py').write_bytes(b'')
    (repo/'tools/qa.py').write_text('import sys\nassert sys.argv[1:]==["fast","--require-policy"]\n')
    (repo/'value.txt').write_text('old\n');git(repo,'add','.');git(repo,'commit','-m','base')
    base=git(repo,'rev-parse','HEAD');tree=git(repo,'rev-parse','HEAD^{tree}');blob=git(repo,'rev-parse','HEAD:value.txt')
    git(repo,'switch','-c','feature/migration');(repo/'value.txt').write_text('new\n');git(repo,'add','.');git(repo,'commit','-m','post')
    manifest={'schema':'devtool.launcher-contract.v3','name':'migration-test',
              'source':{'repository':'Mikeyphw/IceravenX','branch':'feature/migration','source_sha':base,'source_tree':tree},
              'devtool':{'repository':'Mikeyphw/devtool','source_sha':'d'*40,'source_tree':'e'*40,'schema_blob':'f'*40,'module_blob':'1'*40,'runtime_compatibility':{'major':3,'minimum':'3.2.1'},'bootstrap_profile':'native-terminal-v1'},
              'plan':p.validation_profile(profile(),'Mikeyphw/IceravenX',[{'path':'value.txt','action':'modify'}]),
              'inventory':[{'path':'value.txt','action':'modify','source_blob_sha':blob,'payload_sha256':p.sha(b'new\n')}],
              'delivery':{'base':'main','commit_message':'post','pr_title':'Migration','pr_body':''},
              'limitations':dict.fromkeys(('release_qualified','device_qualified','auto_merge_permitted','local_gradle_permitted'),False),'artifact_metadata':[]}
    original=tmp_path/'original.pyz'
    def write(m=manifest):
        original.write_bytes(v3.zip_bytes({'__main__.py':v3.bootstrap_content(m['devtool']).encode(),'manifest.json':p.canonical(m),'payload/value.txt':b'new\n'}))
    write()
    return repo, original, manifest, write


def migrate(repo,original,**kw):
    args={'digest':p.sha(original.read_bytes()),'post':git(repo,'rev-parse','HEAD'),'recipe':'iceravenx-b05-v1',
          'project':'IceravenX','roadmap':{'id':'migration','revision':'1','milestones':[{'id':'M1','title':'Migration'}]},'entry':'one','milestone':'M1'}
    return convert(repo,original,**{**args,**kw})


def test_real_original_migration_deterministic(source):
    repo,original,manifest,_=source;before=original.read_bytes();head=git(repo,'rev-parse','HEAD')
    raw=migrate(repo,original);assert raw==migrate(repo,original)
    package=p.load_bytes(raw,p.sha(raw));assert package.native()==(manifest,{'value.txt':b'new\n'})
    assert p.strict_json(package.members['manifest.json'])['launcher_compatibility']['minimum']=='4.3.0'
    assert original.read_bytes()==before and git(repo,'rev-parse','HEAD')==head and not git(repo,'status','--porcelain')
    assert '__main__.py' not in package.members
    members=p.zip_members(raw);meta=p.strict_json(members['manifest.json']);meta['launcher_compatibility']['minimum']='4.2.0';members['manifest.json']=p.canonical(meta)
    bad=p.archive_bytes(members)
    with pytest.raises(ValueError):p.load_bytes(bad,p.sha(bad))


@pytest.mark.parametrize('patch',[{'recipe':'unknown'},{'hosted_provider':'devtool-ci24-v1'},{'dependencies':['pytest']},{'local_pytest':['tests/test_fixture.py']},{'command':['sh','-c','true']}])
def test_recipe_rejects_downgrade(patch):
    with pytest.raises(ValueError):p.validation_profile({**profile(),**patch},'Mikeyphw/IceravenX',[])


def test_recipe_rejects_cross_repository_and_missing_coverage():
    with pytest.raises(ValueError,match='repository'):p.validation_profile(profile(),'Mikeyphw/Other',[])
    with pytest.raises(ValueError,match='coverage'):p.validation_profile(profile(),'Mikeyphw/IceravenX',[{'path':'other/test_missing.py','action':'add'}])


@pytest.mark.parametrize('bad',['digest','post','plan','repo'])
def test_migration_refuses_mismatch(source,bad):
    repo,original,manifest,write=source;options={}
    if bad=='digest':options['digest']='0'*64
    if bad=='post':options['post']=manifest['source']['source_sha']
    if bad=='plan':
        m=copy.deepcopy(manifest);m['plan']['validation']['tests'].pop();write(m)
    if bad=='repo':git(repo,'remote','set-url','origin','https://github.com/example/other.git')
    with pytest.raises((ValueError,RuntimeError)):migrate(repo,original,**options)


def test_recipe_source_absent(source):
    repo,_,manifest,_=source;bad=copy.deepcopy(manifest)
    git(repo,'rm','-r','tests','tools');git(repo,'commit','-m','remove checks')
    bad['source']['source_sha']=git(repo,'rev-parse','HEAD')
    with pytest.raises(ValueError,match='script absent'):verify_profile_source(repo,bad,{'value.txt':b'new\n'},profile())


def test_reviewed_test_roster_copy_not_mutable():
    plan=p.recipe_tests(profile(),'Mikeyphw/IceravenX');plan[0]['command'].clear()
    assert p.recipe_tests(profile(),'Mikeyphw/IceravenX')[0]['command']==['python3','-B','tools/qa.py','fast','--require-policy']


def forward_profile(**kw):
    return {'schema':p.FORWARD_SCHEMA,'recipe':None,'dependencies':[],
            'local_unittest':['tests/test_fixture.py'],'local_pytest':[],
            'hosted_pytest':[],'hosted_provider':'none',**kw}


@pytest.mark.parametrize('patch',[{'local_unittest':[]},{'local_unittest':['../tests/test_fixture.py']},
    {'local_unittest':['tests/test_fixture.py::TestFixture']},{'local_unittest':['tests/test_fixture.py','tests/test_fixture.py']},
    {'local_unittest':['tests/test_fixture.py;sh']},{'recipe':'not-reviewed'},
    {'hosted_pytest':['tests/test_fixture.py']},{'dependencies':['os']},{'command':['sh','-c','true']}])
def test_forward_profile_rejects_unsafe_or_downgraded_validation(patch):
    with pytest.raises(ValueError):p.validation_profile(forward_profile(**patch),'example/project',[])


def test_forward_recipe_preserves_baseline_and_changed_module_coverage():
    conf=forward_profile(recipe='iceravenx-b05-v1',local_unittest=['new_checks/test_new.py'])
    changes=[{'path':'new_checks/test_new.py','action':'add'}]
    tests=p.forward_tests(conf,'Mikeyphw/IceravenX',changes)
    assert tests[:2]==p.recipe_tests(profile(),'Mikeyphw/IceravenX')
    assert tests[-1]['command']==['python3','-B','-c',p.UNIT_BOOT,'new_checks/test_new.py']
    assert all(t['required'] for t in tests)
    with pytest.raises(ValueError,match='coverage'):
        p.forward_tests(conf,'Mikeyphw/IceravenX',[{'path':'new_checks/test_other.py','action':'add'}])
    with pytest.raises(ValueError,match='repository'):
        p.forward_tests(conf,'example/project',changes)


def test_forward_runtime_compatibility():
    p.require_forward_runtime("VERSION = '4.4.0'")
    for version in ('4.3.0','5.0.0','invalid'):
        with pytest.raises(ValueError):p.require_forward_runtime(f"VERSION = '{version}'")


@pytest.mark.parametrize('body,expected',[
    ('import unittest\nclass Test(unittest.TestCase):\n def test_ok(self): self.assertTrue(True)\n',0),
    ('import unittest\nclass Test(unittest.TestCase):\n def test_fail(self): self.assertTrue(False)\n',1),
    ('import unittest\n',1),
    ('import unittest\nclass Test(unittest.TestCase):\n @unittest.skip("skip")\n def test_skip(self): pass\n',1),
])
def test_forward_unittest_actual_results(tmp_path,body,expected):
    import sys
    (tmp_path/'qa').mkdir();(tmp_path/'qa/__init__.py').write_bytes(b'')
    (tmp_path/'qa/test_value.py').write_text(body)
    result=subprocess.run([sys.executable,'-B','-c',p.UNIT_BOOT,'qa/test_value.py'],cwd=tmp_path,capture_output=True)
    assert result.returncode==expected,result.stderr
