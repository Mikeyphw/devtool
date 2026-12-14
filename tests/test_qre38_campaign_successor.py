"""Linked successor registration and real re-authored native apply."""
from __future__ import annotations

import copy
import json
import subprocess

import pytest

from devtool import git_campaign as campaign, git_campaign_lanes as lanes
from devtool import git_campaign_successor as successor, git_campaign_execution as execution
from devtool import milestone_ledger as ledger, milestone_roadmap as structured
from devtool import launcher_v4_author as author, launcher_v4_package as packages
from devtool.launcher_v4_install import build
from tests.test_launcher_v4_declarative import profile
from tests.test_qre38_campaign_lanes import registered, repo, git, runtime, start, refs  # noqa: F401
from tests.test_qre38_campaign_integration import completed, CID, _combine, _plan, _publish  # noqa: F401
from tests.test_qre38_campaign_cli import call


def _spec(root, dest, result, old, *, name='successor'):
    target = root.parent / name
    git(root, 'worktree', 'add', '-q', '-b', f'feature/{name}', str(target), result['candidate']['commit'])
    return target, {'schema': successor.SPEC, 'predecessor_campaign': old['campaign_id'],
                    'predecessor_sha256': old['digest'], 'integration_sha256': result['state']['digest'],
                    'roots': {'left': str(target)}}


def _linked(completed):
    root, left, right, old = completed
    p = _plan()
    dest, commits = _combine(root, p, left, right)
    result = _publish(p, dest, commits)
    target, spec = _spec(root, dest, result, old)
    return root, left, right, old, dest, result, target, spec


def test_linked_successor_cli(completed, capsys):
    root, left, right, old, dest, result, target, spec = _linked(completed)
    before = refs(root)
    path = root.parent / 'successor.json'; path.write_text(json.dumps(spec))
    proposal = call(capsys, dest, 'lane-plan', 'next', '--lanes-file', path)
    assert proposal['carried'][0]['increments'] == old['lanes'][0]['increments'][1:]
    assert proposal['registration']['primary']['source_sha'] == result['candidate']['commit']
    assert refs(root) == before and not successor._outgoing(CID).exists()
    state = call(capsys, dest, 'lane-start', 'next', '--lanes-file', path, '--plan-sha256', proposal['digest'], yes=True)
    assert state['lanes'][0]['milestones'] == ['QRE42'] and state['revision'] == 0
    assert state['schema_version'] == lanes.LINKED_SCHEMA and state['predecessor_plan_sha256'] == proposal['digest']
    assert state['lanes'][0]['generations'][0]['commit'] == result['candidate']['commit']
    assert campaign.plan_lane_execution('next')['next_lane'] == 'left'
    assert campaign.inspect_lane_campaign(CID)['state'] == old
    assert all(line in refs(root).splitlines() for line in before.splitlines())
    with pytest.raises(campaign.GitCampaignError, match='frozen'):
        campaign.rollback_lane_integration(CID, state_sha256=result['state']['digest'], approved=True)
    assert call(capsys, dest, 'lane-start', 'next', '--lanes-file', path, '--plan-sha256', proposal['digest'], yes=True) == state
    assert git(left, 'rev-parse', 'HEAD') == old['lanes'][0]['generations'][-1]['commit']
    assert git(right, 'rev-parse', 'HEAD') == old['lanes'][1]['generations'][-1]['commit']
    assert git(root, 'rev-parse', 'HEAD') == old['primary']['source_sha']


