"""Versioned, diagnostic execution identity; never an authorization or exit proof.

Distinct invocation, child RUN, session and provider identities are preserved.
An optional parent handoff is consumed once, through a private short-lived
file. Plain environment IDs, paths and argv are not persisted as correlation.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import time
import uuid

from .process_identity import process_start_token

SCHEMA = 'devtool.execution-identity.v1'
ENV = 'DEVTOOL_EXECUTION_IDENTITY_HANDOFF'
MAX_BYTES = 4096
MAX_AGE_NS = 300 * 1_000_000_000
_HEX = {n: re.compile(r'[0-9a-f]{'+str(n)+r'}\Z') for n in (32,40,64)}
_STAGE = re.compile(r'[a-z0-9-]{1,100}\Z')
_ACTIVE: ContextVar[dict | None] = ContextVar('execution_identity', default=None)


def _hex(value, size):
    return type(value) is str and _HEX[size].fullmatch(value) is not None


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def command_digest(argv):
    return hashlib.sha256(canonical(list(argv))).hexdigest()


def _unique(pairs):
    result = {}
    for k, v in pairs:
        if k in result:
            raise ValueError('duplicate handoff key')
        result[k] = v
    return result


def validate(value):
    """Strict bounded projection, independent of any transport or receipt."""
    required = {'schema', 'correlation_id', 'package_sha256'}
    optional = {'launcher_invocation_id', 'carrier_invocation_id', 'carrier_job_id', 'carrier_sha256',
                'runtime_commit', 'runtime_tree', 'cli_sha256'}
    if (not isinstance(value, dict) or not required <= set(value) <= required | optional
            or value['schema'] != SCHEMA or not _hex(value['correlation_id'],32)
            or not _hex(value['package_sha256'],64)):
        raise ValueError('invalid execution identity')
    for key in optional & set(value):
        size = 32 if key.endswith('_id') else 40 if key in ('runtime_commit','runtime_tree') else 64
        if not _hex(value[key],size):
            raise ValueError('invalid execution identity field')
    carrier = {'carrier_invocation_id','carrier_sha256'}
    if (set(value) & (carrier | {'carrier_job_id'})) and not carrier <= set(value):
        raise ValueError('incomplete carrier identity')
    producer = {'runtime_commit','runtime_tree','cli_sha256'}
    if set(value) & producer and not producer <= set(value):
        raise ValueError('incomplete producer identity')
    return dict(value)


def fresh(package_sha256, *, launcher=False):
    value = {'schema': SCHEMA, 'correlation_id': uuid.uuid4().hex, 'package_sha256': package_sha256}
    if launcher:
        value['launcher_invocation_id'] = value['correlation_id']
    return validate(value)


def carrier_identity(package_sha256, carrier_sha256, *, job_id=None):
    """For a separately qualified carrier successor; no permission conveyed."""
    value = fresh(package_sha256)
    value.update(carrier_invocation_id=value['correlation_id'],carrier_sha256=carrier_sha256)
    if job_id is not None:
        value['carrier_job_id'] = job_id
    return validate(value)


def _private(st, *, directory=False):
    return ((stat.S_ISDIR(st.st_mode) if directory else stat.S_ISREG(st.st_mode) and st.st_nlink == 1)
            and st.st_uid == os.geteuid() and not st.st_mode & 0o077)


@contextmanager
def handoff(env, role, identity, *, argv=None, stage=None):
    """Create a parent-owned one-shot handoff; cleanup only our own directory."""
    env.pop(ENV,None)
    if role not in ('carrier','launcher','native-cli'):
        raise ValueError('invalid handoff role')
    value = validate(identity)
    row = {'role':role,'identity':value,'parent_pid':os.getpid(),
           'parent_start':process_start_token(os.getpid()),'created_ns':time.time_ns()}
    if role == 'native-cli':
        if not isinstance(stage,str) or not _STAGE.fullmatch(stage) or argv is None:
            raise ValueError('invalid native handoff stage')
        row.update(command_sha256=command_digest(argv),stage=stage)
    with tempfile.TemporaryDirectory(prefix='devtool-execution-') as tmp:
        root = Path(tmp).resolve()
        path = root/'identity.json'
        fd = os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
        with os.fdopen(fd,'wb') as f:
            f.write(canonical(row));f.flush();os.fsync(f.fileno())
        env[ENV] = str(path)
        try:
            yield
        finally:
            env.pop(ENV,None)


def consume(role, *, package_sha256=None, argv=None, cli_file=None, env=None):
    """Accept only exact immediate-parent evidence, not ambient shell claims.

    Refuse aliases, symlinks, hardlinks, stale/future documents and replay.
    Invalid input does not delete or alter the pointed-to file. Correlation
    absence never authorizes a retry, or changes a native result.
    """
    env = os.environ if env is None else env
    raw = env.pop(ENV,'')
    if not raw or len(raw) > 4096:
        return None
    try:
        path = Path(raw)
        if (not path.is_absolute() or path.name != 'identity.json'
                or not path.parent.name.startswith('devtool-execution-')
                or path.parent.resolve(strict=True) != path.parent):
            return None
        directory = os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
        try:
            if not _private(os.fstat(directory),directory=True):
                return None
            fd = os.open(path.name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=directory)
            with os.fdopen(fd,'rb') as f:
                st=os.fstat(f.fileno())
                if not _private(st) or not 0 < st.st_size <= MAX_BYTES:
                    return None
                data=f.read(MAX_BYTES+1)
                if len(data)!=st.st_size:
                    return None
            row=json.loads(data,object_pairs_hook=_unique)
            keys={'role','identity','parent_pid','parent_start','created_ns'}
            if role=='native-cli':keys|={'command_sha256','stage'}
            if (not isinstance(row,dict) or set(row)!=keys or row['role']!=role
                    or type(row['parent_pid']) is not int or row['parent_pid']!=os.getppid()
                    or not row['parent_start'] or row['parent_start']!=process_start_token(os.getppid())
                    or type(row['created_ns']) is not int or not 0<=time.time_ns()-row['created_ns']<=MAX_AGE_NS):
                return None
            value=validate(row['identity'])
            if package_sha256 is not None and value['package_sha256']!=package_sha256:
                return None
            if role=='carrier' and ('carrier_invocation_id' not in value or 'launcher_invocation_id' in value or 'runtime_commit' in value):
                return None
            if role=='launcher' and ('launcher_invocation_id' not in value or 'runtime_commit' in value):
                return None
            if role=='native-cli':
                if (argv is None or cli_file is None or row['command_sha256']!=command_digest(argv)
                        or not isinstance(row['stage'],str) or not _STAGE.fullmatch(row['stage'])
                        or not _hex(value.get('cli_sha256'),64)
                        or hashlib.sha256(Path(cli_file).read_bytes()).hexdigest()!=value['cli_sha256']):
                    return None
            # Exclusive marker in the already-verified directory. Never unlink
            # user-provided paths, even if malformed or stale.
            consumed=os.open('consumed',os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600,dir_fd=directory)
            os.close(consumed)
            if role=='native-cli':
                return {**value,'command_sha256':row['command_sha256'],'native_stage':row['stage']}
            return value
        finally:
            os.close(directory)
    except (OSError,ValueError,TypeError,KeyError,OverflowError,RecursionError):
        return None


def launcher_identity(package_sha256):
    value=consume('carrier',package_sha256=package_sha256)
    if value is None:
        return fresh(package_sha256,launcher=True)
    return validate({**value,'launcher_invocation_id':uuid.uuid4().hex})


@contextmanager
def native_scope(package_sha256):
    value=consume('launcher',package_sha256=package_sha256) or fresh(package_sha256)
    token=_ACTIVE.set(value)
    try:
        yield
    finally:
        _ACTIVE.reset(token)


def current():
    value=_ACTIVE.get()
    return dict(value) if value is not None else None


def bind_runtime(attested):
    """Called after native runtime/pin verification, not from package metadata."""
    value=current()
    if value is None:
        return
    # The actually imported runtime must be the attested runtime, not another
    # checkout with compatible-looking command names. No absolute path exported.
    try:
        root=Path(attested.root)
        if Path(__file__).resolve().parent.parent!=root:
            return
        producer=validate({**value,'runtime_commit':attested.commit,'runtime_tree':attested.tree,
                           'cli_sha256':hashlib.sha256((root/'devtool/cli.py').read_bytes()).hexdigest()})
    except (OSError,ValueError,TypeError,AttributeError):
        return
    _ACTIVE.set(producer)


@contextmanager
def child_handoff(stage, argv, env):
    env.pop(ENV,None)
    identity=current()
    # Only exact native CLI ingress is supported. Never associate arbitrary
    # validation hooks or provider subprocesses with a producer attestation.
    if (identity is None or 'runtime_commit' not in identity or argv[:4]!=[sys.executable,'-B','-m','devtool']):
        yield
        return
    # Telemetry failures must not suppress native dispatch or invent a result.
    from contextlib import ExitStack
    with ExitStack() as stack:
        try:
            stack.enter_context(handoff(env,'native-cli',identity,argv=argv[4:],stage=stage))
        except (OSError,ValueError):
            env.pop(ENV,None)
        yield
