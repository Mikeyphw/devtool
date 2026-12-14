"""HF04: real Git composition/ref recovery, and a separate native apply fixture."""
from __future__ import annotations

import copy
import subprocess
from pathlib import Path

import pytest

from devtool import git_campaign as campaign, git_campaign_lanes as lanes
from devtool import git_campaign_integration as integration
from devtool import milestone_ledger as ledger, milestone_roadmap as structured
from tests.test_qre38_campaign_lanes import registered, repo, git, runtime, start, refs  # noqa: F401

CID = 'integration-test'
GATES = ['source', 'integration', 'hosted']


def _append(root, milestone, name):
    doc = ledger.parse((root / ledger.LEDGER).read_bytes())
    row = copy.deepcopy(doc['records'][-1]); row.update(milestone=milestone, base=git(root, 'rev-parse', 'HEAD'), next=None)
    for item in row['roadmap']:
        if item['id'] == milestone:
            item['implementation'] = 'SOURCE_COMPLETE'
    file = root / 'tests' / f'test_{name}.py'
    file.write_text(f'def test_{name}():\n    assert True\n')
    row['regression'] = [{'path': f'tests/test_{name}.py', 'sha256': ledger.digest(file.read_bytes()), 'scope': 'Fixture source'}]
    doc['records'].append(row)
    (root / ledger.LEDGER).write_bytes(structured.canonical(doc))
    git(root, 'add', '.'); git(root, 'commit', '-qm', f'Fixture {milestone}')
    return doc


def _synthetic_checkpoint(state, lane_id, root, milestone):
    """Seed *fixture-only* native metadata; not a native acceptance test."""
    old = state; new = copy.deepcopy(old); new.pop('digest')
    lane = lanes._lane(new, lane_id); tip = lane['generations'][-1]
    work = lanes._worktree(root); gen = tip['generation'] + 1
    receipt = {'milestone': milestone, 'commit': work['source_sha'], 'tree': work['source_tree'], 'source_commit': tip['commit']}
    lane['generations'].append(lanes.sealed({'campaign_id': CID, 'lane_id': lane_id, 'generation': gen,
        'parent_digest': tip['digest'], 'commit': work['source_sha'], 'tree': work['source_tree'],
        'milestone': milestone, 'increment_id': milestone, 'planned_milestones': [milestone],
        'native': {'package_sha256': '1'*64, 'receipt': receipt, 'execution_note_sha256': '', 'validation_run_ids': []},
        'changes': lanes._changed_inventory(root, tip['commit'], work['source_sha'])}))
    new.update(revision=old['revision']+1, previous_digest=old['digest'])
    return lanes._transition(Path(old['primary']['root']), old, lanes.sealed(new), checked_worktrees=[old['primary'], work])


@pytest.fixture
def completed(registered):
    root, left, right, spec = registered
    for lane in spec:
        lane['scope'] = {'known': True, 'reads': [], 'writes': ['docs', 'tests'], 'resources': []}
    state = start(registered, CID)
    _append(left, 'QRE41', 'left'); state = _synthetic_checkpoint(state, 'left', left, 'QRE41')
    _append(right, 'QRE43', 'right'); state = _synthetic_checkpoint(state, 'right', right, 'QRE43')
    return root, left, right, state


def _prepare(root, proposal, name='combined'):
    dest = root.parent / name
    result = campaign.prepare_lane_integration(CID, proposal=proposal, plan_sha256=proposal['digest'],
                                               destination=dest, branch=f'feature/{name}', approved=True)
    assert result['disposition'] == 'MATCHING'
    return dest


def _merge(root, lane):
    # Real Git merge in the separately registered candidate checkout.
    git(root, 'merge', '--no-ff', '-m', 'Reviewed lane composition', lane)
    return git(root, 'rev-parse', 'HEAD')


