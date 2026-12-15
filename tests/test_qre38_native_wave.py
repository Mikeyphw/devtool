"""Real native partition wave and independent recovery controls."""
from __future__ import annotations

import json
import subprocess

import pytest

from devtool import git_campaign as campaign, git_campaign_execution as execution
from devtool import git_campaign_wave as wave, milestone_partitions as parts
from devtool import milestone_ledger as ledger
from devtool import launcher_v4_author as author, launcher_v4_package as packages
from devtool.launcher_v4_install import build
from tests.test_qre38_partitioned_ledger import enrolled, append  # noqa: F401
from tests.test_eor14_milestone_ledger import repo, git  # noqa: F401
from tests.test_launcher_v4_declarative import runtime, profile  # noqa: F401


@pytest.fixture
def wave_case(enrolled, runtime, monkeypatch, request):
    fail_right = getattr(request, "param", False)
    folder = enrolled.parent / (enrolled.name + '-wave'); folder.mkdir()
    root = folder/'primary'; enrolled.rename(root)
    monkeypatch.setenv('DEVTOOL_XDG_DIR', str(folder/'native-state'))
    monkeypatch.setenv('XDG_STATE_HOME', str(folder/'state'))
    monkeypatch.setenv('XDG_DATA_HOME', str(folder/'data'))
    git(root, 'remote', 'add', 'origin', 'https://github.com/example/fixture.git')
    base = git(root, 'rev-parse', 'HEAD'); tree = git(root, 'rev-parse', 'HEAD^{tree}')
    rt_commit = git(runtime, 'rev-parse', 'HEAD'); rt_tree = git(runtime, 'rev-parse', 'HEAD^{tree}')
    spec = []; jobs = []; worktrees = []
    for lid, mid in [('left','QRE41'), ('right','QRE43')]:
        branch = 'lane-' + lid; work = folder/lid
        git(root, 'worktree', 'add', '-qb', branch, str(work)); worktrees.append(work)
        private = folder/('author-' + lid)
        subprocess.run(['git','clone','-q','--branch',branch,str(root),str(private)], check=True)
        git(private,'remote','set-url','origin','https://github.com/example/fixture.git')
        git(private,'config','user.name','Fixture author'); git(private,'config','user.email','fixture@example.invalid')
        dest, selector, entry = append(private, mid)
        if fail_right and lid == "right":
            (private/selector).write_text("def test_partition():\n    assert False, 'deliberate native rollback'\n")
            entry["record"]["regression"][0]["sha256"] = ledger.digest((private/selector).read_bytes())
            (private/dest).write_bytes(parts.roadmap.canonical(entry))
        git(private,'add','.'); git(private,'commit','-qm','Author '+lid)
        conf = {'schema':author.AUTHOR_SCHEMA,'project':'Partition wave fixture','repository':'example/fixture',
                'branch':branch,'base_branch':git(root,'branch','--show-current'),'base_commit':base,'base_tree':tree,
                'post_commit':git(private,'rev-parse','HEAD'),'post_tree':git(private,'rev-parse','HEAD^{tree}'),
                'runtime_commit':rt_commit,'runtime_tree':rt_tree,'entry':'one','milestone':mid,
                'roadmap':{'id':'fixture','revision':'1','milestones':[{'id':mid,'title':'Lane increment'}]},
                'name':'partition-'+lid,'commit_message':'feat: '+lid,'pr_title':'Partition fixture','pr_body':'',
                'validation':profile([selector])}
        raw = author.author(private,runtime,conf); archive = folder/(lid+'.zip'); archive.write_bytes(raw)
        jobs.append({'lane_id':lid,'package_path':str(archive),'package_sha256':packages.sha(raw)})
        spec.append({'id':lid,'root':str(work),'milestones':[mid],
                     'scope':{'known':True,'reads':[ledger.LEDGER,parts.MARKER], 'writes':[dest,selector],'resources':[]}})
    cid='native-wave'; proposal=campaign.plan_lane_campaign(root,cid,spec)
    initial=campaign.start_lane_campaign(root,cid,spec,plan_sha256=proposal['digest'],approved=True)
    wave_spec={'schema':wave.SPEC,'mode':'parallel','packages':jobs,'runtime':str(runtime),'runtime_commit':rt_commit,
               'runtime_tree':rt_tree,'launcher_sha256':packages.sha(build(runtime))}
    return folder,root,worktrees,cid,initial,wave_spec


