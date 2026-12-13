"""QRE20 partition evidence controls with real Git and pytest execution."""
from __future__ import annotations
import os
from pathlib import Path
import shutil
import subprocess
import sys
import pytest
from devtool import local_source_qualification as q


def git(root, *args):
    return subprocess.check_output(['git', '-C', str(root), *args], text=True).strip()


@pytest.fixture(scope='module')
def worker(tmp_path_factory):
    if (not sys.platform.startswith('linux') or os.environ.get('TERMUX_VERSION') or
            os.environ.get('GITHUB_ACTIONS') or os.environ.get('CI24_SHARD')):
        pytest.skip('QRE20 full partition execution belongs to isolated Linux agent, not owner or hosted CI24')
    root = tmp_path_factory.mktemp('qre20-venv')
    venv = root / 'venv'
    subprocess.run([sys.executable, '-m', 'venv', '--without-pip', str(venv)], check=True)
    interpreter = venv / 'bin' / 'python'
    site = Path(subprocess.check_output([str(interpreter), '-I', '-B', '-c',
        'import sysconfig;print(sysconfig.get_path("purelib"))'], text=True).strip())
    from importlib import metadata
    for name in ('pytest', 'pluggy', 'packaging', 'iniconfig', 'pygments'):
        distribution = metadata.distribution(name)
        for entry in distribution.files:
            rel = Path(str(entry))
            if '..' in rel.parts or rel.suffix == '.pyc':
                continue
            src = Path(distribution.locate_file(entry))
            if src.is_file():
                dst = site / rel; dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, dst)
    tools = root / 'tools'; tools.mkdir()
    (tools / 'git').symlink_to(Path(shutil.which('git')).resolve())
    identity = q.environment(str(interpreter), [str(tools)], [])
    return {'python': str(interpreter), 'path': [str(tools)], 'extra_inputs': [],
            'environment_sha256': q.digest(q.canonical(identity))}


def reviewed(root, worker, modules, *, partitions=2, timeout=15):
    root.mkdir(); git(root, 'init', '-q'); git(root, 'config', 'user.name', 'Fixture')
    git(root, 'config', 'user.email', 'fixture@example.invalid')
    git(root, 'remote', 'add', 'origin', 'https://github.com/fixture/partition.git')
    (root / '.gitignore').write_text('__pycache__/\n.pytest_cache/\n')
    (root / 'pytest.ini').write_text('[pytest]\ntestpaths = tests\n')
    git(root, 'add', '.'); git(root, 'commit', '-qm', 'base')
    base = git(root, 'rev-parse', 'HEAD')
    (root / 'tests').mkdir()
    for name, content in modules.items():
        (root / 'tests' / name).write_text(content)
    git(root, 'add', '.'); git(root, 'commit', '-qm', 'tests')
    return {'schema': q.REVIEW, 'repository': 'fixture/partition', 'base_commit': base,
            'base_tree': git(root, 'rev-parse', base + '^{tree}'), 'post_commit': git(root, 'rev-parse', 'HEAD'),
            'post_tree': git(root, 'rev-parse', 'HEAD^{tree}'), 'qualifier_sha256': 'f' * 64,
            'runner_sha256': q.file_hash(q.RUNNER)[0], 'observer_sha256': q.file_hash(q.OBSERVER)[0],
            'gate': q.GATE, 'partitions': partitions, 'timeout': timeout, 'origin_timeout': None, **worker}


def plan(root, output, review):
    rp = q.digest(q.canonical(review))
    return rp, q.create_plan(root, output, review, rp)['plan_sha256']


def test_deterministic_full_module_partitions():
    nodes = ['tests/a.py::test_1', 'tests/b.py::test_1', 'tests/a.py::test_2', 'tests/c.py::test_1']
    groups = q.partition(nodes, 2, {'tests/a.py', 'tests/b.py', 'tests/c.py'})
    assert groups == q.partition(nodes, 2, {'tests/a.py', 'tests/b.py', 'tests/c.py'})
    assert sorted(n for g in groups for n in g['nodes']) == sorted(nodes)
    assert sum('tests/a.py' in g['modules'] for g in groups) == 1


@pytest.mark.parametrize('nodes,partitions,tracked', [
    (['a.py::x', 'a.py::x'], 1, {'a.py'}), (['../a.py::x'], 1, {'../a.py'}),
    (['a.py::x'], 2, {'a.py'}), (['a.py::x'], 1, set()), (['a.py'], 1, {'a.py'}), ([], 1, set()),
])
def test_collection_refusals(nodes, partitions, tracked):
    with pytest.raises(q.Refusal):
        q.partition(nodes, partitions, tracked)


