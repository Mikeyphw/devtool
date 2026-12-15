"""HF05: canonical CLI dispatch over real Git campaign fixtures."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from devtool import git_campaign as campaign, git_campaign_cli as adapter
from devtool import git_campaign_lanes as lanes, git_campaign_execution as execution
from devtool.cli import main, build_parser
from devtool.core_registry import assert_parser_matches_canonical_registry
from tests.test_qre38_campaign_lanes import registered, repo, git, refs, runtime  # noqa: F401
from tests.test_qre38_campaign_integration import completed, CID, _merge  # noqa: F401


def call(capsys, root, action, *args, yes=False, rc=0, global_args=()):
    argv = ['--repo', str(root), *global_args, 'git', 'campaign', action, *map(str, args), '--json']
    if yes:
        argv += ['--yes']
    actual = main(argv)
    out = capsys.readouterr()
    assert actual == rc, (argv, actual, out.out, out.err)
    return json.loads(out.out)


def write_spec(registered):
    root, _, _, spec = registered
    path = root.parent / 'lanes.json'
    path.write_text(json.dumps(spec))
    return path


def register(capsys, registered, cid='cli-campaign'):
    root, _, _, _ = registered
    spec = write_spec(registered)
    plan = call(capsys, root, 'lane-plan', cid, '--lanes-file', spec)
    state = call(capsys, root, 'lane-start', cid, '--lanes-file', spec, '--plan-sha256', plan['digest'], yes=True)
    return state, spec


def test_canonical_command_inventory(capsys):
    parser = build_parser()
    assert_parser_matches_canonical_registry(parser)
    for action in adapter.ACTIONS:
        with pytest.raises(SystemExit) as stop:
            parser.parse_args(['git', 'campaign', action, '--help'])
        assert stop.value.code == 0
    capsys.readouterr()


def test_readonly_and_registration_real_cli(registered, capsys):
    root, left, right, _ = registered
    spec = write_spec(registered); cid = 'cli-campaign'
    before = refs(root)
    base = git(root, 'rev-parse', 'HEAD')
    observed = call(capsys, root, 'roadmap-plan', '--source-commit', base)
    assert observed['commit'] == base and not observed['acceptance_verified']
    proposal = call(capsys, root, 'lane-plan', cid, '--lanes-file', spec)
    assert proposal == campaign.plan_lane_campaign(root, cid, json.loads(spec.read_text()))
    assert not campaign.campaign_root(cid).exists() and refs(root) == before
    refused = call(capsys, root, 'lane-start', cid, '--lanes-file', spec, '--plan-sha256', proposal['digest'], rc=2)
    assert 'approval required' in refused['reason'] and not campaign.campaign_root(cid).exists()
    for global_args in (('--dry-run',), ('--force',), ('--ssh', 'example'), ('--offline',)):
        refused = call(capsys, root, 'lane-start', cid, '--lanes-file', spec, '--plan-sha256', proposal['digest'],
                       rc=2, yes=True, global_args=global_args)
        assert 'Unsupported global option' in refused['reason'] and not campaign.campaign_root(cid).exists()
    state = call(capsys, root, 'lane-start', cid, '--lanes-file', spec, '--plan-sha256', proposal['digest'], yes=True)
    assert state['revision'] == 0 and state['subject_kind'] == 'same-repository'
    actual = call(capsys, root, 'lane-status', cid)
    assert actual['state'] == state and actual['refs_match']
    assert call(capsys, root, 'execution-status', cid)['pending_intent'] is None
    plan = call(capsys, root, 'execution-plan', cid, '--mode', 'hybrid', '--max-parallel', 3)
    assert plan == campaign.plan_lane_execution(cid, mode='hybrid', max_parallel=3)
    assert not plan['dispatch_authorized'] and plan['execution_limit'] == 1
    assert call(capsys, root, 'integration-status', cid)['state']['active'] is None
    assert call(capsys, left, 'lane-status', cid, rc=2)['status'] == 'REFUSED'
    assert call(capsys, right, 'execution-status', cid, rc=2)['status'] == 'REFUSED'
    assert refs(root) and all(git(p, 'rev-parse', 'HEAD') == base for p in (root, left, right))


def test_input_refusals_are_side_effect_free(registered, capsys):
    root, _, _, _ = registered; spec = write_spec(registered)
    before = refs(root)
    for value in ('{"a":1,"a":2}', 'null', '[{"unknown":true}]', '[' + ' '*lanes.LIMIT + ']'):
        spec.write_text(value)
        result = call(capsys, root, 'lane-plan', 'bad-input', '--lanes-file', spec, rc=2)
        assert result['status'] == 'REFUSED'
    spec.unlink(); spec.symlink_to(root / 'docs' / 'DEVTOOL_MILESTONE_LEDGER.json')
    assert call(capsys, root, 'lane-plan', 'bad-input', '--lanes-file', spec, rc=2)['status'] == 'REFUSED'
    spec.unlink()
    if hasattr(os, 'mkfifo'):
        os.mkfifo(spec)
        assert call(capsys, root, 'lane-plan', 'bad-input', '--lanes-file', spec, rc=2)['status'] == 'REFUSED'
        spec.unlink()
    assert not campaign.campaign_root('bad-input').exists() and refs(root) == before


@pytest.mark.parametrize('when', ['before', 'after'])
def test_cli_registration_recovery_without_replay(registered, capsys, monkeypatch, when):
    root, _, _, _ = registered; spec = write_spec(registered); cid = 'cli-recover'
    plan = call(capsys, root, 'lane-plan', cid, '--lanes-file', spec)
    original = lanes._git
    def interrupted(repo, *args, **kw):
        if args[0] == 'update-ref':
            if when == 'after':
                original(repo, *args, **kw)
            raise OSError('interrupted fixture')
        return original(repo, *args, **kw)
    with monkeypatch.context() as patch:
        patch.setattr(lanes, '_git', interrupted)
        assert call(capsys, root, 'lane-start', cid, '--lanes-file', spec,
                    '--plan-sha256', plan['digest'], yes=True, rc=2)['status'] == 'REFUSED'
    before = refs(root)
    pending = call(capsys, root, 'lane-status', cid)
    assert pending['state'] is None and pending['pending']
    assert call(capsys, root, 'lane-reconcile', cid, '--journal-sha256', '0'*64, yes=True, rc=2)['status'] == 'REFUSED'
    result = call(capsys, root, 'lane-reconcile', cid, '--journal-sha256', pending['journal_sha256'], yes=True)
    assert result['status'] == ('OBSERVED_NO_REF_EFFECT' if when == 'before' else 'OBSERVED_COMMITTED_REFS')
    assert not result['replay_authorized'] and refs(root) == before
    assert campaign.campaign_path(cid).exists() == (when == 'after')


def test_cli_dispatch_and_checkpoint_refusals(registered, capsys):
    root, _, _, _ = registered; cid = 'cli-campaign'
    state, _ = register(capsys, registered, cid)
    plan = call(capsys, root, 'execution-plan', cid)
    args = (cid, '--plan-sha256', plan['digest'], '--lane-id', plan['next_lane'], '--package', root.parent/'missing.zip',
            '--package-sha256', '0'*64, '--runtime', root.parent/'missing-runtime', '--runtime-commit', '0'*40,
            '--runtime-tree', '0'*40, '--launcher-sha256', '0'*64)
    assert call(capsys, root, 'execution-apply', *args, rc=2)['status'] == 'REFUSED'
    assert call(capsys, root, 'execution-apply', *args, yes=True, rc=2)['status'] == 'REFUSED'
    assert call(capsys, root, 'execution-reconcile', cid, '--intent-sha256', '0'*64, '--package', root.parent/'missing.zip',
                yes=True, rc=2)['status'] == 'REFUSED'
    check = (cid, '--lane-id', 'left', '--expected-revision', 0, '--expected-generation', 0,
             '--state-sha256', state['digest'], '--package', root.parent/'missing.zip', '--package-sha256', '0'*64)
    assert call(capsys, root, 'lane-checkpoint', *check, yes=True, rc=2)['status'] == 'REFUSED'
    assert not execution._pending(cid).exists() and not lanes._pending(cid).exists()
    assert call(capsys, root, 'lane-status', cid)['state'] == state


def test_cli_integration_review_apply_recovery_rollback(completed, capsys, monkeypatch):
    root, left, _, state = completed
    proposal = call(capsys, root, 'integration-plan', CID, '--lane', 'left', '--gate', 'source', '--gate', 'integration')
    proposal_path = root.parent/'proposal.json'; proposal_path.write_text(json.dumps(proposal))
    dest = root.parent/'combined-cli'; before = refs(root)
    args = (CID, '--proposal-file', proposal_path, '--plan-sha256', proposal['digest'],
            '--destination', dest, '--branch', 'feature/combined-cli')
    assert call(capsys, root, 'integration-prepare', *args, rc=2)['status'] == 'REFUSED'
    assert not dest.exists() and refs(root) == before
    assert call(capsys, root, 'integration-prepare', *args, yes=True)['disposition'] == 'MATCHING'
    merge = _merge(dest, git(left, 'rev-parse', 'HEAD'))
    args = (CID, '--proposal-file', proposal_path, '--candidate-root', dest, '--merge-commit', merge)
    review = call(capsys, root, 'integration-review', *args)
    assert not review['qualification_verified'] and not review['native_delivery_authorized']
    assert call(capsys, root, 'integration-apply', *args, '--review-sha256', '0'*64, yes=True, rc=2)['status'] == 'REFUSED'
    original = lanes._git
    def interrupted(repo, *args, **kw):
        if args[0] == 'update-ref':
            original(repo, *args, **kw)
            raise OSError('interrupted fixture')
        return original(repo, *args, **kw)
    with monkeypatch.context() as patch:
        patch.setattr(lanes, '_git', interrupted)
        assert call(capsys, root, 'integration-apply', *args, '--review-sha256', review['digest'],
                    yes=True, rc=2)['status'] == 'REFUSED'
    pending = call(capsys, root, 'integration-status', CID)
    assert pending['pending']; before = refs(root)
    recovered = call(capsys, root, 'integration-reconcile', CID, '--journal-sha256', pending['journal_sha256'], yes=True)
    assert recovered['status'] == 'OBSERVED_COMMITTED_REFS' and refs(root) == before
    active = call(capsys, root, 'integration-status', CID)
    assert active['candidate']['commit'] == merge and not active['qualification_verified']
    assert call(capsys, root, 'integration-rollback', CID, '--state-sha256', '0'*64, yes=True, rc=2)['status'] == 'REFUSED'
    rolled = call(capsys, root, 'integration-rollback', CID, '--state-sha256', active['state']['digest'], yes=True)
    assert rolled['state']['active'] is None and call(capsys, root, 'lane-status', CID)['state'] == state
    assert git(root, 'rev-parse', 'HEAD') == state['primary']['source_sha']


def test_explicit_copy_only_and_stdout_fallback(registered, capsys, monkeypatch):
    from devtool import clipboard
    root, _, _, _ = registered; spec = write_spec(registered); cid = 'copy-fixture'
    seen = []
    def copy(payload, preferred='auto'):
        seen.append(json.loads(payload)); return clipboard.ClipboardResult(False, reason='fixture unavailable')
    monkeypatch.setattr(clipboard, 'copy_text', copy)
    call(capsys, root, 'lane-plan', cid, '--lanes-file', spec)
    assert not seen
    result = call(capsys, root, 'lane-plan', cid, '--lanes-file', spec, global_args=('--copy',))
    assert seen == [result]
    call(capsys, root, 'lane-plan', cid, '--lanes-file', spec, global_args=('--copy', '--no-clipboard'))
    assert len(seen) == 1
    result = call(capsys, root, 'lane-start', cid, '--lanes-file', spec, '--plan-sha256', '0'*64, rc=2, global_args=('--copy',))
    assert len(seen) == 2 and seen[-1] == result


def test_real_process_readonly_plan(registered):
    root, _, _, _ = registered; spec = write_spec(registered); cid = 'subprocess-fixture'
    result = subprocess.run([sys.executable, '-B', '-m', 'devtool', '--repo', str(root), 'git', 'campaign',
                             'lane-plan', cid, '--lanes-file', str(spec), '--json'],
                            cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=60, check=False)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == campaign.plan_lane_campaign(root, cid, json.loads(spec.read_text()))
    assert not campaign.campaign_root(cid).exists() and not refs(root)


@pytest.mark.parametrize('child, expected', [(0, 2), (7, 7), (-15, 143)])
def test_unverified_native_result_is_nonzero(registered, capsys, monkeypatch, child, expected):
    # Boundary-only control: never interpret a nonverified native reply as
    # success. Actual apply/recovery is independently exercised below.
    root, _, _, _ = registered; cid = 'cli-campaign'
    register(capsys, registered, cid)
    plan = call(capsys, root, 'execution-plan', cid)
    result = {'status': 'NATIVE_RECONCILIATION_REQUIRED', 'exit_code': child,
              'intent_sha256': 'a'*64, 'replay_authorized': False}
    monkeypatch.setattr(campaign, 'dispatch_lane_execution', lambda *a, **kw: result)
    assert call(capsys, root, 'execution-apply', cid, '--plan-sha256', plan['digest'],
                '--lane-id', plan['next_lane'], '--package', root.parent/'fixture.zip', '--package-sha256', '0'*64,
                '--runtime', root.parent/'runtime', '--runtime-commit', '0'*40, '--runtime-tree', '0'*40,
                '--launcher-sha256', '0'*64, yes=True, rc=expected) == result


def test_real_native_cli_two_lane_lifecycle(registered, runtime, capsys, monkeypatch):
    """Two real native applies; CLI checkpoint, no-replay recovery and integration."""
    from devtool import launcher_v4_author as author, launcher_v4_package as packages
    from devtool import milestone_ledger as ledger, milestone_roadmap as structured
    from devtool.launcher_v4_install import build
    from tests.test_launcher_v4_declarative import profile
    from tests.test_qre38_campaign_integration import _append
    import copy

    root, left, right, spec = registered; cid = 'native-cli-integration'
    spec[0]['milestones'] = ['QRE41']
    for lane in spec:
        lane['scope'] = {'known': True, 'reads': [], 'writes': ['docs', 'tests'], 'resources': []}
    state, _ = register(capsys, registered, cid); base = state['primary']['source_sha']
    folder = root.parent
    for key, path in [('XDG_STATE_HOME', folder/'state'), ('XDG_DATA_HOME', folder/'data')]:
        monkeypatch.setenv(key, str(path))
    launcher_pin = packages.sha(build(runtime)); runtime_commit = git(runtime, 'rev-parse', 'HEAD')
    runtime_tree = git(runtime, 'rev-parse', 'HEAD^{tree}')
    for lid, mid in [('left', 'QRE41'), ('right', 'QRE43')]:
        private = folder/f'author-{lid}'
        subprocess.run(['git', 'clone', '-q', str(root), str(private)], check=True)
        git(private, 'remote', 'set-url', 'origin', 'https://github.com/example/fixture.git')
        git(private, 'config', 'user.name', 'Fixture author'); git(private, 'config', 'user.email', 'fixture@example.invalid')
        git(private, 'switch', '-c', f'lane-{lid}'); _append(private, mid, lid)
        conf = {'schema': author.AUTHOR_SCHEMA, 'project': 'Private CLI integration fixture', 'repository': 'example/fixture',
                'branch': f'lane-{lid}', 'base_branch': state['primary']['branch'], 'base_commit': base,
                'base_tree': state['primary']['source_tree'], 'post_commit': git(private, 'rev-parse', 'HEAD'),
                'post_tree': git(private, 'rev-parse', 'HEAD^{tree}'), 'runtime_commit': runtime_commit,
                'runtime_tree': runtime_tree, 'entry': 'one', 'milestone': mid,
                'roadmap': {'id': 'fixture', 'revision': '1', 'milestones': [{'id': mid, 'title': 'Lane increment'}]},
                'name': f'cli-{lid}', 'commit_message': f'feat: native {lid} increment', 'pr_title': 'CLI integration', 'pr_body': '',
                'validation': profile([f'tests/test_{lid}.py'])}
        raw = author.author(private, runtime, conf); archive = folder/f'{lid}.zip'; archive.write_bytes(raw)
        plan = call(capsys, root, 'execution-plan', cid, '--mode', 'hybrid')
        assert plan['next_lane'] == lid
        args = (cid, '--plan-sha256', plan['digest'], '--lane-id', lid, '--mode', 'hybrid',
                '--package', archive, '--package-sha256', packages.sha(raw), '--runtime', runtime,
                '--runtime-commit', runtime_commit, '--runtime-tree', runtime_tree, '--launcher-sha256', launcher_pin)
        if lid == 'left':
            result = call(capsys, root, 'execution-apply', *args, yes=True)
            assert result['status'] == 'NATIVE_INCREMENT_CHECKPOINTED'
            state = result['state']
        else:
            # Inject only the dispatcher loss after actual native apply, not
            # the native result or receipt. No subprocess replay is permitted.
            def interrupted(*_args, **_kwargs):
                raise OSError('fixture dispatcher interrupted after native apply')
            with monkeypatch.context() as patch:
                patch.setattr(execution, '_finish', interrupted)
                result = call(capsys, root, 'execution-apply', *args, yes=True, rc=2)
            assert result['status'] == 'REFUSED'
            intent = call(capsys, root, 'execution-status', cid)['pending_intent']
            assert intent['package_sha256'] == packages.sha(raw)
            assert call(capsys, root, 'lane-status', cid)['state'] == state
            assert call(capsys, root, 'execution-apply', *args, yes=True, rc=2)['status'] == 'REFUSED'
            # Explicit checkpoint of the already-applied exact package, then
            # reconcile the original execution intent from its actual receipt.
            state = call(capsys, root, 'lane-checkpoint', cid, '--lane-id', lid,
                         '--expected-revision', state['revision'], '--expected-generation', 0,
                         '--state-sha256', state['digest'], '--package', archive, '--package-sha256', packages.sha(raw), yes=True)
            result = call(capsys, root, 'execution-reconcile', cid, '--intent-sha256', intent['digest'], '--package', archive, yes=True)
            assert result['status'] == 'NATIVE_INCREMENT_CHECKPOINTED' and result['state'] == state
            assert call(capsys, root, 'execution-status', cid)['pending_intent'] is None
        generation = lanes._lane(state, lid)['generations'][-1]
        assert generation['native']['receipt']['session_id'] and generation['native']['receipt']['transaction_id']
        assert generation['tree'] == conf['post_tree']
    assert state['revision'] == 2
    proposal = call(capsys, root, 'integration-plan', cid, '--lane', 'left', '--lane', 'right',
                    '--gate', 'source', '--gate', 'integration', '--gate', 'hosted')
    plan_file = folder/'cli-integration-plan.json'; plan_file.write_text(json.dumps(proposal))
    dest = folder/'cli-combined'
    prepared = call(capsys, root, 'integration-prepare', cid, '--proposal-file', plan_file,
                    '--plan-sha256', proposal['digest'], '--destination', dest, '--branch', 'feature/cli-combined', yes=True)
    assert prepared['disposition'] == 'MATCHING'
    first = _merge(dest, git(left, 'rev-parse', 'HEAD'))
    merge = subprocess.run(['git', '-C', str(dest), 'merge', '--no-ff', '--no-commit', git(right, 'rev-parse', 'HEAD')],
                           capture_output=True, check=False)
    assert merge.returncode == 1 and 'CONFLICT' in merge.stdout.decode()
    a = ledger.parse((left/ledger.LEDGER).read_bytes()); b = ledger.parse((right/ledger.LEDGER).read_bytes())
    a['records'].append(b['records'][-1]); combined = copy.deepcopy(a['records'][-1])
    combined.update(milestone='QRE44', base=first, next=None)
    for item in combined['roadmap']:
        if item['id'] == 'QRE41':
            item['implementation'] = 'SOURCE_COMPLETE'
    a['records'].append(combined); (dest/ledger.LEDGER).write_bytes(structured.canonical(a))
    git(dest, 'add', '.'); git(dest, 'commit', '-qm', 'Reviewed CLI combined history')
    second = git(dest, 'rev-parse', 'HEAD')
    review_args = (cid, '--proposal-file', plan_file, '--candidate-root', dest, '--merge-commit', first, '--merge-commit', second)
    review = call(capsys, root, 'integration-review', *review_args)
    assert review['candidate']['commit'] == second and not review['qualification_verified']
    combined_run = subprocess.run([sys.executable, '-B', '-m', 'pytest', '-q', '-p', 'no:cacheprovider',
                                   'tests/test_left.py', 'tests/test_right.py'], cwd=dest, capture_output=True, text=True,
                                  env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'}, check=False)
    (folder/'combined-source.log').write_text(combined_run.stdout + combined_run.stderr)
    assert combined_run.returncode == 0, combined_run.stdout
    result = call(capsys, root, 'integration-apply', *review_args, '--review-sha256', review['digest'], yes=True)
    assert result['candidate']['commit'] == second and result['refs_match'] and not result['acceptance_verified']
    rolled = call(capsys, root, 'integration-rollback', cid, '--state-sha256', result['state']['digest'], yes=True)
    assert rolled['state']['active'] is None and call(capsys, root, 'lane-status', cid)['state'] == state
    assert git(root, 'rev-parse', 'HEAD') == base
    assert git(left, 'rev-parse', 'HEAD') == lanes._lane(state, 'left')['generations'][-1]['commit']
    assert git(right, 'rev-parse', 'HEAD') == lanes._lane(state, 'right')['generations'][-1]['commit']
    (folder/'cli-native-evidence.json').write_text(json.dumps({'state': state, 'review': review, 'integration': result, 'rollback': rolled}, indent=2))


@pytest.mark.parametrize('status, rc', [('NATIVE_WAVE_CHECKPOINTED', 0), ('NATIVE_WAVE_PARTIAL_ROLLBACK', 2),
                                       ('NATIVE_WAVE_ROLLED_BACK', 2), ('NATIVE_WAVE_RECONCILIATION_REQUIRED', 2)])
def test_wave_cli_preserves_outcome_exit_code(registered, capsys, monkeypatch, status, rc):
    root, _, _, _ = registered
    result = {'status': status, 'exit_code': rc, 'replay_authorized': False, 'acceptance_verified': False}
    monkeypatch.setattr(adapter, '_dispatch', lambda args, action: result)
    assert call(capsys, root, 'execution-wave-reconcile', 'fixture', '--intent-sha256', '0'*64, yes=True, rc=rc) == result
