"""QRE22–QRE25 candidate: reviewed, portable local qualification recovery.

The admitted v1 runner is deliberately unchanged. New epoch and checkpoint
proofs do not grant source admission; a pinned independent consumer must admit
this protocol before replacing any mandatory gate.
"""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager
import hashlib
import os
import re
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import tempfile
import sys
import xml.etree.ElementTree as ET
import zipfile

from devtool import local_source_qualification as q
from devtool import qualification_dependency_preflight as dependency

SCHEMA = 'devtool.local-source-recovery.v1'
REVIEW = 'devtool.local-source-recovery-review.v1'
CHECKPOINT = 'devtool.local-source-checkpoint.v1'
PREFLIGHT = 'devtool.local-source-preflight.v1'
RUNNER = Path(__file__).resolve()
MAX_CHECKPOINT_BYTES = 2 * 1024**3
MAX_CHECKPOINT_FILES = 20_000
COPY_CHUNK = 1024**2
MAX_ARCHIVE_BYTES = MAX_CHECKPOINT_BYTES + 16 * 1024**2
EVIDENCE_FILES = {'argv.json', 'pytest.log', 'events.jsonl', 'junit.xml',
                  'receipt.json', 'admission.json'}
WORKER_DIRS = {'checkout', 'home', 'tmp', 'config', 'cache', 'data', 'state', 'runtime'}
IDENTITY = ('repository', 'base_commit', 'base_tree', 'post_commit', 'post_tree',
            'qualifier_sha256', 'runner_sha256', 'observer_sha256', 'gate',
            'partitions', 'origin_timeout')


def pin(value):
    return q.digest(q.canonical(value))


def pinned(value, digest):
    q.require(isinstance(digest, str) and q.HEX.fullmatch(digest) and pin(value) == digest,
              'RECOVERY_REVIEW_DIGEST_MISMATCH')


def absolute(value):
    q.require(isinstance(value, str) and Path(value).is_absolute() and
              str(Path(value)) == value and '..' not in Path(value).parts,
              'INVALID_HISTORICAL_PATH')
    return Path(value)


