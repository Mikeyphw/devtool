"""QRE40 reviewed dependency roster and read-only, actual-child preflight.

No provisioning, admission, test skipping or mutation of reviewed environments.
The campaign controller pins this roster as part of its v2 preflight review.
"""
from __future__ import annotations

from pathlib import Path, PurePosixPath
import os
import re
import shutil
import subprocess

from . import local_source_qualification as q

SCHEMA = 'devtool.local-source-dependency-preflight.v2'
TOOL_ARGV = {'git': ('--version',), 'go': ('version',), 'node': ('--version',),
             'npm': ('--version',), 'ruff': ('--version',), 'bash': ('--version',),
             'zsh': ('--version',), 'tmux': ('-V',), 'make': ('--version',),
             'tar': ('--version',), 'jq': ('--version',)}
MODULE_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*\Z')
DIST_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z')
MAX_ROSTER = 4096


def requirements(roster):
    """Validate reviewed tracked-path roster and derive local requirements only."""
    q.require(isinstance(roster, list) and 0 < len(roster) <= MAX_ROSTER, 'PREFLIGHT_ROSTER_INVALID')
    paths = set()
    local = set()
    tests = set()
    hosted = set()
    for row in roster:
        q.require(type(row) is dict and set(row) == {'path', 'placement', 'requires'},
                  'PREFLIGHT_ROSTER_INVALID')
        path = row['path']; place = row['placement']; deps = row['requires']
        q.require(isinstance(path, str) and 0 < len(path) <= 4096 and not path.startswith('-') and
                  not any(c in path for c in '\0\n\r\\') and not PurePosixPath(path).is_absolute() and
                  all(p not in ('', '.', '..') for p in path.split('/')) and path not in paths and
                  place in ('test', 'gate', 'hosted') and isinstance(deps, list) and len(deps) <= 128,
                  'PREFLIGHT_ROSTER_INVALID')
        paths.add(path)
        if place == 'test':
            q.require(path.endswith('.py'), 'PREFLIGHT_TEST_PATH_INVALID'); tests.add(path)
        if place == 'hosted':
            hosted.add(path)
        seen = set()
        for dep in deps:
            q.require(type(dep) is dict and set(dep) == {'kind', 'name'} and
                      isinstance(dep['kind'], str) and isinstance(dep['name'], str), 'PREFLIGHT_DEPENDENCY_INVALID')
            kind, name = dep['kind'], dep['name']
            valid = ((kind in ('module', 'module-cli') and MODULE_NAME.fullmatch(name)) or
                     (kind == 'tool' and (name in TOOL_ARGV or place == 'hosted' and DIST_NAME.fullmatch(name))) or
                     (kind == 'git-object' and q.COMMIT.fullmatch(name)) or
                     (kind == 'editable' and DIST_NAME.fullmatch(name)) or
                     (kind == 'crypto' and name == 'ed25519'))
            q.require(valid and (kind, name) not in seen, 'PREFLIGHT_DEPENDENCY_INVALID')
            seen.add((kind, name))
            if place != 'hosted':
                local.add((kind, name))
    q.require(tests, 'PREFLIGHT_TEST_ROSTER_EMPTY')
    q.require(len(local) <= 256, 'PREFLIGHT_DEPENDENCY_ROSTER_LIMIT')
    return {'paths': paths, 'tests': tests, 'hosted': hosted, 'local': local}


def normalize(spec):
    derived = requirements(spec['roster'])
    local = derived['local']
    cli = {'pytest'} | {n for k, n in local if k == 'module-cli'}
    modules = cli | {n for k, n in local if k == 'module'}
    tools = {'git'} | {n for k, n in local if k == 'tool'}
    return {**spec, 'modules': sorted(modules), 'module_cli': sorted(cli), 'tools': sorted(tools)}


