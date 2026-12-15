"""QRE38-HF02 real Git worktree and journal regression controls."""
from __future__ import annotations


import pytest

from devtool import git_campaign as campaign, git_campaign_lanes as lanes
from tests.test_eor14_milestone_ledger import repo, git  # noqa: F401
from tests.test_qre38_structured_ledger import migrated
from tests.test_launcher_v4_declarative import runtime  # noqa: F401


@pytest.fixture
def registered(repo, tmp_path, monkeypatch):
    monkeypatch.setenv('DEVTOOL_XDG_DIR', str(tmp_path / 'native-state'))
    # The enrolled fixture uses its own directory as Git root; put native state
    # and worktrees outside it so worktree cleanliness is a meaningful check.
    root = repo / 'primary'
    root.mkdir()
    for child in list(repo.iterdir()):
        if child != root:
            child.rename(root / child.name)
    monkeypatch.setenv('DEVTOOL_XDG_DIR', str(repo / 'native-state'))
    git(root, 'remote', 'add', 'origin', 'https://github.com/example/fixture.git')
    migrated(root)
    git(root, 'add', '.'); git(root, 'commit', '-qm', 'structured roadmap')
    left, right = repo / 'left', repo / 'right'
    git(root, 'worktree', 'add', '-q', '-b', 'lane-left', str(left))
    git(root, 'worktree', 'add', '-q', '-b', 'lane-right', str(right))
    spec = [{'id': 'left', 'root': str(left), 'milestones': ['QRE41', 'QRE42'],
             'scope': {'known': True, 'reads': ['docs'], 'writes': ['tests'], 'resources': []}},
            {'id': 'right', 'root': str(right), 'milestones': ['QRE43'],
             'scope': {'known': False, 'reads': [], 'writes': [], 'resources': []}}]
    return root, left, right, spec


def refs(root):
    return git(root, 'for-each-ref', '--format=%(refname) %(objectname)', 'refs/devtool/campaigns/')


def start(registered, cid='campaign-test'):
    root, _, _, spec = registered
    plan = campaign.plan_lane_campaign(root, cid, spec)
    return campaign.start_lane_campaign(root, cid, spec, plan_sha256=plan['digest'], approved=True)


def test_registered_lanes_and_read_only_plan(registered):
    root, left, right, spec = registered
    plan = campaign.plan_lane_campaign(root, 'campaign-test', spec)
    assert not campaign.campaign_path('campaign-test').exists() and not refs(root)
    assert not plan['dispatch_authorized']
    assert plan['lanes'][0]['definitions']['QRE42']['dependencies'][0]['target'] == 'QRE41'
    state = start(registered)
    assert state['subject_kind'] == 'same-repository' and state['revision'] == 0
    assert state['lanes'][0]['worktree']['checkout_fingerprint'] != state['lanes'][1]['worktree']['checkout_fingerprint']
    assert state['lanes'][0]['worktree']['common_fingerprint'] == state['lanes'][1]['worktree']['common_fingerprint']
    assert len(refs(root).splitlines()) == 7
    before = refs(root)
    assert campaign.inspect_lane_campaign('campaign-test')['refs_match']
    assert refs(root) == before
    for p in (root, left, right):
        assert not git(p, 'status', '--porcelain')
    with pytest.raises(campaign.GitCampaignError, match='federation'):
        campaign.rollback_campaign('campaign-test', 0)
    with pytest.raises(campaign.GitCampaignError, match='already exists'):
        start(registered)


@pytest.mark.parametrize('fault', ['alias', 'duplicate-id', 'duplicate-milestone', 'unknown-id', 'unknown-scope', 'traversal', 'same-root', 'different-base', 'dirty'])
def test_invalid_registration_never_creates_campaign(registered, fault):
    root, left, right, spec = registered
    cid = 'campaign-test'
    if fault == 'alias':
        alias = root.parent / 'alias'; alias.symlink_to(left, target_is_directory=True); spec[0]['root'] = str(alias)
    elif fault == 'duplicate-id':
        spec[1]['id'] = 'LEFT'
    elif fault == 'duplicate-milestone':
        spec[1]['milestones'] = ['QRE41']
    elif fault == 'unknown-id':
        spec[1]['milestones'] = ['UNKNOWN']
    elif fault == 'unknown-scope':
        spec[1]['scope']['writes'] = ['tests']
    elif fault == 'traversal':
        spec[0]['id'] = '../foreign'
    elif fault == 'same-root':
        spec[1]['root'] = str(root)
    elif fault == 'different-base':
        git(right, 'commit', '--allow-empty', '-qm', 'drift')
    elif fault == 'dirty':
        (left / 'dirty').write_text('preserve')
    with pytest.raises((campaign.GitCampaignError, RuntimeError, ValueError)):
        campaign.plan_lane_campaign(root, cid, spec)
    assert not campaign.campaign_path(cid).exists() and not refs(root)
    if fault == 'dirty':
        assert (left / 'dirty').read_text() == 'preserve'