@pytest.mark.parametrize('fault', ['stale', 'missing', 'extra', 'old-checkout', 'dirty', 'wrong-pin', 'occupied'])
def test_successor_refusals(completed, fault):
    root, left, right, old, dest, result, target, spec = _linked(completed)
    if fault == 'stale':
        spec['integration_sha256'] = '0'*64
    elif fault == 'missing':
        spec['roots'] = {}
    elif fault == 'extra':
        spec['roots']['right'] = str(right)
    elif fault == 'old-checkout':
        spec['roots']['left'] = str(left)
    elif fault == 'dirty':
        (left/'unrecorded').write_text('preserve')
    elif fault == 'occupied':
        roster = [{'id': 'left', 'root': str(target), 'milestones': ['QRE42'], 'scope': old['lanes'][0]['scope']}]
        original = campaign.plan_lane_campaign(dest, 'next', roster)
        campaign.start_lane_campaign(dest, 'next', roster, plan_sha256=original['digest'], approved=True)
    before = refs(root)
    with pytest.raises((campaign.GitCampaignError, OSError, RuntimeError, ValueError)):
        proposal = campaign.plan_lane_campaign(dest, 'next', spec)
        campaign.start_lane_campaign(dest, 'next', spec, plan_sha256='0'*64 if fault=='wrong-pin' else proposal['digest'], approved=True)
    assert refs(root) == before and not successor._outgoing(CID).exists()
    if fault == 'dirty':
        assert (left/'unrecorded').read_text() == 'preserve'


def test_unintegrated_completed_source_cannot_disappear(completed):
    root, left, right, old = completed
    p = _plan(['left'])
    from tests.test_qre38_campaign_integration import _prepare, _merge
    dest = _prepare(root, p); commit = _merge(dest, git(left, 'rev-parse', 'HEAD'))
    result = _publish(p, dest, [commit]); _, spec = _spec(root, dest, result, old)
    with pytest.raises(campaign.GitCampaignError, match='not integrated'):
        campaign.plan_lane_campaign(dest, 'next', spec)


def test_interrupted_link_registration_is_recoverable(completed, monkeypatch):
    root, _, _, old, dest, result, target, spec = _linked(completed)
    proposal = campaign.plan_lane_campaign(dest, 'next', spec)
    before = refs(root)
    original = lanes._write
    with monkeypatch.context() as patch:
        def interrupted(path, value):
            if path == successor._outgoing(CID):
                raise OSError('interrupted after incoming link')
            return original(path, value)
        patch.setattr(lanes, '_write', interrupted)
        with pytest.raises(OSError, match='interrupted'):
            campaign.start_lane_campaign(dest, 'next', spec, plan_sha256=proposal['digest'], approved=True)
    assert refs(root) == before and not successor._outgoing(CID).exists()
    assert successor._incoming('next').exists()
    registration = proposal['registration']
    rows = [{'id': 'left', 'root': str(target), 'scope': old['lanes'][0]['scope'], 'milestones': ['QRE42']}]
    with pytest.raises(campaign.GitCampaignError, match='linked plan'):
        lanes.start(dest, 'next', rows, plan_sha256=registration['digest'], approved=True)
    state = campaign.start_lane_campaign(dest, 'next', spec, plan_sha256=proposal['digest'], approved=True)
    assert state['revision'] == 0 and campaign.plan_lane_execution('next')['next_lane'] == 'left'
    original_link = successor._read_link(successor._outgoing(CID))
    successor._outgoing(CID).unlink()  # Simulate missing persisted lineage, fixture only.
    with pytest.raises(campaign.GitCampaignError, match='predecessor link'):
        campaign.plan_lane_execution('next')
    lanes._write(successor._outgoing(CID), original_link)
    incoming = successor._read_link(successor._incoming('next'))
    successor._incoming('next').unlink()
    with pytest.raises(campaign.GitCampaignError, match='predecessor link'):
        campaign.plan_lane_execution('next')
    lanes._write(successor._incoming('next'), incoming)
    assert campaign.plan_lane_execution('next')['next_lane'] == 'left'