def bind_roster(spec, tracked):
    derived = requirements(spec['roster'])
    q.require(derived['paths'] <= set(tracked), 'PREFLIGHT_ROSTER_UNTRACKED')
    # Reject missing conventional pytest modules before starting collection.
    # The actual collector is independently checked before execution, including
    # project-specific names and collection hooks outside this convention.
    conventional = {p for p in tracked if p.startswith('tests/') and p.endswith('.py') and
                    (PurePosixPath(p).name.startswith('test_') or p.endswith('_test.py'))}
    q.require(conventional <= derived['tests'], 'PREFLIGHT_TEST_ROSTER_INCOMPLETE')
    return derived


def bind_collection(spec, plan):
    expected = requirements(spec['roster'])['tests']
    actual = {q.node_path(n) for n in plan['nodes']}
    q.require(actual == expected, 'PREFLIGHT_COLLECTED_ROSTER_MISMATCH')


# No environment values, paths, exception prose or subprocess output enter a
# refusal. The reviewed dependency identifier is validated before use.
PROBE = '''import importlib, importlib.metadata, json, pathlib, sys
from urllib.parse import urlsplit, unquote
kind, name, root = sys.argv[1:]
try:
    if kind == 'module':
        importlib.import_module(name)
    elif kind == 'crypto':
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        key = Ed25519PrivateKey.generate()
        key.public_key().verify(key.sign(b'qre40'), b'qre40')
    elif kind == 'editable':
        data = json.loads(importlib.metadata.distribution(name).read_text('direct_url.json'))
        url = urlsplit(data['url'])
        if not (url.scheme == 'file' and not url.netloc and not url.query and not url.fragment
                and data.get('dir_info', {}).get('editable') is True
                and pathlib.Path(unquote(url.path)).resolve(strict=True) == pathlib.Path(root)):
            raise ValueError()
        module = importlib.import_module(name.replace('-', '_'))
        if not pathlib.Path(module.__file__).resolve(strict=True).is_relative_to(pathlib.Path(root)):
            raise ValueError()
    else:
        raise ValueError()
except Exception:
    raise SystemExit(2)
'''


def child_checks(repo, review, spec, env, *, path_sensitive_only=False):
    """Probe every reviewed interpreter alias, actual module/CLI and local tool.

    Called only after the controller verifies the immutable environment pin.
    The caller must also revalidate the pin after these read-only probes.
    """
    root = Path(repo).resolve(strict=True)
    result = []
    derived = requirements(spec['roster'])
    exe = {'reviewed': review['python']}
    for alias in spec['python_aliases']:
        path = shutil.which(alias, path=env['PATH'])
        q.require(path is not None, 'PREFLIGHT_SUBPROCESS_INTERPRETER_MISSING')
        exe[alias] = path
    def invoke(argv, code):
        try:
            done = subprocess.run(argv, cwd=root, env=env, capture_output=True,
                                  timeout=30, check=False, umask=0o022)
        except (OSError, subprocess.SubprocessError):
            raise q.Refusal(code) from None
        q.require(done.returncode == 0, code)
        return q.digest(done.stdout + done.stderr)
    for kind, name in sorted(derived['local']):
        if path_sensitive_only and kind not in ('editable', 'git-object'):
            continue
        if kind == 'tool':
            path = shutil.which(name, path=env['PATH'])
            q.require(path is not None and os.access(path, os.X_OK), 'PREFLIGHT_DEPENDENCY_TOOL_MISSING:' + name)
            version = invoke([path, *TOOL_ARGV[name]], 'PREFLIGHT_DEPENDENCY_TOOL_INCOMPATIBLE:' + name)
            result.append({'kind': kind, 'name': name, 'sha256': q.file_hash(Path(path))[0],
                           'probe_sha256': version})
        elif kind == 'git-object':
            # No replace refs, lazy fetch or implicit remote access.
            git_env = {**env, 'GIT_NO_REPLACE_OBJECTS': '1', 'GIT_NO_LAZY_FETCH': '1'}
            try:
                kind_observed = q.git(root, git_env, 'cat-file', '-t', name)
                q.require(kind_observed in ('commit', 'tree', 'blob', 'tag'), 'PREFLIGHT_HISTORY_OBJECT_MISSING')
                if kind_observed == 'commit':
                    q.git(root, git_env, 'cat-file', '-e', name + '^{tree}')
            except (OSError, subprocess.SubprocessError):
                raise q.Refusal('PREFLIGHT_HISTORY_OBJECT_MISSING') from None
            result.append({'kind': kind, 'name': name, 'object_type': kind_observed})
        else:
            observed = {}
            for alias, path in exe.items():
                # Real child invocations; include isolated top-level mode.
                for mode in ('normal', 'isolated') if alias == 'reviewed' else ('normal',):
                    flags = ['-I'] if mode == 'isolated' else []
                    if kind == 'module-cli':
                        argv = [path, *flags, '-B', '-m', name, '--version']
                    else:
                        argv = [path, *flags, '-B', '-c', PROBE, kind, name, str(root)]
                    observed[alias + ':' + mode] = invoke(argv, 'PREFLIGHT_DEPENDENCY_' +
                                                         kind.upper().replace('-', '_') + '_FAILED:' + name)
            if kind == 'module-cli':
                q.require(len(set(observed.values())) == 1, 'PREFLIGHT_MODULE_CLI_DRIFT:' + name)
            result.append({'kind': kind, 'name': name, 'probes': observed})
    return {'schema': SCHEMA, 'status': 'PREFLIGHT_PASS', 'local': result,
            'hosted_paths': sorted(derived['hosted']), 'source_admitted': False}


