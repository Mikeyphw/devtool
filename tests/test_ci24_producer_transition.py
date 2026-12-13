"""Staged producer approval is not remote admission or qualification."""
from copy import deepcopy
import json

import pytest

from devtool import ci24_producer_transition as t, ci24_receiver as r, ci24_profiles as profiles
from devtool import launcher_v4_plan as planner, launcher_v4_native as native
from devtool.github_actions import GitHubActionsError
from devtool.launcher_v4_author import committed_delta
from tests.test_ci24_profiles import git, commit
from tests.test_ci24_receiver import make, admit, put


@pytest.fixture
def transition(tmp_path, monkeypatch):
    root, source, api, policy, path = make(tmp_path, monkeypatch, repo='Mikeyphw/dotcli', integrated=True)
    git(root, 'mv', 'config/tests.json', 'config/ci24-pytest-roster.json')
    policy['inventory']['roster'] = 'config/ci24-pytest-roster.json'
    put(root, r.DECLARATION, policy)
    base = commit(root); api.source = base
    path.write_bytes(r.canonical({**r._review_value(root, base, api.repo, policy), 'predecessor_sha256': None}))
    admit(root, base, api, path)
    put(root, 'tools/producer.py', b'# reviewed changed producer\n')
    put(root, 'tests/test_00.py', b'def test_case(): assert True\ndef test_extra(): assert True\n')
    roster = json.loads((root/'config/ci24-pytest-roster.json').read_text())
    roster['tests/test_00.py'].append('module00::test_extra')
    put(root, 'config/ci24-pytest-roster.json', roster)
    post = commit(root)
    return root, base, post, api, tmp_path/'transition.json'


def review(transition):
    root, base, post, api, path = transition
    record = t.candidate(root, base)
    path.write_bytes(r.canonical(record))
    return record


def stage(transition):
    record = review(transition)
    root, base, post, api, path = transition
    return record, t.stage(root, path, r.digest(path.read_bytes()), approved=True)


def plan(root, base, post):
    node = 'tests/test_00.py::test_extra'
    return planner.plan(root, base, post, mandatory=[node], local_budget=1, targeted=True, reasons={node:'immediate regression'})


def test_reviewed_transition_authoring_and_preflight(transition):
    root, base, post, api, path = transition
    with pytest.raises(GitHubActionsError, match='separate review'):
        plan(root, base, post)
    old = profiles.select(root, base, api.repo).binding()
    record, result = stage(transition)
    assert result['postimage_verified'] and not result['provider_admitted'] and not result['hosted_qualified']
    assert profiles.discover(root, post, api.repo)['status'] == 'SOURCE_DRIFT'
    assert profiles.select(root, base, api.repo).binding() == old
    result = plan(root, base, post)
    inventory, payload = committed_delta(root, base, post)
    manifest = {'source': {'source_sha': base, 'repository': api.repo}, 'inventory': inventory, 'plan': result['native_validation']}
    assert native.verify_profile_source(root, manifest, payload, result['profile'], dependencies=False)['hosted_acceptance'] == 'PENDING'
    provider = profiles.select(root, base, api.repo)
    assert t.verify_package(root, manifest, payload, provider, set(), tree=record['post_tree']) == (record['minimum_roster'], True)
    assert len(result['profile']['hosted_pytest']) == 24


def test_stage_on_base_then_validate_exact_payload(transition):
    root, base, post, api, path = transition
    record = review(transition)
    inventory, payload = committed_delta(root, base, post)
    git(root, 'checkout', '-b', 'feature/host', base)
    result = t.stage(root, path, r.digest(path.read_bytes()), approved=True)
    assert not result['postimage_verified'] and not result['provider_admitted']
    provider = profiles.select(root, base, api.repo)
    manifest = {'source': {'source_sha':base}, 'inventory':inventory}
    assert t.verify_package(root, manifest, payload, provider, set(), tree=record['post_tree'])[1]
    assert git(root, 'rev-parse', 'HEAD') == base
    assert git(root, 'status', '--porcelain') == ''
    assert t.stage(root, path, r.digest(path.read_bytes()), approved=True) == result
    changed = {**payload, 'tools/producer.py':b'# not reviewed\n'}
    with pytest.raises(GitHubActionsError):
        t.verify_package(root, manifest, changed, provider, set())


@pytest.mark.parametrize('fault', ['no_approval','wrong_digest','wrong_repo','wrong_tree','wrong_predecessor','lower_roster','changed_policy'])
def test_staging_refuses_unapproved_or_mismatched_reviews(transition, fault):
    root, base, post, api, path = transition
    record = review(transition)
    if fault == 'wrong_repo': record['repository'] = 'another/repo'
    if fault == 'wrong_tree': record['post_tree'] = '1'*40
    if fault == 'wrong_predecessor': record['base_review_sha256'] = '2'*64
    if fault == 'lower_roster': record['minimum_roster']['tests/test_00.py'] = ['module00::test_extra']
    if fault == 'changed_policy': record['policy_sha256'] = '3'*64
    path.write_bytes(r.canonical(record))
    with pytest.raises((GitHubActionsError, ValueError)):
        t.stage(root, path, '4'*64 if fault=='wrong_digest' else r.digest(path.read_bytes()), approved=fault!='no_approval')
    assert profiles.discover(root, post, api.repo)['status'] == 'SOURCE_DRIFT'


