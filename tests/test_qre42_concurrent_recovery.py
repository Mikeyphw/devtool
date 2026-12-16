"""Independent controllers, shared checkpoint storage, and real lane recovery."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time

import pytest
from devtool import local_source_qualification as q
from devtool import qualification_campaign_recovery as r
from test_qre20_local_source_qualification import reviewed, plan, worker
from test_qre22_qre25_campaign_recovery import pre, scope


def test_controller_leases_and_store_wait(tmp_path):
    store = q.private(tmp_path / 'store', create=True)
    with r.controller_lock(store, 'a' * 64):
        with r.controller_lock(store, 'b' * 64):
            with pytest.raises(q.Refusal, match='CAMPAIGN_BUSY'):
                with r.controller_lock(store, 'a' * 64):
                    pytest.fail('same plan acquired twice')
        assert r.admission(store, 'a' * 64) is None
    with pytest.raises(q.Refusal, match='INVALID_PLAN_PIN'):
        with r.controller_lock(store, '../unsafe'):
            pass
    entered = threading.Event()
    started = threading.Event()
    def waiter():
        started.set()
        with r.checkpoint_store_lock(store, timeout=3):
            entered.set()
    with q.lock(store):
        thread = threading.Thread(target=waiter)
        thread.start()
        assert started.wait(2)
        assert not entered.wait(.15)
        with pytest.raises(q.Refusal, match='CAMPAIGN_BUSY'):
            with r.checkpoint_store_lock(store, timeout=.05):
                pass
    thread.join(4)
    assert entered.is_set() and not thread.is_alive()
    with pytest.raises(q.Refusal, match='CAMPAIGN_BUSY'):
        with r.checkpoint_store_lock(store):
            # The body must not be replayed on a Refusal.
            raise q.Refusal('CAMPAIGN_BUSY')


def test_interrupted_admission_and_review_conflict(tmp_path):
    store = q.private(tmp_path / 'store', create=True)
    pp = 'a' * 64; pf = 'b' * 64
    spec = {'plan_sha256': pp, 'preflight_sha256': pf}
    with r.controller_lock(store, pp):
        lane = q.private(store / 'recovery-controller' / pp, create=True)
        temp = lane / '.publish-admission.json-abcd1234'
        temp.write_text('partial'); temp.chmod(0o600)
        assert r.admission(store, pp) is None
        r.admit(store, pp, spec, r.pin(spec), pf)
        assert not temp.exists()
        assert r.admission(store, pp)['review'] == spec
        changed = {**spec, 'reason': 'changed'}
        with pytest.raises(q.Refusal, match='RECOVERY_ADMISSION_CHANGED'):
            r.admit(store, pp, changed, r.pin(changed), pf)
    with r.controller_lock(store, 'c' * 64):
        other = q.private(store / 'recovery-controller' / ('c' * 64), create=True)
        (other / 'unexpected').write_text('preserve')
        with pytest.raises(q.Refusal, match='UNEXPECTED_RECOVERY_ADMISSION_MEMBER'):
            r.admit(store, 'c' * 64, spec, r.pin(spec), pf)
        assert (other / 'unexpected').read_text() == 'preserve'


SCRIPT = '''import json, os, pathlib, signal, sys, time
from devtool import local_source_qualification as q, qualification_campaign_recovery as r
options, marker, stop = json.loads(sys.argv[1]); original = q.publish
signal.signal(signal.SIGINT, signal.default_int_handler)
signal.signal(signal.SIGTERM, signal.SIG_DFL)
def publish(path, value):
    if path.name == 'receipt.json' and path.parent.parent.name == stop:
        pathlib.Path(marker).write_text('ready')
        while True: time.sleep(.05)
    return original(path, value)
if stop: q.publish = publish
print(json.dumps(r.run(*options)), flush=True)
'''


def test_two_real_lanes_one_interrupted_shared_store(tmp_path, worker):
    paths = [str(Path(worker['python']).parent), *worker['path']]
    binding = {**worker, 'path': paths, 'environment_sha256': r.pin(q.environment(worker['python'], paths, []))}
    repo = tmp_path / 'repo'
    review = reviewed(repo, binding, {'test_a.py': 'import time\ndef test_a(): time.sleep(2)\n',
                                      'test_b.py': 'def test_b(): assert 2\n'}, partitions=2)
    store = q.private(tmp_path / 'store', create=True)
    def options(name):
        root = tmp_path / name; rp, pp = plan(repo, root, review)
        spec, sp = scope(review, pp); pf, pfp = pre(review)
        return [str(repo), str(root), str(store), review, rp, pp, spec, sp, pf, pfp]
    a, b = options('a'), options('b')
    assert a[5] != b[5]
    processes = []
    def start(opts, stop=''):
        marker = tmp_path / (Path(opts[1]).name + '.ready')
        proc = subprocess.Popen([sys.executable, '-c', SCRIPT, json.dumps([opts, str(marker), stop])],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        processes.append(proc)
        return proc, marker
    def finish(proc):
        out, err = proc.communicate(timeout=120)
        assert proc.returncode == 0, (out, err)
        return json.loads(out)
    try:
        pa, marker = start(a, 'partition-002')
        pb, _ = start(b)
        deadline = time.monotonic() + 120
        while not marker.exists():
            assert pa.poll() is None, pa.communicate()
            assert time.monotonic() < deadline
            time.sleep(.05)
        # B must finish while A is still holding its controller lease.
        completed_b = finish(pb)
        assert completed_b['status'] == 'COMPLETE_LOCAL_EVIDENCE'
        assert pa.poll() is None
        with pytest.raises(q.Refusal, match='CAMPAIGN_BUSY'):
            with r.controller_lock(store, a[5]):
                pass
        first_a = Path(a[1]) / 'partition-001/attempt-001/receipt.json'
        first_b = Path(b[1]) / 'partition-001/attempt-001/receipt.json'
        second_b = Path(b[1]) / 'partition-002/attempt-001/receipt.json'
        saved = {p: p.read_bytes() for p in (first_a, first_b, second_b)}
        pa.kill(); pa.communicate(timeout=10)
        assert pa.returncode == -signal.SIGKILL
        assert not (Path(a[1]) / 'partition-002/attempt-001/receipt.json').exists()
        started = time.monotonic()
        ra, _ = start(a); rb, _ = start(b)
        resumed_a, resumed_b = finish(ra), finish(rb)
        elapsed = time.monotonic() - started
        assert resumed_a['status'] == resumed_b['status'] == 'COMPLETE_LOCAL_EVIDENCE'
        assert all(p.read_bytes() == raw for p, raw in saved.items())
        assert not (Path(a[1]) / 'partition-001/attempt-002').exists()
        assert (Path(a[1]) / 'partition-002/attempt-002/receipt.json').exists()
        assert not (Path(b[1]) / 'partition-001/attempt-002').exists()
        assert not (Path(b[1]) / 'partition-002/attempt-002').exists()
        assert len(resumed_b['checkpoints']) == 1
        for opts, result in ((a, resumed_a), (b, resumed_b)):
            assert r.verify(*opts)['status'] == 'COMPLETE_LOCAL_EVIDENCE'
            for row in result['checkpoints']:
                _, manifest = r.inspect_checkpoint(store, row['sha256'])
                assert manifest['plan_sha256'] == opts[5]
        print('QRE42 concurrent recovery:', json.dumps({'resume_wall_seconds': round(elapsed, 3),
            'executed_partitions': 1, 'retained_partitions': 3, 'fresh_partitions': 4}))
    finally:
        for proc in processes:
            if proc.poll() is None:
                proc.kill(); proc.communicate(timeout=10)