def test_real_two_native_partition_applies(wave_case):
    folder,root,worktrees,cid,initial,spec=wave_case
    plan=campaign.plan_lane_wave(cid,spec=spec)
    assert plan['native_wave_reviewed'] and not plan['dispatch_authorized']
    assert not execution._pending(cid).exists()
    with pytest.raises(campaign.GitCampaignError,match='Stale or unreviewed'):
        campaign.dispatch_lane_wave(cid,spec=spec,plan_sha256='0'*64,approved=True)
    assert not execution._pending(cid).exists()
    result=campaign.dispatch_lane_wave(cid,spec=spec,plan_sha256=plan['digest'],approved=True)
    (folder/'wave-result.json').write_text(json.dumps(result,indent=2))
    assert result['status']=='NATIVE_WAVE_CHECKPOINTED',result
    assert result['state']['revision']==2 and not execution._pending(cid).exists()
    receipts=[lane['generations'][1]['native']['receipt'] for lane in result['state']['lanes']]
    assert receipts[0]['session_id']!=receipts[1]['session_id']
    assert receipts[0]['transaction_id']!=receipts[1]['transaction_id']
    assert all(receipt['source_commit']==initial['primary']['source_sha'] for receipt in receipts)
    assert git(root,'rev-parse','HEAD')==initial['primary']['source_sha']
    proposal=campaign.plan_lane_integration(cid,selected_lanes=['left','right'],required_gates=['source','integration'])
    dest=folder/'combined'
    campaign.prepare_lane_integration(cid,proposal=proposal,plan_sha256=proposal['digest'],destination=dest,branch='feature/combined',approved=True)
    commits=[]
    for work in worktrees:
        git(dest,'merge','--no-ff','-m','Reviewed partition integration',git(work,'rev-parse','HEAD'))
        commits.append(git(dest,'rev-parse','HEAD'))
    review=campaign.review_lane_integration(cid,proposal=proposal,candidate_root=dest,merge_commits=commits)
    final=campaign.publish_lane_integration(cid,proposal=proposal,candidate_root=dest,merge_commits=commits,review_sha256=review['digest'],approved=True)
    assert final['candidate']['commit']==commits[-1]
    assert {row['id'] for row in ledger.roadmap_plan(dest,commit=commits[-1])['settled']} >= {'QRE41','QRE43'}
    assert (dest/ledger.LEDGER).read_bytes()==(root/ledger.LEDGER).read_bytes()


@pytest.mark.parametrize('wave_case', [True], indirect=True)
def test_native_wave_independent_rollback_and_archive_recovery(wave_case, monkeypatch):
    from devtool import git_campaign_lanes as lanes
    folder,root,worktrees,cid,initial,spec=wave_case
    plan=campaign.plan_lane_wave(cid,spec=spec)
    with pytest.raises(campaign.GitCampaignError,match='approval required'):
        campaign.dispatch_lane_wave(cid,spec=spec,plan_sha256=plan['digest'],approved=False)
    assert not execution._pending(cid).exists()
    original=wave.os.replace
    def interrupt_archive(src,dst, **kwargs):
        if str(dst).split('/')[-1].startswith('lane-execution-wave-'):
            raise OSError('simulated interruption before terminal wave archive')
        return original(src,dst, **kwargs)
    monkeypatch.setattr(wave.os,'replace',interrupt_archive)
    with pytest.raises(OSError,match='simulated interruption'):
        campaign.dispatch_lane_wave(cid,spec=spec,plan_sha256=plan['digest'],approved=True)
    monkeypatch.setattr(wave.os,'replace',original)
    intent=lanes._read(execution._pending(cid))
    observed=campaign.inspect_lane_execution(cid)
    assert observed['pending_intent'] == intent
    partial=lanes._state(cid)
    assert partial['revision']==1
    left_tip=git(worktrees[0],'rev-parse','HEAD')
    assert left_tip!=initial['primary']['source_sha']
    assert git(worktrees[1],'rev-parse','HEAD')==initial['primary']['source_sha']
    with pytest.raises(campaign.GitCampaignError,match='wave reconciliation'):
        campaign.checkpoint_lane_campaign(cid,'right',expected_revision=1,expected_generation=0,state_sha256=partial['digest'],package_path=spec['packages'][1]['package_path'],package_sha256=spec['packages'][1]['package_sha256'],approved=True)
    result=campaign.reconcile_lane_wave(cid,intent_sha256=intent['digest'],approved=True)
    (folder/'wave-rollback-result.json').write_text(json.dumps(result,indent=2))
    assert result['status']=='NATIVE_WAVE_PARTIAL_ROLLBACK',result
    assert [x['status'] for x in result['outcomes']]==['CHECKPOINTED','ROLLED_BACK']
    assert result['state']==partial and not result['replay_authorized']
    assert git(worktrees[0],'rev-parse','HEAD')==left_tip
    assert git(root,'rev-parse','HEAD')==initial['primary']['source_sha']
    assert not execution._pending(cid).exists()
    assert execution._failure_path(cid,spec['packages'][1]['package_sha256']).is_file()
