"""QRE20 local full-pytest partition evidence. Never grants source admission.

The caller must independently review the exact source, runner, environment and
partition policy. This tool does not replace the committed source qualifier,
register a hosted CI24 run, or publish anything. Linux agent only.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import contextmanager
import fcntl
import ctypes
import errno
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET

SCHEMA = 'devtool.local-source-partitions.v1'
REVIEW = 'devtool.local-source-partition-review.v1'
RETRY_REVIEW = 'devtool.local-source-partition-retry-review.v1'
GATE = ['{python}', '-m', 'pytest']
HEX = re.compile(r'[a-f0-9]{64}\Z')
COMMIT = re.compile(r'[a-f0-9]{40}\Z')
REPO = re.compile(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z')
MAX_FILES = 250_000
MAX_BYTES = 16 * 1024**3
MAX_EVIDENCE = 128 * 1024**2
MAX_NODES = 250_000
MAX_ATTEMPTS = 20
RUNNER = Path(__file__).resolve()
OBSERVER = RUNNER.with_name('source_partition_observer.py')
GUARD_SHA256 = '3fd5e9c5101c5c5e63baebcffe9756dc1eea920d6eed79578bccd63d30aeb545'
BOOTSTRAP = '''import importlib.util, pathlib, sys
root, plugin, out, *args = sys.argv[1:]
sys.path.insert(0, root)
spec = importlib.util.spec_from_file_location('_qre20_observer', plugin)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
import pytest
raise SystemExit(pytest.main(args, plugins=[module.Observer(out)]))
'''


class Refusal(ValueError):
    pass


def require(ok, code):
    if not ok:
        raise Refusal(code)


def canonical(value):
    return (json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(',', ':'),
                       allow_nan=False) + '\n').encode()


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def read(path, limit=MAX_EVIDENCE):
    path = Path(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, 'rb') as f:
        before = os.fstat(f.fileno())
        require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1 and
                before.st_size <= limit, 'UNSAFE_EVIDENCE_FILE')
        raw = f.read(limit + 1)
        after = os.fstat(f.fileno())
        require(len(raw) == before.st_size and len(raw) <= limit and
                signature(before) == signature(after), 'EVIDENCE_CHANGED')
        return raw


def signature(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns)


def file_hash(path):
    # Environment files may be larger than receipt limits and legitimately
    # have hard links; bind the actual regular bytes and verify stable reads.
    path = Path(path).resolve(strict=True)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, 'rb') as f:
        before = os.fstat(f.fileno())
        require(stat.S_ISREG(before.st_mode) and before.st_size <= MAX_BYTES,
                'UNSAFE_INPUT_FILE')
        h = hashlib.sha256()
        count = 0
        for block in iter(lambda: f.read(1024**2), b''):
            count += len(block)
            require(count <= before.st_size, 'INPUT_CHANGED')
            h.update(block)
        require(count == before.st_size and signature(before) == signature(os.fstat(f.fileno())),
                'INPUT_CHANGED')
        return h.hexdigest(), count, stat.S_IMODE(before.st_mode)


def parse(raw):
    def pairs(items):
        value = {}
        for k, v in items:
            require(k not in value, 'DUPLICATE_JSON_KEY')
            value[k] = v
        return value
    def bad(_):
        raise Refusal('NONFINITE_JSON')
    return json.loads(raw, object_pairs_hook=pairs, parse_constant=bad)


def load(path, pin=None):
    raw = read(path)
    if pin is not None:
        require(isinstance(pin, str) and HEX.fullmatch(pin) and digest(raw) == pin,
                'TRUSTED_DIGEST_MISMATCH')
    return parse(raw)


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def rename_noreplace(source, target):
    """Atomic create-only rename; never leave a second link to a receipt."""
    libc = ctypes.CDLL(None, use_errno=True)
    rename = getattr(libc, 'renameat2', None)
    require(rename is not None, 'ATOMIC_PUBLICATION_UNAVAILABLE')
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    if rename(-100, os.fsencode(source), -100, os.fsencode(target), 1):
        code = ctypes.get_errno()
        if code in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP):
            raise Refusal('ATOMIC_PUBLICATION_UNAVAILABLE')
        raise OSError(code, os.strerror(code), str(target))


def publish(path, value):
    """Durable create-only receipt publication. No replace of prior evidence."""
    path = Path(path)
    fd, name = tempfile.mkstemp(prefix='.publish-' + path.name + '-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(canonical(value)); f.flush(); os.fsync(f.fileno())
        rename_noreplace(name, path)
        sync_dir(path.parent)
    finally:
        if os.path.exists(name): os.unlink(name)


def discard_unpublished(directory, names):
    """Only under the campaign lease: staging bytes never constitute evidence."""
    private(directory)
    changed = False
    for path in directory.iterdir():
        if not any(re.fullmatch(r'\.publish-' + re.escape(name) + r'-[a-z0-9_]{8}', path.name)
                   for name in names):
            continue
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and
                stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1,
                'UNSAFE_UNPUBLISHED_EVIDENCE')
        path.unlink(); changed = True
    if changed: sync_dir(directory)


def recover_publication(root):
    """Discard only uncommitted, recognized staging under the held lease."""
    discard_unpublished(root, ('plan.json',))
    collection = root / 'collection'
    if collection.exists():
        discard_unpublished(collection, ('argv.json', 'receipt.json', 'preflight-review.json'))
    for partition in root.glob('partition-*'):
        require(re.fullmatch(r'partition-[0-9]{3}', partition.name) is not None,
                'INVALID_PARTITION_DIRECTORY')
        for attempt in attempt_roster(partition):
            discard_unpublished(attempt, ('admission.json', 'argv.json', 'receipt.json'))


def private(path, create=False):
    path = Path(path).absolute()
    require(not any(x.is_symlink() for x in (path, *path.parents)), 'UNSAFE_DIRECTORY')
    if create:
        path.mkdir(mode=0o700)
        path.chmod(0o700)  # inherited SGID is not an isolated fixture policy
    info = path.stat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and
            stat.S_IMODE(info.st_mode) == 0o700, 'PRIVATE_DIRECTORY_REQUIRED')
    return path


@contextmanager
def lock(root):
    fd = os.open(root / 'campaign.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW |
                 os.O_CLOEXEC, 0o600)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and
                info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o600,
                'UNSAFE_CAMPAIGN_LOCK')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Refusal('CAMPAIGN_BUSY') from exc
        yield fd  # child inherits lock while alive, including parent SIGKILL
    finally:
        os.close(fd)


def agent_only():
    require(sys.platform.startswith('linux') and not os.environ.get('TERMUX_VERSION') and
            not str(sys.executable).startswith('/data/data/com.termux/') and
            not os.environ.get('GITHUB_ACTIONS') and not os.environ.get('CI24_SHARD'),
            'ISOLATED_LINUX_AGENT_REQUIRED')


def path_list(values):
    require(isinstance(values, list) and values and len(values) <= 128 and
            all(isinstance(x, str) and Path(x).is_absolute() and '\n' not in x and
                ':' not in x for x in values) and len(set(values)) == len(values),
            'INVALID_INPUT_PATHS')
    return values


def base_env(paths):
    return {'PATH': os.pathsep.join(path_list(paths)), 'LANG': 'C.UTF-8',
            'LC_ALL': 'C.UTF-8', 'TZ': 'UTC', 'GIT_CONFIG_NOSYSTEM': '1',
            'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_TERMINAL_PROMPT': '0',
            'GIT_NO_LAZY_FETCH': '1', 'PIP_NO_INDEX': '1',
            'PIP_DISABLE_PIP_VERSION_CHECK': '1', 'PYTHONDONTWRITEBYTECODE': '1'}


def isolated_env(paths, directory):
    env = base_env(paths)
    for name, rel in [('HOME', 'home'), ('TMPDIR', 'tmp'), ('XDG_CONFIG_HOME', 'config'),
                      ('XDG_CACHE_HOME', 'cache'), ('XDG_DATA_HOME', 'data'),
                      ('XDG_STATE_HOME', 'state'), ('XDG_RUNTIME_DIR', 'runtime')]:
        env[name] = str(private(directory / rel, create=True))
    return env


def manifest(paths):
    """Hash actual dependency/tool bytes, not package version labels alone."""
    rows = []
    count = total = 0
    for raw in sorted(set(paths)):
        root = Path(raw)
        if not root.exists():
            require(not root.is_symlink(), 'BROKEN_INPUT_LINK')
            rows.append([raw, 'missing']); continue
        resolved = root.resolve(strict=True)
        if resolved.is_dir():
            def walk_error(exc):
                raise exc
            entries = []
            for d, dirs, files in os.walk(resolved, followlinks=False, onerror=walk_error):
                dirs.sort(); files.sort()
                for name in dirs:
                    require(not (Path(d) / name).is_symlink(), 'UNREVIEWED_INPUT_DIRECTORY_LINK')
                entries.extend(Path(d) / name for name in files)
                require(len(entries) <= MAX_FILES, 'INPUT_INVENTORY_LIMIT')
        else:
            entries = [resolved]
        h = hashlib.sha256()
        for p in entries:
            # Missing/changed inputs refuse, including symlink target changes.
            sha, size, mode = file_hash(p)
            rel = p.relative_to(resolved).as_posix() if resolved.is_dir() else '.'
            h.update(canonical([rel, str(p.resolve()) if p.is_symlink() else None,
                                sha, size, mode]))
            count += 1; total += size
            require(count <= MAX_FILES and total <= MAX_BYTES, 'INPUT_INVENTORY_LIMIT')
        rows.append([raw, str(resolved), len(entries), h.hexdigest()])
    return {'roots': rows, 'file_count': count, 'total_bytes': total}


def environment(python, paths, extra):
    agent_only()
    require(isinstance(python, str) and Path(python).is_absolute(), 'EXACT_PYTHON_REQUIRED')
    path_list(paths)
    if extra:
        path_list(extra)
    require(isinstance(extra, list), 'INVALID_EXTRA_INPUTS')
    env = base_env(paths)
    probe = ('import json,platform,sys,sysconfig,pytest; '
             'print(json.dumps(dict(executable=sys.executable,version=sys.version,'
             'prefix=sys.prefix,base_prefix=sys.base_prefix,paths=sys.path,'
             'pytest=pytest.__version__,platform=platform.platform(),'
             'abi=sysconfig.get_config_var("SOABI"))))')
    proc = subprocess.run([python, '-I', '-B', '-c', probe], env=env, cwd='/',
                          capture_output=True, check=True, timeout=60, umask=0o022)
    info = parse(proc.stdout)
    require(info['executable'] == python and all(Path(x).is_absolute() for x in info['paths']),
            'INTERPRETER_PATH_DRIFT')
    inputs = list(info['paths']) + list(paths) + list(extra) + [python]
    cfg = Path(info['prefix']) / 'pyvenv.cfg'
    if cfg.is_file():
        inputs.append(str(cfg))
    # Native dependencies outside these roots must be declared in extra_inputs
    # by the independent environment review. This is not an OS sandbox.
    return {'python': python, 'path': paths, 'extra_inputs': extra, 'probe': info,
            'inputs': manifest(inputs), 'env': env, 'host': platform.uname()._asdict()}


def git(root, env, *args):
    return subprocess.check_output(['git', '-c', 'core.hooksPath=/dev/null', '-c',
                                    'core.fsmonitor=false', '-C', str(root), *args],
                                   env=env, stderr=subprocess.PIPE, timeout=120).decode().strip()


def source(root, review, env, *, worker=False):
    root = Path(root).resolve(strict=True)
    require(git(root, env, 'rev-parse', '--show-toplevel') == str(root) and
            git(root, env, 'rev-parse', 'HEAD') == review['post_commit'] and
            git(root, env, 'rev-parse', 'HEAD^{tree}') == review['post_tree'] and
            git(root, env, 'rev-parse', review['base_commit'] + '^{tree}') == review['base_tree'],
            'SOURCE_IDENTITY_MISMATCH')
    require(git(root, env, 'remote', 'get-url', 'origin') in
            (f'https://github.com/{review["repository"]}.git',
             f'https://github.com/{review["repository"]}',
             f'git@github.com:{review["repository"]}.git'), 'SOURCE_ORIGIN_MISMATCH')
    git(root, env, 'merge-base', '--is-ancestor', review['base_commit'], review['post_commit'])
    require(not git(root, env, 'status', '--porcelain=v1', '--untracked-files=all'), 'SOURCE_DIRTY')
    rows = git(root, env, 'ls-files', '-v').splitlines()
    require(rows and all(x.startswith('H ') for x in rows), 'UNSUPPORTED_INDEX_FLAGS')
    tracked = git(root, env, 'ls-tree', '-r', '-z', review['post_commit']).rstrip('\0').split('\0')
    require(all(r.startswith(('100644 blob ', '100755 blob ')) for r in tracked),
            'SUBMODULE_OR_SYMLINK_ADAPTER_REQUIRED')
    if worker:
        # Hash every working file directly; Git's stat cache cannot hide an
        # edit that restores mtime. Blob identities include the Git header.
        for row in tracked:
            meta, rel = row.split('\t', 1)
            mode, _, blob = meta.split()
            p = root / rel
            require(p.is_file() and not p.is_symlink() and p.resolve().is_relative_to(root),
                    'WORKER_SOURCE_CHANGED')
            raw = p.read_bytes()
            require(hashlib.sha1(f'blob {len(raw)}\0'.encode() + raw, usedforsecurity=False).hexdigest() == blob and
                    bool(p.stat().st_mode & stat.S_IXUSR) == (mode == '100755'),
                    'WORKER_SOURCE_CHANGED')
    return {row.split('\t', 1)[1] for row in tracked}


def review_model(row):
    required = {'schema', 'repository', 'base_commit', 'base_tree', 'post_commit', 'post_tree',
                'qualifier_sha256', 'runner_sha256', 'observer_sha256', 'gate',
                'environment_sha256', 'python', 'path', 'extra_inputs', 'partitions', 'timeout',
                'origin_timeout'}
    require(isinstance(row, dict) and set(row) == required and row['schema'] == REVIEW and
            isinstance(row['repository'], str) and REPO.fullmatch(row['repository']) and
            all(isinstance(row[k], str) and COMMIT.fullmatch(row[k]) for k in
                ('base_commit', 'base_tree', 'post_commit', 'post_tree')) and
            all(isinstance(row[k], str) and HEX.fullmatch(row[k]) for k in
                ('qualifier_sha256', 'runner_sha256', 'observer_sha256', 'environment_sha256')) and
            row['gate'] == GATE and type(row['partitions']) is int and 1 <= row['partitions'] <= 256 and
            type(row['timeout']) is int and 1 <= row['timeout'] <= 1800,
            'INVALID_PARTITION_REVIEW')
    timeout = row['origin_timeout']
    require(timeout is None or (isinstance(timeout, dict) and
            set(timeout) == {'receipt_path', 'receipt_sha256', 'log_sha256', 'runner_sha256'} and
            isinstance(timeout['receipt_path'], str) and Path(timeout['receipt_path']).is_absolute() and
            all(isinstance(timeout[k], str) and HEX.fullmatch(timeout[k]) for k in
                ('receipt_sha256', 'log_sha256', 'runner_sha256'))), 'INVALID_ORIGINAL_TIMEOUT')
    require(row['runner_sha256'] == file_hash(RUNNER)[0] and
            row['observer_sha256'] == file_hash(OBSERVER)[0], 'RUNNER_OR_OBSERVER_CHANGED')
    return row


def current_environment(review):
    value = environment(review['python'], review['path'], review['extra_inputs'])
    require(digest(canonical(value)) == review['environment_sha256'], 'ENVIRONMENT_DRIFT')
    return value


def checkout(root, dest, review, env):
    # Never import the owner's Git config, hooks, sessions or worktree state.
    subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', 'clone', '--local', '--no-hardlinks',
                    '--no-checkout', '--', str(root), str(dest)], env=env,
                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=True, timeout=120)
    git(dest, env, 'remote', 'set-url', 'origin', f'https://github.com/{review["repository"]}.git')
    git(dest, env, 'checkout', '--detach', review['post_commit'])
    return source(dest, review, env, worker=True)


def node_path(node):
    require(isinstance(node, str) and 0 < len(node) <= 16384 and '\0' not in node and
            '\n' not in node and '::' in node, 'UNSUPPORTED_NODE_ID')
    rel = node.split('::', 1)[0]
    require(not rel.startswith('-') and not Path(rel).is_absolute() and
            all(x not in ('', '.', '..') for x in rel.split('/')) and rel.endswith('.py'),
            'UNSUPPORTED_NODE_PATH')
    return rel


def partition(nodes, count, tracked):
    require(isinstance(nodes, list) and 0 < len(nodes) <= MAX_NODES and
            len(set(nodes)) == len(nodes), 'INVALID_FULL_COLLECTION')
    modules = defaultdict(list)
    for n in nodes:
        rel = node_path(n)
        require(rel in tracked, 'UNTRACKED_TEST_NODE')
        modules[rel].append(n)
    require(count <= len(modules), 'EMPTY_PARTITION_REFUSED')
    groups = [{'modules': [], 'nodes': []} for _ in range(count)]
    for name, values in sorted(modules.items(), key=lambda r: (-len(r[1]), r[0])):
        index = min(range(count), key=lambda i: (len(groups[i]['nodes']), i))
        groups[index]['modules'].append(name)
        groups[index]['nodes'].extend(values)
    # Preserve original collection order within each module/partition.
    for group in groups:
        chosen = set(group['modules'])
        group['modules'] = list(dict.fromkeys(node_path(n) for n in nodes if node_path(n) in chosen))
        group['nodes'] = [n for n in nodes if node_path(n) in chosen]
    return groups


def execute(root, directory, review, modules, fd, *, collect=False, worker_preflight=None):
    env = isolated_env(review['path'], directory)
    worker = directory / 'checkout'
    tracked = checkout(root, worker, review, env)
    # Child Python commands launched by the tests must see this exact
    # checkout, never the controller's installed/editable source.
    env['PYTHONPATH'] = str(worker)
    dependency_receipt = worker_preflight(worker, review, env) if worker_preflight is not None else None
    args = ['--collect-only', '-q'] if collect else ['--junitxml=' + str(directory / 'junit.xml'), *modules]
    argv = [review['python'], '-I', '-B', '-c', BOOTSTRAP, str(worker), str(OBSERVER),
            str(directory), *args]
    publish(directory / 'argv.json', argv)
    started = time.monotonic()
    timed_out = False
    with (directory / 'pytest.log').open('xb') as log:
        # Guard owns the native lease until its child group is stopped, even
        # when this controller is killed before its finally block can run.
        guard_source = read(RUNNER.with_name('qualification_worker_guard.py'))
        require(digest(guard_source) == GUARD_SHA256, 'WORKER_GUARD_CHANGED')
        parent_read, parent_write = os.pipe()
        guard = [sys.executable, '-I', '-B', '-c', guard_source.decode(),
                 str(fd), str(parent_read), '', *argv]
        try:
            proc = subprocess.Popen(guard, cwd=worker, env=env, stdout=log, stderr=subprocess.STDOUT,
                                    start_new_session=True, pass_fds=(fd, parent_read), umask=0o022)
        except BaseException:
            os.close(parent_write); raise
        finally:
            os.close(parent_read)
        try:
            rc = proc.wait(timeout=review['timeout'])
        except subprocess.TimeoutExpired:
            timed_out = True
            rc = 124
        finally:
            os.close(parent_write)
            proc.wait()
            log.flush(); os.fsync(log.fileno())
    stable = True
    try:
        source(worker, review, env, worker=True)
    except (Refusal, OSError, subprocess.SubprocessError):
        stable = False
    files = {}
    for name in ('argv.json', 'pytest.log', 'events.jsonl', 'junit.xml'):
        p = directory / name
        if p.exists():
            files[name] = digest(read(p))
    result = {'schema': SCHEMA, 'exit_code': rc, 'timed_out': timed_out,
              'source_unchanged': stable, 'seconds': round(time.monotonic() - started, 3),
              'files': files}
    if dependency_receipt is not None:
        result['dependency_preflight'] = dependency_receipt
    return result, tracked


def events(path):
    rows = [parse(line) for line in read(path).splitlines()]
    require(rows and len(rows) <= 4 * MAX_NODES + MAX_NODES and
            all(isinstance(row, dict) and row.get('kind') in
                ('collection', 'finish', 'phase', 'subtest', 'deselected', 'collect-report') for row in rows),
            'INVALID_EVENT_STREAM')
    collections = [x for x in rows if x['kind'] == 'collection']
    require(len(collections) == 1 and rows[-1] == {'kind': 'finish', 'exit_code': 0} and
            sum(x['kind'] == 'finish' for x in rows) == 1 and
            not any(x['kind'] in ('deselected', 'collect-report') for x in rows),
            'INCOMPLETE_OR_FILTERED_COLLECTION')
    nodes = collections[0]['nodes']
    require(isinstance(nodes, list) and 0 < len(nodes) <= MAX_NODES and
            all(isinstance(n, str) for n in nodes) and len(set(nodes)) == len(nodes),
            'INVALID_EVENT_COLLECTION')
    return nodes, rows


def check_files(directory, receipt, expected):
    require(receipt['schema'] == SCHEMA and receipt['exit_code'] == 0 and
            receipt['source_unchanged'] is True and receipt['timed_out'] is False and
            set(receipt['files']) == set(expected), 'EXECUTION_INCOMPLETE_OR_FAILED')
    require(all(digest(read(directory / name)) == pin for name, pin in receipt['files'].items()),
            'EXECUTION_EVIDENCE_CHANGED')


def counts(directory, receipt, group):
    check_files(directory, receipt, ('argv.json', 'pytest.log', 'events.jsonl', 'junit.xml'))
    nodes, rows = events(directory / 'events.jsonl')
    require(Counter(nodes) == Counter(group['nodes']), 'PARTITION_NODE_DRIFT')
    phases = defaultdict(dict)
    expected_nodes = set(group['nodes'])
    subtests = Counter()
    for row in rows:
        if row['kind'] not in ('phase', 'subtest'):
            continue
        node, phase, outcome = row['node'], row['phase'], row['outcome']
        duration = row['duration']
        require(node in expected_nodes and phase in ('setup', 'call', 'teardown') and
                outcome in ('passed', 'skipped') and type(duration) in (float, int) and
                math.isfinite(duration) and duration >= 0 and
                not (outcome == 'passed' and row.get('xfail')), 'FAILED_OR_INVALID_PHASE')
        if outcome == 'skipped':
            require(isinstance(row['reason'], str) and bool(row['reason'].strip()), 'MISSING_SKIP_REASON')
        if row['kind'] == 'subtest':
            require(phase == 'call' and isinstance(row['context'], str) and row['context'],
                    'INVALID_SUBTEST_REPORT')
            subtests[outcome] += 1
        else:
            require(phase not in phases[node], 'DUPLICATE_PRIMARY_PHASE')
            phases[node][phase] = row
    require(set(phases) == set(nodes), 'MISSING_PRIMARY_PHASE')
    primary = Counter()
    expected_skips = set()
    for node, values in phases.items():
        require(set(values) in ({'setup', 'call', 'teardown'}, {'setup', 'teardown'}) and
                ('call' in values or values['setup']['outcome'] == 'skipped') and
                values['teardown']['outcome'] == 'passed' and
                (values['setup']['outcome'] == 'passed' or 'call' not in values),
                'INVALID_PRIMARY_PHASE_ROSTER')
        if any(x['outcome'] == 'skipped' for x in values.values()):
            primary['xfailed' if any(x.get('xfail') for x in values.values()) else 'skipped'] += 1
            expected_skips.add(node)
        else:
            primary['passed'] += 1
    xml = read(directory / 'junit.xml')
    require(b'<!DOCTYPE' not in xml.upper() and b'<!ENTITY' not in xml.upper(), 'UNSAFE_JUNIT')
    cases = list(ET.fromstring(xml).iter('testcase'))
    seen = set()
    for case in cases:
        ids = [p.get('value') for p in case.findall('properties/property') if p.get('name') == 'qre20.nodeid']
        require(len(ids) == 1 and ids[0] in phases and ids[0] not in seen and
                case.find('failure') is None and case.find('error') is None,
                'JUNIT_NODE_OR_OUTCOME_MISMATCH')
        node = ids[0]; seen.add(node)
        skipped = case.find('skipped')
        require((skipped is not None) == (node in expected_skips) and
                (skipped is None or bool(skipped.get('message') or skipped.text)), 'JUNIT_SKIP_MISMATCH')
    require(seen == set(nodes), 'JUNIT_COVERAGE_MISMATCH')
    return {'passed': primary['passed'], 'skipped': primary['skipped'], 'xfailed': primary['xfailed'],
            'subtests_passed': subtests['passed'], 'subtests_skipped': subtests['skipped']}


def original_timeout(review, directory, *, copy=False):
    """Keep the old genuine failure separate; never rewrite it as a success."""
    binding = review['origin_timeout']
    if binding is None:
        require(not directory.exists() and not directory.is_symlink(), 'UNEXPECTED_ORIGIN_TIMEOUT')
        return
    receipt_path = Path(binding['receipt_path']) if copy else directory / 'receipt.json'
    raw = read(receipt_path)
    rec = parse(raw)
    require(digest(raw) == binding['receipt_sha256'] and rec.get('schema') == 'agent.source-qualification.v2' and
            rec.get('runner_sha256') == binding['runner_sha256'] and rec.get('status') == 'FAIL' and
            rec.get('execution_kind') == 'ACTUAL_NATIVE' and rec.get('environment') == 'LOCAL' and
            rec.get('repository') == review['repository'] and rec.get('source_commit') == review['base_commit'] and
            rec.get('source_tree') == review['base_tree'] and rec.get('post_commit') == review['post_commit'] and
            rec.get('post_tree') == review['post_tree'] and rec.get('postimage_unchanged') is True,
            'ORIGINAL_TIMEOUT_SOURCE_MISMATCH')
    steps = [x for x in rec['steps'] if x.get('id') == 'python-tests']
    require(len(steps) == 1 and steps[0].get('argv') == GATE and steps[0].get('status') == 'FAIL' and
            steps[0].get('exit_code') == 124 and steps[0].get('log') == 'python-tests.log' and
            steps[0].get('log_sha256') == binding['log_sha256'], 'ORIGINAL_TIMEOUT_NOT_PROVEN')
    log = read(receipt_path.parent / 'python-tests.log')
    require(digest(log) == binding['log_sha256'], 'ORIGINAL_TIMEOUT_LOG_MISMATCH')
    if copy:
        private(directory, create=True)
        for name, data in [('receipt.json', raw), ('python-tests.log', log)]:
            with (directory / name).open('xb') as stream:
                stream.write(data); stream.flush(); os.fsync(stream.fileno())
        sync_dir(directory)


def create_plan(repo, output, review, review_pin, *, worker_preflight=None):
    agent_only(); review_model(review)
    require(digest(canonical(review)) == review_pin, 'REVIEW_DIGEST_MISMATCH')
    env = current_environment(review)
    root = Path(output).absolute()
    require(not root.is_relative_to(Path(repo).resolve()) and not Path(repo).resolve().is_relative_to(root),
            'EVIDENCE_MUST_BE_OUTSIDE_SOURCE')
    root = private(root, create=True)
    with lock(root) as fd:
        source(repo, review, env['env'])
        original_timeout(review, root / 'original-timeout', copy=True)
        directory = private(root / 'collection', create=True)
        result, tracked = execute(repo, directory, review, [], fd, collect=True,
                                  **({'worker_preflight': worker_preflight} if worker_preflight is not None else {}))
        publish(directory / 'receipt.json', result)
        check_files(directory, result, ('argv.json', 'pytest.log', 'events.jsonl'))
        nodes, rows = events(directory / 'events.jsonl')
        require(not any(x['kind'] in ('phase', 'subtest') for x in rows), 'COLLECTION_EXECUTED_TESTS')
        groups = partition(nodes, review['partitions'], tracked)
        require(current_environment(review) == env, 'ENVIRONMENT_DRIFT')
        plan = {'schema': SCHEMA, 'review_sha256': review_pin, 'review': review,
                'environment': env, 'collection_receipt_sha256': digest(read(directory / 'receipt.json')),
                'nodes': nodes, 'groups': groups}
        publish(root / 'plan.json', plan)
        return {'plan_sha256': digest(read(root / 'plan.json')), 'nodes': len(nodes),
                'partitions': len(groups), 'status': 'PLAN_ONLY'}


def load_plan(repo, root, review, review_pin, plan_pin):
    review_model(review)
    require(digest(canonical(review)) == review_pin, 'REVIEW_DIGEST_MISMATCH')
    plan = load(root / 'plan.json', plan_pin)
    require(plan['schema'] == SCHEMA and plan['review_sha256'] == review_pin and
            plan['review'] == review and plan['environment'] == current_environment(review),
            'PLAN_OR_ENVIRONMENT_DRIFT')
    tracked = source(repo, review, plan['environment']['env'])
    original_timeout(review, root / 'original-timeout')
    allowed = {'campaign.lock', 'plan.json', 'collection'} | {f'partition-{i:03d}' for i in range(1, review['partitions']+1)}
    if review['origin_timeout'] is not None:
        allowed.add('original-timeout')
    require(all(p.name in allowed and not p.is_symlink() for p in root.iterdir()), 'UNEXPECTED_CAMPAIGN_MEMBER')
    collection = root / 'collection'
    receipt = load(collection / 'receipt.json', plan['collection_receipt_sha256'])
    check_files(collection, receipt, ('argv.json', 'pytest.log', 'events.jsonl'))
    argv = load(collection / 'argv.json')
    require(argv == [review['python'], '-I', '-B', '-c', BOOTSTRAP, str(collection / 'checkout'),
                     str(OBSERVER), str(collection), '--collect-only', '-q'], 'COLLECTION_COMMAND_CHANGED')
    nodes, rows = events(collection / 'events.jsonl')
    require(not any(x['kind'] in ('phase', 'subtest') for x in rows), 'COLLECTION_EXECUTED_TESTS')
    require(nodes == plan['nodes'] and plan['groups'] == partition(nodes, review['partitions'], tracked),
            'PARTITION_PLAN_MISMATCH')
    return plan


def attempt_roster(directory):
    if not directory.exists():
        return []
    private(directory)
    entries = sorted(directory.iterdir())
    require(len(entries) <= MAX_ATTEMPTS and all(p.name == f'attempt-{i:03d}' for i, p in enumerate(entries, 1)),
            'INVALID_ATTEMPT_ROSTER')
    return [private(p) for p in entries]


def inspect_attempt(directory, plan_pin, index, group, review, prior):
    path = directory / 'receipt.json'
    if not path.exists():
        require(not path.is_symlink(), 'UNSAFE_EVIDENCE_FILE')
        return None
    receipt = load(path)
    approval = load(directory / 'admission.json')
    require(receipt.get('admission_sha256') == digest(read(directory / 'admission.json')), 'ATTEMPT_ADMISSION_CHANGED')
    verify_admission(approval, prior, plan_pin, index)
    require(receipt['plan_sha256'] == plan_pin and receipt['partition'] == index and
            receipt['attempt'] == directory.name and receipt['group_sha256'] == digest(canonical(group)),
            'ATTEMPT_SCOPE_MISMATCH')
    require(set(receipt['files']) <= {'argv.json', 'pytest.log', 'events.jsonl', 'junit.xml'} and
            all(digest(read(directory / k)) == v for k, v in receipt['files'].items()),
            'EXECUTION_EVIDENCE_CHANGED')
    argv = load(directory / 'argv.json')
    expected = [review['python'], '-I', '-B', '-c', BOOTSTRAP, str(directory / 'checkout'),
                str(OBSERVER), str(directory), '--junitxml=' + str(directory / 'junit.xml'), *group['modules']]
    require(argv == expected, 'PARTITION_COMMAND_CHANGED')
    if receipt.get('validation_refusal') is not None or receipt.get('environment_unchanged') is not True:
        require(receipt['counts'] is None, 'FAILED_ATTEMPT_COUNTS_REFUSED')
        return None
    if receipt['exit_code'] == 0 and receipt['source_unchanged'] and not receipt['timed_out']:
        result = counts(directory, receipt, group)
        require(receipt['counts'] == result, 'PARTITION_COUNTS_CHANGED')
        return result
    require(receipt['counts'] is None, 'FAILED_ATTEMPT_COUNTS_REFUSED')
    return None


def selected(root, plan, pin, review):
    result = []
    for index, group in enumerate(plan['groups'], 1):
        attempts = attempt_roster(root / f'partition-{index:03d}')
        passed = None
        prior = None
        for directory in attempts:
            value = inspect_attempt(directory, pin, index, group, review, prior)
            prior = directory
            require(passed is None, 'ATTEMPT_AFTER_SUCCESS')
            if value is not None:
                passed = {'partition': index, 'attempt': directory.name, 'counts': value,
                          'receipt_sha256': digest(read(directory / 'receipt.json')),
                          'history': attempt_history(attempts[:attempts.index(directory)+1])}
        result.append(passed)
    return result


def attempt_history(attempts):
    """Keep every prior terminal receipt visible in the reconciled summary."""
    return [{'attempt': p.name, 'receipt_sha256': digest(read(p / 'receipt.json'))
             if (p / 'receipt.json').is_file() else None,
             'admission_sha256': digest(read(p / 'admission.json'))
             if (p / 'admission.json').is_file() else None} for p in attempts]


def retry_admission(prior, plan_pin, index, retry_review):
    base = {'plan_sha256': plan_pin, 'partition': index, 'prior_attempt': None,
            'prior_receipt_sha256': None, 'kind': 'INITIAL', 'review': None,
            'review_sha256': None}
    if prior is None:
        require(retry_review is None, 'UNEXPECTED_RETRY_REVIEW')
        return base
    base['prior_attempt'] = prior.name
    path = prior / 'receipt.json'
    if not path.exists():
        require(not path.is_symlink() and retry_review is None, 'INVALID_INTERRUPTED_RETRY')
        return {**base, 'kind': 'INTERRUPTED'}  # held lock excludes live worker
    rec = load(path)
    base['prior_receipt_sha256'] = digest(read(path))
    if rec['exit_code'] == 124 and rec['timed_out'] is True and rec['source_unchanged'] is True and rec.get('environment_unchanged') is True:
        require(retry_review is None, 'UNEXPECTED_RETRY_REVIEW')
        return {**base, 'kind': 'TIMEOUT'}
    require(isinstance(retry_review, dict) and set(retry_review) ==
            {'schema', 'plan_sha256', 'partition', 'prior_receipt_sha256', 'reason'} and
            retry_review['schema'] == RETRY_REVIEW and retry_review['plan_sha256'] == plan_pin and
            retry_review['partition'] == index and retry_review['prior_receipt_sha256'] == base['prior_receipt_sha256'] and
            isinstance(retry_review['reason'], str) and 0 < len(retry_review['reason'].strip()) <= 4096,
            'FAILED_ATTEMPT_REQUIRES_INDEPENDENT_REVIEW')
    return {**base, 'kind': 'REVIEWED_FAILURE', 'review': retry_review,
            'review_sha256': digest(canonical(retry_review))}


def verify_admission(admission, prior, plan_pin, index):
    require(isinstance(admission, dict) and admission == retry_admission(prior, plan_pin, index, admission.get('review')),
            'ATTEMPT_ADMISSION_MISMATCH')


def run(repo, output, review, review_pin, plan_pin, retry=False, only=None, retry_review=None, *, worker_preflight=None):
    agent_only(); root = private(output)
    with lock(root) as fd:
        recover_publication(root)
        plan = load_plan(repo, root, review, review_pin, plan_pin)
        previous = selected(root, plan, plan_pin, review)
        if only is not None:
            require(1 <= only <= len(previous), 'UNKNOWN_PARTITION')
        for index, group in enumerate(plan['groups'], 1):
            if previous[index - 1] is not None or (only is not None and only != index):
                continue
            directory = root / f'partition-{index:03d}'
            attempts = attempt_roster(directory)
            if attempts and not retry:
                continue
            admission = retry_admission(attempts[-1] if attempts else None, plan_pin, index,
                                        retry_review if attempts else None)
            require(len(attempts) < MAX_ATTEMPTS, 'ATTEMPT_LIMIT')
            if not attempts and not directory.exists():
                private(directory, create=True)
            attempt = private(directory / f'attempt-{len(attempts)+1:03d}', create=True)
            publish(attempt / 'admission.json', admission)
            result, _ = execute(repo, attempt, review, group['modules'], fd,
                                **({'worker_preflight': worker_preflight} if worker_preflight is not None else {}))
            # Environment/source drift invalidates this attempt, not a prior
            # receipt. Keep the original exit and raw evidence on every retry.
            try:
                stable_env = current_environment(review) == plan['environment']
            except (Refusal, OSError, subprocess.SubprocessError):
                stable_env = False
            result.update(environment_unchanged=stable_env, plan_sha256=plan_pin, partition=index, attempt=attempt.name,
                          group_sha256=digest(canonical(group)), counts=None,
                          admission_sha256=digest(read(attempt / 'admission.json')))
            if not stable_env:
                result['validation_refusal'] = 'ENVIRONMENT_DRIFT'
            if stable_env and result['exit_code'] == 0 and result['source_unchanged'] and not result['timed_out']:
                try:
                    result['counts'] = counts(attempt, result, group)
                except (Refusal, OSError, ValueError, KeyError, TypeError, ET.ParseError) as exc:
                    result['validation_refusal'] = str(exc) if isinstance(exc, Refusal) else type(exc).__name__
            publish(attempt / 'receipt.json', result)
            require(stable_env, 'ENVIRONMENT_DRIFT')
        source(repo, review, plan['environment']['env'])
        return summarize(root, plan, plan_pin, review)


def summarize(root, plan, pin, review):
    rows = selected(root, plan, pin, review)
    valid = [x for x in rows if x is not None]
    totals = Counter()
    for row in valid:
        totals.update(row['counts'])
    covered = [n for row in valid for n in plan['groups'][row['partition'] - 1]['nodes']]
    complete = (len(valid) == len(rows) and Counter(covered) == Counter(plan['nodes']) and
                totals['passed'] + totals['skipped'] + totals['xfailed'] == len(covered))
    return {'schema': SCHEMA, 'status': 'COMPLETE_LOCAL_EVIDENCE' if complete else 'INCOMPLETE',
            'plan_sha256': pin, 'repository': review['repository'], 'base_commit': review['base_commit'],
            'base_tree': review['base_tree'], 'post_commit': review['post_commit'], 'post_tree': review['post_tree'],
            'qualifier_sha256': review['qualifier_sha256'], 'collected': len(plan['nodes']),
            'covered': len(covered), 'partitions': len(rows), 'completed': len(valid),
            'counts': dict(totals), 'receipts': valid,
            'attempt_history': [{'partition': i, 'attempts': attempt_history(attempt_roster(root / f'partition-{i:03d}'))}
                                for i in range(1, len(rows)+1)], 'source_admitted': False,
            'hosted_ci24_qualified': False, 'release_qualified': False}


def verify(repo, output, review, review_pin, plan_pin, *, worker_preflight=None):
    agent_only(); root = private(output)
    with lock(root) as fd:
        recover_publication(root)
        plan = load_plan(repo, root, review, review_pin, plan_pin)
        # Recollect independently in a fresh sibling checkout, without
        # rewriting any campaign evidence. Compare the complete node roster.
        with tempfile.TemporaryDirectory(prefix='qre20-verify-', dir=root.parent) as name:
            scratch = Path(name)
            scratch.chmod(0o700)
            observed, tracked = execute(repo, scratch, review, [], fd, collect=True,
                                        **({'worker_preflight': worker_preflight} if worker_preflight is not None else {}))
            check_files(scratch, observed, ('argv.json', 'pytest.log', 'events.jsonl'))
            nodes, rows = events(scratch / 'events.jsonl')
            require(not any(x['kind'] in ('phase', 'subtest') for x in rows) and
                    nodes == plan['nodes'] and partition(nodes, review['partitions'], tracked) == plan['groups'],
                    'INDEPENDENT_COLLECTION_DRIFT')
        require(current_environment(review) == plan['environment'], 'ENVIRONMENT_DRIFT')
        return summarize(root, plan, plan_pin, review)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest='action', required=True)
    e = sub.add_parser('environment'); e.add_argument('--python', required=True)
    e.add_argument('--path', action='append', required=True); e.add_argument('--extra-input', action='append', default=[])
    for action in ('plan', 'run', 'verify'):
        q = sub.add_parser(action); q.add_argument('--repo', type=Path, required=True)
        q.add_argument('--output', type=Path, required=True); q.add_argument('--review', type=Path, required=True)
        q.add_argument('--review-sha256', required=True)
        if action != 'plan':
            q.add_argument('--plan-sha256', required=True)
        if action == 'run':
            q.add_argument('--retry-failed', action='store_true'); q.add_argument('--partition', type=int)
            q.add_argument('--retry-review', type=Path); q.add_argument('--retry-review-sha256')
    args = p.parse_args(argv)
    try:
        if args.action == 'environment':
            result = environment(args.python, args.path, args.extra_input)
        else:
            review = load(args.review, args.review_sha256)
            if args.action == 'plan':
                result = create_plan(args.repo, args.output, review, args.review_sha256)
            elif args.action == 'run':
                require(bool(args.retry_review) == bool(args.retry_review_sha256) and
                        (not args.retry_review or args.retry_failed), 'RETRY_REVIEW_PIN_REQUIRED')
                retry_review = load(args.retry_review, args.retry_review_sha256) if args.retry_review else None
                if retry_review is not None:
                    require(digest(canonical(retry_review)) == args.retry_review_sha256 and
                            args.partition == retry_review.get('partition'), 'RETRY_REVIEW_SCOPE_REQUIRED')
                result = run(args.repo, args.output, review, args.review_sha256, args.plan_sha256,
                             retry=args.retry_failed, only=args.partition, retry_review=retry_review)
            else:
                result = verify(args.repo, args.output, review, args.review_sha256, args.plan_sha256)
        print(canonical(result).decode(), end='')
        return 2 if result.get('status') == 'INCOMPLETE' else 0
    except (Refusal, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, ET.ParseError) as exc:
        # Do not project arbitrary commands, paths, environment or provider
        # error text into the terminal receipt.
        code = str(exc) if isinstance(exc, Refusal) else type(exc).__name__
        print(canonical({'schema': SCHEMA, 'status': 'REFUSED', 'reason': code,
                         'source_admitted': False}).decode(), end='')
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