def preflight_model(spec, spec_pin):
    pinned(spec, spec_pin)
    q.require(isinstance(spec, dict), 'INVALID_PREFLIGHT_REVIEW')
    if spec.get('schema') == dependency.SCHEMA:
        q.require(set(spec) == {'schema', 'runner_sha256', 'dependency_sha256', 'review_sha256', 'python_aliases', 'roster'},
                  'INVALID_PREFLIGHT_REVIEW')
        q.require(spec['dependency_sha256'] == q.file_hash(Path(dependency.__file__))[0],
                  'PREFLIGHT_DEPENDENCY_RUNNER_CHANGED')
        spec = dependency.normalize(spec)
    else:
        q.require(set(spec) == {'schema', 'runner_sha256', 'python_aliases', 'modules', 'module_cli',
                  'tools', 'review_sha256'} and spec.get('schema') == PREFLIGHT, 'INVALID_PREFLIGHT_REVIEW')
    q.require(spec['runner_sha256'] == q.file_hash(RUNNER)[0], 'INVALID_PREFLIGHT_REVIEW')
    for name in ('python_aliases', 'modules', 'module_cli', 'tools'):
        values = spec[name]
        q.require(isinstance(values, list) and len(values) <= 128 and
                  all(isinstance(x, str) and (all(y.isidentifier() for y in x.split('.')) if name in ('modules', 'module_cli')
                      else re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.+-]*', x)) for x in values) and len(set(values)) == len(values), 'INVALID_PREFLIGHT_ROSTER')
    q.require(set(spec['python_aliases']) >= {'python', 'python3'} and
              'pytest' in spec['modules'] and 'pytest' in spec['module_cli'] and
              set(spec['module_cli']) <= set(spec['modules']) and 'git' in spec['tools'],
              'PREFLIGHT_REQUIRED_CAPABILITIES_MISSING')
    return spec


PROBE = '''import importlib, importlib.metadata, json, os, signal, sys, sysconfig
mods = {name: str(getattr(importlib.import_module(name), "__file__", None)) for name in sys.argv[1:]}
print(json.dumps(dict(executable=sys.executable, prefix=sys.prefix, base_prefix=sys.base_prefix,
 version=sys.version, abi=sysconfig.get_config_var("SOABI"), modules=mods,
 plugins=sorted([str(e.name) + "=" + str(e.value) for e in importlib.metadata.entry_points(group="pytest11")]),
 sigint=str(signal.getsignal(signal.SIGINT)), sigterm=str(signal.getsignal(signal.SIGTERM)),
 blocked=sorted(int(s) for s in signal.pthread_sigmask(signal.SIG_BLOCK, [])))))
'''
SIGNAL_PROBE = '''import signal, sys
s = int(sys.argv[1])
if signal.getsignal(s) == signal.SIG_IGN or s in signal.pthread_sigmask(signal.SIG_BLOCK, []):
    raise SystemExit(99)
def handle(signum, frame):
    raise SystemExit(128 + signum)
signal.signal(s, handle)
print("ready", flush=True)
while True: signal.pause()
'''


def preflight(repo, review, spec, spec_pin):
    """Exercise the actual subprocess resolution and signal path before collection."""
    q.agent_only(); q.review_model(review); spec = preflight_model(spec, spec_pin)
    q.require(spec['review_sha256'] == pin(review), 'PREFLIGHT_SOURCE_REVIEW_MISMATCH')
    env_identity = q.current_environment(review)
    repo = Path(repo).resolve(strict=True)
    tracked = q.source(repo, review, env_identity['env'])
    reviewed_dependencies = spec['schema'] == dependency.SCHEMA
    if reviewed_dependencies:
        dependency.bind_roster(spec, tracked)
    dependency_receipt = None
    with tempfile.TemporaryDirectory(prefix='qre25-preflight-') as name:
        Path(name).chmod(0o700)
        root = q.private(Path(name))
        env = q.isolated_env(review['path'], root)
        env['PYTHONPATH'] = str(repo)
        if reviewed_dependencies:
            dependency_receipt = dependency.child_checks(repo, review, spec, env)
            executable = root / 'execution-probe'
            executable.write_bytes(b'#!/bin/sh\nexit 0\n')
            executable.chmod(0o700)
            try:
                ran = subprocess.run([str(executable)], cwd=root, env=env, capture_output=True,
                                     timeout=10, check=False)
                q.require(ran.returncode == 0, 'PREFLIGHT_TEMP_EXECUTION_FAILED')
            except (OSError, subprocess.SubprocessError):
                raise q.Refusal('PREFLIGHT_TEMP_EXECUTION_FAILED') from None
            dependency_receipt['temporary_execution'] = True
        def probe(exe, isolated):
            argv = [exe, *(['-I'] if isolated else []), '-B', '-c', PROBE, *spec['modules']]
            result = subprocess.run(argv, cwd=repo, env=env, capture_output=True,
                                    timeout=30, check=False, umask=0o022)
            q.require(result.returncode == 0, 'PREFLIGHT_PYTHON_IMPORT_FAILED')
            try:
                row = q.parse(result.stdout)
            except (ValueError, TypeError) as exc:
                raise q.Refusal('PREFLIGHT_PYTHON_PROBE_INVALID') from exc
            q.require(not ({int(signal.SIGINT), int(signal.SIGTERM)} & set(row['blocked'])) and
                      row['sigint'] != str(signal.SIG_IGN) and row['sigterm'] != str(signal.SIG_IGN),
                      'PREFLIGHT_SIGNAL_DISPOSITION')
            return row
        direct = probe(review['python'], False)
        # Match the isolated top-level runner as well as its ordinary children.
        isolated = probe(review['python'], True)
        fields = ('prefix', 'base_prefix', 'version', 'abi', 'modules', 'plugins')
        q.require(all(direct[k] == isolated[k] for k in fields), 'PREFLIGHT_ISOLATED_IMPORT_DRIFT')
        q.require(direct['executable'] == review['python'], 'PREFLIGHT_INTERPRETER_DRIFT')
        children = {}
        for alias in spec['python_aliases']:
            exe = shutil.which(alias, path=env['PATH'])
            q.require(exe is not None, 'PREFLIGHT_SUBPROCESS_INTERPRETER_MISSING')
            child = probe(exe, False)
            q.require(all(child[k] == direct[k] for k in fields) and
                      q.file_hash(Path(child['executable'])) == q.file_hash(Path(direct['executable'])),
                      'PREFLIGHT_SUBPROCESS_INTERPRETER_DRIFT')
            children[alias] = {'path': exe, 'identity': child}
        module_cli = {}
        for name in spec['module_cli']:
            invocations = [('isolated', review['python'], True), ('direct', review['python'], False)]
            invocations.extend((alias, child['path'], False) for alias, child in children.items())
            observed = {}
            for label, executable, isolated_mode in invocations:
                argv = [executable, *(['-I'] if isolated_mode else []), '-B', '-m', name, '--version']
                res = subprocess.run(argv, env=env, cwd=repo, capture_output=True,
                                     timeout=30, check=False, umask=0o022)
                q.require(res.returncode == 0, 'PREFLIGHT_MODULE_CLI_FAILED:' + name)
                observed[label] = q.digest(res.stdout + res.stderr)
            q.require(len(set(observed.values())) == 1, 'PREFLIGHT_MODULE_CLI_DRIFT:' + name)
            module_cli[name] = observed
        tools = {}
        for tool in spec['tools']:
            path = shutil.which(tool, path=env['PATH'])
            q.require(path is not None, 'PREFLIGHT_EXECUTABLE_MISSING')
            version_args = dependency.TOOL_ARGV[tool] if reviewed_dependencies else ('--version',)
            res = subprocess.run([path, *version_args], env=env, cwd=root, capture_output=True,
                                 timeout=30, check=False, umask=0o022)
            q.require(res.returncode == 0, 'PREFLIGHT_EXECUTABLE_FAILED')
            tools[tool] = {'path': path, 'sha256': q.file_hash(Path(path))[0],
                           'version_sha256': q.digest(res.stdout + res.stderr)}
        signals = []
        for sig in (signal.SIGINT, signal.SIGTERM):
            # The child sends a readiness handshake after installing its handler.
            # select prevents a broken signal environment hanging preflight.
            import select
            proc = subprocess.Popen([review['python'], '-I', '-B', '-c', SIGNAL_PROBE, str(int(sig))],
                                    cwd=root, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    start_new_session=True, umask=0o022)
            try:
                ready, _, _ = select.select([proc.stdout], [], [], 10)
                q.require(bool(ready) and proc.stdout.readline() == b'ready\n', 'PREFLIGHT_SIGNAL_HANDSHAKE')
                os.killpg(proc.pid, sig)
                q.require(proc.wait(timeout=10) == 128 + int(sig), 'PREFLIGHT_SIGNAL_DELIVERY_FAILED')
                signals.append(int(sig))
            finally:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.communicate(timeout=10)
        q.require(q.current_environment(review) == env_identity, 'PREFLIGHT_ENVIRONMENT_DRIFT')
    return {'schema': PREFLIGHT, 'status': 'PREFLIGHT_PASS', 'review_sha256': spec_pin,
            'environment_sha256': review['environment_sha256'], 'interpreter': direct,
            'isolated_interpreter': isolated, 'children': children, 'tools': tools, 'module_cli': module_cli,
            'signals': signals, 'source_admitted': False,
            **({'dependency_preflight': dependency_receipt} if reviewed_dependencies else {})}


def historical_plan(root, origin, observer, review_pin, plan_pin, tracked):
    """Verify retained evidence without treating a former environment as current."""
    plan = q.load(root / 'plan.json', plan_pin)
    review = q.review_model(plan['review'])
    pinned(review, review_pin)
    q.require(plan['schema'] == q.SCHEMA and plan['review_sha256'] == review_pin and
              pin(plan['environment']) == review['environment_sha256'], 'HISTORICAL_PLAN_MISMATCH')
    q.require(plan['environment']['python'] == review['python'] and
              plan['environment']['path'] == review['path'] and
              plan['environment']['extra_inputs'] == review['extra_inputs'] and
              plan['environment']['env'] == q.base_env(review['path']), 'HISTORICAL_ENVIRONMENT_MISMATCH')
    q.original_timeout(review, root / 'original-timeout')
    allowed = {'campaign.lock', 'plan.json', 'collection'} | {f'partition-{i:03d}' for i in range(1, review['partitions'] + 1)}
    if review['origin_timeout'] is not None:
        allowed.add('original-timeout')
    q.require(all(p.name in allowed and not p.is_symlink() for p in root.iterdir()), 'UNEXPECTED_CAMPAIGN_MEMBER')
    directory = root / 'collection'; historical = origin / 'collection'
    receipt = q.load(directory / 'receipt.json', plan['collection_receipt_sha256'])
    q.check_files(directory, receipt, ('argv.json', 'pytest.log', 'events.jsonl'))
    q.require(q.load(directory / 'argv.json') == [review['python'], '-I', '-B', '-c', q.BOOTSTRAP,
              str(historical / 'checkout'), str(observer), str(historical), '--collect-only', '-q'],
              'HISTORICAL_COLLECTION_COMMAND_CHANGED')
    nodes, rows = q.events(directory / 'events.jsonl')
    q.require(not any(row['kind'] in ('phase', 'subtest') for row in rows) and nodes == plan['nodes'] and
              plan['groups'] == q.partition(nodes, review['partitions'], tracked), 'HISTORICAL_COLLECTION_CHANGED')
    return plan


def historical_attempts(root, origin, observer, plan, plan_pin, index):
    group = plan['groups'][index - 1]; review = plan['review']
    attempts = q.attempt_roster(root / f'partition-{index:03d}')
    prior = None; passed = None
    for attempt in attempts:
        q.require(passed is None, 'ATTEMPT_AFTER_SUCCESS')
        path = attempt / 'receipt.json'
        if path.exists():
            rec = q.load(path); adm = q.load(attempt / 'admission.json')
            q.require(rec['admission_sha256'] == q.digest(q.read(attempt / 'admission.json')),
                      'ATTEMPT_ADMISSION_CHANGED')
            q.verify_admission(adm, prior, plan_pin, index)
            q.require(rec['schema'] == q.SCHEMA and rec['plan_sha256'] == plan_pin and
                      rec['partition'] == index and rec['attempt'] == attempt.name and
                      rec['group_sha256'] == pin(group), 'ATTEMPT_SCOPE_MISMATCH')
            q.require(set(rec['files']) <= {'argv.json', 'pytest.log', 'events.jsonl', 'junit.xml'} and
                      all(q.digest(q.read(attempt / k)) == v for k, v in rec['files'].items()),
                      'EXECUTION_EVIDENCE_CHANGED')
            historical = origin / attempt.relative_to(root)
            argv = [review['python'], '-I', '-B', '-c', q.BOOTSTRAP, str(historical / 'checkout'),
                    str(observer), str(historical), '--junitxml=' + str(historical / 'junit.xml'), *group['modules']]
            q.require(q.load(attempt / 'argv.json') == argv, 'HISTORICAL_PARTITION_COMMAND_CHANGED')
            good = (rec.get('validation_refusal') is None and rec.get('environment_unchanged') is True and
                    rec['exit_code'] == 0 and rec['source_unchanged'] is True and rec['timed_out'] is False)
            if good:
                counts = q.counts(attempt, rec, group)
                q.require(counts == rec['counts'], 'PARTITION_COUNTS_CHANGED')
                passed = {'partition': index, 'attempt': attempt.name, 'counts': counts,
                          'receipt_sha256': q.digest(q.read(path))}
            else:
                q.require(rec['counts'] is None, 'FAILED_ATTEMPT_COUNTS_REFUSED')
        else:
            q.require(not path.is_symlink(), 'UNSAFE_EVIDENCE_FILE')
            if (attempt / 'admission.json').exists():
                q.verify_admission(q.load(attempt / 'admission.json'), prior, plan_pin, index)
        prior = attempt
    history = q.attempt_history(attempts)
    return {'history': history, 'success': passed}


def evidence_paths(root, plan):
    """Keep only evidence, never clone/config/cache/credential or session trees."""
    result = [root / 'plan.json']
    dirs = [root / 'collection']
    if plan['review']['origin_timeout'] is not None:
        dirs.append(root / 'original-timeout')
    for i in range(1, plan['review']['partitions'] + 1):
        dirs.extend(q.attempt_roster(root / f'partition-{i:03d}'))
    for directory in dirs:
        q.private(directory)
        for p in sorted(directory.iterdir()):
            q.require(not p.is_symlink(), 'UNSAFE_CHECKPOINT_MEMBER')
            if p.name in EVIDENCE_FILES or (directory.name == 'original-timeout' and p.name == 'python-tests.log'):
                q.require(p.is_file(), 'UNSAFE_CHECKPOINT_MEMBER'); result.append(p)
            else:
                q.require(p.name in WORKER_DIRS and p.is_dir(), 'UNKNOWN_CHECKPOINT_MEMBER')
    q.require(len(result) <= MAX_CHECKPOINT_FILES, 'CHECKPOINT_MEMBER_LIMIT')
    # Retain even empty interrupted-attempt directories.
    directory_roster = {str(d.relative_to(root)) for d in dirs}
    for directory in dirs:
        if directory.parent != root:
            directory_roster.add(str(directory.parent.relative_to(root)))
    return sorted(result), sorted(directory_roster)


def write_bytes(path, raw):
    with path.open('xb') as stream:
        stream.write(raw); stream.flush(); os.fsync(stream.fileno())
    path.chmod(0o600)


def stream_copy(source, destination, limit):
    """Bound memory and byte count, and hash the actual bytes copied."""
    h = hashlib.sha256(); size = 0
    while True:
        block = source.read(min(COPY_CHUNK, limit - size + 1))
        if not block:
            break
        size += len(block)
        q.require(size <= limit, 'CHECKPOINT_BYTE_LIMIT')
        h.update(block)
        if destination is not None:
            destination.write(block)
    return {'size': size, 'sha256': h.hexdigest()}


def stream_file(path, destination=None, limit=q.MAX_EVIDENCE):
    # Match the v1 evidence reader's no-follow, regular-file, single-link,
    # stable-read guarantees without materializing potentially huge archives.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, 'rb') as source:
        before = os.fstat(source.fileno())
        q.require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1 and
                  before.st_size <= limit, 'UNSAFE_EVIDENCE_FILE')
        result = stream_copy(source, destination, limit)
        q.require(result['size'] == before.st_size and
                  q.signature(before) == q.signature(os.fstat(source.fileno())), 'EVIDENCE_CHANGED')
        return result


def copy_evidence(source, destination, limit=q.MAX_EVIDENCE):
    fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, 'wb') as output:
        result = stream_file(source, output, limit)
        output.flush(); os.fsync(output.fileno())
    return result


