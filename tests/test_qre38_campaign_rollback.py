"""HF06: fresh native failure/rollback evidence and corrected successor."""
from __future__ import annotations

import copy
from pathlib import Path
import subprocess

import pytest

from devtool import git_campaign as campaign, git_campaign_lanes as lanes
from devtool import git_campaign_execution as execution
from devtool import launcher_v4_author as author, launcher_v4_package as packages
from devtool import milestone_ledger as ledger, milestone_roadmap as structured
from devtool.launcher_v4_failure import run_snapshot
from devtool.launcher_v4_install import build
from tests.test_launcher_v4_declarative import profile
from tests.test_qre38_campaign_lanes import registered, repo, git, runtime, start, refs  # noqa: F401
from tests.test_qre38_campaign_cli import call


def test_failed_successor_recovers_without_replay(registered, runtime, monkeypatch, capsys):
    root, left, right, spec = registered
    spec[0]['scope']['writes'] = ['docs', 'tests']
    cid = 'native-rollback'
    initial = start(registered, cid)
    folder = root.parent
    for key, path in [('XDG_STATE_HOME', folder/'state'), ('XDG_DATA_HOME', folder/'data')]:
        monkeypatch.setenv(key, str(path))
    runtime_commit = git(runtime, 'rev-parse', 'HEAD')
    runtime_tree = git(runtime, 'rev-parse', 'HEAD^{tree}')
    launcher_pin = packages.sha(build(runtime))

    def package(mid, name, succeeds):
        private = folder / ('author-' + name)
        subprocess.run(['git', 'clone', '-q', '--branch', 'lane-left', str(root), str(private)], check=True)
        git(private, 'remote', 'set-url', 'origin', 'https://github.com/example/fixture.git')
        git(private, 'config', 'user.name', 'Fixture author')
        git(private, 'config', 'user.email', 'fixture@example.invalid')
        base = git(left, 'rev-parse', 'HEAD')
        tree = git(left, 'rev-parse', 'HEAD^{tree}')
        assert git(private, 'rev-parse', 'HEAD') == base
        doc = ledger.parse((private/ledger.LEDGER).read_bytes())
        row = copy.deepcopy(doc['records'][-1]); row.update(milestone=mid, base=base, next=None)
        for item in row['roadmap']:
            if item['id'] == mid:
                item['implementation'] = 'SOURCE_COMPLETE'
        selector = 'tests/test_' + name + '.py'
        target = private/selector
        target.write_text(f'def test_{name}():\n    assert {succeeds}\n')
        row['regression'] = [{'path': selector, 'sha256': ledger.digest(target.read_bytes()), 'scope': 'Native rollback fixture'}]
        doc['records'].append(row)
        (private/ledger.LEDGER).write_bytes(structured.canonical(doc))
        git(private, 'add', '.'); git(private, 'commit', '-qm', 'Fixture ' + name)
        conf = {'schema': author.AUTHOR_SCHEMA, 'project': 'Private rollback fixture', 'repository': 'example/fixture',
                'branch': 'lane-left', 'base_branch': initial['primary']['branch'], 'base_commit': base, 'base_tree': tree,
                'post_commit': git(private, 'rev-parse', 'HEAD'), 'post_tree': git(private, 'rev-parse', 'HEAD^{tree}'),
                'runtime_commit': runtime_commit, 'runtime_tree': runtime_tree, 'entry': 'one', 'milestone': mid,
                'roadmap': {'id': 'fixture', 'revision': '1', 'milestones': [{'id': mid, 'title': 'Lane increment'}]},
                'name': name, 'commit_message': 'feat: ' + name, 'pr_title': 'Rollback fixture', 'pr_body': '',
                'validation': profile([selector])}
        raw = author.author(private, runtime, conf)
        archive = folder/(name + '.zip'); archive.write_bytes(raw)
        return archive, packages.sha(raw)

    def arguments(archive, digest):
        plan = campaign.plan_lane_execution(cid)
        assert plan['next_lane'] == 'left'
        return dict(plan_sha256=plan['digest'], lane_id='left', mode='sequential', max_parallel=2,
                    package_path=archive, package_sha256=digest, runtime=runtime, runtime_commit=runtime_commit,
                    runtime_tree=runtime_tree, launcher_sha256=launcher_pin, approved=True)

    first, first_pin = package('QRE41', 'first', True)
    success = campaign.dispatch_lane_execution(cid, **arguments(first, first_pin))
    assert success['status'] == 'NATIVE_INCREMENT_CHECKPOINTED'
    prior = success['state']; old_refs = refs(root); old_head = git(left, 'rev-parse', 'HEAD')
    bad, bad_pin = package('QRE42', 'bad', False)
    before = run_snapshot(left)
    result = campaign.dispatch_lane_execution(cid, **arguments(bad, bad_pin))
    assert result['status'] == 'NATIVE_RECONCILIATION_REQUIRED' and result['exit_code'] != 0
    intent = campaign.inspect_lane_execution(cid)['pending_intent']
    assert intent['before_runs'] == sorted(before)
    after = run_snapshot(left)
    from devtool.native_interruption import _catalog
    assert execution._fresh_apply_run(left, before, _catalog(left).runs) in after - before
    assert git(left, 'rev-parse', 'HEAD') == old_head and refs(root) == old_refs
    assert campaign.inspect_lane_campaign(cid)['state'] == prior
    original = execution.os.replace
    with monkeypatch.context() as patch:
        def interrupted(src, dst, **kwargs):
            if src == execution._pending(cid):
                raise OSError('interrupted before archive')
            return original(src, dst, **kwargs)
        patch.setattr(execution.os, 'replace', interrupted)
        with pytest.raises(OSError, match='interrupted before archive'):
            campaign.reconcile_lane_execution(cid, intent_sha256=intent['digest'], package_path=bad, approved=True)
    record = lanes._read(execution._failure_path(cid, bad_pin))
    assert record['failure']['rollback_current_verified'] and record['failure']['run_id'] in after - before
    assert campaign.inspect_lane_execution(cid)['pending_intent'] == intent
    result = call(capsys, root, 'execution-reconcile', cid, '--intent-sha256', intent['digest'], '--package', bad,
                  yes=True, rc=record['failure']['native_exit'])
    assert result['status'] == 'NATIVE_INCREMENT_ROLLED_BACK' and result['state'] == prior
    assert result['rollback_sha256'] == record['digest'] and not result['replay_authorized']
    assert run_snapshot(left) == after and refs(root) == old_refs
    assert campaign.inspect_lane_execution(cid)['pending_intent'] is None
    with pytest.raises(campaign.GitCampaignError, match='cannot be replayed'):
        campaign.dispatch_lane_execution(cid, **arguments(bad, bad_pin))
    assert run_snapshot(left) == after
    good, good_pin = package('QRE42', 'corrected', True)
    corrected = campaign.dispatch_lane_execution(cid, **arguments(good, good_pin))
    assert corrected['status'] == 'NATIVE_INCREMENT_CHECKPOINTED'
    final = corrected['state']
    assert final['revision'] == prior['revision'] + 1
    assert final['lanes'][0]['generations'][:2] == prior['lanes'][0]['generations']
    assert final['lanes'][1] == prior['lanes'][1]
    assert git(root, 'rev-parse', 'HEAD') == git(right, 'rev-parse', 'HEAD') == initial['primary']['source_sha']
    assert run_snapshot(left) - after


