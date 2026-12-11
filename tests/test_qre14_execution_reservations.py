"""Native reservation attachment, process-exit recovery and exact output reuse."""
from copy import deepcopy
import hashlib
import os
from pathlib import Path
import subprocess
import sys
from threading import Barrier, Thread

import pytest

from devtool import actions_dispatch as dispatch, ci24_receipts as receipts
from devtool import native_merge_delivery as merge_delivery, qualification_reservations as reservations
from devtool import qualification_workflows as q, release_reuse as release
from devtool.github_actions import GitHubActionsError
from tests.test_eor04_ci24_receipts import source, store  # noqa: F401
from tests.test_native_merge_delivery import merge, git  # noqa: F401
from tests.test_qualification_workflows import FakeApi, SLUG
from test_qre07_release_reuse import scenario, RUN  # noqa: F401


@pytest.fixture
def manual(source, monkeypatch):
    root, other, head, tree = source
    repository = {'id': 81, 'full_name': SLUG}
    plan = {'repository': SLUG, 'repository_id': 81, 'workflow_id': 42,
            'workflow_path': '.github/workflows/' + q.WORKFLOW,
            'pre_dispatch_sha': head, 'ref': 'feature/source'}
    api = FakeApi(head)
    remote = {**api.get_run(SLUG, 1234), 'repository': repository,
              'head_repository': repository, 'path': plan['workflow_path']}
    api.get_run = lambda *a: deepcopy(remote)
    posts = []
    def fake_dispatch(*a, **kw):
        if not kw['execute']:
            return plan.copy()
        posts.append(1)
        request = kw['reserved_request_id']
        dispatch._durable_record(dispatch._request_root(request) / (request + '.json'), {
            **plan, 'schema': 1, 'request_id': request, 'state': 'accepted-correlated',
            'run_id': 1234, 'inputs_sha256': dispatch._inputs_digest({})})
        return {**plan, 'request_id': request, 'run_id': 1234}
    monkeypatch.setattr(q, 'dispatch_workflow', fake_dispatch)
    return root, other, head, tree, api, remote, posts


def test_equivalent_worktrees_share_one_native_dispatch(manual):
    root, other, _, _, api, _, posts = manual
    barrier = Barrier(2)
    results, errors = [], []
    def start(path):
        try:
            barrier.wait(timeout=10)
            results.append(q.ci24_start(path, client=api, slug=SLUG, share_execution=True))
        except BaseException as exc:
            errors.append(exc)
    threads = [Thread(target=start, args=(path,)) for path in (root, other)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(40)
    assert not any(t.is_alive() for t in threads) and not errors
    assert posts == [1]
    assert {x['state'] for x in results} == {'DISPATCHED_UNOBSERVED', 'SHARED_RUN_ATTACHED'}
    assert all(x['run_id'] == 1234 and not x['ci_verified'] for x in results)


@pytest.mark.parametrize('field,value', [('head_sha','0'*40), ('run_attempt',2), ('workflow_id',99),
    ('head_repository',{'id':82,'full_name':SLUG}), ('path','.github/workflows/other.yml')])
def test_drift_never_reattaches_or_dispatches(manual, field, value):
    root, other, _, _, api, remote, posts = manual
    q.ci24_start(root, client=api, slug=SLUG)
    remote[field] = value
    with pytest.raises(GitHubActionsError):
        q.ci24_start(other, client=api, slug=SLUG, share_execution=True)
    assert posts == [1]


def test_unresolved_dispatch_is_not_replayed(manual, monkeypatch):
    root, other, _, _, api, _, posts = manual
    original = q.dispatch_workflow
    def unknown(*args, **kwargs):
        if kwargs['execute']:
            posts.append(1)
            raise GitHubActionsError('uncertain')
        return original(*args, **kwargs)
    monkeypatch.setattr(q, 'dispatch_workflow', unknown)
    with pytest.raises(GitHubActionsError, match='DO NOT RETRY'):
        q.ci24_start(root, client=api, slug=SLUG)
    result = q.ci24_start(other, client=api, slug=SLUG, share_execution=True)
    assert posts == [1] and result['state'] == 'SHARED_EXECUTION_PENDING'
    assert result['run_id'] is None and not result['qualification_complete']


def test_reservation_cannot_be_rebound(source, manual):
    root, _, _, _, api, _, _ = manual
    q.ci24_start(root, client=api, slug=SLUG)
    s = store(source)
    with s.locked():
        old = s.select()
        row = deepcopy(old.row)
        row['execution_reservation']['inputs_sha256'] = '0' * 64
        with pytest.raises(GitHubActionsError, match='reservation changed'):
            s.save(row, old)
        assert s.select().row == old.row


def test_output_lock_serializes_real_process_and_recovers(tmp_path, monkeypatch):
    monkeypatch.setenv('DEVTOOL_XDG_DIR', str(tmp_path/'state'))
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path/'legacy'))
    destination = tmp_path/'output'
    env = {**os.environ, 'PYTHONPATH': str(Path(__file__).resolve().parents[1])}
    child = subprocess.Popen([sys.executable, '-c', '''from devtool.qualification_reservations import output_lock
import sys,time
with output_lock(sys.argv[1]):
    print('LOCKED',flush=True)
    time.sleep(60)
''', str(destination)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    try:
        assert child.stdout.readline().strip() == 'LOCKED'
        monkeypatch.setattr(reservations, 'WAIT_SECONDS', 0)
        with pytest.raises(GitHubActionsError, match='active'):
            with reservations.output_lock(destination):
                pytest.fail('concurrent ownership')
    finally:
        child.kill(); child.communicate(timeout=10)
    with reservations.output_lock(destination):
        assert not destination.exists()


def test_shared_release_revalidates_bytes_and_native_proof(scenario, monkeypatch, tmp_path):
    monkeypatch.setenv('DEVTOOL_XDG_DIR', str(tmp_path/'state'))
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path/'legacy'))
    f = scenario()
    original = f.prepare()
    monkeypatch.setattr(release, 'stage_candidate', lambda *a: pytest.fail('duplicate staging'))
    def attach():
        return release.prepare(f.root, f.api, str(f.policy_file), RUN, 1, f.destination, share_execution=True)
    assert attach() == original and not original['qualified_release']
    (f.destination/'app.apk').write_bytes(b'tampered')
    with pytest.raises((GitHubActionsError, ValueError)):
        attach()


