"""Real reviewed epoch transitions; no hosted or Termux execution."""
from pathlib import Path
import shutil
import signal

import pytest
from devtool import local_source_qualification as q
from devtool import qualification_campaign_recovery as r
from test_qre20_local_source_qualification import reviewed, plan, worker


def update(review, extras=None):
    if extras is not None:
        review = {**review, 'extra_inputs': [str(x) for x in extras]}
    return {**review, 'environment_sha256': r.pin(q.environment(review['python'], review['path'], review['extra_inputs']))}


def pre(review):
    spec = {'schema': r.PREFLIGHT, 'runner_sha256': q.file_hash(r.RUNNER)[0],
            'review_sha256': r.pin(review), 'python_aliases': ['python', 'python3'],
            'modules': ['pytest', 'pluggy'], 'module_cli': ['pytest'], 'tools': ['git']}
    return spec, r.pin(spec)


def scope(review, pp, checkpoints=(), extras=None, hostname=False, retries=()):
    spec = {'schema': r.REVIEW, 'runner_sha256': q.file_hash(r.RUNNER)[0],
            'review_sha256': r.pin(review), 'plan_sha256': pp,
            'checkpoint_pins': list(checkpoints), 'hostname_independent': hostname,
            'scoped_extra_inputs': extras or {}, 'retry_partitions': list(retries),
            'reason': 'fixture review: exact source and partition closure', 'preflight_sha256': pre(review)[1]}
    return spec, r.pin(spec)


@pytest.fixture
def campaign(tmp_path, worker):
    paths = [str(Path(worker['python']).parent), *worker['path']]
    binding = {**worker, 'path': paths, 'environment_sha256': r.pin(q.environment(worker['python'], paths, []))}
    repo = tmp_path / 'repo'
    review = reviewed(repo, binding, {'test_a.py': 'def test_a(): assert 1\n', 'test_b.py': 'def test_b(): assert 2\n'})
    return repo, review, q.private(tmp_path / 'store', create=True)


def test_preflight_real_subprocess_and_signal(tmp_path, campaign):
    repo, review, _ = campaign
    result = r.preflight(repo, review, *pre(review))
    assert result['status'] == 'PREFLIGHT_PASS'
    assert set(result['children']) == {'python', 'python3'}
    assert result['signals'] == [signal.SIGINT, signal.SIGTERM]
    assert set(result['module_cli']['pytest']) == {'isolated', 'direct', 'python', 'python3'}
    spec, _ = pre(review); spec['module_cli'].append('pluggy')
    with pytest.raises(q.Refusal, match='PREFLIGHT_MODULE_CLI_FAILED:pluggy'):
        r.preflight(repo, review, spec, r.pin(spec))
    bad = tmp_path / 'bad'; bad.mkdir(); (bad / 'python3').symlink_to(shutil.which('git'))
    modified = update({**review, 'path': [str(bad), *review['path']]})
    with pytest.raises(q.Refusal, match='PREFLIGHT_PYTHON_IMPORT_FAILED'):
        r.preflight(repo, modified, *pre(modified))
    previous = signal.signal(signal.SIGTERM, signal.SIG_IGN)
    try:
        with pytest.raises(q.Refusal, match='PREFLIGHT_SIGNAL_DISPOSITION'):
            r.preflight(repo, review, *pre(review))
    finally:
        signal.signal(signal.SIGTERM, previous)


def test_reviewed_transition_selectively_reruns_and_verifies(tmp_path, campaign):
    repo, review, store = campaign
    dep = tmp_path / 'dependency'; dep.write_text('one'); review = update(review, [dep])
    old = tmp_path / 'old'; rp, pp = plan(repo, old, review)
    assert q.run(repo, old, review, rp, pp)['status'] == 'COMPLETE_LOCAL_EVIDENCE'
    cp = r.checkpoint(repo, old, store, review, rp, pp)['sha256']
    assert r.checkpoint(repo, old, store, review, rp, pp)['sha256'] == cp
    dep.write_text('two'); current = update(review); out = tmp_path / 'new'; rp2, pp2 = plan(repo, out, current)
    with pytest.raises(q.Refusal, match='ENVIRONMENT_DRIFT'):
        q.run(repo, old, review, rp, pp)
    conservative, cpin = scope(current, pp2, [cp])
    state = r.reconcile(repo, out, store, current, rp2, pp2, conservative, cpin)
    assert [x['state'] for x in state['partitions']] == ['INVALIDATED', 'INVALIDATED']
    spec, sp = scope(current, pp2, [cp], extras={str(dep): [2]})
    result = r.run(repo, out, store, current, rp2, pp2, spec, sp, *pre(current))
    assert result['status'] == 'COMPLETE_LOCAL_EVIDENCE'
    assert [x['state'] for x in result['partitions']] == ['REUSED', 'CURRENT']
    assert not (out / 'partition-001').exists()
    checked = r.verify(repo, out, store, current, rp2, pp2, spec, sp, *pre(current))
    assert checked['status'] == 'COMPLETE_LOCAL_EVIDENCE' and checked['covered'] == 2
    assert checked['current_epoch']['status'] == 'INCOMPLETE' and not checked['source_admitted']
    with pytest.raises(q.Refusal, match='RECOVERY_ADMISSION_CHANGED'):
        r.reconcile(repo, out, store, current, rp2, pp2, conservative, cpin)
    again = r.run(repo, out, store, current, rp2, pp2, spec, sp, *pre(current))
    assert len(again['checkpoints']) == 1
    assert not (out / 'partition-001').exists()