@pytest.mark.parametrize('fault', ['policy','delete_producer','reduce_tests','tamper_review','other_tree','incomplete_inventory'])
def test_preflight_refuses_scope_or_tree_drift(transition, fault):
    root, base, post, api, path = transition
    record, _ = stage(transition)
    provider = profiles.select(root, base, api.repo)
    inventory, payload = committed_delta(root, base, post); deleted=set(); tree=record['post_tree']
    if fault == 'policy': payload[r.DECLARATION] = b'{}'
    if fault == 'delete_producer': payload.pop('tools/producer.py'); deleted.add('tools/producer.py')
    if fault == 'reduce_tests':
        roster=deepcopy(record['minimum_roster']); roster['tests/test_00.py']=['module00::test_extra']; payload['config/ci24-pytest-roster.json']=r.canonical(roster)
    if fault == 'tamper_review':
        target=t._path(root,api.repo,base,tree); altered=deepcopy(record); altered['producers']['tools/producer.py']='9'*64; target.write_bytes(r.canonical(altered))
    if fault == 'other_tree': tree='1'*40
    if fault == 'incomplete_inventory': payload['tests/test_unlisted.py']=b'def test_x(): pass\n'
    with pytest.raises(GitHubActionsError): t.validate(root,base,provider,payload,deleted=deleted,tree=tree)


def test_promotion_waits_for_actual_remote_and_keeps_history(transition):
    root, base, post, api, path = transition
    record, _ = stage(transition); old=profiles.select(root,base,api.repo).binding()
    api.branch=git(root,'branch','--show-current'); api.source=base
    with pytest.raises(GitHubActionsError): t.promote(root,post,api.repo,api,pr_number=9,branch=api.branch)
    assert profiles.select(root,base,api.repo).binding()==old
    assert profiles.discover(root,post,api.repo)['status']=='SOURCE_DRIFT'
    api.source=post
    token=api._token; api._token=None
    with pytest.raises(GitHubActionsError,match='authenticated'): t.promote(root,post,api.repo,api,pr_number=9,branch=api.branch)
    api._token=token
    assert t.promote(root,post,api.repo,api,pr_number=9,branch=api.branch)['status']=='ADMITTED'
    assert t.promote(root,post,api.repo,api,pr_number=9,branch=api.branch)['status']=='ALREADY_ADMITTED'
    assert profiles.select(root,base,api.repo).binding()==old
    successor=profiles.select(root,post,api.repo)
    assert successor.roster==record['minimum_roster'] and successor.binding()!=old
    assert t.pending(root,post,api.repo)[1] is True
    assert plan(root,base,post)['hosted_acceptance']=='PENDING'


def test_unstaged_remote_source_cannot_promote(transition):
    root,base,post,api,path=transition
    api.source=post
    assert t.promote(root,post,api.repo,api,pr_number=9,branch='main') is None
    assert profiles.discover(root,post,api.repo)['status']=='SOURCE_DRIFT'


def test_native_watch_promotes_before_normal_tracker(transition, monkeypatch):
    from types import SimpleNamespace
    from devtool import qualification_workflows as q
    root, base, post, api, path = transition
    stage(transition)
    api.source = post; api.branch = git(root, 'branch', '--show-current')
    record = {'source_binding':'matching', 'head_sha':post, 'head':api.branch,
              'repository':api.repo, 'base':'main', 'base_repository':api.repo,
              'head_repository':api.repo, 'remote_verified':True,
              'pr':{'number':9,'head_sha':post,'head':api.branch,'base':'main',
                    'base_repository':api.repo,'head_repository':api.repo}}
    monkeypatch.setattr(native, 'bound_session', lambda *_a: deepcopy(record))
    monkeypatch.setattr(q, '_client', lambda _root: (api,api.repo))
    calls=[]
    def observe(root, **kwargs):
        assert profiles.discover(root, post, api.repo)['status']=='REVIEWED_SOURCE'
        assert kwargs['approved'] is False and kwargs['pr_number']==9
        calls.append(kwargs)
        return {'source_sha':post,'pr_number':9,'repository':api.repo,'event':'pull_request','ci_verified':False}
    monkeypatch.setattr(q, 'ci24_track', observe)
    args=SimpleNamespace(ci24_checks=1,interval=1)
    rc, result=native._ci24(root,'1'*32,args,False)
    assert rc==3 and not result['ci_verified'] and len(calls)==1
    assert native._ci24(root,'1'*32,args,False)[0]==3 and len(calls)==2


def test_no_admission_on_native_remote_binding_failure(transition, monkeypatch):
    from types import SimpleNamespace
    from devtool import qualification_workflows as q
    root,base,post,api,path=transition
    stage(transition)
    api.source=post
    record={'source_binding':'matching','head_sha':post,'head':'main','repository':api.repo,
            'remote_verified':False,'pr':{'number':9,'head_sha':post}}
    monkeypatch.setattr(native,'bound_session',lambda *_a: deepcopy(record))
    monkeypatch.setattr(q,'_client',lambda *_a: pytest.fail('must not acquire remote client'))
    monkeypatch.setattr(q,'ci24_track',lambda *_a,**_kw: pytest.fail('must not track'))
    with pytest.raises(ValueError,match='remote source/PR not verified'):
        native._ci24(root,'1'*32,SimpleNamespace(ci24_checks=1,interval=1),False)
    assert profiles.discover(root,post,api.repo)['status']=='SOURCE_DRIFT'


def test_approval_cli_refuses_missing_explicit_approval(transition):
    root,base,post,api,path=transition
    review(transition)
    with pytest.raises(SystemExit) as ex:
        t.main(['stage','--repo',str(root),'--review',str(path),'--review-sha256',r.digest(path.read_bytes())])
    assert ex.value.code==2
    assert profiles.discover(root,post,api.repo)['status']=='SOURCE_DRIFT'
