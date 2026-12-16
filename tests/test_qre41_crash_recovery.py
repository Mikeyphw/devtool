"""Actual process death at publication and worker boundaries (private agent)."""
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import pytest

from devtool import local_source_qualification as q
from devtool import qualification_guest_gate as guest
from devtool.models import OperationResult
from devtool.summary import build_runner_json, render_summary
from devtool.tasker import _completion_payload
from test_qre41_guest_gate import runtime, options  # noqa: F401
from test_qre20_local_source_qualification import worker  # noqa: F401


ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(not sys.platform.startswith('linux') or bool(os.environ.get('TERMUX_VERSION')),
                                reason='Linux private-agent crash recovery')


def child(code, *args, **kwargs):
    return subprocess.Popen([sys.executable, '-B', '-c', code, *map(str, args)],
                            env={**os.environ, 'PYTHONPATH': str(ROOT)}, **kwargs)


def wait_for(predicate, proc=None, timeout=45):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate(): return
        if proc is not None and proc.poll() is not None:
            pytest.fail(f'worker exited early: {proc.returncode}')
        time.sleep(.02)
    pytest.fail('timed out waiting for crash boundary')


@pytest.mark.parametrize('after', [False, True])
def test_receipt_publication_sigkill(tmp_path, after):
    out = q.private(tmp_path / 'campaign', create=True)
    receipt = out / 'plan.json'
    code = '''from devtool import local_source_qualification as q
from pathlib import Path
import os,signal,sys
root=Path(sys.argv[1]); after=sys.argv[2]=='True'; rename=q.rename_noreplace
def die(src,dst):
    if after: rename(src,dst)
    os.kill(os.getpid(),signal.SIGKILL)
q.rename_noreplace=die
with q.lock(root): q.publish(root/'plan.json', {'value': 42})
'''
    proc = child(code, out, after)
    assert proc.wait(timeout=15) == -signal.SIGKILL
    with q.lock(out):
        q.recover_publication(out)
        assert not list(out.glob('.publish-*'))
        if after:
            assert q.load(receipt) == {'value': 42}
            assert receipt.stat().st_nlink == 1
            with pytest.raises(FileExistsError): q.publish(receipt, {'value': 43})
        else:
            assert not receipt.exists()
            q.publish(receipt, {'value': 44})
            assert q.load(receipt) == {'value': 44}


def test_unknown_publication_alias_not_removed(tmp_path):
    out = q.private(tmp_path / 'campaign', create=True)
    target = out / 'plan.json'; q.publish(target, {'value': 1})
    alias = out / '.publish-plan.json-12345678'; os.link(target, alias)
    with q.lock(out), pytest.raises(q.Refusal, match='UNSAFE_UNPUBLISHED_EVIDENCE'):
        q.recover_publication(out)
    assert alias.exists() and target.stat().st_nlink == 2


def test_guard_stops_orphan_group_after_controller_sigkill(tmp_path):
    from devtool import qualification_worker_guard as guard
    from devtool.process_identity import observe_process, process_start_token
    out = q.private(tmp_path / 'campaign', create=True)
    # The worker creates a real descendant; both share the guarded group.
    code = '''from devtool import local_source_qualification as q
from devtool import qualification_worker_guard as guard
from pathlib import Path
import os,subprocess,sys,time
root=Path(sys.argv[1])
with q.lock(root) as fd:
    r,w=os.pipe()
    worker="import os,sys,subprocess,time; from pathlib import Path; p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(120)']); Path(sys.argv[1]).write_text(str(os.getpid())+' '+str(p.pid)); time.sleep(120)"
    proc=subprocess.Popen([sys.executable,'-I','-B',guard.__file__,str(fd),str(r),'',sys.executable,'-c',worker,str(root/'pids')],pass_fds=(fd,r),start_new_session=True)
    os.close(r)
    proc.wait()
'''
    proc = child(code, out)
    try:
        wait_for(lambda: (out/'pids').is_file() and len((out/'pids').read_text().split()) == 2, proc)
        pids = list(map(int, (out/'pids').read_text().split()))
        tokens = [process_start_token(pid) for pid in pids]
        assert all(tokens)
        with pytest.raises(q.Refusal, match='CAMPAIGN_BUSY'):
            with q.lock(out): pass
        proc.kill(); assert proc.wait(timeout=10) == -signal.SIGKILL
        def stopped(pid, token):
            if observe_process(pid, token) == 'dead': return True
            try:
                # A container init may not reap orphan zombies promptly.
                return Path(f'/proc/{pid}/stat').read_text().rpartition(')')[2].split()[0] == 'Z'
            except FileNotFoundError:
                return True
        wait_for(lambda: all(stopped(pid, token) for pid, token in zip(pids, tokens)))
        def released():
            try:
                with q.lock(out): return True
            except q.Refusal: return False
        wait_for(released)
    finally:
        if proc.poll() is None: proc.kill(); proc.wait()