def test_checkpoint_restore_and_tamper(tmp_path, campaign, monkeypatch):
    repo, review, store = campaign; old = tmp_path / 'old'; rp, pp = plan(repo, old, review)
    q.run(repo, old, review, rp, pp, only=1)
    q.private(q.private(old / 'partition-002', create=True) / 'attempt-001', create=True)
    cp = r.checkpoint(repo, old, store, review, rp, pp)['sha256']
    # The exact repeated capture still verifies every member and epoch, but
    # must not write a redundant staging copy of the completed evidence.
    with monkeypatch.context() as m:
        m.setattr(r, 'copy_evidence', lambda *a, **kw: pytest.fail('duplicate checkpoint copy'))
        assert r.checkpoint(repo, old, store, review, rp, pp)['sha256'] == cp
        retained = store / cp / 'evidence/partition-001/attempt-001/pytest.log'
        original = retained.read_bytes()
        retained.write_bytes(b'tamper')
        try:
            with pytest.raises(q.Refusal, match='CHECKPOINT_MEMBER_CHANGED'):
                r.checkpoint(repo, old, store, review, rp, pp)
        finally:
            retained.write_bytes(original)
    archive = tmp_path / 'external.zip'
    exported = r.export_checkpoint(store, cp, archive, repo, review)
    external = q.private(tmp_path / 'external-store', create=True)
    with pytest.raises(q.Refusal, match='CHECKPOINT_ARCHIVE_CHANGED'):
        r.import_checkpoint(external, cp, archive, '0' * 64, repo, review)
    assert r.import_checkpoint(external, cp, archive, exported['archive_sha256'], repo, review)['status'] == 'CHECKPOINT_IMPORTED'
    assert r.import_checkpoint(external, cp, archive, exported['archive_sha256'], repo, review)['status'] == 'CHECKPOINT_IMPORTED'
    dest = tmp_path / 'restored'
    result = r.restore(external, cp, dest, repo, review)
    assert not result['same_execution_path']
    assert (dest / 'partition-002/attempt-001').is_dir()
    with pytest.raises(q.Refusal, match='RESTORE_DESTINATION_CONFLICT'):
        r.restore(store, cp, dest, repo, review)
    shutil.rmtree(old)
    assert r.restore(store, cp, old, repo, review)['same_execution_path']
    resumed = q.run(repo, old, review, rp, pp, retry=True)
    assert resumed['status'] == 'COMPLETE_LOCAL_EVIDENCE'
    (store / cp / 'evidence/partition-001/attempt-001/pytest.log').write_text('tamper')
    with pytest.raises(q.Refusal, match='CHECKPOINT_MEMBER_CHANGED'):
        r.inspect_checkpoint(store, cp)


def test_checkpoint_streaming_bounded_and_no_follow(tmp_path, monkeypatch):
    import io

    monkeypatch.setattr(r, 'COPY_CHUNK', 32)
    payload = b'x' * 257

    class Bounded(io.BytesIO):
        def read(self, size=-1):
            assert 0 < size <= 32
            return super().read(size)

    sink = io.BytesIO()
    assert r.stream_copy(Bounded(payload), sink, len(payload)) == {
        'size': len(payload), 'sha256': q.digest(payload)}
    assert sink.getvalue() == payload
    with pytest.raises(q.Refusal, match='CHECKPOINT_BYTE_LIMIT'):
        r.stream_copy(Bounded(payload), None, len(payload) - 1)
    original = tmp_path / 'original'; original.write_bytes(payload)
    target = tmp_path / 'target'
    assert r.copy_evidence(original, target, len(payload)) == r.stream_file(original)
    assert target.read_bytes() == payload
    with pytest.raises(FileExistsError):
        r.copy_evidence(original, target)
    link = tmp_path / 'link'; link.symlink_to(original)
    with pytest.raises(OSError):
        r.stream_file(link)
    alias = tmp_path / 'alias'; alias.hardlink_to(original)
    with pytest.raises(q.Refusal, match='UNSAFE_EVIDENCE_FILE'):
        r.stream_file(original)


