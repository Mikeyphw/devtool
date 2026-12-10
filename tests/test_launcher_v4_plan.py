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


def test_targeted_placement_preserves_complete_hosted_roster(repo):
    root,base,post=repo
    node='tests/test_00.py::test_ok'
    kwargs=dict(mandatory=[node],local_budget=3,targeted=True,reasons={node:'Immediate changed behavior smoke check'})
    result=planner.plan(root,base,post,**kwargs)
    assert result==planner.plan(root,base,post,**kwargs)
    profile=result['profile']
    assert profile['local_pytest']==[node]
    assert profile['hosted_pytest']==[f'tests/test_{i:02d}.py' for i in range(26)]
    assert result['local_selector_count']==1 and result['hosted_module_count']==26
    assert result['local_reasons']==kwargs['reasons']
    assert result['local_argv']==['python3','-B','-m','pytest','-x','-q',node]
    assert result['hosted_acceptance']=='PENDING'
    assert result['native_validation']['validation']['rollback_on_failure'] is True


@pytest.mark.parametrize('selector,reason,error',[
    ('tests/test_00.py','local safety','exact pytest'),
    ('tests/test_00.py::test_unknown','local safety','function missing'),
    ('tests/test_00.py::test_ok[extra]','local safety','exact pytest'),
    ('tests/test_99.py::test_ok','local safety','module missing'),
    ('tests/test_00.py::test_ok','','explicit bounded'),
    ('tests/test_00.py::test_ok','bad\nreason','explicit bounded'),
])
def test_targeted_placement_refuses_unreviewed_selectors(repo,selector,reason,error):
    root,base,post=repo
    with pytest.raises(ValueError,match=error):
        planner.plan(root,base,post,mandatory=[selector],local_budget=1,targeted=True,reasons={selector:reason})


def test_targeted_budget_and_reason_roster_are_strict(repo):
    root,base,post=repo
    nodes=['tests/test_00.py::test_ok','tests/test_01.py::test_ok']
    with pytest.raises(ValueError,match='exceed'):
        planner.plan(root,base,post,mandatory=nodes,local_budget=1,targeted=True,reasons=dict.fromkeys(nodes,'local safety'))
    with pytest.raises(ValueError,match='explicit bounded'):
        planner.plan(root,base,post,mandatory=nodes,local_budget=2,targeted=True,reasons={nodes[0]:'local safety'})


def test_large_hosted_roster_uses_bound_bulk_inventory(repo,monkeypatch):
    from devtool import launcher_v4_native as native, launcher_v4_package as package
    root,base,post=repo
    node='tests/test_00.py::test_ok'
    result=planner.plan(root,base,post,mandatory=[node],local_budget=1,targeted=True,reasons={node:'local safety'})
    profile=result['profile']; native_plan=result['native_validation']
    manifest={'source':{'source_sha':base,'repository':'Mikeyphw/devtool'},'plan':native_plan}
    payload={'tests/test_25.py':ci.blob(root,post,'tests/test_25.py')}
    monkeypatch.setattr(native,'CI24_BLOBS',dict(ci.profile_for('Mikeyphw/devtool').pins))
    calls=[]; original=native._git
    def checked(root,*args):
        calls.append(args)
        return original(root,*args)
    monkeypatch.setattr(native,'_git',checked)
    placement=native.verify_profile_source(root,manifest,payload,profile,dependencies=False)
    assert placement['local_selectors']==[node] and placement['local_argv']==result['local_argv']
    assert placement['hosted_modules']==26 and placement['hosted_acceptance']=='PENDING'
    assert placement['hosted_roster_sha256']==package.sha(package.canonical(profile['hosted_pytest']))
    assert not any(args[0]=='ls-tree' for args in calls),calls
    profile['hosted_pytest'].append('tests/test_missing.py')
    with pytest.raises(ValueError,match='missing from reviewed postimage'):
        native.verify_profile_source(root,manifest,payload,profile,dependencies=False)