def ensure_private_dirs(root, path):
    for parent in reversed(path.relative_to(root).parents):
        p = root / parent
        if not p.exists():
            q.private(p, create=True)
        else:
            q.private(p)


def safe_member(name):
    q.require(isinstance(name, str) and name and '\\' not in name and '\0' not in name and
              not Path(name).is_absolute() and str(Path(name)) == name and
              all(p not in ('.', '..') for p in name.split('/')), 'UNSAFE_CHECKPOINT_MEMBER')
    parts = name.split('/')
    allowed = (parts == ['plan.json'] or
               (len(parts) == 2 and parts[0] == 'collection' and parts[1] in EVIDENCE_FILES) or
               (len(parts) == 2 and parts[0] == 'original-timeout' and parts[1] in ('receipt.json', 'python-tests.log')) or
               (len(parts) == 3 and parts[0].startswith('partition-') and parts[0][10:].isdigit() and
                parts[1].startswith('attempt-') and parts[1][8:].isdigit() and parts[2] in EVIDENCE_FILES))
    q.require(allowed, 'UNSAFE_CHECKPOINT_MEMBER')
    return Path(name)


def safe_directory(name):
    q.require(isinstance(name, str) and (name in ('collection', 'original-timeout') or
              re.fullmatch(r'partition-[0-9]{3}(?:/attempt-[0-9]{3})?', name)), 'UNSAFE_CHECKPOINT_DIRECTORY')
    return Path(name)