def _combine(root, proposal, left, right, *, name='combined', lose=False):
    dest = _prepare(root, proposal, name)
    first = _merge(dest, git(left, 'rev-parse', 'HEAD'))
    result = subprocess.run(['git', '-C', str(dest), 'merge', '--no-ff', '--no-commit', git(right, 'rev-parse', 'HEAD')],
                            capture_output=True, check=False)
    assert result.returncode == 1 and 'CONFLICT' in result.stdout.decode()
    a = ledger.parse((left / ledger.LEDGER).read_bytes()); b = ledger.parse((right / ledger.LEDGER).read_bytes())
    a['records'].append(b['records'][-1])
    combined = copy.deepcopy(a['records'][-1]); combined.update(milestone='QRE44', base=first, next=None)
    for item in combined['roadmap']:
        if item['id'] == 'QRE41' and not lose:
            item['implementation'] = 'SOURCE_COMPLETE'
    a['records'].append(combined)
    (dest / ledger.LEDGER).write_bytes(structured.canonical(a))
    git(dest, 'add', '.'); git(dest, 'commit', '-qm', 'Resolve parallel ledger histories')
    return dest, [first, git(dest, 'rev-parse', 'HEAD')]


def _plan(selected=None):
    return campaign.plan_lane_integration(CID, selected_lanes=selected or ['left', 'right'], required_gates=GATES)


def _review(proposal, dest, commits):
    return campaign.review_lane_integration(CID, proposal=proposal, candidate_root=dest, merge_commits=commits)


def _publish(proposal, dest, commits, *, pin=None):
    review = _review(proposal, dest, commits)
    return campaign.publish_lane_integration(CID, proposal=proposal, candidate_root=dest, merge_commits=commits,
                                             review_sha256=pin or review['digest'], approved=True)


def test_two_lane_integration_and_rollback(completed):
    root, left, right, state = completed
    before = refs(root)
    proposal = _plan()
    assert proposal == _plan() and refs(root) == before and not integration._path(CID).exists()
    assert proposal['scope_conflicts'] and not proposal['qualification_verified']
    dest, commits = _combine(root, proposal, left, right)
    review = _review(proposal, dest, commits)
    assert review['steps'][1]['ledger_continuity']['source_continuity']
    assert {r['path'] for r in review['steps'][1]['resolutions']} == {ledger.LEDGER}
    assert {x['path'] for x in review['changes']} == {ledger.LEDGER, 'tests/test_left.py', 'tests/test_right.py'}
    assert not review['qualification_verified'] and not review['native_delivery_authorized']
    with pytest.raises(campaign.GitCampaignError, match='review pin'):
        _publish(proposal, dest, commits, pin='0'*64)
    assert refs(root) == before
    result = _publish(proposal, dest, commits)
    assert result['candidate']['commit'] == commits[-1] and result['refs_match'] and not result['primary_mutated']
    assert all(row['source_included'] for row in result['remaining_lanes'])
    assert result['remaining_lanes'][0]['review_required']  # QRE42 still pending.
    assert campaign.inspect_lane_campaign(CID)['state'] == state
    assert git(root, 'rev-parse', 'HEAD') == state['primary']['source_sha']
    assert git(left, 'rev-parse', 'HEAD') == state['lanes'][0]['generations'][-1]['commit']
    assert git(right, 'rev-parse', 'HEAD') == state['lanes'][1]['generations'][-1]['commit']
    with pytest.raises(campaign.GitCampaignError, match='already integrated'):
        _plan(['left'])
    with pytest.raises(campaign.GitCampaignError, match='REAUTHOR_REQUIRED'):
        campaign.plan_lane_execution(CID)
    rolled = campaign.rollback_lane_integration(CID, state_sha256=result['state']['digest'], approved=True)
    assert rolled['state']['active'] is None and rolled['state']['revision'] == 2
    assert rolled['candidate']['commit'] == state['primary']['source_sha']
    assert git(root, 'rev-parse', integration._ref(CID, 'generations/1')) == commits[-1]
    assert git(dest, 'rev-parse', 'HEAD') == commits[-1]
    assert all(line in refs(root).splitlines() for line in before.splitlines())
    assert campaign.inspect_lane_campaign(CID)['state'] == state