@pytest.fixture
def dotcli_review(tmp_path, monkeypatch):
    from tests.test_ci24_receiver import make, admit, put
    from devtool import ci24_receiver as receiver
    root, _, api, policy, path = make(tmp_path, monkeypatch, repo='Mikeyphw/dotcli', integrated=True)
    # A committed declaration is not sufficient: explicitly admit the exact
    # review with the existing receiver's authenticated fixture API.
    git(root, 'mv', 'config/tests.json', 'config/ci24-pytest-roster.json')
    policy['inventory']['roster'] = 'config/ci24-pytest-roster.json'
    put(root, receiver.DECLARATION, policy)
    git(root, 'add', '.'); git(root, 'commit', '-m', 'reviewed declaration')
    base = git(root, 'rev-parse', 'HEAD'); api.source = base
    path.write_bytes(receiver.canonical({**receiver._review_value(root, base, api.repo, policy), 'predecessor_sha256': None}))
    admit(root, base, api, path)
    put(root, 'dotcli/core.py', b'VALUE = 1\n')
    put(root, 'tests/test_00.py', b'def test_case(): assert True\ndef test_immediate(): assert True\n')
    import json
    roster = json.loads((root/'config/ci24-pytest-roster.json').read_text())
    roster['tests/test_00.py'].append('module00::test_immediate')
    put(root, 'config/ci24-pytest-roster.json', roster)
    git(root, 'add', '.'); git(root, 'commit', '-m', 'successor')
    return root, base, git(root, 'rev-parse', 'HEAD')


def test_dotcli_targeted_placement_and_native_prospective_verification(dotcli_review):
    from devtool import launcher_v4_native as native, launcher_v4_package as package
    from devtool.launcher_v4_author import committed_delta
    root, base, post = dotcli_review
    node = 'tests/test_00.py::test_immediate'
    result = planner.plan(root, base, post, mandatory=[node], local_budget=1, targeted=True, reasons={node:'Immediate local safety'})
    profile = result['profile']
    assert profile['hosted_provider'] == package.DOTCLI_CI24_PROVIDER
    assert len(profile['hosted_pytest']) == 24
    assert result['hosted_workflow'] == 'ci.yml'
    assert result['local_argv'] == ['python3','-B','-m','pytest','-x','-q',node]
    _, payload = committed_delta(root, base, post)
    manifest = {'source': {'source_sha': base, 'repository': 'Mikeyphw/dotcli'}, 'plan': result['native_validation']}
    placement = native.verify_profile_source(root, manifest, payload, profile, dependencies=False)
    assert placement['hosted_acceptance'] == 'PENDING' and placement['local_required'] == 1


@pytest.mark.parametrize('fault', ['missing_review', 'incomplete_roster', 'producer_drift', 'missing_node', 'whole_module', 'other_repository', 'case_reduction'])
def test_dotcli_hosted_placement_refuses_downgrade(dotcli_review, fault):
    import json
    from devtool import launcher_v4_native as native, launcher_v4_package as package, ci24_receiver as receiver
    from devtool.launcher_v4_author import committed_delta
    root, base, post = dotcli_review
    node = 'tests/test_00.py::test_immediate'
    result = planner.plan(root, base, post, mandatory=[node], local_budget=1, targeted=True, reasons={node:'Immediate local safety'})
    profile = result['profile']
    repository = 'Mikeyphw/dotcli'
    inventory, payload = committed_delta(root, base, post)
    changes = [{'path': item['path'], 'action': item['action']} for item in inventory]
    if fault == 'missing_review': receiver._review_path(root,repository).unlink()
    elif fault == 'incomplete_roster': profile['hosted_pytest'].pop()
    elif fault == 'producer_drift': payload['tools/producer.py'] = b'# unauthorized producer change'
    elif fault == 'missing_node': profile['local_pytest'] = ['tests/test_00.py::test_nonexistent']
    elif fault == 'whole_module': profile['local_pytest'] = ['tests/test_00.py']
    elif fault == 'other_repository': repository = 'unknown/consumer'
    elif fault == 'case_reduction':
        roster = json.loads(payload['config/ci24-pytest-roster.json'])
        roster['tests/test_00.py'] = ['module00::test_immediate']
        payload['config/ci24-pytest-roster.json'] = receiver.canonical(roster)
    with pytest.raises(ValueError):
        manifest = {'source': {'source_sha': base, 'repository': repository}, 'plan': package.validation_profile(profile, repository, changes)}
        native.verify_profile_source(root, manifest, payload, profile, dependencies=False)


def test_dotcli_placement_requires_independent_runtime_capability():
    from devtool import launcher_v4_package as package
    with pytest.raises(ValueError, match='capability unavailable'):
        package.require_dotcli_placement_runtime("VERSION = '4.5.0'\n")
    package.require_dotcli_placement_runtime("NATIVE_DOTCLI_PLACEMENT = 'devtool.dotcli-ci24-placement.v1'\n")