def test_review_requires_exact_unfiltered_gate():
    with pytest.raises(q.Refusal, match='INVALID_PARTITION_REVIEW'):
        q.review_model({'schema': q.REVIEW, 'gate': ['{python}', '-m', 'pytest', '-k', 'fast']})


def test_real_resume_and_verification(tmp_path, worker):
    root = tmp_path / 'repo'; out = tmp_path / 'evidence'
    review = reviewed(root, worker, {
        'test_a.py': 'import pytest\ndef test_pass(): assert 3 == 3\n'
                     '@pytest.mark.skip(reason="fixture reason")\ndef test_skip(): pass\n'
                     '@pytest.mark.xfail(reason="expected")\ndef test_expected(): assert False\n',
        'test_b.py': 'def test_subtests(subtests):\n'
                     '    for n in range(2):\n'
                     '        with subtests.test(n=n): assert n >= 0\n'})
    rp, pp = plan(root, out, review)
    first = q.run(root, out, review, rp, pp, only=1)
    assert first['status'] == 'INCOMPLETE' and first['completed'] == 1
    original = (out / 'partition-001/attempt-001/receipt.json').read_bytes()
    done = q.run(root, out, review, rp, pp)
    assert done['status'] == 'COMPLETE_LOCAL_EVIDENCE'
    assert done['counts'] == {'passed': 2, 'skipped': 1, 'xfailed': 1, 'subtests_passed': 2, 'subtests_skipped': 0}
    assert done['source_admitted'] is done['hosted_ci24_qualified'] is False
    assert q.run(root, out, review, rp, pp) == done
    assert q.verify(root, out, review, rp, pp) == done
    assert (out / 'partition-001/attempt-001/receipt.json').read_bytes() == original
    assert not (out / 'partition-001/attempt-002').exists()
    with (out / 'partition-001/attempt-001/pytest.log').open('ab') as f:
        f.write(b'tamper')
    with pytest.raises(q.Refusal, match='EXECUTION_EVIDENCE_CHANGED'):
        q.run(root, out, review, rp, pp)


def test_real_failure_is_not_replayed_or_accepted(tmp_path, worker):
    root = tmp_path / 'repo'; out = tmp_path / 'evidence'
    review = reviewed(root, worker, {'test_a.py': 'def test_failure(): assert False\n'}, partitions=1)
    rp, pp = plan(root, out, review); first = q.run(root, out, review, rp, pp)
    assert first['status'] == 'INCOMPLETE' and first['completed'] == 0
    receipt = out / 'partition-001/attempt-001/receipt.json'; raw = receipt.read_bytes()
    assert q.load(receipt)['exit_code'] == 1
    assert q.run(root, out, review, rp, pp) == first
    assert not (out / 'partition-001/attempt-002').exists()
    with pytest.raises(q.Refusal, match='FAILED_ATTEMPT_REQUIRES_INDEPENDENT_REVIEW'):
        q.run(root, out, review, rp, pp, retry=True)
    retry = {'schema': q.RETRY_REVIEW, 'plan_sha256': pp, 'partition': 1,
             'prior_receipt_sha256': q.digest(raw), 'reason': 'fixture reviewed retry of same exact failed source'}
    assert q.run(root, out, review, rp, pp, retry=True, only=1, retry_review=retry)['status'] == 'INCOMPLETE'
    assert receipt.read_bytes() == raw
    second = out / 'partition-001/attempt-002'
    assert q.load(second / 'receipt.json')['exit_code'] == 1
    assert q.load(second / 'admission.json')['review'] == retry
    assert q.verify(root, out, review, rp, pp)['status'] == 'INCOMPLETE'


def test_real_timeout(tmp_path, worker):
    root = tmp_path / 'repo'; out = tmp_path / 'evidence'
    review = reviewed(root, worker, {'test_a.py': 'import time\ndef test_long(): time.sleep(10)\n'}, partitions=1, timeout=2)
    rp, pp = plan(root, out, review); result = q.run(root, out, review, rp, pp)
    assert result['status'] == 'INCOMPLETE'
    receipt = q.load(out / 'partition-001/attempt-001/receipt.json')
    assert receipt['exit_code'] == 124 and receipt['timed_out'] is True
    assert q.run(root, out, review, rp, pp) == result