def test_pin_approval_and_native_reservation_refusal(registered):
    root, left, _, spec = registered
    plan = campaign.plan_lane_campaign(root, 'campaign-test', spec)
    for pin, approved in [('0' * 64, True), (plan['digest'], False)]:
        with pytest.raises(campaign.GitCampaignError):
            campaign.start_lane_campaign(root, 'campaign-test', spec, plan_sha256=pin, approved=approved)
    from devtool.single_run import SingleRunLock
    with SingleRunLock(left, run_id='lane-existing'):
        with pytest.raises(campaign.GitCampaignError, match='Unresolved native'):
            campaign.start_lane_campaign(root, 'campaign-test', spec, plan_sha256=plan['digest'], approved=True)
    assert not refs(root)


def test_checkpoint_rejects_stale_and_plain_git_commit(registered, tmp_path):
    root, left, right, _ = registered
    state = start(registered)
    before = refs(root)
    arguments = dict(expected_revision=0, expected_generation=0, state_sha256=state['digest'],
                     package_path=tmp_path / 'missing.zip', package_sha256='0' * 64, approved=True)
    with pytest.raises(campaign.GitCampaignError, match='No new lane'):
        campaign.checkpoint_lane_campaign('campaign-test', 'left', **arguments)
    with pytest.raises(campaign.GitCampaignError, match='Stale lane'):
        campaign.checkpoint_lane_campaign('campaign-test', 'left', **{**arguments, 'expected_generation': 1})
    git(left, 'commit', '--allow-empty', '-qm', 'not native')
    with pytest.raises((OSError, ValueError, RuntimeError)):
        campaign.checkpoint_lane_campaign('campaign-test', 'left', **arguments)
    assert refs(root) == before
    report = campaign.inspect_lane_campaign('campaign-test')
    assert report['lanes'][0]['head_matches'] is False and report['lanes'][1]['head_matches'] is True
    assert git(right, 'rev-parse', 'HEAD') == state['primary']['source_sha']


@pytest.mark.parametrize('when', ['before', 'after'])
def test_registration_crash_reconciliation(registered, monkeypatch, when):
    root, left, right, spec = registered
    original = lanes._git
    def interrupted(root, *args, **kw):
        if args[0] == 'update-ref':
            if when == 'after':
                original(root, *args, **kw)
            raise OSError('interrupted fixture')
        return original(root, *args, **kw)
    with monkeypatch.context() as patch:
        patch.setattr(lanes, '_git', interrupted)
        with pytest.raises(OSError, match='interrupted'):
            start(registered)
    assert not campaign.campaign_path('campaign-test').exists()
    journal = lanes._read(lanes._pending('campaign-test'))
    before = refs(root)
    report = campaign.reconcile_lane_campaign('campaign-test', journal_sha256=journal['digest'], approved=True)
    assert report['status'] == ('OBSERVED_NO_REF_EFFECT' if when == 'before' else 'OBSERVED_COMMITTED_REFS')
    assert not report['replay_authorized'] and refs(root) == before
    assert campaign.campaign_path('campaign-test').exists() == (when == 'after')
    assert not lanes._pending('campaign-test').exists()
    for p in (root, left, right):
        assert not git(p, 'status', '--porcelain')


def test_symbolic_ref_refusal_and_tampered_state(registered):
    root, left, _, _ = registered
    state = start(registered)
    file = campaign.campaign_path('campaign-test')
    raw = file.read_bytes(); file.write_bytes(raw.replace(b'"revision":0', b'"revision":1'))
    with pytest.raises(campaign.GitCampaignError, match='digest mismatch'):
        campaign.inspect_lane_campaign('campaign-test')
    file.write_bytes(raw)
    git(root, 'symbolic-ref', 'refs/devtool/campaigns/campaign-test/lanes/left/tip', 'refs/heads/lane-left')
    with pytest.raises(campaign.GitCampaignError, match='Symbolic private'):
        campaign.inspect_lane_campaign('campaign-test')
    assert git(left, 'rev-parse', 'HEAD') == state['primary']['source_sha']


