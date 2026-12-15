"""HF03: real registered worktrees, scheduling controls and native dispatch."""
from __future__ import annotations

import pytest

from devtool import git_campaign as campaign, git_campaign_lanes as lanes
from devtool import git_campaign_execution as execution
from tests.test_qre38_campaign_lanes import registered, repo, git, runtime, start, refs  # noqa: F401


@pytest.mark.parametrize('mode,expected', [('sequential', [['left'], ['right']]),
                                         ('parallel', [['left', 'right']]),
                                         ('hybrid', [['left', 'right']])])
def test_independent_waves(registered, mode, expected):
    root, _, _, spec = registered
    spec[1]['scope'] = {'known': True, 'reads': ['src'], 'writes': ['assets'], 'resources': []}
    start(registered)
    before = refs(root)
    plan = campaign.plan_lane_execution('campaign-test', mode=mode)
    assert plan['candidate_waves'] == expected
    assert plan['next_lane'] == 'left' and plan['execution_limit'] == 1
    assert plan['dispatch_authorized'] is False
    assert not plan['qualification_verified'] and not plan['acceptance_verified']
    assert refs(root) == before and not execution._pending('campaign-test').exists()
    assert campaign.plan_lane_execution('campaign-test', mode=mode) == plan


@pytest.mark.parametrize('fault', ['unknown', 'write', 'read', 'resource'])
def test_conflicts_serialize(registered, fault):
    _, _, _, spec = registered
    if fault != 'unknown':
        spec[1]['scope'] = {'known': True, 'reads': ['src'], 'writes': ['assets'], 'resources': []}
    if fault == 'write':
        spec[1]['scope']['writes'] = ['tests/new']
    elif fault == 'read':
        spec[1]['scope']['reads'] = ['tests/new']
    elif fault == 'resource':
        for item in spec:
            item['scope']['resources'] = ['device/one']
    start(registered)
    result = campaign.plan_lane_execution('campaign-test', mode='parallel')
    assert result['candidate_waves'] == [['left'], ['right']]
    assert len(result['conflicts']) == 1
    assert ('unknown' if fault == 'unknown' else 'overlap' if fault in ('write', 'read') else 'reservation') in result['conflicts'][0]['reason']


def test_cross_lane_source_dependency_and_external_block(registered):
    _, _, _, spec = registered
    spec[0]['milestones'] = ['QRE41']
    spec[1]['milestones'] = ['QRE42', 'QRE44']
    start(registered)
    result = campaign.plan_lane_execution('campaign-test', mode='hybrid')
    assert result['candidate_waves'] == [['left']]
    assert result['integration_required']
    right = result['lanes'][1]
    assert right['reasons'][0]['code'] == 'CROSS_LANE_INTEGRATION_REQUIRED'
    assert right['reasons'][0]['provider_lanes'] == ['left']


def test_external_gate_blocks_even_with_ready_lane(registered):
    _, _, _, spec = registered
    spec[1]['milestones'] = ['QRE44']
    start(registered)
    plan = campaign.plan_lane_execution('campaign-test', mode='hybrid')
    assert plan['lanes'][1]['reasons'][0]['code'] == 'INDEPENDENT_PREREQUISITE_REQUIRED'
    assert plan['candidate_waves'] == [['left']]


def test_dirty_and_drift_are_not_repaired(registered):
    root, left, right, _ = registered
    start(registered)
    (left / 'dirty').write_text('keep')
    plan = campaign.plan_lane_execution('campaign-test', mode='parallel')
    assert plan['next_lane'] == 'right'
    assert (left / 'dirty').read_text() == 'keep'
    git(right, 'commit', '--allow-empty', '-qm', 'not native')
    assert campaign.plan_lane_execution('campaign-test')['next_lane'] is None
    git(root, 'commit', '--allow-empty', '-qm', 'primary drift')
    with pytest.raises(campaign.GitCampaignError, match='reconciliation'):
        campaign.plan_lane_execution('campaign-test')


def test_native_reservation_blocks_selected_lane(registered):
    from devtool.single_run import SingleRunLock
    _, left, _, _ = registered
    start(registered)
    with SingleRunLock(left, run_id='other-native-run'):
        result = campaign.plan_lane_execution('campaign-test')
        assert result['lanes'][0]['status'] == 'BLOCKED'
        assert result['next_lane'] == 'right'


