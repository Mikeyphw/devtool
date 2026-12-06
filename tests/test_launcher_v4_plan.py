from pathlib import Path
import subprocess
import pytest
from dataclasses import replace
from devtool import ci24_profiles as ci
from devtool import launcher_v4_plan as planner


def git(r,*a):return subprocess.check_output(['git','-C',str(r),*a],text=True).strip()


@pytest.fixture
def repo(tmp_path,monkeypatch):
    r=tmp_path/'repo';r.mkdir();git(r,'init','-b','feature/plan');git(r,'config','user.name','Fixture');git(r,'config','user.email','fixture@example.invalid');git(r,'remote','add','origin','https://github.com/Mikeyphw/devtool.git')
    (r/'devtool').mkdir();(r/'tests').mkdir()
    (r/'devtool/a.py').write_text('VALUE=1\n');(r/'devtool/b.py').write_text('from . import a\n')
    for i in range(26):(r/f'tests/test_{i:02d}.py').write_text(('from devtool import b\n' if i<3 else '')+'def test_ok(): assert True\n')
    wf=r/'.github/workflows/devtool-full-repository-pytest.yml';wf.parent.mkdir(parents=True);wf.write_text('name: reviewed fixture\n')
    git(r,'add','.');git(r,'commit','-m','base');base=git(r,'rev-parse','HEAD')
    profile=replace(ci.DEVTOOL,pins=((str(wf.relative_to(r)),git(r,'rev-parse','HEAD:.github/workflows/devtool-full-repository-pytest.yml')),))
    monkeypatch.setitem(ci.PROFILES,'mikeyphw/devtool',profile)
    (r/'devtool/a.py').write_text('VALUE=2\n');(r/'tests/test_25.py').write_text('def test_changed(): assert True\n')
    git(r,'add','.');git(r,'commit','-m','post');return r,base,git(r,'rev-parse','HEAD')


def test_deterministic_complete_placement(repo):
    root,base,post=repo;kw={'mandatory':['tests/test_00.py'],'local_budget':3}
    first=planner.plan(root,base,post,**kw);assert first==planner.plan(root,base,post,**kw)
    assert first['affected_modules']==['tests/test_00.py','tests/test_01.py','tests/test_02.py','tests/test_25.py']
    profile=first['profile'];assert profile['local_pytest']==['tests/test_00.py','tests/test_01.py','tests/test_25.py']
    assert len(profile['hosted_pytest'])==23 and not set(profile['local_pytest'])&set(profile['hosted_pytest'])
    assert first['native_validation']['validation']['tests'][0]['command']==['python3','-B','-m','pytest','-x','-q',*profile['local_pytest']]
    assert first['hosted_acceptance']=='PENDING'


def test_no_unreviewed_or_oversized_placement(repo):
    root,base,post=repo
    with pytest.raises(ValueError,match='exceed'):planner.plan(root,base,post,mandatory=['tests/test_00.py'],local_budget=1)
    with pytest.raises(ValueError,match='mandatory'):planner.plan(root,base,post,mandatory=[],local_budget=3)
    (root/'devtool/a.py').write_text('dirty')
    with pytest.raises(RuntimeError,match='DIRTY'):planner.plan(root,base,post,mandatory=['tests/test_00.py'],local_budget=3)


def test_removed_module_and_test_are_postimage_aware(repo):
    root,base,post=repo
    git(root,'rm','devtool/a.py','tests/test_25.py');git(root,'commit','--amend','--no-edit')
    result=planner.plan(root,base,git(root,'rev-parse','HEAD'),mandatory=['tests/test_00.py'],local_budget=3)
    assert result['affected_modules']==['tests/test_00.py','tests/test_01.py','tests/test_02.py']
    assert result['native_validation']['changes']==[{'path':'devtool/a.py','action':'delete'},{'path':'tests/test_25.py','action':'delete'}]
    assert 'tests/test_25.py' not in result['profile']['hosted_pytest']+result['profile']['local_pytest']
    with pytest.raises(ValueError,match='mandatory'):
        planner.plan(root,base,git(root,'rev-parse','HEAD'),mandatory=['tests/test_25.py'],local_budget=3)