def test_incomplete_reporting_is_not_success(tmp_path):
    from rich.console import Console
    from io import StringIO
    phase = OperationResult('qualification-graph', [], 0, 1, '', [], skipped=True,
                            metadata={'validation_pause_evidence':True, 'validation_attempt_verdict':'interrupted'})
    pause = OperationResult('validation-paused', [], 0, 0, '', [], skipped=True,
                            metadata={'validation_complete':False, 'validation_interrupted':True})
    rows = [phase, pause]
    output = StringIO(); totals = render_summary(rows, console_obj=Console(file=output, width=120))
    assert 'Validation interrupted' in output.getvalue()
    assert 'Completed successfully' not in output.getvalue()
    machine = build_runner_json(rows, repo_root=str(tmp_path), command='validate', raw_output='', summary_text='')
    assert machine['ok'] is False and machine['exit_code'] == 0
    assert machine['machine']['operation']['status'] == 'interrupted'
    assert machine['clipboard']['json']['validation_complete'] is False
    assert machine['results'][0]['status'] == 'interrupted'
    assert _completion_payload(ok=True, totals=totals, results=rows)['ok'] is False


def test_real_mixed_graph_sigkill_before_receipt(tmp_path, worker, runtime, options):
    from test_qre41_mixed_graph import make_mixed
    from devtool import qualification_graph_session as adapter
    _, root, store, common, policies, request = make_mixed(tmp_path, worker, runtime, options, partitions=2)
    path = tmp_path/'request.json'; path.write_bytes(q.canonical(request)); pin = guest.sha(path.read_bytes())
    attempt = guest._scope(store, policies['b'])/'attempt-000001'
    first = attempt/'campaign/partition-001/attempt-001/receipt.json'
    second = attempt/'campaign/partition-002/attempt-001/receipt.json'
    code = '''from devtool import qualification_graph_session as a, local_source_qualification as q
from pathlib import Path
import os,signal,sys
rename=q.rename_noreplace
def die(src,dst):
    dst=Path(dst)
    if dst.name=='receipt.json' and dst.parent.parent.name=='partition-002':
        os.kill(os.getpid(),signal.SIGKILL)
    return rename(src,dst)
q.rename_noreplace=die
a.execute(Path(sys.argv[1]),Path(sys.argv[2]),sys.argv[3],'abrupt-mixed')
'''
    proc = child(code, root, path, pin)
    try:
        assert proc.wait(timeout=120) == -signal.SIGKILL
        assert first.is_file() and not second.exists()
        original = q.read(first)
        assert list(second.parent.glob('.publish-receipt.json-*'))
        report = adapter.execute(root, path, pin, 'abrupt-mixed')
        assert report['local_coverage_complete'], report
        assert q.read(first) == original
        assert not (first.parent.parent/'attempt-002').exists()
        assert q.load(second.parent.parent/'attempt-002/admission.json')['kind'] == 'INTERRUPTED'
        assert not list(second.parent.glob('.publish-*'))
    finally:
        if proc.poll() is None: proc.kill(); proc.wait()


def test_oci_recovery_requires_label_mount_and_exact_recorded_id(tmp_path):
    import json
    from devtool import qualification_runtime_envelope as oci
    from devtool import qualification_effective_inputs as e
    from test_qre41_runtime_envelope import inspect_fixture
    journal = q.private(tmp_path / 'journal', create=True)
    binding = {'review': 'pinned', 'source': 'exact'}
    run, record = oci._engine_intent(journal, [], binding)
    review, _, row = inspect_fixture(run/'stage')
    cid = 'a'*64
    row['Id'] = cid
    row['Config']['Labels'] = {oci.OWNER_LABEL:record['token']}
    records = oci._engine_records(journal, binding)
    removed = []
    def command(*args):
        if args[:2] == ('container','ls'):
            return b'' if removed else (cid+'\n').encode()
        if args[:2] == ('container','inspect'):
            assert args[2] == cid
            return json.dumps([row]).encode()
        if args[:2] == ('rm','-f'):
            removed.append(args[2]); return b''
        raise AssertionError(args)
    # Create completed before ID publication: label and exact mount roster
    # identify the owned container, but no completed output is adopted.
    assert oci._owned_container(command, records, review) == cid
    row['Config']['Labels'][oci.OWNER_LABEL] = 'b'*32
    with pytest.raises(e.InputRefusal,match='FOREIGN_RESERVATION'):
        oci._cleanup_owned(command, records, review)
    assert not removed
    row['Config']['Labels'][oci.OWNER_LABEL] = record['token']
    row['Mounts'][0]['Source'] = '/foreign'
    with pytest.raises(e.InputRefusal,match='MOUNT_ROSTER_CHANGED'):
        oci._cleanup_owned(command, records, review)
    assert not removed
    row['Mounts'][0]['Source'] = oci.expected_mounts(run/'stage')[row['Mounts'][0]['Destination']]
    q.publish(run/'container.json',{'id':cid,'token':record['token']})
    oci._cleanup_owned(command, records, review)
    assert removed == [cid]
    assert oci._owned_container(command, records, review) is None
    with pytest.raises(e.InputRefusal,match='INTENT_CHANGED'):
        oci._engine_records(journal, {'review':'changed'})