def inspect_checkpoint(store, checkpoint_pin):
    q.require(isinstance(checkpoint_pin, str) and q.HEX.fullmatch(checkpoint_pin), 'INVALID_CHECKPOINT_PIN')
    root = q.private(Path(store) / checkpoint_pin)
    manifest = q.load(root / 'manifest.json', checkpoint_pin)
    q.require(set(manifest) == {'schema', 'origin', 'observer', 'plan_sha256', 'review_sha256', 'members', 'directories', 'predecessors', 'recovery_review_sha256'} and
              manifest['schema'] == CHECKPOINT, 'INVALID_CHECKPOINT_MANIFEST')
    absolute(manifest['origin']); absolute(manifest['observer'])
    for key in ('plan_sha256', 'review_sha256'):
        q.require(isinstance(manifest[key], str) and q.HEX.fullmatch(manifest[key]), 'INVALID_CHECKPOINT_MANIFEST')
    data = q.private(root / 'evidence'); members = manifest['members']
    q.require(isinstance(members, dict) and 0 < len(members) <= MAX_CHECKPOINT_FILES and
              'plan.json' in members, 'INVALID_CHECKPOINT_MANIFEST')
    directories = manifest['directories']; predecessors = manifest['predecessors']
    q.require(isinstance(directories, list) and len(directories) <= MAX_CHECKPOINT_FILES and
              sorted(set(directories)) == directories and all(safe_directory(x) for x in directories),
              'INVALID_CHECKPOINT_DIRECTORY_ROSTER')
    q.require(isinstance(predecessors, list) and len(predecessors) <= 256 and
              len(set(predecessors)) == len(predecessors) and
              all(isinstance(x, str) and q.HEX.fullmatch(x) for x in predecessors) and
              (manifest['recovery_review_sha256'] is None or
               isinstance(manifest['recovery_review_sha256'], str) and q.HEX.fullmatch(manifest['recovery_review_sha256'])) and
              (not predecessors or manifest['recovery_review_sha256'] is not None), 'INVALID_CHECKPOINT_LINEAGE')
    seen = set(); seen_dirs = set(); total = 0
    for p in data.rglob('*'):
        q.require(not p.is_symlink(), 'UNSAFE_CHECKPOINT_MEMBER')
        if p.is_dir():
            q.private(p); name = p.relative_to(data).as_posix(); safe_directory(name)
            seen_dirs.add(name); continue
        name = p.relative_to(data).as_posix(); safe_member(name)
        q.require(name in members, 'UNKNOWN_CHECKPOINT_MEMBER')
        observed = stream_file(p, limit=min(q.MAX_EVIDENCE, MAX_CHECKPOINT_BYTES - total)); total += observed['size']
        q.require(total <= MAX_CHECKPOINT_BYTES and members[name] == observed,
                  'CHECKPOINT_MEMBER_CHANGED'); seen.add(name)
    q.require(seen_dirs == set(directories) and seen == set(members) and set(x.name for x in root.iterdir()) == {'manifest.json', 'evidence'},
              'CHECKPOINT_ROSTER_CHANGED')
    q.require(members['plan.json']['sha256'] == manifest['plan_sha256'], 'CHECKPOINT_PLAN_CHANGED')
    return data, manifest


def tracked_source(repo, review):
    # The caller's exact current checkout is independent of the historical
    # environment; all epochs must have the same reviewed source identity.
    return q.source(repo, review, q.base_env(review['path']))


def verify_epoch(data, manifest, tracked):
    plan = historical_plan(data, absolute(manifest['origin']), absolute(manifest['observer']),
                           manifest['review_sha256'], manifest['plan_sha256'], tracked)
    rows = [historical_attempts(data, absolute(manifest['origin']), absolute(manifest['observer']),
                                plan, manifest['plan_sha256'], i) for i in range(1, len(plan['groups']) + 1)]
    return plan, rows


def checkpoint(repo, root, store, review, review_pin, plan_pin):
    q.agent_only(); q.review_model(review); pinned(review, review_pin)
    root = q.private(root); store = q.private(store)
    q.require(not root.is_relative_to(store) and not store.is_relative_to(root) and
              not store.is_relative_to(Path(repo).resolve()), 'CHECKPOINT_STORE_MUST_BE_SEPARATE')
    tracked = tracked_source(repo, review)
    with q.lock(root):
        plan = historical_plan(root, root, q.OBSERVER, review_pin, plan_pin, tracked)
        for i in range(1, len(plan['groups']) + 1):
            historical_attempts(root, root, q.OBSERVER, plan, plan_pin, i)
        paths, directories = evidence_paths(root, plan)
        with q.lock(store), tempfile.TemporaryDirectory(prefix='.checkpoint-', dir=store) as name:
            Path(name).chmod(0o700)
            stage = q.private(Path(name)); data = q.private(stage / 'evidence', create=True)
            for rel in directories:
                ensure_private_dirs(data, data / safe_directory(rel) / 'placeholder')
            members = {}; total = 0
            for p in paths:
                rel = p.relative_to(root); safe_member(rel.as_posix())
                ensure_private_dirs(data, data / rel)
                observed = copy_evidence(p, data / rel, min(q.MAX_EVIDENCE, MAX_CHECKPOINT_BYTES - total))
                total += observed['size']; members[rel.as_posix()] = observed
            manifest = {'schema': CHECKPOINT, 'origin': str(root), 'observer': str(q.OBSERVER),
                        'plan_sha256': plan_pin, 'review_sha256': review_pin, 'members': members,
                        'directories': directories, 'predecessors': [], 'recovery_review_sha256': None}
            admitted = admission(store, plan_pin)
            if admitted is not None:
                manifest.update(predecessors=admitted['review']['checkpoint_pins'],
                                recovery_review_sha256=admitted['review_sha256'])
            checkpoint_pin = pin(manifest); target = store / checkpoint_pin
            q.publish(stage / 'manifest.json', manifest)
            for p in sorted((p for p in data.rglob('*') if p.is_dir()), key=lambda p: -len(p.parts)):
                q.sync_dir(p)
            q.sync_dir(data); q.sync_dir(stage)
            if not target.exists() and not target.is_symlink():
                # The store is private and the exclusive store lock serializes
                # publishers. Rename of a complete directory is atomic.
                stage.rename(target); q.sync_dir(store)
            saved, observed = inspect_checkpoint(store, checkpoint_pin)
            q.require(observed == manifest, 'CHECKPOINT_PUBLICATION_CONFLICT')
            verify_epoch(saved, observed, tracked)
    return {'schema': CHECKPOINT, 'status': 'CHECKPOINT_VERIFIED', 'sha256': checkpoint_pin,
            'members': len(members), 'bytes': total, 'source_admitted': False}