def test_incremental_private_integration(completed):
    root, left, right, _ = completed
    p = _plan(['left']); dest = _prepare(root, p)
    first = _merge(dest, git(left, 'rev-parse', 'HEAD'))
    r = _publish(p, dest, [first]); assert r['state']['active'] == 1
    p2 = _plan(['right']); assert p2['base']['commit'] == first
    # A separately prepared successor starts at the retained integrated commit.
    next_dest = _prepare(root, p2, 'combined2')
    result = subprocess.run(['git','-C',str(next_dest),'merge','--no-ff','--no-commit',git(right,'rev-parse','HEAD')],capture_output=True)
    assert result.returncode == 1
    a = ledger.parse((left / ledger.LEDGER).read_bytes()); b = ledger.parse((right / ledger.LEDGER).read_bytes())
    a['records'].append(b['records'][-1]); row = copy.deepcopy(a['records'][-1]); row.update(milestone='QRE44',base=first,next=None)
    next(x for x in row['roadmap'] if x['id']=='QRE41')['implementation']='SOURCE_COMPLETE'
    a['records'].append(row); (next_dest/ledger.LEDGER).write_bytes(structured.canonical(a))
    git(next_dest,'add','.'); git(next_dest,'commit','-qm','Retain both lane histories')
    second = git(next_dest,'rev-parse','HEAD'); r2 = _publish(p2,next_dest,[second]); assert r2['state']['active']==2
    rolled=campaign.rollback_lane_integration(CID,state_sha256=r2['state']['digest'],approved=True)
    assert rolled['candidate']['commit']==first and rolled['state']['revision']==3
    assert git(root,'rev-parse',integration._ref(CID,'generations/2'))==second


@pytest.mark.parametrize('fault', ['duplicate', 'foreign', 'gate', 'stale', 'unreviewed', 'dirty', 'wrong-parent', 'lost-status', 'extra-ref'])
def test_refusal_controls(completed, fault):
    root, left, right, state = completed
    before = refs(root)
    if fault == 'duplicate':
        with pytest.raises(campaign.GitCampaignError): _plan(['left', 'left'])
    elif fault == 'foreign':
        with pytest.raises(campaign.GitCampaignError): _plan(['foreign'])
    elif fault == 'gate':
        with pytest.raises(campaign.GitCampaignError): campaign.plan_lane_integration(CID, selected_lanes=['left'], required_gates=['source'])
    elif fault == 'stale':
        p = _plan(['left']); git(root,'commit','--allow-empty','-qm','Primary drift')
        with pytest.raises(campaign.GitCampaignError): _prepare(root,p)
    elif fault == 'unreviewed':
        p = _plan(['left'])
        with pytest.raises(campaign.GitCampaignError): campaign.prepare_lane_integration(CID,proposal=p,plan_sha256='0'*64,destination=root.parent/'candidate',branch='feature/candidate',approved=True)
    elif fault == 'dirty':
        (left/'dirty').write_text('preserve')
        with pytest.raises(RuntimeError): _plan(['left'])
        assert (left/'dirty').read_text()=='preserve'
    elif fault == 'wrong-parent':
        p=_plan(['left']); dest=_prepare(root,p); merged=_merge(dest,git(right,'rev-parse','HEAD'))
        with pytest.raises(campaign.GitCampaignError,match='two-parent'): _review(p,dest,[merged])
    elif fault == 'lost-status':
        p=_plan(); dest,commits=_combine(root,p,left,right,lose=True)
        with pytest.raises(ledger.LedgerError,match='loses completed'): _review(p,dest,commits)
    else:
        git(root,'update-ref',integration._ref(CID,'unexpected'),state['primary']['source_sha'])
        with pytest.raises(campaign.GitCampaignError,match='refs differ'): _plan(['left'])
        git(root,'update-ref','-d',integration._ref(CID,'unexpected'))
    assert refs(root)==before and not integration._path(CID).exists() and not integration._pending(CID).exists()