def test_native_admission_accounts_for_mandatory_ledger(registered):
    root, _, _, spec = registered
    spec[1]['scope'] = {'known': True, 'reads': ['src'], 'writes': ['assets'], 'resources': []}
    start(registered)
    before = refs(root)
    plan = campaign.plan_lane_execution('campaign-test', mode='parallel')
    assert plan['candidate_waves'] == [['left', 'right']]
    assert plan['native_waves'] == [['left'], ['right']]
    assert plan['native_conflicts'] == [{'left': 'left', 'right': 'right',
                                         'code': 'REQUIRED_LEDGER_WRITE_OVERLAP', 'path': ledger.LEDGER}]
    assert plan['execution_limit'] == 1 and not plan['parallel_native_admitted']
    assert refs(root) == before


def test_real_native_reauthor_on_integrated_base(registered, runtime, monkeypatch, capsys):
    root, left, right, spec = registered
    spec[0]['scope']['writes'] = ['docs', 'tests']
    folder = root.parent
    monkeypatch.setenv('XDG_STATE_HOME', str(folder/'state'))
    monkeypatch.setenv('XDG_DATA_HOME', str(folder/'data'))
    cid = 'native-successor-parent'
    initial = start(registered, cid)
    runtime_commit = git(runtime, 'rev-parse', 'HEAD')
    runtime_tree = git(runtime, 'rev-parse', 'HEAD^{tree}')
    launcher_pin = packages.sha(build(runtime))

    def package(work, primary, mid, name):
        branch = git(work, 'branch', '--show-current')
        base = git(work, 'rev-parse', 'HEAD')
        tree = git(work, 'rev-parse', 'HEAD^{tree}')
        private = folder / ('author-' + name)
        subprocess.run(['git', 'clone', '-q', '--branch', branch, str(root), str(private)], check=True)
        git(private, 'remote', 'set-url', 'origin', 'https://github.com/example/fixture.git')
        git(private, 'config', 'user.name', 'Fixture author'); git(private, 'config', 'user.email', 'fixture@example.invalid')
        doc = ledger.parse((private/ledger.LEDGER).read_bytes())
        row = copy.deepcopy(doc['records'][-1]); row.update(milestone=mid, base=base, next=None)
        for item in row['roadmap']:
            if item['id'] == mid:
                item['implementation'] = 'SOURCE_COMPLETE'
        selector = 'tests/test_' + name.replace('-', '_') + '.py'
        # The successor verifies that the integrated predecessor source is
        # actually available. Merely changing a source pin cannot pass.
        body = ('from pathlib import Path\n\ndef test_successor():\n'
                '    assert (Path(__file__).parent / "test_first.py").is_file()\n'
                if mid == 'QRE42' else 'def test_first():\n    assert 1 + 2 == 3\n')
        (private/selector).write_text(body)
        row['regression'] = [{'path': selector, 'sha256': ledger.digest((private/selector).read_bytes()), 'scope': 'Native successor fixture'}]
        doc['records'].append(row); (private/ledger.LEDGER).write_bytes(structured.canonical(doc))
        git(private, 'add', '.'); git(private, 'commit', '-qm', 'Author ' + name)
        conf = {'schema': author.AUTHOR_SCHEMA, 'project': 'Private successor fixture', 'repository': 'example/fixture',
                'branch': branch, 'base_branch': git(primary, 'branch', '--show-current'), 'base_commit': base, 'base_tree': tree,
                'post_commit': git(private, 'rev-parse', 'HEAD'), 'post_tree': git(private, 'rev-parse', 'HEAD^{tree}'),
                'runtime_commit': runtime_commit, 'runtime_tree': runtime_tree, 'entry': 'one', 'milestone': mid,
                'roadmap': {'id': 'fixture', 'revision': '1', 'milestones': [{'id': mid, 'title': 'Lane increment'}]},
                'name': name, 'commit_message': 'feat: ' + name, 'pr_title': 'Successor fixture', 'pr_body': '',
                'validation': profile([selector])}
        raw = author.author(private, runtime, conf)
        archive = folder/(name+'.zip'); archive.write_bytes(raw)
        return archive, packages.sha(raw)

    def dispatch(campaign_id, path, pin):
        plan = campaign.plan_lane_execution(campaign_id)
        assert plan['next_lane'] == 'left'
        return campaign.dispatch_lane_execution(campaign_id, plan_sha256=plan['digest'], lane_id='left',
            mode='sequential', max_parallel=2, package_path=path, package_sha256=pin, runtime=runtime,
            runtime_commit=runtime_commit, runtime_tree=runtime_tree, launcher_sha256=launcher_pin, approved=True)

    path, pin = package(left, root, 'QRE41', 'first')
    old = dispatch(cid, path, pin)['state']
    assert old['revision'] == 1 and old['lanes'][0]['generations'][1]['native']['receipt']['session_id']
    old_tip = git(left, 'rev-parse', 'HEAD')
    # Author a valid old-base package, then change the campaign base by a real
    # reviewed merge. Re-authoring must not reuse the prior package bytes.
    stale, stale_pin = package(left, root, 'QRE42', 'stale')
    proposal = campaign.plan_lane_integration(cid, selected_lanes=['left'], required_gates=['source','integration'])
    dest = folder/'merged'
    campaign.prepare_lane_integration(cid, proposal=proposal, plan_sha256=proposal['digest'], destination=dest,
                                      branch='feature/merged', approved=True)
    git(dest, 'merge', '--no-ff', '-m', 'Reviewed integration', old_tip)
    merged = git(dest, 'rev-parse', 'HEAD')
    review = campaign.review_lane_integration(cid, proposal=proposal, candidate_root=dest, merge_commits=[merged])
    combined = campaign.publish_lane_integration(cid, proposal=proposal, candidate_root=dest, merge_commits=[merged],
                                                 review_sha256=review['digest'], approved=True)
    assert combined['candidate']['commit'] == merged
    newleft, newright = folder/'next-left', folder/'next-right'
    git(root, 'worktree', 'add', '-q', '-b', 'feature/next-left', str(newleft), merged)
    git(root, 'worktree', 'add', '-q', '-b', 'feature/next-right', str(newright), merged)
    spec = {'schema': successor.SPEC, 'predecessor_campaign': cid, 'predecessor_sha256': old['digest'],
            'integration_sha256': combined['state']['digest'], 'roots': {'left': str(newleft), 'right': str(newright)}}
    specfile = folder/'next-spec.json'; specfile.write_text(json.dumps(spec))
    linked = call(capsys, dest, 'lane-plan', 'native-next', '--lanes-file', specfile)
    new = call(capsys, dest, 'lane-start', 'native-next', '--lanes-file', specfile, '--plan-sha256', linked['digest'], yes=True)
    assert [row['milestones'] for row in new['lanes']] == [['QRE42'], ['QRE43']]
    from devtool.launcher_v4_failure import run_snapshot
    before = run_snapshot(newleft)
    with pytest.raises(campaign.GitCampaignError, match='source differs'):
        dispatch('native-next', stale, stale_pin)
    assert run_snapshot(newleft) == before and not execution._pending('native-next').exists()
    path, pin = package(newleft, dest, 'QRE42', 'reauthored')
    assert pin != stale_pin
    final = dispatch('native-next', path, pin)['state']
    receipt = final['lanes'][0]['generations'][1]['native']['receipt']
    assert receipt['source_commit'] == merged and receipt['commit'] == git(newleft, 'rev-parse', 'HEAD')
    assert final['lanes'][1] == new['lanes'][1] and git(newright, 'rev-parse', 'HEAD') == merged
    assert campaign.inspect_lane_campaign(cid)['state'] == old and git(left, 'rev-parse', 'HEAD') == old_tip
    assert git(root, 'rev-parse', 'HEAD') == git(right, 'rev-parse', 'HEAD') == initial['primary']['source_sha']
    assert not execution._pending(cid).exists() and not execution._pending('native-next').exists()
    (folder/'successor-evidence.json').write_text(json.dumps({'old': old, 'integration': combined, 'link': linked,
                                                             'new': new, 'final': final, 'stale_pin': stale_pin,
                                                             'fresh_pin': pin}, indent=2))