def export_checkpoint(store, checkpoint_pin, archive, repo, review):
    """Publish a portable evidence-only archive without overwriting prior bytes."""
    q.agent_only(); q.review_model(review)
    data, manifest = inspect_checkpoint(q.private(store), checkpoint_pin)
    plan, _ = verify_epoch(data, manifest, tracked_source(repo, review))
    q.require(all(plan['review'][k] == review[k] for k in IDENTITY), 'CHECKPOINT_SOURCE_MISMATCH')
    archive = Path(archive).absolute(); parent = q.private(archive.parent)
    q.require(not archive.exists() and not archive.is_symlink() and
              not archive.is_relative_to(Path(repo).resolve()) and
              not archive.is_relative_to(Path(store).resolve()), 'EXPORT_DESTINATION_CONFLICT')
    with tempfile.TemporaryDirectory(prefix='.export-', dir=parent) as name:
        stage = Path(name) / 'archive.zip'
        with zipfile.ZipFile(stage, 'x', compression=zipfile.ZIP_STORED) as z:
            z.writestr('manifest.json', q.canonical(manifest))
            for member, expected in sorted(manifest['members'].items()):
                with z.open('evidence/' + member, 'w', force_zip64=True) as output:
                    observed = stream_file(data / safe_member(member), output)
                q.require(expected == observed, 'CHECKPOINT_MEMBER_CHANGED')
        stage.chmod(0o600)
        with stage.open('rb') as stream:
            os.fsync(stream.fileno())
        observed = stream_file(stage, limit=MAX_ARCHIVE_BYTES)
        digest, size = observed['sha256'], observed['size']
        os.link(stage, archive); q.sync_dir(parent)
    return {'schema': CHECKPOINT, 'status': 'CHECKPOINT_EXPORTED', 'sha256': checkpoint_pin,
            'archive_sha256': digest, 'archive_bytes': size, 'source_admitted': False}