def test_partition_scope_refuses_overlapping_and_aliased_roots(tmp_path):
    common = str(tmp_path / 'common'); alias = str(tmp_path / 'alias')
    nested = common + '/child'
    review = {k: None for k in r.IDENTITY}
    plan = {'environment': {'inputs': {'roots': [[common, common, 1, 'a'],
                                                [alias, nested, 1, 'b']]},
                            'probe': {'paths': [common], 'prefix': common},
                            'path': [], 'python': common + '/python', 'host': {}},
            'review': review, 'groups': [{'nodes': ['one']}]}
    spec = {'scoped_extra_inputs': {alias: [1]}, 'hostname_independent': False}
    with pytest.raises(q.Refusal, match='OVERLAPPING_PARTITION_INPUT_SCOPE'):
        r.fingerprint(plan, spec, 1)


def test_qre42_automatic_resume_after_controller_death(tmp_path, worker):
    import json, os, subprocess, sys, time
    paths = [str(Path(worker['python']).parent), *worker['path']]
    binding = {**worker, 'path': paths, 'environment_sha256': r.pin(q.environment(worker['python'], paths, []))}
    repo = tmp_path/'repo'
    review = reviewed(repo, binding, {'test_a.py': 'import time\ndef test_a(): time.sleep(4)\n',
        'test_b.py': 'def test_b(): assert 2\n', 'test_c.py': 'def test_c(): assert 3\n'}, partitions=3)
    out = tmp_path/'out'; rp, pp = plan(repo, out, review)
    store = q.private(tmp_path/'store', create=True)
    spec, sp = scope(review, pp); pf, pfp = pre(review)
    options = [str(repo), str(out), str(store), review, rp, pp, spec, sp, pf, pfp]
    script = '''import json, os, signal, sys
from devtool import local_source_qualification as q, qualification_campaign_recovery as r
original = q.publish
def crash(path, value):
    if path.name == 'receipt.json' and path.parent.parent.name == 'partition-002':
        os.kill(os.getpid(), signal.SIGKILL)
    return original(path, value)
q.publish = crash
r.run(*json.loads(sys.argv[1]))
'''
    # A real worker completes, then the controller dies before publishing its verdict.
    interrupted = subprocess.run([sys.executable, '-c', script, json.dumps(options)], timeout=90)
    assert interrupted.returncode == -signal.SIGKILL
    first = out/'partition-001'/'attempt-001'/'receipt.json'
    saved = first.read_bytes()
    assert not (out/'partition-002'/'attempt-001'/'receipt.json').exists()
    assert (out/'partition-002'/'attempt-001'/'events.jsonl').exists()
    started = time.monotonic()
    resumed = r.run(*options)
    resume_seconds = time.monotonic()-started
    assert resumed['status'] == 'COMPLETE_LOCAL_EVIDENCE'
    assert first.read_bytes() == saved and not (out/'partition-001'/'attempt-002').exists()
    assert (out/'partition-002'/'attempt-002'/'receipt.json').exists()
    assert (out/'partition-003'/'attempt-001'/'receipt.json').exists()
    assert len(resumed['checkpoints']) == 2
    assert r.verify(*options)['status'] == 'COMPLETE_LOCAL_EVIDENCE'
    fresh = tmp_path/'fresh'; fresh_rp, fresh_pp = plan(repo, fresh, review)
    fresh_store = q.private(tmp_path/'fresh-store', create=True)
    fresh_spec, fresh_sp = scope(review, fresh_pp)
    started = time.monotonic()
    full = r.run(repo, fresh, fresh_store, review, fresh_rp, fresh_pp, fresh_spec, fresh_sp, pf, pfp)
    fresh_seconds = time.monotonic()-started
    assert full['status'] == 'COMPLETE_LOCAL_EVIDENCE'
    assert len(full['checkpoints']) == 2
    print('QRE42 measurement:', json.dumps({'fresh_seconds':round(fresh_seconds,3), 'resume_seconds':round(resume_seconds,3),
        'retained_partition_seconds':q.load(first)['seconds'], 'fresh_partitions':3, 'resumed_partitions':2,
        'fresh_snapshots':len(full['checkpoints']), 'previous_fresh_snapshot_count':4}))
