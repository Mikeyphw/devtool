"""Strict inspected local OCI execution, fresh-only for arbitrary native code.

The bounded deterministic guest backend is the local cross-tree reuse route.
OCI configuration equality alone does not prove time/entropy independence.
This module does not change the existing hosted source receipt protocol.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import hashlib
import json
import os
import pwd
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid

from . import qualification_artifact_tree as artifacts
from . import qualification_effective_inputs as e
from . import local_source_qualification as q

SCHEMA = 'devtool.local-oci-envelope.v1'
RESERVATION = 'devtool-qre-runtime-exclusive'
IMAGE_ID = re.compile(r'sha256:[0-9a-f]{64}\Z')
IMAGE_REF = re.compile(r'[a-z0-9][a-z0-9./:_-]{0,254}@sha256:[a-f0-9]{64}\Z')
MEMORY = 1024**3
SCRATCH = 512*1024**2
TMPFS = 'rw,nosuid,nodev,noexec,size=536870912,mode=1777'
MARKER = b'DEVTOOL_CAPSULE_KERNEL_OK_v1\n'
# The image itself is independently trusted and pinned. The launcher checks
# its actual execution context immediately before exec; no guest result is
# accepted if the probe cannot run. Output prefix is not a historical receipt.
PROBE = b'''#!/bin/sh
set -eu
workload_path=${PATH-}
PATH=/usr/sbin:/usr/bin:/sbin:/bin
export PATH
[ "$(id -u)" = 65534 ]
[ "$(id -g)" = 65534 ]
grep -Eq '^CapEff:[[:space:]]+0+$' /proc/self/status
grep -Eq '^NoNewPrivs:[[:space:]]+1$' /proc/self/status
awk '$5=="/" && $6 ~ /(^|,)ro(,|$)/ {ok=1} END{exit !ok}' /proc/self/mountinfo
for p in /src /deps /devtool-control /etc/hosts /etc/hostname /etc/resolv.conf; do
  awk -v p="$p" '$5==p && $6 ~ /(^|,)ro(,|$)/ {ok=1} END{exit !ok}' /proc/self/mountinfo
done
awk '$5=="/tmp" && $6 ~ /(^|,)rw(,|$)/ && $6 ~ /(^|,)nosuid(,|$)/ && $6 ~ /(^|,)nodev(,|$)/ && $6 ~ /(^|,)noexec(,|$)/ {ok=1} END{exit !ok}' /proc/self/mountinfo
for p in hosts hostname resolv.conf; do cmp "/etc/$p" "/devtool-control/$p"; done
[ "$(hostname)" = devtool-capsule ]
[ "$(ls /sys/class/net)" = lo ]
[ "$(wc -l </proc/net/route)" -le 1 ]
printf 'DEVTOOL_CAPSULE_KERNEL_OK_v1\\n'
PATH=$workload_path
export PATH
exec "$@"
'''
NETWORK_FILES = {'hosts': b'127.0.0.1 localhost devtool-capsule\n::1 localhost\n',
                 'hostname': b'devtool-capsule\n', 'resolv.conf': b'# offline qualification\n'}


def need(ok, reason):
    e.need(ok, reason)


def review_model(review, pin):
    fields = {'schema','image','image_id','paths','external','environment','argv','runtime'}
    need(type(review) is dict and set(review) == fields and review['schema'] == SCHEMA and
         e.digest(review) == pin, 'OCI_REVIEW_PIN_REQUIRED')
    need(type(review['image']) is str and IMAGE_REF.fullmatch(review['image']) and
         type(review['image_id']) is str and IMAGE_ID.fullmatch(review['image_id']), 'OCI_IMAGE_PIN_REQUIRED')
    need(type(review['paths']) is list and type(review['external']) is dict and
         type(review['environment']) is dict and len(review['environment']) <= 64 and
         type(review['argv']) is list and 0 < len(review['argv']) <= 128 and
         all(type(x) is str and 0 < len(x) <= 4096 and '\0' not in x for x in review['argv']) and
         review['argv'][0].startswith('/') and review['runtime'] == 'fresh-only', 'OCI_REVIEW_SCHEMA')
    for k, v in review['environment'].items():
        need(type(k) is str and re.fullmatch(r'[A-Z][A-Z0-9_]{0,63}', k) and type(v) is str and
             len(v) <= 4096 and '\0' not in v and '\n' not in v and not k.startswith(('LD_', 'DYLD_', 'DOCKER_', 'GITHUB_')) and
             k not in {'BASH_ENV','ENV','SHELLOPTS','SHELL'} and not re.search(r'TOKEN|SECRET|PASSWORD|CREDENTIAL|AUTH|PRIVATE|SIGNING|PROXY', k), 'OCI_UNREVIEWED_ENVIRONMENT')
    for path, digest in review['external'].items():
        e.path_name(path); need(type(digest) is str and re.fullmatch(r'[a-f0-9]{64}', digest), 'OCI_DEPENDENCY_PIN')
    return review


def material_manifest(root):
    root = Path(root)
    # The bind-mounted root itself is material. A symlink to identical bytes
    # or a changed root mode/owner is not the original staged namespace.
    info = root.lstat()
    need(stat.S_ISDIR(info.st_mode) and not root.is_symlink(), 'OCI_UNSAFE_STAGED_INPUT')
    attrs = os.listxattr(root, follow_symlinks=False) if hasattr(os,'listxattr') else []
    need(not attrs, 'OCI_UNREVIEWED_XATTR')
    root_identity = (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid,
                     info.st_mtime_ns, info.st_ctime_ns)
    rows = [{'path':'', 'mode':stat.S_IMODE(info.st_mode), 'uid':info.st_uid, 'gid':info.st_gid,
             'mtime_ns':info.st_mtime_ns, 'directory':True}]
    for p in sorted(root.rglob('*')):
        info = p.lstat(); rel = p.relative_to(root).as_posix()
        e.path_name(rel)
        need(not p.is_symlink() and (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode) and info.st_nlink == 1),
             'OCI_UNSAFE_STAGED_INPUT')
        attrs = os.listxattr(p, follow_symlinks=False) if hasattr(os,'listxattr') else []
        need(not attrs, 'OCI_UNREVIEWED_XATTR')
        row = {'path':rel, 'mode':stat.S_IMODE(info.st_mode), 'uid':info.st_uid, 'gid':info.st_gid,
               'mtime_ns':info.st_mtime_ns, 'directory':stat.S_ISDIR(info.st_mode)}
        if not row['directory']:
            digest, size = artifacts.staged_digest(p); after=p.lstat()
            need((info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns)==
                 (after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns,after.st_ctime_ns) and size==info.st_size,
                 'OCI_STAGED_INPUT_CHANGED')
            row.update(size=size,sha256=digest)
        rows.append(row)
    after = root.lstat()
    need(root_identity == (after.st_dev, after.st_ino, after.st_mode, after.st_uid, after.st_gid,
                           after.st_mtime_ns, after.st_ctime_ns), 'OCI_STAGED_INPUT_CHANGED')
    return rows


def _stage(directory, data, modes=None):
    directory.mkdir(mode=0o755)
    for rel, raw in sorted(data.items()):
        e.path_name(rel); path=directory/rel; path.parent.mkdir(parents=True,exist_ok=True)
        with path.open('xb') as output:
            artifacts.write_material(output, raw)
            output.flush(); os.fsync(output.fileno())
        path.chmod(0o555 if modes and modes.get(rel)=='100755' else 0o444); os.utime(path,(0,0))
    # Directories stay owner-writable for cleanup, but mounted read-only and
    # guest uid lacks write access. Normalize effective permission/time inputs.
    for p in sorted([directory,*[p for p in directory.rglob('*') if p.is_dir()]],key=lambda x:-len(x.parts)):
        p.chmod(0o755); os.utime(p,(0,0))


def expected_mounts(stage):
    return {'/src': str(stage/'source'), '/deps': str(stage/'dependencies'),
            '/devtool-control':str(stage/'control'),
            **{'/etc/'+name:str(stage/'network'/name) for name in NETWORK_FILES}}


def verify_inspect(row, review, mounts, *, running=False):
    """Check actual engine-created container configuration, not intended argv."""
    c=row.get('Config') or {}; h=row.get('HostConfig') or {}; state=row.get('State') or {}
    need(row.get('Image') == review['image_id'] and row.get('Name') == '/'+RESERVATION,
         'OCI_CONTAINER_IDENTITY')
    need(c.get('Entrypoint') == ['/bin/sh'] and c.get('Cmd') == ['/devtool-control/check.sh',*review['argv']] and
         c.get('User') == '65534:65534' and c.get('WorkingDir') == '/src' and c.get('Hostname') == 'devtool-capsule' and
         not c.get('Tty') and not c.get('OpenStdin') and not c.get('Volumes') and
         ((c.get('Healthcheck') or {}).get('Test') in (None, ['NONE'])), 'OCI_EFFECTIVE_COMMAND_CHANGED')
    env=c.get('Env'); expected=[k+'='+v for k,v in sorted(review['environment'].items())]
    need(type(env) is list and sorted(env)==expected,'OCI_EFFECTIVE_ENVIRONMENT_CHANGED')
    need(h.get('NetworkMode')=='none' and h.get('ReadonlyRootfs') is True and h.get('Privileged') is False and
         h.get('CapDrop')==['ALL'] and not h.get('CapAdd') and h.get('SecurityOpt') in (['no-new-privileges'],['no-new-privileges:true']) and
         h.get('IpcMode')=='private' and h.get('PidMode') in ('','private') and h.get('UTSMode') in ('','private') and
         h.get('CgroupnsMode')=='private' and h.get('UsernsMode') in ('','private') and h.get('Runtime')=='runc',
         'OCI_ISOLATION_CONFIGURATION_CHANGED')
    need(h.get('Memory')==MEMORY and h.get('MemorySwap')==MEMORY and h.get('NanoCpus')==10**9 and h.get('PidsLimit')==256 and
         h.get('Tmpfs')=={'/tmp':TMPFS} and h.get('ShmSize')==64*1024**2,'OCI_RESOURCE_LIMIT_CHANGED')
    need(not any(h.get(k) for k in ('Devices','DeviceRequests','DeviceCgroupRules','GroupAdd','PortBindings','PublishAllPorts',
                                     'Binds','VolumesFrom','Links','ExtraHosts','Dns','DnsOptions','DnsSearch','AutoRemove','Sysctls','Init')) and
         (h.get('RestartPolicy') or {}).get('Name') in ('no',''), 'OCI_UNEXPECTED_HOST_CAPABILITY')
    actual=row.get('Mounts'); need(type(actual) is list and len(actual)==len(mounts),'OCI_MOUNT_ROSTER_CHANGED')
    seen={}
    for mount in actual:
        dest=mount.get('Destination'); need(dest not in seen and mount.get('Type')=='bind' and mount.get('RW') is False and
             mount.get('Propagation') in ('rprivate','private',''), 'OCI_MOUNT_CAPABILITY_CHANGED')
        seen[dest]=mount.get('Source')
    need(seen==mounts,'OCI_MOUNT_ROSTER_CHANGED')
    networks=(row.get('NetworkSettings') or {}).get('Networks') or {}
    need(set(networks)<= {'none'}, 'OCI_NETWORK_CHANGED')
    if not running:
        need(state.get('Running') is False and state.get('Status') in ('created','exited'),'OCI_CONTAINER_STATE_CHANGED')
    # Exclude machine-specific container IDs and staging paths from this
    # observation. This is not a runtime determinism certificate.
    return {'image_id':row['Image'],'command':review['argv'],'environment':dict(review['environment']),
            'mounts':sorted(mounts),'resources':{'cpu':1,'memory':MEMORY,'pids':256,'scratch':SCRATCH},
            'network':'none','root':'readonly','user':'65534:65534','reuse_authorized':False}


OWNER_LABEL = 'org.devtool.qualification.execution'
STANDALONE_RUN_LIMIT = 10_000

# Executed as a guarded, isolated Python child, not by the controller that
# may die while Docker's daemon is still processing the request. The driver
# journals dispatch and the actual CLI outcome before releasing its lease.
# A failed/unknown outcome is NOT evidence that the daemon did nothing.
CREATE_DRIVER = r"""
import ctypes, json, os, re, subprocess, sys, tempfile
from pathlib import Path
root, token, binary, *args = sys.argv[1:]
root = Path(root)
def publish(name, value):
    fd, temp = tempfile.mkstemp(prefix='.publish-' + name + '-', dir=root)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(json.dumps(value, sort_keys=True, separators=(',', ':')).encode('ascii'))
            f.flush(); os.fsync(f.fileno())
        rename = ctypes.CDLL(None, use_errno=True).renameat2
        rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
        rename.restype = ctypes.c_int
        if rename(-100, os.fsencode(temp), -100, os.fsencode(root/name), 1):
            raise OSError(ctypes.get_errno(), 'create journal publication failed')
        directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try: os.fsync(directory)
        finally: os.close(directory)
    finally:
        if os.path.exists(temp): os.unlink(temp)