@pytest.mark.parametrize('when', ['before', 'after', 'after-state'])
def test_integration_interruption_recovery(completed, monkeypatch, when):
    root,left,_,state=completed; p=_plan(['left']); dest=_prepare(root,p); commits=[_merge(dest,git(left,'rev-parse','HEAD'))]
    original=lanes._git; archive=integration._archive
    def interrupted(root,*args,**kw):
        if args[0]=='update-ref':
            if when=='after': original(root,*args,**kw)
            raise OSError('interrupted fixture')
        return original(root,*args,**kw)
    with monkeypatch.context() as patch:
        if when=='after-state':
            def stop(*_args): raise OSError('interrupted fixture')
            patch.setattr(integration,'_archive',stop)
        else:
            patch.setattr(lanes,'_git',interrupted)
        with pytest.raises(OSError,match='interrupted'): _publish(p,dest,commits)
    assert integration._pending(CID).exists()
    before=refs(root); journal=lanes._read(integration._pending(CID))
    with pytest.raises(campaign.GitCampaignError,match='reconciliation'):
        campaign.plan_lane_execution(CID)
    result=campaign.reconcile_lane_integration(CID,journal_sha256=journal['digest'],approved=True)
    assert result['status']==('OBSERVED_NO_REF_EFFECT' if when=='before' else 'OBSERVED_COMMITTED_REFS')
    assert not result['replay_authorized'] and refs(root)==before and not integration._pending(CID).exists()
    assert campaign.inspect_lane_campaign(CID)['state']==state
    assert result['integration']['state']['active']==(None if when=='before' else 1)


def test_mode_and_unexpected_change_inventory(completed):
    root,left,_,_=completed;p=_plan(['left']);dest=_prepare(root,p)
    git(dest,'merge','--no-ff','--no-commit',git(left,'rev-parse','HEAD'))
    (dest/'extra.txt').write_text('requires independent review')
    (dest/'extra.txt').chmod(0o755)
    git(dest,'add','.');git(dest,'commit','-qm','Mode and additional source review')
    review=_review(p,dest,[git(dest,'rev-parse','HEAD')])
    r={x['path']:x for x in review['steps'][0]['resolutions']}
    assert r['extra.txt']['reason']=='ADDITIONAL_OR_DROPPED_SOURCE'
    assert r['extra.txt']['merged'][0]=='100755'
    assert review['semantic_review_required'] and not review['qualification_verified']


def test_regression_mode_change_refused(completed):
    root,left,_,_=completed; p=_plan(['left']); dest=_prepare(root,p)
    git(dest,'merge','--no-ff','--no-commit',git(left,'rev-parse','HEAD'))
    (dest/'tests/test_left.py').chmod(0o755)
    git(dest,'add','.');git(dest,'commit','-qm','Unsafe regression evidence mode')
    with pytest.raises(ledger.LedgerError,match='unsafe ledger Git entry'):
        _review(p,dest,[git(dest,'rev-parse','HEAD')])