def worker_check(spec, spec_pin):
    """Bind path-sensitive probes to each actual disposable worker, before pytest.

    A controller-bound editable install is never silently treated as a worker
    install. A missing binding requires separately reviewed provisioning.
    """
    def check(repo, review, env):
        observed = child_checks(repo, review, spec, env, path_sensitive_only=True)
        return {**observed, 'review_sha256': spec_pin, 'post_commit': review['post_commit'],
                'post_tree': review['post_tree'], 'environment_sha256': review['environment_sha256'],
                'worker_path_sha256': q.digest(str(Path(repo).resolve()).encode())}
    return check


def verify_worker_receipt(receipt, spec, spec_pin, review, worker, *, historical=False):
    proof = receipt.get('dependency_preflight')
    q.require(type(proof) is dict and proof.get('schema') == SCHEMA and
              proof.get('status') == 'PREFLIGHT_PASS' and proof.get('source_admitted') is False and
              proof.get('review_sha256') == spec_pin and proof.get('post_commit') == review['post_commit'] and
              proof.get('post_tree') == review['post_tree'] and
              proof.get('environment_sha256') == review['environment_sha256'] and
              proof.get('worker_path_sha256') == q.digest(str(Path(worker) if historical else Path(worker).resolve()).encode()),
              'PREFLIGHT_WORKER_RECEIPT_MISSING_OR_CHANGED')
    required = {(k, n) for k, n in requirements(spec['roster'])['local'] if k in ('editable', 'git-object')}
    rows = proof.get('local')
    q.require(type(rows) is list and all(type(x) is dict and type(x.get('kind')) is str and
              type(x.get('name')) is str for x in rows) and
              len(rows) == len(required) and {(x.get('kind'), x.get('name')) for x in rows} == required,
              'PREFLIGHT_WORKER_RECEIPT_ROSTER_MISMATCH')
    for item in rows:
        if item['kind'] == 'git-object':
            q.require(set(item) == {'kind', 'name', 'object_type'} and
                      item['object_type'] in ('commit', 'tree', 'blob', 'tag'),
                      'PREFLIGHT_WORKER_RECEIPT_ROSTER_MISMATCH')
        else:
            keys = {'reviewed:normal', 'reviewed:isolated'} | {a + ':normal' for a in spec['python_aliases']}
            probes = item.get('probes')
            q.require(set(item) == {'kind', 'name', 'probes'} and type(probes) is dict and set(probes) == keys
                      and all(type(x) is str and q.HEX.fullmatch(x) for x in probes.values()),
                      'PREFLIGHT_WORKER_RECEIPT_ROSTER_MISMATCH')
    q.require(proof.get('hosted_paths') == sorted(requirements(spec['roster'])['hosted']),
              'PREFLIGHT_WORKER_RECEIPT_ROSTER_MISMATCH')