publish('create-started.json', {'token': token})
code, cid = None, None
try:
    result = subprocess.run([binary, *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            timeout=30, check=False)
    code = result.returncode
    if code == 0 and re.fullmatch(rb'[a-f0-9]{64}\n?', result.stdout):
        cid = result.stdout.decode('ascii').strip()
except (OSError, subprocess.SubprocessError):
    pass
publish('create-outcome.json', {'token': token, 'exit_code': code, 'id': cid})
sys.exit(0 if cid else 2)
"""


def _create_state(directory, record):
    def present(name):
        path = directory / name
        if not (path.exists() or path.is_symlink()): return None
        value = q.load(path)
        need(type(value) is dict, 'OCI_CREATE_JOURNAL_CHANGED')
        return value
    started = present('create-started.json')
    if started is not None:
        need(started == {'token': record['token']}, 'OCI_CREATE_JOURNAL_CHANGED')
    outcome = present('create-outcome.json')
    cid = None
    if outcome is not None:
        need(started is not None and type(outcome) is dict and
             set(outcome) == {'token', 'exit_code', 'id'} and outcome['token'] == record['token'] and
             (outcome['exit_code'] is None or type(outcome['exit_code']) is int) and
             (outcome['id'] is None or outcome['exit_code'] == 0 and type(outcome['id']) is str and
              re.fullmatch('[a-f0-9]{64}', outcome['id'])), 'OCI_CREATE_JOURNAL_CHANGED')
        cid = outcome['id']
    observed = present('container.json')
    if observed is not None:
        need(type(observed) is dict and set(observed) == {'id', 'token'} and
             observed['token'] == record['token'] and type(observed['id']) is str and
             re.fullmatch('[a-f0-9]{64}', observed['id']) and (cid is None or cid == observed['id']),
             'OCI_RECOVERY_CONTAINER_CHANGED')
        cid = observed['id']
    # Legacy intent records did not distinguish undispatched create requests.
    # Absence is not enough to clear such an unknown attempt either.
    uncertain = cid is None and (started is not None or record.get('create_protocol') != 1)
    return cid, uncertain


def _owned_container(command, records, review, *, details=False):
    """Resolve an interrupted create by inspected ownership, never name alone.

    An unknown reservation is intentionally left untouched. No receipt can be
    derived from a recovered container, even if it already exited successfully.
    """
    roster = command('container', 'ls', '--all', '--no-trunc',
                     '--filter', 'name=^/' + RESERVATION + '$', '--format', '{{.ID}}').decode().splitlines()
    need(len(roster) <= 1 and all(re.fullmatch(r'[a-f0-9]{64}', x) for x in roster),
         'OCI_RECOVERY_AMBIGUOUS_RESERVATION')
    if not roster:
        return None
    cid = roster[0]
    rows = json.loads(command('container', 'inspect', cid))
    need(type(rows) is list and len(rows) == 1 and rows[0].get('Id') == cid,
         'OCI_RECOVERY_INSPECT_IDENTITY')
    row = rows[0]
    token = (row.get('Config') or {}).get('Labels') or {}
    matches = [(directory, record) for directory, record in records if token.get(OWNER_LABEL) == record['token']]
    need(len(matches) == 1, 'OCI_RECOVERY_FOREIGN_RESERVATION')
    directory, record = matches[0]
    # A returned or independently observed exact ID is stronger than a label.
    known, _ = _create_state(directory, record)
    need(known is None or known == cid, 'OCI_RECOVERY_CONTAINER_CHANGED')
    verify_inspect(row, review, expected_mounts(directory / 'stage'), running=True)
    return (cid, directory, record) if details else cid


def _engine_records(journal, binding, *, limit=None, recover=True):
    if limit is None: limit = q.MAX_ATTEMPTS
    records = []
    for index, directory in enumerate(sorted(journal.glob('run-*')), 1):
        need(directory.name == f'run-{index:06d}', 'OCI_RECOVERY_ROSTER_CHANGED')
        q.private(directory)
        record = q.load(directory / 'intent.json')
        need(type(record) is dict and set(record) in ({'binding', 'token', 'sequence'}, {'binding', 'token', 'sequence', 'create_protocol'}) and
             ('create_protocol' not in record or type(record['create_protocol']) is int and record['create_protocol'] == 1) and
             type(record['sequence']) is int and record['sequence'] == index and record['binding'] == binding and
             type(record['token']) is str and re.fullmatch('[a-f0-9]{32}', record['token']) and
             all(record['token'] != old['token'] for _, old in records), 'OCI_RECOVERY_INTENT_CHANGED')
        if recover:
            q.discard_unpublished(directory, ('container.json', 'create-started.json', 'create-outcome.json', 'execution.json'))
        _create_state(directory, record)
        records.append((directory, record))
    need(len(records) <= limit, 'OCI_RECOVERY_ATTEMPT_LIMIT')
    return records


def _engine_intent(journal, records, binding):
    seq = len(records) + 1
    stage = Path(tempfile.mkdtemp(prefix='.pending-run-', dir=journal)); stage.chmod(0o700)
    directory = journal / f'run-{seq:06d}'
    record = {'binding': binding, 'token': uuid.uuid4().hex, 'sequence': seq, 'create_protocol': 1}
    try:
        q.publish(stage / 'intent.json', record)
        q.sync_dir(stage); q.rename_noreplace(stage, directory); q.sync_dir(journal)
    finally:
        if stage.exists(): shutil.rmtree(stage)
    return directory, record


def _cleanup_owned(command, records, review):
    """Reap only a uniquely proven owned reservation, then verify absence."""
    owned = _owned_container(command, records, review, details=True)
    if owned is not None:
        cid, directory, record = owned
        # Persist the independently observed ID BEFORE removal. If the daemon
        # response was lost and removal is interrupted, absence is now safe to
        # interpret for this exact create. No workload result is adopted.
        if not (directory/'container.json').exists():
            q.discard_unpublished(directory, ('container.json',))
            q.publish(directory/'container.json', {'id':cid, 'token':record['token']})
        command('rm', '-f', cid)
        need(_owned_container(command, records, review) is None, 'OCI_RECOVERY_RESERVATION_STILL_PRESENT')
    for directory, record in records:
        _, uncertain = _create_state(directory, record)
        need(not uncertain, 'OCI_CREATE_OUTCOME_UNCERTAIN')


def _discard_standalone_material(records):
    # Called only after ownership reconciliation under the journal lease.
    # Standalone execution used to remove its staging tree on normal exit;
    # keep that behavior without discarding unresolved crash material.
    for directory, _ in records:
        stage = directory / 'stage'
        if stage.exists() or stage.is_symlink():
            shutil.rmtree(q.private(stage))
            q.sync_dir(directory)


def _pending_recovery(exc):
    # Cleanup uncertainty must not become a terminal gate refusal. Preserve the
    # epoch and the intent so the same graph can try recovery again.
    return q.Refusal('OCI_RECOVERY_PENDING:' + (str(exc) if isinstance(exc, (e.InputRefusal, q.Refusal)) else type(exc).__name__))


@contextmanager
def _guarded_client(binary, args, env, lease, *, linger=0, **pipes):
    need(lease is not None, 'OCI_JOURNAL_LEASE_REQUIRED')
    # A detached attach client cannot hold the engine lease indefinitely after
    # controller death. The create driver gets a bounded finish window to
    # publish the actual daemon response; uncertainty remains fenced.
    guard = q.read(q.RUNNER.with_name('qualification_worker_guard.py'))
    need(q.digest(guard) == q.GUARD_SHA256, 'WORKER_GUARD_CHANGED')
    reader, writer = os.pipe()
    proc = None
    try:
        argv = [sys.executable, '-I', '-B', '-c', guard.decode()]
        if linger: argv.append('--linger-seconds=' + str(linger))
        proc = subprocess.Popen([*argv, str(lease), str(reader), '', binary, *args],
                                env=env, pass_fds=(lease, reader), start_new_session=True, **pipes)
        os.close(reader); reader = None
        yield proc
    finally:
        if reader is not None: os.close(reader)
        os.close(writer)
        if proc is not None:
            proc.wait()
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe is not None: pipe.close()


def _private_directory(directory):
    try:
        q.private(directory, create=True)
    except FileExistsError:
        pass
    return q.private(directory)


def _owner_oci_home():
    # HOME is an ambient input. A different HOME must not bypass ownership
    # of the same local engine socket and fixed reservation name.
    return _private_directory(Path(pwd.getpwuid(os.getuid()).pw_dir) / '.devtool-qualification-oci')


def _engine_registry():
    return _private_directory(_owner_oci_home() / 'engine-reservation')


def _reservation_identity(registry, journal, binding):
    q.discard_unpublished(registry, ('active.json',))
    expected = {'schema':'devtool.oci-reservation.v1', 'journal':str(journal),
                'binding_sha256':e.digest(binding)}
    path = registry / 'active.json'
    if path.exists() or path.is_symlink():
        if q.load(path) != expected:
            raise q.Refusal('OCI_RECOVERY_PENDING:RESUME_ORIGINAL_OCI_JOURNAL')
    return expected


def _reserve(registry, identity):
    path = registry / 'active.json'
    if path.exists() or path.is_symlink():
        need(q.load(path) == identity, 'OCI_RESERVATION_CHANGED')
    else:
        q.publish(path, identity)


def _release_reservation(registry, identity):
    path = registry / 'active.json'
    if path.exists() or path.is_symlink():
        need(q.load(path) == identity, 'OCI_RESERVATION_CHANGED')
        path.unlink()
        q.sync_dir(registry)


def _standalone_journal(root, binding, journal_root):
    # Stable owner-private location outside the source checkout. An identical
    # request can recover its owned container after the invoking process dies.
    # Other bindings cannot remove that container merely by knowing its name.
    home = _owner_oci_home() if journal_root is None else Path(journal_root).absolute()
    source = Path(root).resolve()
    need(not home.is_relative_to(source) and not source.is_relative_to(home), 'OCI_JOURNAL_MUST_BE_SEPARATE')
    _private_directory(home)
    return _private_directory(home / e.digest({'source_root': str(source), 'binding': binding}))


def verify_graph_execution(attempt, review, receipt, effective, projection):
    """Read actual native observations in the original graph attempt only.

    The returned proof identifies a physical execution. It is deliberately
    separate from the logical output receipt supplied as guest material.
    This does not establish arbitrary OCI runtime equivalence.
    """
    journal = q.private(Path(attempt) / 'oci-journal')
    with q.lock(journal):
        runs = sorted(journal.glob('run-*'))
        need(bool(runs), 'OCI_GRAPH_EXECUTION_MISSING')
        last = q.load(q.private(runs[-1]) / 'intent.json')
        binding = last['binding']
        binary = shutil.which('docker')
        need(binary is not None, 'OCI_ENGINE_UNAVAILABLE')
        binary = str(Path(binary).resolve())
        expected = {'commit': effective['commit'], 'tree': effective['tree'],
                    'review': e.digest(review), 'projection': effective['projection_sha256'],
                    'inputs': {**effective['external'], **effective['material']},
                    'engine': binary, 'engine_sha256': q.file_hash(binary)[0]}
        need(binding == expected and e.digest(projection) == expected['projection'], 'OCI_GRAPH_EXECUTION_BINDING_CHANGED')
        records = _engine_records(journal, expected, recover=False)
        directory, record = records[-1]
        cid, uncertain = _create_state(directory, record)
        need(cid is not None and not uncertain and
             q.load(directory / 'container.json') == {'id': cid, 'token': record['token']} and
             q.load(directory / 'create-outcome.json') == {'token': record['token'], 'id': cid, 'exit_code': 0},
             'OCI_GRAPH_EXECUTION_IDENTITY_CHANGED')
        evidence = q.load(directory / 'execution.json')
        need(type(evidence) is dict and set(evidence) == {'receipt', 'intent_sha256', 'before', 'after', 'sha256'} and
             evidence['sha256'] == e.digest({k:v for k,v in evidence.items() if k != 'sha256'}) and
             evidence['intent_sha256'] == e.digest(record) and evidence['receipt'] == receipt,
             'OCI_GRAPH_EXECUTION_EVIDENCE_CHANGED')
        stage = q.private(directory / 'stage')
        mounts = expected_mounts(stage)
        for row in (evidence['before'], evidence['after']):
            need(type(row) is dict and row.get('Id') == cid and ((row.get('Config') or {}).get('Labels') or {}).get(OWNER_LABEL) == record['token'] and
                 verify_inspect(row, review, mounts) == receipt['effective_envelope'], 'OCI_GRAPH_EXECUTION_OBSERVATION_CHANGED')
        need(evidence['before']['State']['Status'] == 'created' and evidence['after']['State']['Status'] == 'exited' and
             evidence['after']['State'].get('ExitCode') == receipt['exit_code'], 'OCI_GRAPH_EXECUTION_STATE_CHANGED')
        staged = {p:material_manifest(stage / p) for p in ('source','dependencies','control','network')}
        # Reconcile the staged source and immutable Git projection separately
        # from the execution record's own content hash.
        source = {r['path']:(r['sha256'],r['size'],r['mode']) for r in staged['source'] if not r['directory']}
        projected = {r['path']:(r['sha256'],r['size'],0o555 if r['mode']=='100755' else 0o444) for r in projection}
        control = {r['path']:r['sha256'] for r in staged['control'] if not r['directory']}
        network = {r['path']:r['sha256'] for r in staged['network'] if not r['directory']}
        expected_network = {k:hashlib.sha256(v).hexdigest() for k,v in NETWORK_FILES.items()}
        need(e.digest(staged) == receipt['material_sha256'] and source == projected and
             control == {**expected_network,'check.sh':hashlib.sha256(PROBE).hexdigest()} and network == expected_network and
             {r['path']:r['sha256'] for r in staged['dependencies'] if not r['directory']} == expected['inputs'] and
             receipt['source'] == expected['commit'] and receipt['tree'] == expected['tree'] and
             receipt['projection_sha256'] == expected['projection'] and receipt['review_sha256'] == expected['review'],
             'OCI_GRAPH_EXECUTION_MATERIAL_CHANGED')
        return {'sequence': record['sequence'], 'intent_sha256': e.digest(record),
                'execution_sha256': evidence['sha256']}


def execute(root, commit, review, pin, *, external=None, timeout=1800,
            _graph_material=None, _capture_output=False, _graph_attempt=None, journal_root=None):
    """Run an actual inspected local container; any unknown ambient input stays fresh."""
    review_model(review,pin)
    need(type(timeout) in (int,float) and 0<timeout<=1800,'OCI_TIMEOUT_RANGE')
    binary=shutil.which('docker'); need(binary is not None,'OCI_ENGINE_UNAVAILABLE')
    binary=str(Path(binary).resolve()); external={} if external is None else external
    need(type(external) is dict and set(external)==set(review['external']),'OCI_DEPENDENCY_ROSTER_CHANGED')
    for k,v in external.items():
        need(type(v) is bytes and hashlib.sha256(v).hexdigest()==review['external'][k],'OCI_DEPENDENCY_CHANGED')
    # Graph material is supplied only by the reviewed graph controller.
    # Keep this namespace distinct from independently pinned external inputs.
    material = {} if _graph_material is None else _graph_material
    need(type(material) is dict and all(type(k) is str and k.startswith('prerequisite/') and
         type(v) in (bytes, artifacts.ObjectRef) for k, v in material.items()), 'OCI_GRAPH_MATERIAL_INVALID')
    need(not material or not any(k == 'prerequisite' or k.startswith('prerequisite/') for k in external),
         'OCI_GRAPH_NAMESPACE_CONFLICT')
    external = {**external, **material}
    need(sum(len(v) for v in external.values())<=e.MAX_BYTES,'OCI_DEPENDENCY_LIMIT')
    source, data=e.projection(root,commit,review['paths'],max_files=e.MAX_FILES,max_bytes=e.MAX_BYTES)
    with ExitStack() as stack:
        binding = {'commit': commit, 'tree': source['tree'], 'review': pin,
                   'projection': source['projection_sha256'],
                   'inputs': {k: artifacts.material_digest(v) for k, v in sorted(external.items())},
                   'engine': binary, 'engine_sha256': q.file_hash(binary)[0]}
        if _graph_attempt is not None:
            need(journal_root is None, 'OCI_GRAPH_JOURNAL_OVERRIDE')
            journal = Path(_graph_attempt) / 'oci-journal'
            if not journal.exists(): q.private(journal, create=True)
        else:
            journal = _standalone_journal(root, binding, journal_root)
        # One owner-wide fence protects the fixed Docker reservation across
        # graph stores, standalone journals and changed review/binary bindings.
        # The guard inherits this outer lease, so controller death cannot let
        # a different invocation overlap a still-running daemon create client.
        registry = _engine_registry()
        source_root = Path(root).resolve()
        need(not registry.is_relative_to(source_root) and not source_root.is_relative_to(registry),
             'OCI_JOURNAL_MUST_BE_SEPARATE')
        lease = stack.enter_context(q.lock(registry))
        stack.enter_context(q.lock(q.private(journal)))
        identity = _reservation_identity(registry, journal, binding)
        limit = q.MAX_ATTEMPTS if _graph_attempt is not None else STANDALONE_RUN_LIMIT
        records = _engine_records(journal, binding, limit=limit)
        config = journal / 'recovery-config'
        if not config.exists(): q.private(config, create=True)
        q.private(config)
        env = {'PATH':'/usr/bin:/bin','LANG':'C','TZ':'UTC','HOME':str(config),'DOCKER_CONFIG':str(config),
               'DOCKER_HOST':'unix:///var/run/docker.sock'}

        def command(*args, limit=1024*1024, seconds=30):
            # Engine calls inherit the journal lease. A resumed invocation
            # cannot overlap a live client from this same reviewed epoch.
            with _guarded_client(binary, args, env, lease,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
                output, _ = proc.communicate(timeout=seconds)
                rc = proc.returncode
            need(rc==0 and len(output)<=limit,'OCI_ENGINE_COMMAND_FAILED')
            return output
        try:
            _cleanup_owned(command, records, review)
        except (e.InputRefusal, q.Refusal, OSError, ValueError, subprocess.SubprocessError) as exc:
            # Legacy journals can predate the global fence; retain ownership
            # if their cleanup cannot be established.
            if records: _reserve(registry, identity)
            raise _pending_recovery(exc) from exc
        _release_reservation(registry, identity)
        if _graph_attempt is None: _discard_standalone_material(records)
        # Always allow recovery at the attempt limit; only new work is bounded.
        need(len(records) < limit, 'OCI_RECOVERY_ATTEMPT_LIMIT')
        directory, record = _engine_intent(journal, records, binding)
        records.append((directory, record))
        stage = q.private(directory / 'stage', create=True)
        image=json.loads(command('image','inspect',review['image_id']))
        need(type(image) is list and len(image)==1 and image[0].get('Id')==review['image_id'] and
             review['image'] in image[0].get('RepoDigests',[]) and image[0].get('Os')=='linux' and image[0].get('Architecture')=='amd64' and
             not (image[0].get('Config') or {}).get('Volumes'),'OCI_IMAGE_IDENTITY_CHANGED')
        _stage(stage/'source',data,{row['path']:row['mode'] for row in source['inputs']})
        _stage(stage/'dependencies',external); _stage(stage/'control',{'check.sh':PROBE, **NETWORK_FILES}); _stage(stage/'network',NETWORK_FILES)
        staged={p:material_manifest(stage/p) for p in ('source','dependencies','control','network')}
        mounts=expected_mounts(stage)
        args=['create','--name',RESERVATION,'--pull=never','--platform','linux/amd64','--no-healthcheck','--init=false','--network','none','--read-only','--cap-drop','ALL',
              '--security-opt','no-new-privileges','--user','65534:65534','--ipc','private','--cgroupns','private',
              '--runtime','runc','--memory',str(MEMORY),'--memory-swap',str(MEMORY),'--cpus','1','--pids-limit','256',
              '--shm-size',str(64*1024**2),'--tmpfs','/tmp:'+TMPFS,'--hostname','devtool-capsule','--workdir','/src',
              '--entrypoint','/bin/sh']
        args += ['--label', OWNER_LABEL+'='+record['token']]
        for k,v in sorted(review['environment'].items()): args+=['--env',k+'='+v]
        for dest,path in sorted(mounts.items()):
            need(not any(c in path for c in ',\r\n'),'OCI_UNSAFE_MOUNT_PATH')
            args+=['--mount',f'type=bind,source={path},target={dest},readonly']
        # If a prior capsule reserves this name, create refuses. Never remove
        # or attach to an existing unknown container.
        _reserve(registry, identity)
        try:
            create_args = [*args, review['image_id'], '/devtool-control/check.sh', *review['argv']]
            # No controller-side pipe carries the only copy of the ID. A
            # controller SIGKILL leaves the driver alive long enough to settle
            # the bounded create request and publish its outcome independently.
            with _guarded_client(sys.executable, ['-I','-B','-c',CREATE_DRIVER,str(directory),
                                 record['token'],binary,*create_args], env, lease, linger=40,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as proc:
                rc = proc.wait(timeout=40)
            cid, _ = _create_state(directory, record)
            need(rc == 0 and cid is not None, 'OCI_CREATE_OUTCOME_UNCERTAIN')
        except (e.InputRefusal, OSError, ValueError, subprocess.SubprocessError) as exc:
            raise _pending_recovery(exc) from exc
        try:
            q.publish(directory/'container.json', {'id':cid,'token':record['token']})
            need(_owned_container(command, records, review)==cid,'OCI_RECOVERY_CONTAINER_CHANGED')
            def inspect():
                rows=json.loads(command('container','inspect',cid)); need(type(rows) is list and len(rows)==1 and rows[0].get('Id')==cid,'OCI_INSPECT_IDENTITY')
                return rows[0]
            before_row=inspect(); before=verify_inspect(before_row,review,mounts)
            need(before_row['State']['Status']=='created','OCI_CONTAINER_STATE_CHANGED')
            # Bounded capture is delegated to the existing producer helper;
            # env must remain fixed, so use a bounded subprocess read here.
            import selectors, time
            result=bytearray(); deadline=time.monotonic()+timeout
            with _guarded_client(binary, ['start','--attach',cid], env, lease,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as proc:
                with selectors.DefaultSelector() as sel:
                    sel.register(proc.stdout,selectors.EVENT_READ)
                    while True:
                        remaining=deadline-time.monotonic()
                        need(remaining>0 and bool(sel.select(remaining)),'OCI_EXECUTION_TIMEOUT')
                        raw=os.read(proc.stdout.fileno(),65536)
                        if not raw: break
                        result.extend(raw); need(len(result)<=1024*1024,'OCI_OUTPUT_LIMIT')
                code=proc.wait(timeout=max(0,deadline-time.monotonic()))
            after=inspect(); need(verify_inspect(after,review,mounts)==before,'OCI_RUNTIME_ENVELOPE_CHANGED')
            need(after['State']['Status']=='exited' and after['State'].get('ExitCode')==code and result.startswith(MARKER),'OCI_KERNEL_PROBE_REFUSED')
            need({p:material_manifest(stage/p) for p in staged}==staged,'OCI_STAGED_MATERIAL_CHANGED')
            need(e.projection(root,commit,review['paths'],max_files=e.MAX_FILES,max_bytes=e.MAX_BYTES)[0]==source,'OCI_SOURCE_CHANGED')
            need(q.file_hash(binary)[0] == binding['engine_sha256'], 'OCI_ENGINE_CHANGED')
            body={'schema':SCHEMA,'source':commit,'tree':source['tree'],'review_sha256':pin,
                  'projection_sha256':source['projection_sha256'],'material_sha256':e.digest(staged),'effective_envelope':before,
                  'kernel_probe_observed':True,'exit_code':code,'output_sha256':hashlib.sha256(result[len(MARKER):]).hexdigest(),
                  'qualification_passed':code==0,'historical_reuse_authorized':False,'hosted_qualified':False}
            if _capture_output:
                payload = bytes(result[len(MARKER):])
                need(len(payload) <= 65536, 'OCI_GRAPH_OUTPUT_LIMIT')
                body['output'] = payload.hex()
            receipt = {**body,'receipt_sha256':e.digest(body)}
        finally:
            # Exact owned ID only, including timeout cleanup.
            try:
                _cleanup_owned(command, records, review)
                _release_reservation(registry, identity)
                if _graph_attempt is None: _discard_standalone_material(records)
            except (e.InputRefusal, q.Refusal, OSError, ValueError, subprocess.SubprocessError) as exc:
                raise _pending_recovery(exc) from exc
        if _graph_attempt is not None:
            # Publish only after cleanup is independently established. A crash
            # before the enclosing graph result still causes fresh native work;
            # an earlier journal receipt is never adopted as graph completion.
            evidence = {'receipt': receipt, 'intent_sha256': e.digest(record),
                        'before': before_row, 'after': after}
            q.publish(directory / 'execution.json', {**evidence, 'sha256': e.digest(evidence)})
        return receipt