def test_stale_plan_approval_and_pending_refuse_before_package(registered, tmp_path):
    start(registered)
    plan = campaign.plan_lane_execution('campaign-test')
    args = dict(plan_sha256=plan['digest'], lane_id='left', mode='sequential', max_parallel=2,
                package_path=tmp_path/'missing', package_sha256='0'*64, runtime=tmp_path/'missing',
                runtime_commit='0'*40, runtime_tree='0'*40, launcher_sha256='0'*64, approved=True)
    for changed in ({'approved': False}, {'plan_sha256': '0'*64}, {'lane_id': 'right'}):
        with pytest.raises(campaign.GitCampaignError):
            campaign.dispatch_lane_execution('campaign-test', **{**args, **changed})
        assert not execution._pending('campaign-test').exists()
    lanes._write(execution._pending('campaign-test'), lanes.sealed({'schema': execution.INTENT, 'campaign_id': 'campaign-test'}))
    with pytest.raises(campaign.GitCampaignError, match='Pending execution'):
        campaign.dispatch_lane_execution('campaign-test', **args)


@pytest.mark.parametrize("interrupted", [False, True])
def test_real_native_dispatch_and_checkpoint(registered, runtime, monkeypatch, interrupted):
    """Observe the actual native session, transaction, artifact and source."""
    import copy
    from pathlib import Path
    import subprocess

    from devtool import launcher_v4_author as author, launcher_v4_package as packages
    from devtool import milestone_ledger as ledger, milestone_roadmap as structured
    from devtool.launcher_v4_install import build
    from tests.test_launcher_v4_declarative import profile

    root, left, right, spec = registered
    # A separately retained campaign with an insufficient scope must refuse
    # the exact same valid native package before execution.
    start(registered, 'scope-refusal')
    spec[0]['scope']['writes'] = ['docs', 'tests']
    state = start(registered, 'native-campaign')
    base = state['primary']['source_sha']
    folder = root.parent
    private = folder / 'author'
    subprocess.run(['git', 'clone', '-q', str(root), str(private)], check=True)
    git(private, 'remote', 'set-url', 'origin', 'https://github.com/example/fixture.git')
    git(private, 'config', 'user.name', 'Fixture author'); git(private, 'config', 'user.email', 'fixture@example.invalid')
    git(private, 'switch', '-c', 'lane-left')
    doc = ledger.parse((private / ledger.LEDGER).read_bytes())
    row = copy.deepcopy(doc['records'][-1]); row.update(milestone='QRE41', base=base, next='QRE42')
    for item in row['roadmap']:
        if item['id'] == 'QRE41':
            item['implementation'] = 'SOURCE_COMPLETE'
    (private / 'tests/test_lane.py').write_text('def test_lane():\n    assert 1 + 1 == 2\n')
    row['regression'] = [{'path': 'tests/test_lane.py', 'sha256': ledger.digest((private / 'tests/test_lane.py').read_bytes()), 'scope': 'Native lane fixture'}]
    doc['records'].append(row)
    (private / ledger.LEDGER).write_bytes(structured.canonical(doc))
    git(private, 'add', '.'); git(private, 'commit', '-qm', 'Private author metadata')
    conf = {'schema': author.AUTHOR_SCHEMA, 'project': 'Private lane fixture', 'repository': 'example/fixture',
            'branch': 'lane-left', 'base_branch': state['primary']['branch'], 'base_commit': base,
            'base_tree': state['primary']['source_tree'], 'post_commit': git(private, 'rev-parse', 'HEAD'),
            'post_tree': git(private, 'rev-parse', 'HEAD^{tree}'), 'runtime_commit': git(runtime, 'rev-parse', 'HEAD'),
            'runtime_tree': git(runtime, 'rev-parse', 'HEAD^{tree}'), 'entry': 'one', 'milestone': 'QRE41',
            'roadmap': {'id': 'fixture', 'revision': '1', 'milestones': [{'id': 'QRE41', 'title': 'Lane increment'}]},
            'name': 'lane-reference', 'commit_message': 'feat: native lane increment', 'pr_title': 'Lane', 'pr_body': '',
            'validation': profile(['tests/test_lane.py'])}
    raw = author.author(private, runtime, conf)
    archive = folder / 'one.zip'; archive.write_bytes(raw)
    exe = folder / 'launcher.pyz'; exe.write_bytes(build(Path(__file__).resolve().parents[1]))
    for key, path in [('XDG_STATE_HOME', folder / 'state'), ('XDG_DATA_HOME', folder / 'data')]:
        monkeypatch.setenv(key, str(path))
    plan = campaign.plan_lane_execution('native-campaign', mode='hybrid')
    args = dict(plan_sha256=plan['digest'], lane_id='left', mode='hybrid', max_parallel=2,
                package_path=archive, package_sha256=packages.sha(raw), runtime=runtime,
                runtime_commit=conf['runtime_commit'], runtime_tree=conf['runtime_tree'],
                launcher_sha256=packages.sha(exe.read_bytes()), approved=True)
    with pytest.raises(campaign.GitCampaignError, match='launcher build differs'):
        campaign.dispatch_lane_execution('native-campaign', **{**args, 'launcher_sha256': '0'*64})
    assert not execution._pending('native-campaign').exists()
    wrong_scope = campaign.plan_lane_execution('scope-refusal', mode='hybrid')
    with pytest.raises(campaign.GitCampaignError, match='writes exceed'):
        campaign.dispatch_lane_execution('scope-refusal', **{**args, 'plan_sha256': wrong_scope['digest']})
    assert not execution._pending('scope-refusal').exists()
    from devtool.single_run import SingleRunLock, NativeLockRefusal
    with SingleRunLock(right, run_id=execution.DISPATCH_RUN_ID):
        locked = campaign.plan_lane_execution('native-campaign', mode='hybrid')
        with pytest.raises((NativeLockRefusal, OSError)):
            campaign.dispatch_lane_execution('native-campaign', **{**args, 'plan_sha256': locked['digest']})
    assert not execution._pending('native-campaign').exists()
    with SingleRunLock(right, run_id='unrelated-native-sibling'):
        locked = campaign.plan_lane_execution('native-campaign', mode='hybrid')
        with pytest.raises(campaign.GitCampaignError, match='Unresolved native'):
            campaign.dispatch_lane_execution('native-campaign', **{**args, 'plan_sha256': locked['digest']})
    assert not execution._pending('native-campaign').exists()
    if interrupted:
        # Lose the dispatcher after the real native apply, before the lane
        # checkpoint. Recovery must observe the actual completed receipt.
        with monkeypatch.context() as patch:
            def interrupted_finish(*_args, **_kwargs):
                raise OSError('interrupted before checkpoint')
            patch.setattr(execution, '_finish', interrupted_finish)
            with pytest.raises(OSError, match='interrupted before checkpoint'):
                campaign.dispatch_lane_execution('native-campaign', **args)
        intent = campaign.inspect_lane_execution('native-campaign')['pending_intent']
        assert campaign.inspect_lane_campaign('native-campaign')['state']['revision'] == 0
        with pytest.raises(campaign.GitCampaignError, match='Pending execution'):
            campaign.dispatch_lane_execution('native-campaign', **args)
        original = execution.os.replace
        with monkeypatch.context() as patch:
            def interrupted_archive(src, dst, **kwargs):
                if src == execution._pending('native-campaign'):
                    raise OSError('interrupted after checkpoint')
                return original(src, dst, **kwargs)
            patch.setattr(execution.os, 'replace', interrupted_archive)
            with pytest.raises(OSError, match='interrupted after checkpoint'):
                campaign.reconcile_lane_execution('native-campaign', intent_sha256=intent['digest'], package_path=archive, approved=True)
        assert campaign.inspect_lane_campaign('native-campaign')['state']['revision'] == 1
        assert campaign.inspect_lane_execution('native-campaign')['pending_intent'] == intent
        result = campaign.reconcile_lane_execution('native-campaign', intent_sha256=intent['digest'], package_path=archive, approved=True)
    else:
        result = campaign.dispatch_lane_execution('native-campaign', **args)
    assert result['status'] == 'NATIVE_INCREMENT_CHECKPOINTED', result
    advanced = result['state']
    assert advanced['revision'] == 1 and advanced['previous_digest'] == state['digest']
    assert not execution._pending('native-campaign').exists()
    assert campaign.inspect_lane_execution('native-campaign')['pending_intent'] is None
    assert len(list(campaign.campaign_root('native-campaign').glob('lane-execution-*.json'))) == 1
    assert git(left, 'rev-parse', 'HEAD') != conf['post_commit']
    lane = advanced['lanes'][0]; gen = lane['generations'][1]
    assert gen['commit'] == git(left, 'rev-parse', 'HEAD') and gen['tree'] == conf['post_tree']
    assert gen['native']['receipt']['session_id']
    assert {row['path'] for row in gen['changes']} == {ledger.LEDGER, 'tests/test_lane.py'}
    assert advanced['lanes'][1] == state['lanes'][1] and git(right, 'rev-parse', 'HEAD') == base
    assert git(root, 'rev-parse', 'HEAD') == base
    assert campaign.inspect_lane_campaign('native-campaign')['refs_match']
    new = campaign.plan_lane_execution('native-campaign', mode='hybrid')
    assert new['lanes'][0]['increment']['native_milestone'] == 'QRE42'
    assert new['lanes'][0]['status'] == 'READY'
    with pytest.raises(campaign.GitCampaignError, match='Stale plan'):
        campaign.dispatch_lane_execution('native-campaign', **args)