def test_real_native_two_lane_integration(registered, runtime, monkeypatch):
    """Two actual declarative applies and an exact reviewed combined successor."""
    import sys
    from devtool import launcher_v4_author as author, launcher_v4_package as packages
    from devtool.launcher_v4_install import build
    from tests.test_launcher_v4_declarative import profile

    root, left, right, spec = registered
    spec[0]['milestones'] = ['QRE41']
    for lane in spec:
        lane['scope'] = {'known': True, 'reads': [], 'writes': ['docs', 'tests'], 'resources': []}
    state = start(registered, CID); base = state['primary']['source_sha']
    folder = root.parent
    for key, path in [('XDG_STATE_HOME', folder / 'state'), ('XDG_DATA_HOME', folder / 'data')]:
        monkeypatch.setenv(key, str(path))
    launcher = build(Path(__file__).resolve().parents[1]); launcher_pin = packages.sha(launcher)
    runtime_commit = git(runtime,'rev-parse','HEAD'); runtime_tree = git(runtime,'rev-parse','HEAD^{tree}')
    for lid, mid in [('left','QRE41'),('right','QRE43')]:
        private = folder / f'author-{lid}'
        subprocess.run(['git','clone','-q',str(root),str(private)],check=True)
        git(private,'remote','set-url','origin','https://github.com/example/fixture.git')
        git(private,'config','user.name','Fixture author');git(private,'config','user.email','fixture@example.invalid')
        git(private,'switch','-c',f'lane-{lid}')
        _append(private,mid,lid)
        conf = {'schema':author.AUTHOR_SCHEMA,'project':'Private integration fixture','repository':'example/fixture',
                'branch':f'lane-{lid}','base_branch':state['primary']['branch'],'base_commit':base,
                'base_tree':state['primary']['source_tree'],'post_commit':git(private,'rev-parse','HEAD'),
                'post_tree':git(private,'rev-parse','HEAD^{tree}'),'runtime_commit':runtime_commit,
                'runtime_tree':runtime_tree,'entry':'one','milestone':mid,
                'roadmap':{'id':'fixture','revision':'1','milestones':[{'id':mid,'title':'Lane increment'}]},
                'name':f'lane-{lid}','commit_message':f'feat: native {lid} increment','pr_title':'Integration fixture','pr_body':'',
                'validation':profile([f'tests/test_{lid}.py'])}
        raw=author.author(private,runtime,conf); archive=folder/f'{lid}.zip';archive.write_bytes(raw)
        plan=campaign.plan_lane_execution(CID,mode='hybrid')
        assert plan['next_lane']==lid
        result=campaign.dispatch_lane_execution(CID,plan_sha256=plan['digest'],lane_id=lid,mode='hybrid',max_parallel=2,
              package_path=archive,package_sha256=packages.sha(raw),runtime=runtime,runtime_commit=runtime_commit,
              runtime_tree=runtime_tree,launcher_sha256=launcher_pin,approved=True)
        assert result['status']=='NATIVE_INCREMENT_CHECKPOINTED',result
        gen=lanes._lane(result['state'],lid)['generations'][-1]
        assert gen['native']['receipt']['session_id'] and gen['native']['receipt']['transaction_id']
        assert gen['tree']==conf['post_tree']
    state=campaign.inspect_lane_campaign(CID)['state']; assert state['revision']==2
    proposal=_plan(); dest,commits=_combine(root,proposal,left,right)
    review=_review(proposal,dest,commits)
    assert len(review['steps'])==2 and all(x['native_receipts'][0]['receipt']['history_id'] for x in proposal['selected'])
    # Execute the combined checkout's real source regressions, not inherited
    # lane verdicts. Native acceptance remains explicitly independent.
    import os
    subprocess.run([sys.executable,'-B','-m','pytest','-q','-p','no:cacheprovider',
                    'tests/test_left.py','tests/test_right.py'],cwd=dest,check=True,
                   env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'})
    result=_publish(proposal,dest,commits)
    assert result['candidate']['commit']==commits[-1] and result['refs_match']
    assert not result['qualification_verified'] and not result['acceptance_verified']
    assert campaign.inspect_lane_campaign(CID)['state']==state
    assert git(root,'rev-parse','HEAD')==base
    rolled=campaign.rollback_lane_integration(CID,state_sha256=result['state']['digest'],approved=True)
    assert rolled['state']['active'] is None
    assert campaign.inspect_lane_campaign(CID)['state']==state


def test_unfinished_git_operation_and_dirty_primary_refuse(completed):
    root,left,_,_=completed; p=_plan(['left']);dest=_prepare(root,p)
    merged=_merge(dest,git(left,'rev-parse','HEAD'))
    marker=Path(git(dest,'rev-parse','--path-format=absolute','--git-path','MERGE_HEAD'))
    marker.write_text(git(left,'rev-parse','HEAD')+'\n')
    with pytest.raises(campaign.GitCampaignError,match='Unfinished Git operation'):
        _review(p,dest,[merged])
    assert marker.exists();marker.unlink()  # fixture-only marker
    (root/'dirty').write_text('preserve primary data')
    with pytest.raises(RuntimeError): _review(p,dest,[merged])
    assert (root/'dirty').read_text()=='preserve primary data'
    assert not integration._path(CID).exists()


def test_mixed_ref_recovery_refuses_without_repair(completed,monkeypatch):
    root,left,_,state=completed;p=_plan(['left']);dest=_prepare(root,p);merged=_merge(dest,git(left,'rev-parse','HEAD'))
    original=lanes._git
    def stop(root,*args,**kw):
        if args[0]=='update-ref': raise OSError('interrupt before ref transaction')
        return original(root,*args,**kw)
    with monkeypatch.context() as patch:
        patch.setattr(lanes,'_git',stop)
        with pytest.raises(OSError): _publish(p,dest,[merged])
    journal=lanes._read(integration._pending(CID))
    git(root,'update-ref',integration._ref(CID,'generations/1'),merged)
    before=refs(root)
    with pytest.raises(campaign.GitCampaignError,match='Mixed or divergent'):
        campaign.reconcile_lane_integration(CID,journal_sha256=journal['digest'],approved=True)
    assert refs(root)==before and integration._pending(CID).exists()
    assert campaign.inspect_lane_campaign(CID)['state']==state