def import_checkpoint(store, checkpoint_pin, archive, archive_pin, repo, review):
    """Validate exact external bytes and evidence before atomic local admission."""
    q.agent_only(); q.review_model(review)
    q.require(isinstance(checkpoint_pin, str) and q.HEX.fullmatch(checkpoint_pin) and
              isinstance(archive_pin, str) and q.HEX.fullmatch(archive_pin), 'INVALID_CHECKPOINT_PIN')
    store = q.private(store); tracked = tracked_source(repo, review)
    q.require(not store.is_relative_to(Path(repo).resolve()), 'CHECKPOINT_STORE_MUST_BE_SEPARATE')
    with q.lock(store), tempfile.TemporaryDirectory(prefix='.import-', dir=store) as name:
        stage = q.private(Path(name)); incoming = stage / 'archive.zip'
        observed = copy_evidence(archive, incoming, MAX_ARCHIVE_BYTES)
        q.require(observed['sha256'] == archive_pin, 'CHECKPOINT_ARCHIVE_CHANGED')
        root = q.private(stage / checkpoint_pin, create=True)
        data = q.private(root / 'evidence', create=True)
        with zipfile.ZipFile(incoming) as z:
            infos = z.infolist(); names = [x.filename for x in infos]
            q.require(0 < len(infos) <= MAX_CHECKPOINT_FILES + 1 and len(set(names)) == len(names) and
                      'manifest.json' in names and all(x.compress_type == zipfile.ZIP_STORED and
                      not x.is_dir() and not x.flag_bits & 1 and
                      stat.S_IFMT(x.external_attr >> 16) in (0, stat.S_IFREG) for x in infos), 'UNSAFE_CHECKPOINT_ARCHIVE')
            q.require(sum(x.file_size for x in infos) <= MAX_CHECKPOINT_BYTES + q.MAX_EVIDENCE,
                      'CHECKPOINT_BYTE_LIMIT')
            mi = z.getinfo('manifest.json')
            q.require(mi.file_size <= q.MAX_EVIDENCE, 'CHECKPOINT_BYTE_LIMIT')
            mr = z.read(mi); q.require(q.digest(mr) == checkpoint_pin, 'CHECKPOINT_MANIFEST_CHANGED')
            manifest = q.parse(mr); members = manifest['members']; directories = manifest['directories']
            q.require(isinstance(members, dict) and isinstance(directories, list) and
                      len(directories) <= MAX_CHECKPOINT_FILES and
                      set(names) == {'manifest.json'} | {'evidence/' + x for x in members}, 'CHECKPOINT_ROSTER_CHANGED')
            for rel in directories:
                ensure_private_dirs(data, data / safe_directory(rel) / 'placeholder')
            for member, expected in members.items():
                rel = safe_member(member); info = z.getinfo('evidence/' + member)
                q.require(info.file_size <= q.MAX_EVIDENCE and info.file_size == expected['size'], 'CHECKPOINT_BYTE_LIMIT')
                ensure_private_dirs(data, data / rel)
                fd = os.open(data / rel, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
                with os.fdopen(fd, 'wb') as output, z.open(info) as payload:
                    observed = stream_copy(payload, output, info.file_size)
                    output.flush(); os.fsync(output.fileno())
                q.require(expected == observed, 'CHECKPOINT_MEMBER_CHANGED')
            write_bytes(root / 'manifest.json', mr)
        saved, observed = inspect_checkpoint(stage, checkpoint_pin)
        plan, _ = verify_epoch(saved, observed, tracked)
        q.require(all(plan['review'][k] == review[k] for k in IDENTITY), 'CHECKPOINT_SOURCE_MISMATCH')
        for p in sorted((p for p in root.rglob('*') if p.is_dir()), key=lambda p: -len(p.parts)):
            q.sync_dir(p)
        q.sync_dir(root)
        target = store / checkpoint_pin
        if not target.exists() and not target.is_symlink():
            root.rename(target); q.sync_dir(store)
        saved, observed = inspect_checkpoint(store, checkpoint_pin); verify_epoch(saved, observed, tracked)
    return {'schema': CHECKPOINT, 'status': 'CHECKPOINT_IMPORTED', 'sha256': checkpoint_pin,
            'archive_sha256': archive_pin, 'source_admitted': False}


def restore(store, checkpoint_pin, destination, repo, current_review):
    """Restore immutable historical evidence; never overwrite a live campaign."""
    q.agent_only(); q.review_model(current_review)
    tracked = tracked_source(repo, current_review)
    data, manifest = inspect_checkpoint(q.private(store), checkpoint_pin)
    old_plan, _ = verify_epoch(data, manifest, tracked)
    q.require(all(old_plan['review'][k] == current_review[k] for k in IDENTITY), 'CHECKPOINT_SOURCE_MISMATCH')
    dest = Path(destination).absolute(); parent = q.private(dest.parent)
    q.require(not dest.exists() and not dest.is_symlink() and not dest.is_relative_to(Path(repo).resolve()) and
              not dest.is_relative_to(Path(store).absolute()), 'RESTORE_DESTINATION_CONFLICT')
    with q.lock(parent), tempfile.TemporaryDirectory(prefix='.restore-', dir=parent) as name:
        Path(name).chmod(0o700)
        stage = q.private(Path(name))
        for rel in manifest['directories']:
            ensure_private_dirs(stage, stage / safe_directory(rel) / 'placeholder')
        for member, expected in manifest['members'].items():
            rel = safe_member(member)
            ensure_private_dirs(stage, stage / rel)
            q.require(expected == copy_evidence(data / rel, stage / rel), 'CHECKPOINT_MEMBER_CHANGED')
        verify_epoch(stage, manifest, tracked)
        for p in sorted((p for p in stage.rglob('*') if p.is_dir()), key=lambda p: -len(p.parts)):
            q.sync_dir(p)
        q.sync_dir(stage)
        q.require(not dest.exists() and not dest.is_symlink(), 'RESTORE_DESTINATION_CONFLICT')
        stage.rename(dest); q.sync_dir(parent)
        verify_epoch(dest, manifest, tracked)
    return {'schema': CHECKPOINT, 'status': 'RESTORED_HISTORICAL_EVIDENCE', 'sha256': checkpoint_pin,
            'same_execution_path': str(dest) == manifest['origin'] and str(q.OBSERVER) == manifest['observer'],
            'source_admitted': False}


def recovery_model(spec, spec_pin, plan, review_pin, plan_pin):
    pinned(spec, spec_pin)
    fields = {'schema', 'runner_sha256', 'review_sha256', 'plan_sha256', 'checkpoint_pins',
              'hostname_independent', 'scoped_extra_inputs', 'retry_partitions', 'reason', 'preflight_sha256'}
    q.require(isinstance(spec, dict) and set(spec) == fields and spec['schema'] == REVIEW and
              spec['runner_sha256'] == q.file_hash(RUNNER)[0] and spec['review_sha256'] == review_pin and
              spec['plan_sha256'] == plan_pin and type(spec['hostname_independent']) is bool and
              isinstance(spec['reason'], str) and 0 < len(spec['reason'].strip()) <= 4096 and
              isinstance(spec['preflight_sha256'], str) and q.HEX.fullmatch(spec['preflight_sha256']),
              'INVALID_RECOVERY_REVIEW')
    cps = spec['checkpoint_pins']; scopes = spec['scoped_extra_inputs']; retries = spec['retry_partitions']
    count = len(plan['groups'])
    q.require(isinstance(cps, list) and len(cps) <= 256 and len(set(cps)) == len(cps) and
              all(isinstance(p, str) and q.HEX.fullmatch(p) for p in cps), 'INVALID_CHECKPOINT_ROSTER')
    q.require(isinstance(scopes, dict) and set(scopes) <= set(plan['review']['extra_inputs']) and
              all(isinstance(ids, list) and ids and len(set(ids)) == len(ids) and
                  all(type(i) is int and 1 <= i <= count for i in ids) for ids in scopes.values()),
              'INVALID_PARTITION_DEPENDENCY_CLOSURE')
    q.require(isinstance(retries, list) and len(set(retries)) == len(retries) and
              all(type(i) is int and 1 <= i <= count for i in retries), 'INVALID_RETRY_PARTITION_ROSTER')


def fingerprint(plan, spec, index):
    """All interpreter, PATH, platform and unknown roots stay common.

    Only independently declared extra-input roots may have a narrower scope.
    No inference from filenames, skip counts or prior passing tests is allowed.
    """
    env = plan['environment']; scopes = spec['scoped_extra_inputs']
    rows = env['inputs']['roots']; common = set(env['probe']['paths']) | set(env['path']) | {env['python']}
    cfg = str(Path(env['probe']['prefix']) / 'pyvenv.cfg')
    common.add(cfg)
    q.require(not (set(scopes) & common), 'COMMON_INPUT_CANNOT_BE_PARTITION_SCOPED')
    q.require(set(scopes) <= {row[0] for row in rows}, 'UNKNOWN_SCOPED_INPUT')
    # A narrow declaration must not hide overlapping or aliased inventory
    # roots. Check lexical and captured resolved paths in each epoch.
    def roots(row):
        return {absolute(row[0])} | ({absolute(row[1])} if len(row) == 4 else set())
    for row in rows:
        if row[0] not in scopes:
            continue
        for other in rows:
            if row[0] == other[0]:
                continue
            if any(a.is_relative_to(b) or b.is_relative_to(a) for a in roots(row) for b in roots(other)):
                q.require(other[0] in scopes and set(scopes[row[0]]) == set(scopes[other[0]]),
                          'OVERLAPPING_PARTITION_INPUT_SCOPE')
    host = dict(env['host'])
    if spec['hostname_independent']:
        host.pop('node', None)
    retained = [row for row in rows if row[0] not in scopes or index in scopes[row[0]]]
    return pin({'environment': {k: v for k, v in env.items() if k not in ('host', 'inputs')},
                'host': host, 'roots': retained, 'group': plan['groups'][index - 1],
                'identity': {k: plan['review'][k] for k in IDENTITY}})


def reconcile(repo, root, store, review, review_pin, plan_pin, spec, spec_pin):
    """Reconcile exact current and reviewed historical epochs; never execute tests."""
    root = q.private(root); store = q.private(store)
    with q.lock(root):
        plan = q.load_plan(repo, root, review, review_pin, plan_pin)
        recovery_model(spec, spec_pin, plan, review_pin, plan_pin)
        existing = admission(store, plan_pin)
        q.require(existing is None or existing['review_sha256'] == spec_pin, 'RECOVERY_ADMISSION_CHANGED')
        tracked = q.source(repo, review, plan['environment']['env'])
        epochs = []
        seen_plans = set()
        for checkpoint_pin in spec['checkpoint_pins']:
            data, manifest = inspect_checkpoint(store, checkpoint_pin)
            old, rows = verify_epoch(data, manifest, tracked)
            q.require(manifest['plan_sha256'] != plan_pin and manifest['plan_sha256'] not in seen_plans and
                      all(old['review'][k] == review[k] for k in IDENTITY) and
                      old['review']['extra_inputs'] == review['extra_inputs'] and
                      old['nodes'] == plan['nodes'] and old['groups'] == plan['groups'],
                      'EPOCH_IDENTITY_OR_COLLECTION_DRIFT')
            q.require(manifest['predecessors'] == [cp for cp, _, _ in epochs] if manifest['recovery_review_sha256'] is not None
                      else not manifest['predecessors'], 'CHECKPOINT_LINEAGE_MISMATCH')
            seen_plans.add(manifest['plan_sha256']); epochs.append((checkpoint_pin, old, rows))
        current = [historical_attempts(root, root, q.OBSERVER, plan, plan_pin, i)
                   for i in range(1, len(plan['groups']) + 1)]
        decisions = []; totals = Counter(); covered = []
        for i, row in enumerate(current, 1):
            current_fp = fingerprint(plan, spec, i)
            result = {'partition': i, 'fingerprint': current_fp, 'state': 'MISSING',
                      'proof': None, 'history': []}
            for cp, old, rows in epochs:
                previous = rows[i - 1]
                result['history'].append({'checkpoint_sha256': cp, 'fingerprint': fingerprint(old, spec, i),
                                          'attempts': previous['history']})
                if not previous['history']:
                    continue
                if previous['success'] is not None and fingerprint(old, spec, i) == current_fp:
                    result.update(state='REUSED', proof={'checkpoint_sha256': cp, **previous['success']})
                elif previous['success'] is not None:
                    result.update(state='INVALIDATED', proof=None)
                else:
                    result.update(state='RETRY_REVIEW_REQUIRED' if i not in spec['retry_partitions'] else 'REVIEWED_RETRY', proof=None)
            result['history'].append({'checkpoint_sha256': None, 'fingerprint': current_fp, 'attempts': row['history']})
            if row['success'] is not None:
                result.update(state='CURRENT', proof=row['success'])
            elif row['history']:
                # A later failed or interrupted attempt cannot be hidden by a
                # prior pass. The v1 native retry review still applies.
                result.update(state='CURRENT_ATTEMPT_INCOMPLETE', proof=None)
            if result['proof'] is not None:
                totals.update(result['proof']['counts']); covered.extend(plan['groups'][i - 1]['nodes'])
            decisions.append(result)
        complete = (all(d['proof'] is not None for d in decisions) and Counter(covered) == Counter(plan['nodes']) and
                    sum(totals[k] for k in ('passed', 'skipped', 'xfailed')) == len(covered))
        return {'schema': SCHEMA, 'status': 'COMPLETE_LOCAL_EVIDENCE' if complete else 'INCOMPLETE',
                'review_sha256': spec_pin, 'plan_sha256': plan_pin, 'collected': len(plan['nodes']),
                'covered': len(covered), 'counts': dict(totals), 'partitions': decisions,
                'source_admitted': False, 'hosted_ci24_qualified': False, 'release_qualified': False}


def admission(store, plan_pin):
    q.require(isinstance(plan_pin, str) and q.HEX.fullmatch(plan_pin), 'INVALID_PLAN_PIN')
    lane = Path(store) / 'recovery-controller' / plan_pin
    if not lane.exists():
        q.require(not lane.is_symlink(), 'UNSAFE_RECOVERY_ADMISSION'); return None
    q.private(lane)
    row = q.load(lane / 'admission.json')
    q.require(set(row) == {'schema', 'plan_sha256', 'review', 'review_sha256', 'preflight_review_sha256'} and
              row['schema'] == REVIEW and row['plan_sha256'] == plan_pin and
              row['review']['plan_sha256'] == plan_pin and row['review']['preflight_sha256'] == row['preflight_review_sha256'],
              'INVALID_RECOVERY_ADMISSION')
    pinned(row['review'], row['review_sha256'])
    return row


def admit(store, plan_pin, spec, spec_pin, preflight_pin):
    lane = Path(store) / 'recovery-controller' / plan_pin
    row = {'schema': REVIEW, 'plan_sha256': plan_pin, 'review': spec, 'review_sha256': spec_pin,
           'preflight_review_sha256': preflight_pin}
    existing = admission(store, plan_pin)
    if existing is None:
        q.private(lane, create=True); q.publish(lane / 'admission.json', row); q.sync_dir(lane.parent)
    else:
        q.require(existing == row, 'RECOVERY_ADMISSION_CHANGED')


@contextmanager
def controller_lock(store):
    # Separate orchestration lock; q.run and checkpoint retain their own locks.
    lane = Path(store) / 'recovery-controller'
    try:
        q.private(lane, create=True)
    except FileExistsError:
        q.private(lane)
    with q.lock(lane):
        yield


def reviewed_worker_options(repo, root, review, review_pin, plan_pin, spec, spec_pin):
    if spec['schema'] != dependency.SCHEMA:
        return {}
    plan = q.load_plan(repo, root, review, review_pin, plan_pin)
    dependency.bind_collection(spec, plan)
    dependency.verify_worker_receipt(q.load(root / 'collection' / 'receipt.json'), spec, spec_pin, review,
                                     root / 'collection' / 'checkout')
    # The new review cannot silently adopt earlier evidence without its exact
    # worker probe. Recovery across preflight revisions needs independent review.
    for index in range(1, len(plan['groups']) + 1):
        for attempt in q.attempt_roster(root / f'partition-{index:03d}'):
            receipt = attempt / 'receipt.json'
            if receipt.is_file():
                dependency.verify_worker_receipt(q.load(receipt), spec, spec_pin, review, attempt / 'checkout')
    return {'worker_preflight': dependency.worker_check(spec, spec_pin)}


def run(repo, root, store, review, review_pin, plan_pin, spec, spec_pin, preflight_spec, preflight_pin,
        *, only=None, retry=False, retry_review=None):
    q.agent_only(); q.require(spec['preflight_sha256'] == preflight_pin, 'PREFLIGHT_REVIEW_PIN_MISMATCH')
    store = q.private(store)
    with controller_lock(store):
        pre = preflight(repo, review, preflight_spec, preflight_pin)
        worker_options = reviewed_worker_options(repo, root, review, review_pin, plan_pin, preflight_spec, preflight_pin)
        if worker_options:
            q.require(not spec['checkpoint_pins'], 'PREFLIGHT_REVIEWED_CHECKPOINT_ADMISSION_REQUIRED')
        state = reconcile(repo, root, store, review, review_pin, plan_pin, spec, spec_pin)
        q.require(only is None or type(only) is int and 1 <= only <= len(state['partitions']), 'UNKNOWN_PARTITION')
        q.require(retry_review is None or retry and only == retry_review.get('partition'), 'RETRY_REVIEW_SCOPE_REQUIRED')
        admit(store, plan_pin, spec, spec_pin, preflight_pin)
        checkpoints = [checkpoint(repo, root, store, review, review_pin, plan_pin)]
        for decision in state['partitions']:
            i = decision['partition']
            if decision['proof'] is not None or (only is not None and only != i):
                continue
            if decision['state'] == 'RETRY_REVIEW_REQUIRED' or (decision['state'] == 'CURRENT_ATTEMPT_INCOMPLETE' and not retry):
                continue
            try:
                q.run(repo, root, review, review_pin, plan_pin, retry=retry, only=i,
                      retry_review=retry_review if only == i else None, **worker_options)
            finally:
                # Persist each attempt, including a terminal refusal or
                # interruption. Never overwrite a predecessor checkpoint.
                checkpoints.append(checkpoint(repo, root, store, review, review_pin, plan_pin))
        result = reconcile(repo, root, store, review, review_pin, plan_pin, spec, spec_pin)
        if worker_options:
            reviewed_worker_options(repo, root, review, review_pin, plan_pin, preflight_spec, preflight_pin)
        return {**result, 'preflight': pre, 'checkpoints': checkpoints}


def verify(repo, root, store, review, review_pin, plan_pin, spec, spec_pin, preflight_spec, preflight_pin):
    q.require(spec['preflight_sha256'] == preflight_pin, 'PREFLIGHT_REVIEW_PIN_MISMATCH')
    pre = preflight(repo, review, preflight_spec, preflight_pin)
    worker_options = reviewed_worker_options(repo, root, review, review_pin, plan_pin, preflight_spec, preflight_pin)
    if worker_options:
        q.require(not spec['checkpoint_pins'], 'PREFLIGHT_REVIEWED_CHECKPOINT_ADMISSION_REQUIRED')
    admitted = admission(q.private(store), plan_pin)
    q.require(admitted is not None and admitted['review_sha256'] == spec_pin, 'RECOVERY_ADMISSION_REQUIRED')
    # Independent full collection (not execution) plus v1 evidence validation.
    # Its incomplete status is retained; only the independently reviewed union
    # can be complete. No native or shared qualifier result is rewritten.
    current = q.verify(repo, root, review, review_pin, plan_pin, **worker_options)
    result = reconcile(repo, root, store, review, review_pin, plan_pin, spec, spec_pin)
    return {**result, 'current_epoch': current, 'preflight': pre}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    for action in ('preflight', 'plan', 'checkpoint', 'restore', 'export', 'import', 'reconcile', 'run', 'verify'):
        p = sub.add_parser(action)
        p.add_argument('--repo', type=Path, required=True)
        p.add_argument('--review', type=Path, required=True); p.add_argument('--review-sha256', required=True)
        if action not in ('preflight', 'export', 'import'):
            p.add_argument('--output', type=Path, required=True)
        if action in ('checkpoint', 'restore', 'export', 'import', 'reconcile', 'run', 'verify'):
            p.add_argument('--store', type=Path, required=True)
        if action in ('checkpoint', 'reconcile', 'run', 'verify'):
            p.add_argument('--plan-sha256', required=True)
        if action in ('restore', 'export', 'import'):
            p.add_argument('--checkpoint-sha256', required=True)
        if action in ('export', 'import'):
            p.add_argument('--archive', type=Path, required=True)
        if action == 'import':
            p.add_argument('--archive-sha256', required=True)
        if action in ('reconcile', 'run', 'verify'):
            p.add_argument('--recovery-review', type=Path, required=True)
            p.add_argument('--recovery-review-sha256', required=True)
        if action in ('preflight', 'plan', 'run', 'verify'):
            p.add_argument('--preflight-review', type=Path, required=True)
            p.add_argument('--preflight-review-sha256', required=True)
        if action == 'run':
            p.add_argument('--partition', type=int); p.add_argument('--retry-failed', action='store_true')
            p.add_argument('--retry-review', type=Path); p.add_argument('--retry-review-sha256')
    args = parser.parse_args(argv)
    try:
        q.agent_only(); review = q.load(args.review, args.review_sha256); pinned(review, args.review_sha256)
        if args.action in ('preflight', 'plan', 'run', 'verify'):
            ps = q.load(args.preflight_review, args.preflight_review_sha256)
        if args.action == 'preflight':
            result = preflight(args.repo, review, ps, args.preflight_review_sha256)
        elif args.action == 'plan':
            pre = preflight(args.repo, review, ps, args.preflight_review_sha256)
            options = ({'worker_preflight': dependency.worker_check(ps, args.preflight_review_sha256)}
                       if ps['schema'] == dependency.SCHEMA else {})
            result = {**q.create_plan(args.repo, args.output, review, args.review_sha256, **options), 'preflight': pre}
            if ps['schema'] == dependency.SCHEMA:
                dependency.bind_collection(ps, q.load(args.output / 'plan.json', result['plan_sha256']))
        elif args.action == 'checkpoint':
            result = checkpoint(args.repo, args.output, args.store, review, args.review_sha256, args.plan_sha256)
        elif args.action == 'export':
            result = export_checkpoint(args.store, args.checkpoint_sha256, args.archive, args.repo, review)
        elif args.action == 'import':
            result = import_checkpoint(args.store, args.checkpoint_sha256, args.archive, args.archive_sha256, args.repo, review)
        elif args.action == 'restore':
            result = restore(args.store, args.checkpoint_sha256, args.output, args.repo, review)
        else:
            spec = q.load(args.recovery_review, args.recovery_review_sha256)
            common = (args.repo, args.output, args.store, review, args.review_sha256, args.plan_sha256,
                      spec, args.recovery_review_sha256)
            if args.action == 'reconcile':
                result = reconcile(*common)
            elif args.action == 'verify':
                result = verify(*common, ps, args.preflight_review_sha256)
            else:
                q.require(bool(args.retry_review) == bool(args.retry_review_sha256), 'RETRY_REVIEW_PIN_REQUIRED')
                rr = q.load(args.retry_review, args.retry_review_sha256) if args.retry_review else None
                if rr is not None:
                    pinned(rr, args.retry_review_sha256)
                result = run(*common, ps, args.preflight_review_sha256, only=args.partition,
                             retry=args.retry_failed, retry_review=rr)
        print(q.canonical(result).decode(), end='')
        return 2 if result.get('status') == 'INCOMPLETE' else 0
    except (q.Refusal, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, ET.ParseError, zipfile.BadZipFile) as exc:
        print(q.canonical({'schema': SCHEMA, 'status': 'REFUSED',
                           'reason': str(exc) if isinstance(exc, q.Refusal) else type(exc).__name__,
                           'source_admitted': False}).decode(), end='')
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
