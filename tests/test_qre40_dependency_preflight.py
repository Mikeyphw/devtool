"""Real child dependencies, reviewed roster closure and pre-collection refusal."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from devtool import local_source_qualification as q
from devtool import qualification_campaign_recovery as r
from devtool import qualification_dependency_preflight as d

from test_qre22_qre25_campaign_recovery import campaign, worker  # noqa: F401 -- fixture registration


def row(path='tests/test_a.py', placement='test', *deps):
    return {'path': path, 'placement': placement,
            'requires': [{'kind': k, 'name': n} for k, n in deps]}


def reviewed_spec(review, roster):
    spec = {'schema': d.SCHEMA, 'runner_sha256': q.file_hash(r.RUNNER)[0],
            'dependency_sha256': q.file_hash(Path(d.__file__))[0],
            'review_sha256': r.pin(review), 'python_aliases': ['python', 'python3'], 'roster': roster}
    return spec, r.pin(spec)


@pytest.fixture
def child(tmp_path):
    root = tmp_path / 'repo'; root.mkdir()
    subprocess.run(['git', 'init', '-q', str(root)], check=True)
    subprocess.run(['git', '-C', str(root), '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                    'commit', '--allow-empty', '-qm', 'fixture'], check=True)
    tools = tmp_path / 'tools'; tools.mkdir()
    for name, path in [('python', sys.executable), ('python3', sys.executable), ('git', shutil.which('git'))]:
        (tools / name).symlink_to(path)
    env = q.base_env([str(tools)]); env['HOME'] = str(tmp_path); env['PYTHONPATH'] = str(root)
    return root, {'python': sys.executable}, tools, env


def check(child, *deps):
    root, review, _, env = child
    return d.child_checks(root, review, {'python_aliases': ['python', 'python3'],
                          'roster': [row('tests/test_a.py', 'test', *deps)]}, env)


@pytest.mark.parametrize('tool', ['go', 'node', 'npm', 'ruff'])
def test_missing_local_tool_is_specific(child, tool):
    with pytest.raises(q.Refusal, match='PREFLIGHT_DEPENDENCY_TOOL_MISSING:' + tool):
        check(child, ('tool', tool))


@pytest.mark.parametrize('kind,name,code', [
    ('module', 'qre40_nonexistent_cryptography_dependency', 'MODULE'),
    ('module-cli', 'qre40_nonexistent_ruff_cli', 'MODULE_CLI'),
    ('git-object', 'a' * 40, 'HISTORY_OBJECT_MISSING'),
])
def test_missing_dependency_is_not_test_failure(child, kind, name, code):
    with pytest.raises(q.Refusal, match=code):
        check(child, (kind, name))


def test_real_go_node_and_crypto_history(child):
    root, _, tools, env = child
    env['PATH'] = str(Path(sys.executable).parent) + ':' + str(tools)
    actual = [('module', 'json'), ('module-cli', 'pytest'), ('git-object', q.git(root, child[3], 'rev-parse', 'HEAD'))]
    # Exercise real optional prerequisites when present. Missing-tool controls
    # remain unconditional and separate from this host capability observation.
    for name in ('go', 'node', 'npm'):
        binary = shutil.which(name)
        if binary:
            (tools / name).symlink_to(binary)
            actual.append(('tool', name))
    pytest.importorskip('cryptography')
    actual.append(('crypto', 'ed25519'))
    result = check(child, *actual)
    assert result['status'] == 'PREFLIGHT_PASS' and not result['source_admitted']
    assert {(x['kind'], x['name']) for x in result['local']} == set(actual)


def test_missing_cryptography_and_wrong_editable_are_refused(child, tmp_path):
    root, _, tools, env = child
    venv = tmp_path / 'bare'
    subprocess.run([sys.executable, '-m', 'venv', '--without-pip', str(venv)], check=True)
    exe = venv / 'bin/python'
    for alias in ('python', 'python3'):
        (tools / alias).unlink(); (tools / alias).symlink_to(exe)
    # Use the actual venv bin paths rather than a symlink outside it.
    env['PATH'] = str(venv / 'bin') + ':' + str(tools)
    bare = root, {'python': str(exe)}, tools, env
    with pytest.raises(q.Refusal, match='PREFLIGHT_DEPENDENCY_CRYPTO_FAILED:ed25519'):
        check(bare, ('crypto', 'ed25519'))
    with pytest.raises(q.Refusal, match='PREFLIGHT_DEPENDENCY_MODULE_CLI_FAILED:ruff'):
        check(bare, ('module-cli', 'ruff'))
    site = Path(subprocess.check_output([str(exe), '-I', '-c',
                    'import sysconfig; print(sysconfig.get_path("purelib"))'], text=True).strip())
    (root / 'qre40_fixture.py').write_text('VALUE = 1\n')
    (site / 'qre40_fixture.pth').write_text(str(root) + '\n')
    dist = site / 'qre40_fixture-1.0.dist-info'; dist.mkdir()
    (dist / 'METADATA').write_text('Name: qre40-fixture\nVersion: 1.0\n')
    direct = dist / 'direct_url.json'
    direct.write_text(json.dumps({'url': root.as_uri(), 'dir_info': {'editable': True}}))
    assert check(bare, ('editable', 'qre40-fixture'))['status'] == 'PREFLIGHT_PASS'
    direct.write_text(json.dumps({'url': tmp_path.as_uri(), 'dir_info': {'editable': True}}))
    with pytest.raises(q.Refusal, match='PREFLIGHT_DEPENDENCY_EDITABLE_FAILED:qre40-fixture'):
        check(bare, ('editable', 'qre40-fixture'))


def test_hosted_only_does_not_enter_local_roster(child):
    root, review, _, env = child
    roster = [row(), row('.github/workflows/android.yml', 'hosted', ('tool', 'gradle'), ('tool', 'node'))]
    spec = {'python_aliases': ['python', 'python3'], 'roster': roster}
    assert d.normalize(spec)['tools'] == ['git']
    result = d.child_checks(root, review, spec, env)
    assert result['local'] == [] and result['hosted_paths'] == ['.github/workflows/android.yml']
    with pytest.raises(q.Refusal, match='PREFLIGHT_DEPENDENCY_INVALID'):
        d.requirements([row('tests/test_a.py', 'test', ('tool', 'gradle'))])


def test_roster_refusals_and_actual_collection():
    spec = {'roster': [row()]}
    assert d.bind_roster(spec, {'tests/test_a.py'})['tests'] == {'tests/test_a.py'}
    with pytest.raises(q.Refusal, match='PREFLIGHT_TEST_ROSTER_INCOMPLETE'):
        d.bind_roster(spec, {'tests/test_a.py', 'tests/test_b.py'})
    with pytest.raises(q.Refusal, match='PREFLIGHT_ROSTER_UNTRACKED'):
        d.bind_roster(spec, {'tests/test_b.py'})
    with pytest.raises(q.Refusal, match='PREFLIGHT_COLLECTED_ROSTER_MISMATCH'):
        d.bind_collection(spec, {'nodes': ['tests/test_a.py::test_x', 'extra.py::test_y']})
    d.bind_collection(spec, {'nodes': ['tests/test_a.py::test_x']})
    for bad in ([row('../test_a.py')], [row(), row()], [row('tests/test_a.py', 'test', ('tool', 'shell'))]):
        with pytest.raises(q.Refusal):
            d.requirements(bad)


def test_real_controller_and_worker_preflight(tmp_path, campaign):  # noqa: F811
    repo, review, _ = campaign
    spec, pin = reviewed_spec(review, [row('tests/test_a.py', 'test', ('git-object', review['base_commit'])), row('tests/test_b.py')])
    result = r.preflight(repo, review, spec, pin)
    assert result['dependency_preflight']['temporary_execution'] is True
    assert result['signals'] and not result['source_admitted']
    output = tmp_path / 'new-plan'
    rp = r.pin(review)
    pp = q.create_plan(repo, output, review, rp, worker_preflight=d.worker_check(spec, pin))['plan_sha256']
    opts = r.reviewed_worker_options(repo, output, review, rp, pp, spec, pin)
    assert q.run(repo, output, review, rp, pp, only=1, **opts)['covered'] == 1
    assert r.reviewed_worker_options(repo, output, review, rp, pp, spec, pin)
    receipt = q.load(output / 'collection/receipt.json')
    with pytest.raises(q.Refusal, match='PREFLIGHT_WORKER_RECEIPT_MISSING_OR_CHANGED'):
        d.verify_worker_receipt({k: v for k, v in receipt.items() if k != 'dependency_preflight'}, spec, pin, review,
                                output / 'collection' / 'checkout')
    with pytest.raises(q.Refusal, match='PREFLIGHT_WORKER_RECEIPT_MISSING_OR_CHANGED'):
        d.verify_worker_receipt(receipt, spec, pin, review, repo)
    with pytest.raises(q.Refusal, match='PREFLIGHT_DEPENDENCY_RUNNER_CHANGED'):
        bad = {**spec, 'dependency_sha256': '0' * 64}
        r.preflight(repo, review, bad, r.pin(bad))


def test_worker_refuses_before_pytest(tmp_path, campaign):  # noqa: F811
    repo, review, _ = campaign
    output = tmp_path / 'refused-plan'
    def refuse(worker, review, env):
        assert worker.name == 'checkout' and env['PYTHONPATH'] == str(worker)
        raise q.Refusal('PREFLIGHT_DEPENDENCY_EDITABLE_FAILED:fixture')
    with pytest.raises(q.Refusal, match='PREFLIGHT_DEPENDENCY_EDITABLE_FAILED'):
        q.create_plan(repo, output, review, r.pin(review), worker_preflight=refuse)
    assert not (output / 'collection/pytest.log').exists()


def test_dependency_checkpoint_migrates_without_original_worker(tmp_path, campaign):
    from test_qre22_qre25_campaign_recovery import update, scope
    repo, review, _ = campaign
    extra = tmp_path / 'scoped-input'; extra.write_text('before')
    review = update(review, [extra])
    roster = [row('tests/test_a.py', 'test', ('git-object', review['base_commit'])), row('tests/test_b.py')]
    spec, sp = reviewed_spec(review, roster)
    rp = r.pin(review); old = tmp_path / 'old-worker'
    pp = q.create_plan(repo, old, review, rp, worker_preflight=d.worker_check(spec, sp))['plan_sha256']
    store = q.private(tmp_path / 'checkpoints', create=True)
    rs, _ = scope(review, pp); rs['preflight_sha256'] = sp; rsp = r.pin(rs)
    first = r.run(repo, old, store, review, rp, pp, rs, rsp, spec, sp, only=1)
    assert first['partitions'][0]['state'] == 'CURRENT'
    cp = first['checkpoints'][-1]['sha256']
    _, manifest = r.inspect_checkpoint(store, cp)
    assert manifest['preflight_review'] == {'review': spec, 'sha256': sp}
    # Export/import validates historical worker proofs after the original path is gone.
    shutil.rmtree(old)
    archive = tmp_path / 'checkpoint.zip'
    exported = r.export_checkpoint(store, cp, archive, repo, review)
    other = q.private(tmp_path / 'imported', create=True)
    r.import_checkpoint(other, cp, archive, exported['archive_sha256'], repo, review)
    extra.write_text('after')
    current = update(review); crp = r.pin(current)
    cs, csp = reviewed_spec(current, roster)
    fresh = tmp_path / 'replacement'
    cpp = q.create_plan(repo, fresh, current, crp, worker_preflight=d.worker_check(cs, csp))['plan_sha256']
    recovery, _ = scope(current, cpp, [cp], extras={str(extra): [2]})
    recovery['preflight_sha256'] = csp; recovery_pin = r.pin(recovery)
    result = r.run(repo, fresh, other, current, crp, cpp, recovery, recovery_pin, cs, csp)
    assert [x['state'] for x in result['partitions']] == ['REUSED', 'CURRENT']
    assert r.verify(repo, fresh, other, current, crp, cpp, recovery, recovery_pin, cs, csp)['status'] == 'COMPLETE_LOCAL_EVIDENCE'
    assert not (fresh / 'partition-001/attempt-001').exists()


def test_legacy_producer_review_is_exactly_pinned(tmp_path):
    import copy
    runner, dep = next(iter(r.HISTORICAL_PREFLIGHT_PRODUCERS))
    original = {'schema': d.SCHEMA, 'runner_sha256': runner, 'dependency_sha256': dep,
                'review_sha256': 'a' * 64, 'python_aliases': ['python', 'python3'], 'roster': [row()]}
    assert r.preflight_model(original, r.pin(original), historical=True)['schema'] == d.SCHEMA
    with pytest.raises(q.Refusal):
        r.preflight_model(original, r.pin(original))
    bad = copy.deepcopy(original); bad['runner_sha256'] = '0' * 64
    with pytest.raises(q.Refusal):
        r.preflight_model(bad, r.pin(bad), historical=True)