def test_interrupted_attempt_is_preserved(tmp_path, worker):
    root = tmp_path / 'repo'; out = tmp_path / 'evidence'
    review = reviewed(root, worker, {'test_a.py': 'def test_pass(): assert True\n'}, partitions=1)
    rp, pp = plan(root, out, review)
    part = q.private(out / 'partition-001', create=True); attempt = q.private(part / 'attempt-001', create=True)
    (attempt / 'pytest.log').write_text('interrupted, no terminal receipt\n')
    assert q.run(root, out, review, rp, pp)['status'] == 'INCOMPLETE'
    result = q.run(root, out, review, rp, pp, retry=True)
    assert result['status'] == 'COMPLETE_LOCAL_EVIDENCE' and result['receipts'][0]['attempt'] == 'attempt-002'
    assert (attempt / 'pytest.log').read_text() == 'interrupted, no terminal receipt\n'
    assert not (attempt / 'receipt.json').exists()


def test_source_drift_refused(tmp_path, worker):
    root = tmp_path / 'repo'; out = tmp_path / 'evidence'
    review = reviewed(root, worker, {'test_a.py': 'def test_pass(): assert True\n'}, partitions=1)
    rp, pp = plan(root, out, review); (root / 'tests/test_a.py').write_text('def test_pass(): assert False\n')
    with pytest.raises(q.Refusal, match='SOURCE_DIRTY'):
        q.run(root, out, review, rp, pp)


def test_environment_changed_refused(tmp_path, worker):
    root = tmp_path / 'repo'; out = tmp_path / 'evidence'; extra = tmp_path / 'dependency.txt'
    extra.write_text('pinned dependency'); env = q.environment(worker['python'], worker['path'], [str(extra)])
    binding = {**worker, 'extra_inputs': [str(extra)], 'environment_sha256': q.digest(q.canonical(env))}
    review = reviewed(root, binding, {'test_a.py': 'def test_pass(): assert True\n'}, partitions=1)
    rp, pp = plan(root, out, review); extra.write_text('different dependency')
    with pytest.raises(q.Refusal, match='ENVIRONMENT_DRIFT'):
        q.run(root, out, review, rp, pp)


def test_termux_and_hosted_refused(monkeypatch):
    monkeypatch.setenv('TERMUX_VERSION', 'fixture')
    with pytest.raises(q.Refusal, match='ISOLATED_LINUX_AGENT_REQUIRED'):
        q.agent_only()
    monkeypatch.delenv('TERMUX_VERSION'); monkeypatch.setenv('GITHUB_ACTIONS', 'true')
    with pytest.raises(q.Refusal, match='ISOLATED_LINUX_AGENT_REQUIRED'):
        q.agent_only()


def test_atomic_no_clobber_and_symlink_refusal(tmp_path):
    p = tmp_path / 'receipt.json'; q.publish(p, {'one': 1})
    with pytest.raises(FileExistsError): q.publish(p, {'two': 2})
    assert q.load(p) == {'one': 1}
    link = tmp_path / 'link'; link.symlink_to(p)
    with pytest.raises(OSError): q.read(link)


def test_campaign_lock_refuses_concurrent_execution(tmp_path):
    p = q.private(tmp_path / 'campaign', create=True)
    with q.lock(p), pytest.raises(q.Refusal, match='CAMPAIGN_BUSY'):
        with q.lock(p): raise AssertionError('overlapping execution')


def test_original_timeout_is_preserved_and_source_bound(tmp_path, worker):
    root = tmp_path / 'repo'; out = tmp_path / 'evidence'
    review = reviewed(root, worker, {'test_a.py': 'def test_pass(): assert True\n'}, partitions=1)
    previous = tmp_path / 'previous'; previous.mkdir()
    log = b'original interrupted monolithic qualification\n'
    (previous / 'python-tests.log').write_bytes(log)
    rec = {'schema': 'agent.source-qualification.v2', 'runner_sha256': 'a'*64,
           'status': 'FAIL', 'execution_kind': 'ACTUAL_NATIVE', 'environment': 'LOCAL',
           'repository': review['repository'], 'source_commit': review['base_commit'],
           'source_tree': review['base_tree'], 'post_commit': review['post_commit'],
           'post_tree': review['post_tree'], 'postimage_unchanged': True,
           'steps': [{'id': 'python-tests', 'argv': q.GATE, 'status': 'FAIL', 'exit_code': 124,
                      'log': 'python-tests.log', 'log_sha256': q.digest(log)}]}
    q.publish(previous / 'receipt.json', rec)
    review['origin_timeout'] = {'receipt_path': str(previous / 'receipt.json'), 'receipt_sha256': q.digest(q.canonical(rec)),
                                'log_sha256': q.digest(log), 'runner_sha256': 'a'*64}
    rp, pp = plan(root, out, review)
    assert (out / 'original-timeout/receipt.json').read_bytes() == (previous / 'receipt.json').read_bytes()
    assert q.run(root, out, review, rp, pp)['status'] == 'COMPLETE_LOCAL_EVIDENCE'
    assert q.load(out / 'original-timeout/receipt.json')['status'] == 'FAIL'
    (out / 'original-timeout/python-tests.log').write_bytes(b'changed')
    with pytest.raises(q.Refusal, match='ORIGINAL_TIMEOUT_LOG_MISMATCH'):
        q.verify(root, out, review, rp, pp)