def test_concurrent_merge_preparation_imports_once(merge, tmp_path):
    repo, binding = merge
    bundle = tmp_path/'merge.bundle'
    git(repo, 'bundle', 'create', str(bundle), 'refs/heads/feature/sync', '^'+binding['base_commit'])
    target = tmp_path/'target'
    subprocess.run(['git','clone','--no-local','--single-branch','--branch','main',str(repo),str(target)],check=True,capture_output=True)
    git(target,'remote','set-url','origin','https://github.com/example/fork.git')
    dest = tmp_path/'candidate'
    digest = hashlib.sha256(bundle.read_bytes()).hexdigest()
    barrier = Barrier(2)
    results, errors = [], []
    def prepare():
        try:
            barrier.wait(timeout=10)
            results.append(merge_delivery.prepare(target,dest,binding,bundle,digest))
        except BaseException as exc:
            errors.append(exc)
    threads = [Thread(target=prepare) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(40)
    assert not any(t.is_alive() for t in threads) and not errors
    assert sorted(r['imported'] for r in results) == [False, True]
    assert all(r['disposition']=='MATCHING' for r in results)
    assert git(dest,'rev-parse','HEAD') == binding['merge_commit']


def test_running_and_failed_are_not_qualified(manual):
    root, other, _, _, api, remote, posts = manual
    q.ci24_start(root, client=api, slug=SLUG)
    remote.update(status='in_progress', conclusion=None)
    result = q.ci24_start(other, client=api, slug=SLUG, share_execution=True)
    assert result['shared_execution']['execution_disposition'] == 'RUNNING_SHARED'
    remote.update(status='completed', conclusion='failure')
    result = q.ci24_start(other, client=api, slug=SLUG, share_execution=True)
    assert result['shared_execution']['remote_conclusion'] == 'failure'
    assert result['shared_execution']['execution_disposition'] == 'REVERIFY_REQUIRED'
    assert not result['qualification_complete'] and not result['ci_verified'] and posts == [1]


def test_tampered_dispatch_journal_refuses_attachment(manual):
    root, other, _, _, api, _, posts = manual
    request = q.ci24_start(root, client=api, slug=SLUG)['request_id']
    path = dispatch._request_root(request) / (request + '.json')
    row = receipts.read(path)[1]
    row['inputs_sha256'] = '0'*64
    dispatch._durable_record(path, row)
    with pytest.raises(GitHubActionsError, match='journal does not bind'):
        q.ci24_start(other, client=api, slug=SLUG, share_execution=True)
    assert posts == [1]


def test_observer_waits_without_dispatch(monkeypatch):
    calls, waits = [], []
    def observe():
        calls.append(1)
        if len(calls) == 1:
            raise receipts.OperationActive('active')
        return {'ci_verified': True}
    monkeypatch.setattr(q.presentation, 'message', lambda *_: True)
    monkeypatch.setattr(q.presentation, 'wait', lambda delay, **kw: waits.append(delay))
    assert q._observe_ci24(observe, checks=2, interval=1, pending_message='pending')['ci_verified']
    assert calls == [1, 1] and waits == [1]