def test_real_native_apply_and_lane_checkpoint(registered, runtime, monkeypatch):
    """Observe the actual native session, transaction, artifact and source."""
    import copy
    import json
    import os
    from pathlib import Path
    import subprocess
    import sys

    from devtool import launcher_v4_author as author, launcher_v4_package as packages
    from devtool import milestone_ledger as ledger, milestone_roadmap as structured
    from devtool.launcher_v4_install import build
    from tests.test_launcher_v4_declarative import profile

    root, left, right, spec = registered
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
    env = dict(os.environ, PATH=str(Path(sys.executable).parent) + os.pathsep + os.environ['PATH'])
    result = subprocess.run([sys.executable, '-I', '-B', str(exe), 'apply', '--package', str(archive),
                            '--sha256', packages.sha(raw), '--repo', str(left), '--runtime', str(runtime),
                            '--runtime-commit', conf['runtime_commit'], '--runtime-tree', conf['runtime_tree'],
                            '--json', '--approve-apply'], env=env, capture_output=True, text=True, timeout=240)
    (folder / 'native-output.json').write_text(result.stdout + '\n' + result.stderr)
    assert result.returncode == 0, (result.stdout, result.stderr)
    native = json.loads(result.stdout)
    assert native['native_result_verified']
    assert git(left, 'rev-parse', 'HEAD') != conf['post_commit']
    opts = dict(expected_revision=0, expected_generation=0, state_sha256=state['digest'],
                package_path=archive, package_sha256=packages.sha(raw), approved=True)
    advanced = campaign.checkpoint_lane_campaign('native-campaign', 'left', **opts)
    assert advanced['revision'] == 1 and advanced['previous_digest'] == state['digest']
    lane = advanced['lanes'][0]; gen = lane['generations'][1]
    assert gen['commit'] == git(left, 'rev-parse', 'HEAD') and gen['tree'] == conf['post_tree']
    assert gen['native']['receipt']['session_id'] == native['native']['data']['session']['id']
    assert {row['path'] for row in gen['changes']} == {ledger.LEDGER, 'tests/test_lane.py'}
    assert advanced['lanes'][1] == state['lanes'][1] and git(right, 'rev-parse', 'HEAD') == base
    assert git(root, 'rev-parse', 'HEAD') == base
    assert campaign.inspect_lane_campaign('native-campaign')['refs_match']
    with pytest.raises(campaign.GitCampaignError, match='Stale lane'):
        campaign.checkpoint_lane_campaign('native-campaign', 'left', **opts)


def test_explicit_many_to_many_planned_increments(registered):
    root, _, _, spec = registered
    spec[0]['increments'] = [{'id': 'first', 'native_milestone': 'QRE41-P1', 'milestones': ['QRE41']},
                             {'id': 'next', 'native_milestone': 'QRE41-P2', 'milestones': ['QRE41', 'QRE42']}]
    spec[1]['milestones'] = ['QRE41', 'QRE43']
    spec[1]['increments'] = [{'id': 'right-part', 'native_milestone': 'QRE41-R', 'milestones': ['QRE41', 'QRE43']}]
    state = start(registered, 'mapping')
    assert state['lanes'][0]['increments'][1]['milestones'] == ['QRE41', 'QRE42']
    assert state['lanes'][1]['increments'][0]['milestones'] == ['QRE41', 'QRE43']
    assert not campaign.inspect_lane_campaign('mapping')['acceptance_verified']


def test_ambient_git_environment_cannot_alias_checkout_identity(registered, monkeypatch):
    root, left, _, spec = registered
    monkeypatch.setenv('GIT_DIR', str(root / '.git'))
    monkeypatch.setenv('GIT_WORK_TREE', str(root))
    with pytest.raises(campaign.GitCampaignError, match='trusted Git'):
        campaign.plan_lane_campaign(root, 'ambient', spec)
    assert not campaign.campaign_path('ambient').exists()


def test_lane_state_atomic_cleanup_owns_only_created_inode(tmp_path, monkeypatch):
    target=tmp_path/'state.json'
    target.write_text('old')
    original=lanes.os.replace
    def fail(*args,**kwargs):
        raise OSError('controlled write failure')
    monkeypatch.setattr(lanes.os,'replace',fail)
    with pytest.raises(OSError,match='controlled'):
        lanes._write(target,{'new':True})
    assert target.read_text()=='old' and not list(tmp_path.glob('.lane-*'))
    monkeypatch.setattr(lanes.os,'replace',original)
    lanes._write(target,{'new':True})
    assert target.read_text()=='{"new":true}\n' and not list(tmp_path.glob('.lane-*'))


@pytest.mark.parametrize('kind',['file','symlink','hardlink'])
def test_lane_state_cleanup_preserves_substituted_path(tmp_path,monkeypatch,kind):
    import os
    target=tmp_path/'state.json';target.write_text('old')
    foreign=tmp_path/'foreign';foreign.write_text('foreign')
    def substitute(src,dst,*,src_dir_fd,dst_dir_fd):
        temp=tmp_path/src
        temp.unlink()
        if kind=='file':temp.write_text('replacement')
        elif kind=='symlink':temp.symlink_to(foreign)
        else:os.link(foreign,temp)
        raise OSError('controlled substitution')
    monkeypatch.setattr(lanes.os,'replace',substitute)
    with pytest.raises(OSError,match='controlled'):
        lanes._write(target,{'new':True})
    found=list(tmp_path.glob('.lane-*'))
    assert len(found)==1 and found[0].read_text()==('replacement' if kind=='file' else 'foreign')
    assert foreign.read_text()=='foreign' and target.read_text()=='old'