def test_fresh_apply_run_with_validation(tmp_path):
    root = tmp_path
    def row(rid, command, **changes):
        return dict(run_id=rid, repo_root=str(root), command_id=command,
                    dispatch_state='terminal', status='succeeded', exit_code=0,
                    transaction_intents=[]) | changes
    before = frozenset({'old'})
    rows = {'old': {}, 'validation': row('validation', 'validate-overlay'),
            'apply': row('apply', 'apply', status='failed', exit_code=1)}
    assert execution._fresh_apply_run(root, before, rows) == 'apply'
    for bad in (
        {k: v for k, v in rows.items() if k != 'old'},
        {k: v for k, v in rows.items() if k != 'apply'},
        rows | {'other': row('other', 'apply')},
        rows | {'other': row('other', 'validate-overlay')},
        rows | {'other': row('other', 'status')},
        rows | {'validation': row('validation', 'validate-overlay', transaction_intents=['tx'])},
        rows | {'validation': row('validation', 'validate-overlay', exit_code=1)},
        rows | {'apply': row('apply', 'apply', repo_root='/other')},
        rows | {'apply': row('apply', 'apply', dispatch_state='running')},
    ):
        with pytest.raises(campaign.GitCampaignError):
            execution._fresh_apply_run(root, before, bad)