def test_candidate_bridge_exact_pin_and_refusals(tmp_path):
    from devtool import partitioned_source_qualification as bridge
    p = tmp_path / 'qualifier.py'; p.write_text('raise AssertionError("must not execute")')
    with pytest.raises(q.Refusal, match='PINNED_QUALIFIER_CHANGED'):
        bridge.qualifier(p)


def test_candidate_bridge_preserves_every_original_gate(tmp_path, worker):
    from devtool import partitioned_source_qualification as bridge
    # External governance is not bundled in ordinary project test discovery.
    # Agent-side independent qualification explicitly supplies the pinned file.
    authority = os.environ.get('QRE20_TEST_QUALIFIER')
    if not authority:
        pytest.skip('requires independently retained committed v1.139 source qualifier')
    helper = bridge.qualifier(authority)
    root = tmp_path / 'repo'; out = tmp_path / 'evidence'
    review = reviewed(root, worker, {'test_a.py': 'def test_pass(): assert True\n'}, partitions=1)
    review['qualifier_sha256'] = bridge.QUALIFIER_SHA256
    changed, profiles, steps = bridge.generic_plan(helper, root, review)
    previous = tmp_path / 'previous'; previous.mkdir()
    rows = []; prior = {}
    # The prefix runs genuinely; the terminal timeout is a deliberately
    # constructed negative fixture, not a source qualification receipt.
    for step in steps:
        name = step['id']; argv = [worker['python'], *step['argv'][1:]]
        log = previous / (name + '.log')
        if name == 'python-tests':
            log.write_bytes(b'fixture timeout, not an actual source admission\n'); rc = 124
        else:
            with log.open('wb') as stream:
                rc = subprocess.run(argv, cwd=root, stdout=stream, stderr=subprocess.STDOUT,
                                    timeout=30, check=False).returncode
        binary = Path(worker['python']).resolve()
        reason = helper.unavailable_reason(step, rc, log.read_text(), False, str(binary), prior)
        state = 'PASS' if rc == 0 else helper.PENDING if reason else 'FAIL'
        row = {'id': name, 'argv': helper.normalized(step['argv']), 'actual_argv': argv,
               'executable': str(binary), 'executable_sha256': q.file_hash(binary)[0],
               'exit_code': rc, 'log': log.name, 'log_sha256': q.digest(log.read_bytes()), 'status': state}
        if reason: row['reason'] = reason
        rows.append(row); prior[name] = state
    rec = {'schema': helper.SCHEMA, 'runner_sha256': bridge.QUALIFIER_SHA256,
           'status': 'FAIL', 'execution_kind': 'ACTUAL_NATIVE', 'environment': 'LOCAL',
           'repository': review['repository'], 'source_commit': review['base_commit'],
           'checkout_base': review['base_commit'], 'source_tree': review['base_tree'],
           'post_commit': review['post_commit'], 'post_tree': review['post_tree'],
           'postimage_unchanged': True, 'steps': rows, 'changed_paths': changed, 'profiles': profiles}
    q.publish(previous / 'receipt.json', rec)
    review['origin_timeout'] = {'receipt_path': str(previous / 'receipt.json'),
                                'receipt_sha256': q.digest(q.canonical(rec)),
                                'log_sha256': rows[-1]['log_sha256'], 'runner_sha256': bridge.QUALIFIER_SHA256}
    rp, pp = plan(root, out, review)
    with pytest.raises(q.Refusal, match='PARTITION_COVERAGE_INCOMPLETE'):
        bridge.reconcile(root, out, review, rp, pp, authority)
    done = q.run(root, out, review, rp, pp)
    assert done['status'] == 'COMPLETE_LOCAL_EVIDENCE'
    result = bridge.reconcile(root, out, review, rp, pp, authority)
    assert result['status'] in ('COMPLETE_LOCAL_EVIDENCE', 'CAPABILITY_PENDING')
    assert result['original_status'] == 'FAIL' and not result['source_admitted']
    assert result['prefix_steps'] == rows[:-1]
    assert result['partition_gate']['summary'] == done
    assert q.load(previous / 'receipt.json') == rec
    (previous / 'python-version.log').write_text('tampered')
    with pytest.raises(q.Refusal, match='ORIGINAL_GATE_LOG_CHANGED'):
        bridge.reconcile(root, out, review, rp, pp, authority)
