"""QRE21: reviewed standalone JavaScript evidence, not source admission.

Only the pinned qualifier's exact unrecognized-standalone refusal is eligible.
The original non-JavaScript plan remains mandatory. Execution is isolated Linux
agent evidence; the shared qualification authority must admit this adapter.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import signal
import subprocess
import sys
import tempfile

from devtool import local_source_qualification as q
from devtool.partitioned_source_qualification import qualifier, QUALIFIER_SHA256

REVIEW = 'devtool.standalone-js-review.v1'
SCHEMA = 'devtool.standalone-js-evidence.v1'
REFUSAL = 'pinned root npm project or exact reviewed standalone ObtainX JS layout required'
JS = {'.js', '.mjs', '.cjs', '.jsx', '.ts', '.tsx', '.mts', '.cts'}
SUPPORTED = {'.js', '.mjs', '.cjs'}
MARKERS = {'package.json', 'package-lock.json', 'npm-shrinkwrap.json', '.npmrc',
           'yarn.lock', '.yarnrc', '.yarnrc.yml', 'pnpm-lock.yaml',
           'pnpm-workspace.yaml', 'bun.lock', 'bun.lockb', 'bunfig.toml',
           'deno.json', 'deno.jsonc', 'deno.lock', 'jsconfig.json', 'tsconfig.json',
           'lerna.json', 'rush.json', 'nx.json', 'turbo.json', 'node_modules',
           'import_map.json', '.pnp.cjs', '.pnp.js', 'eslint.config.js',
           'eslint.config.mjs', 'eslint.config.cjs', 'eslint.config.ts',
           '.node-version', '.nvmrc', '.npmignore', '.eslintignore', 'bower.json',
           'webpack.config', 'gulpfile.js', 'gruntfile.js'}
MARKER_PREFIX = ('tsconfig.', 'jsconfig.', 'vite.config.', 'webpack.config.',
                 'rollup.config.', 'babel.config.', '.babelrc', '.eslintrc',
                 'esbuild.config.', 'eslint.config.')
RUNNER = Path(__file__).resolve()
DOTCLI_BROWSER = RUNNER.with_name('dotcli_standalone_browser.py')
DOTCLI_NODE = RUNNER.parent / 'resources/qualification/dotcli_stream.test.mjs'
DOTCLI_SCRIPT = 'dotcli/web/static/app.js'
DOTCLI_REPOSITORY = 'Mikeyphw/dotcli'
DOTCLI_REQUIRED = {
    DOTCLI_SCRIPT, 'dotcli/web/templates/base.html',
    'dotcli/web/templates/operations_job_detail.html',
    'tests/test_ov23_24_web_state_streaming.py', 'tests/test_web_stream_and_filters.py',
}
BROWSER_CASES = ['snapshot', 'line', 'done', 'error', 'reconnect', 'end', 'absent-stream']


def safe_path(value):
    q.require(isinstance(value, str) and 0 < len(value) < 1024 and
              re.fullmatch(r'[A-Za-z0-9_.@+/-]+', value) and
              not value.startswith(('/', '-')) and
              all(p not in ('', '.', '..') and not p.startswith('-')
                  for p in value.split('/')), 'UNSAFE_REVIEW_PATH')
    return value


def layout(paths):
    scripts, markers = [], []
    for p in sorted(paths):
        name = PurePosixPath(p).name.lower()
        if PurePosixPath(p).suffix.lower() in JS:
            scripts.append(safe_path(p))
        if any(x.lower() == 'node_modules' for x in PurePosixPath(p).parts) or \
                name in MARKERS or name.startswith(MARKER_PREFIX):
            markers.append(safe_path(p))
    return {'scripts': scripts, 'markers': markers}


def hash_map(value):
    q.require(isinstance(value, dict) and value and all(
        safe_path(k) and isinstance(v, str) and q.HEX.fullmatch(v)
        for k, v in value.items()), 'INVALID_REVIEW_INPUTS')
    return value


def discovered_tests(scripts):
    return sorted(p for p in scripts if
                  re.search(r'(?:^|[._/-])test\.(?:[cm]?js)$', p) or
                  re.search(r'(?:^|/)test[-_][^/]+\.(?:[cm]?js)$', p))


def review_model(row):
    fields = {'schema', 'repository', 'base_commit', 'base_tree', 'post_commit',
              'post_tree', 'qualifier_sha256', 'adapter_sha256', 'base_layout',
              'post_layout', 'inputs', 'tests', 'mode', 'globals', 'expected_tests',
              'browser_harness_sha256', 'node_harness_sha256', 'python', 'path', 'extra_inputs',
              'environment_sha256', 'timeout'}
    q.require(isinstance(row, dict) and set(row) == fields and row['schema'] == REVIEW and
              isinstance(row['repository'], str) and q.REPO.fullmatch(row['repository']) and
              all(isinstance(row[k], str) and q.COMMIT.fullmatch(row[k]) for k in
                  ('base_commit', 'base_tree', 'post_commit', 'post_tree')) and
              row['qualifier_sha256'] == QUALIFIER_SHA256 and
              row['adapter_sha256'] == q.file_hash(RUNNER)[0] and
              isinstance(row['environment_sha256'], str) and q.HEX.fullmatch(row['environment_sha256']) and
              type(row['timeout']) is int and 1 <= row['timeout'] <= 1800,
              'INVALID_STANDALONE_REVIEW')
    for name in ('base_layout', 'post_layout'):
        item = row[name]
        q.require(isinstance(item, dict) and set(item) == {'scripts', 'markers'} and
                  all(isinstance(item[k], list) and item[k] == sorted(set(item[k])) and
                      all(safe_path(p) for p in item[k]) for k in item), 'INVALID_LAYOUT_REVIEW')
    q.require(not row['base_layout']['markers'] and not row['post_layout']['markers'],
              'PACKAGE_OR_BUILD_LAYOUT_REQUIRES_OWN_ADAPTER')
    all_scripts = set(row['base_layout']['scripts']) | set(row['post_layout']['scripts'])
    q.require(row['post_layout']['scripts'] and all(PurePosixPath(p).suffix.lower() in SUPPORTED
              for p in all_scripts), 'UNSUPPORTED_JS_OR_TS_LAYOUT')
    inputs = hash_map(row['inputs'])
    q.require(set(row['post_layout']['scripts']) <= set(inputs), 'UNPINNED_SCRIPT')
    globals_ = row['globals']
    q.require(isinstance(globals_, list) and len(globals_) <= 128 and
              globals_ == sorted(set(globals_)) and all(isinstance(x, str) and
              re.fullmatch(r'[A-Za-z_$][A-Za-z0-9_$]*', x) for x in globals_),
              'INVALID_GLOBALS')
    tests = row['tests']
    q.require(isinstance(tests, list) and tests == sorted(set(tests)) and
              all(safe_path(p) and p in row['post_layout']['scripts'] for p in tests) and
              type(row['expected_tests']) is int and 0 < row['expected_tests'] <= 100000,
              'INVALID_BEHAVIOR_ROSTER')
    if row['mode'] == 'node-test':
        q.require(tests and set(tests) < set(row['post_layout']['scripts']) and
                  tests == discovered_tests(row['post_layout']['scripts']) and
                  row['browser_harness_sha256'] is None and row['node_harness_sha256'] is None,
                  'REAL_NODE_TEST_ROSTER_REQUIRED')
    elif row['mode'] == 'dotcli-browser':
        q.require(row['repository'] == DOTCLI_REPOSITORY and not tests and
                  row['base_layout']['scripts'] == row['post_layout']['scripts'] == [DOTCLI_SCRIPT] and
                  DOTCLI_REQUIRED <= set(inputs) and globals_ == ['EventSource', 'document'] and
                  row['expected_tests'] == len(BROWSER_CASES) and
                  row['browser_harness_sha256'] == q.file_hash(DOTCLI_BROWSER)[0] and
                  row['node_harness_sha256'] == q.file_hash(DOTCLI_NODE)[0],
                  'DOTCLI_BROWSER_LAYOUT_REVIEW_REQUIRED')
    else:
        raise q.Refusal('UNREVIEWED_EXECUTION_MODEL')
    return row


def source(root, row, env, *, worker=False):
    tracked = q.source(root, row, env, worker=worker)
    root = Path(root).resolve(strict=True)
    canonical = f'https://github.com/{row["repository"]}.git'
    q.require(q.git(root, env, 'remote', 'get-url', '--all', 'origin') == canonical and
              q.git(root, env, 'remote', 'get-url', '--push', '--all', 'origin') == canonical,
              'CANONICAL_ORIGIN_REQUIRED')
    base = set(q.git(root, env, 'ls-tree', '-r', '--name-only', '-z',
                     row['base_commit']).rstrip('\0').split('\0'))
    q.require(layout(base) == row['base_layout'] and layout(tracked) == row['post_layout'],
              'JS_OR_BUILD_MARKER_INVENTORY_DRIFT')
    # The exact tree is pinned; additionally require the full document input
    # roster in the independent review. Node-only mode cannot silently drop
    # browser entrypoints or embedded executable script blocks.
    documents = {p for p in tracked if PurePosixPath(p).suffix.lower() in ('.html', '.htm', '.xhtml')}
    q.require(documents <= set(row['inputs']), 'UNREVIEWED_HTML_INPUT')
    if row['mode'] == 'node-test':
        q.require(not any(re.search(rb'<script\b', (root / p).read_bytes(), re.I) for p in documents),
                  'BROWSER_LAYOUT_REQUIRES_OWN_ADAPTER')
    for path, pin in row['inputs'].items():
        p = root / path
        q.require(path in tracked and p.is_file() and p.resolve().is_relative_to(root) and
                  not any(a.is_symlink() for a in (p, *p.parents) if a.is_relative_to(root)) and
                  q.file_hash(p)[0] == pin, 'REVIEWED_SOURCE_OR_HARNESS_DRIFT')
    return tracked


def js_steps(row):
    steps = [{'id': 'node-version', 'argv': ['node', '--version']},
             {'id': 'javascript-eslint-version', 'argv': ['eslint', '--version']}]
    scripts = row['post_layout']['scripts']
    for i, p in enumerate(scripts):
        steps.append({'id': f'javascript-syntax-{i}', 'argv': ['node', '--check', p]})
    # Disable config lookup, ignore rules and inline rule changes. Review only
    # exact globals; no unreviewed parser/plugin or npm installation is used.
    lint = ['eslint', '--no-config-lookup', '--no-ignore', '--no-inline-config',
            '--rule', 'no-undef:error', '--rule', 'no-unused-vars:error', '--max-warnings=0',
            '--format', 'json']
    if row['globals']:
        lint += ['--global', ','.join(row['globals'])]
    steps.append({'id': 'javascript-lint', 'argv': [*lint, '--', *scripts]})
    behavior = (['node', '--test', '--test-reporter=tap', *row['tests']]
                if row['mode'] == 'node-test' else
                [row['python'], '-I', '-B', str(DOTCLI_BROWSER)])
    if row['mode'] == 'dotcli-browser':
        steps.append({'id': 'javascript-node-behavior', 'argv': ['node', '--test', '--test-reporter=tap', str(DOTCLI_NODE)]})
    steps.append({'id': 'javascript-tests', 'argv': behavior})
    return steps


def plan(root, row, qualifier_path):
    """Return the complete candidate plan, never override an admitted route."""
    review_model(row)
    root = Path(root).resolve(strict=True)
    env = q.base_env(row['path'])
    source(root, row, env, worker=True)
    original = qualifier(qualifier_path)
    original.require_source_profile_available(row['repository'])
    pre, post, tracked, changed = original.inventory(root, row['base_commit'], row['post_commit'])
    original.require_source_profile_available(row['repository'], post)
    profiles = original.detect(root, tracked, changed, row['repository'])
    q.require(pre == row['base_tree'] and post == row['post_tree'] and
              'javascript' in profiles and 'typescript' not in profiles,
              'EXACT_STANDALONE_JS_PROFILE_REQUIRED')
    try:
        original.plan(root, tracked, changed, profiles, row['repository'])
    except ValueError as exc:
        q.require(str(exc) == REFUSAL, 'EXISTING_QUALIFIER_REFUSAL_PRESERVED')
    else:
        raise q.Refusal('EXISTING_QUALIFIER_ROUTE_PRESERVED')
    # The original planner remains authoritative for all other languages. A
    # special combined-language plan that refuses the split is not overridden.
    rest = [p for p in profiles if p != 'javascript']
    non_js = original.plan(root, tracked, changed, rest, row['repository'])
    steps = js_steps(row)
    q.require(not ({s['id'] for s in non_js} & {s['id'] for s in steps}) and
              len({s['id'] for s in non_js}) == len(non_js), 'PLAN_GATE_COLLISION')
    return {'schema': SCHEMA, 'repository': row['repository'], 'base_commit': row['base_commit'],
            'base_tree': pre, 'post_commit': row['post_commit'], 'post_tree': post,
            'changed_paths': changed, 'profiles': profiles,
            'original_refusal': REFUSAL, 'javascript_steps': steps,
            'retained_non_javascript_steps': non_js, 'source_admitted': False}


def environment(row):
    # Bind the reviewed tool roots, actual commands, Python runtime and package
    # inventory. Review must include native dependency roots outside PATH.
    q.agent_only()
    paths = q.path_list(row['path'])
    extra = row['extra_inputs']
    q.require(isinstance(extra, list) and (not extra or q.path_list(extra)), 'INVALID_EXTRA_INPUTS')
    env = q.base_env(paths)
    python = row['python']
    q.require(isinstance(python, str) and Path(python).is_absolute(), 'EXACT_PYTHON_REQUIRED')
    tools = {}
    for name in ('git', 'node', 'eslint'):
        path = shutil.which(name, path=env['PATH'])
        q.require(path is not None, 'REQUIRED_TOOL_UNAVAILABLE:' + name)
        tools[name] = [path, str(Path(path).resolve(strict=True)), q.file_hash(path)[0]]
    # A wrapper hash alone is insufficient: both Node and ESLint must live
    # under explicitly reviewed complete tool roots. The reviewer additionally
    # declares interpreter, shared-library and native runtime dependencies.
    roots = [Path(p).resolve(strict=True) for p in extra]
    q.require(all(any(Path(tools[name][1]).is_relative_to(p) for p in roots)
                  for name in ('node', 'eslint')), 'COMPLETE_JS_TOOL_ROOTS_REQUIRED')
    if row.get('mode') == 'dotcli-browser':
        browser_paths = [Path('/usr/bin/chromium').resolve(strict=True),
                         Path('/usr/lib/chromium/chromium').resolve(strict=True)]
        q.require(all(any(p.is_relative_to(r) for r in roots) for p in browser_paths),
                  'COMPLETE_BROWSER_TOOL_ROOTS_REQUIRED')
    probe = q.parse(subprocess.check_output([python, '-I', '-B', '-c',
        'import json,sys,sysconfig;print(json.dumps(dict(executable=sys.executable,version=sys.version,paths=sys.path,prefix=sys.prefix,abi=sysconfig.get_config_var("SOABI"))))'],
        env=env, cwd='/', timeout=30))
    q.require(probe['executable'] == python and all(Path(p).is_absolute() for p in probe['paths']),
              'PYTHON_ENVIRONMENT_DRIFT')
    return {'tools': tools, 'python': probe, 'env': env,
            'inputs': q.manifest([*paths, *extra, *probe['paths'], python])}


def semantic(row, step, raw, rc, worker=None):
    if rc != 0:
        return False
    text = raw.decode('utf-8', errors='replace')
    if step == 'node-version':
        return bool(re.fullmatch(r'v(?:2[2-9]|[3-9][0-9])\.\d+\.\d+\s*', text))
    if step == 'javascript-eslint-version':
        return bool(re.fullmatch(r'v(?:9|[1-9][0-9]+)\.\d+\.\d+\s*', text))
    if step == 'javascript-lint':
        # ESLint may report success after ignoring a file. Require exactly the
        # reviewed file roster and zero errors, warnings or suppressed issues.
        try:
            results = q.parse(raw)
            paths = [Path(x['filePath']).relative_to(worker).as_posix() for x in results]
            return (sorted(paths) == row['post_layout']['scripts'] and
                    all(not x['messages'] and not x.get('suppressedMessages') and
                        all(x[k] == 0 for k in ('errorCount', 'warningCount', 'fatalErrorCount'))
                        for x in results))
        except (ValueError, TypeError, KeyError):
            return False
    if step not in ('javascript-tests', 'javascript-node-behavior'):
        return True
    if row['mode'] == 'dotcli-browser' and step == 'javascript-tests':
        markers = [line for line in text.splitlines() if line.startswith('QRE21_BROWSER_PASS ')]
        return markers == ['QRE21_BROWSER_PASS ' + c for c in BROWSER_CASES]
    # Node's real TAP runner summary must contain one exact, nonempty successful
    # result with no skipped, TODO, cancelled or failed tests.
    counts = {}
    for line in text.splitlines():
        match = re.fullmatch(r'# (tests|pass|fail|cancelled|skipped|todo) ([0-9]+)', line)
        if match:
            key = match[1]
            if key in counts:
                return False
            counts[key] = int(match[2])
    return counts == {'tests': row['expected_tests'], 'pass': row['expected_tests'],
                      'fail': 0, 'cancelled': 0, 'skipped': 0, 'todo': 0}


def observe(root, out, row, review_pin, qualifier_path):
    q.agent_only()
    reviewed = plan(root, row, qualifier_path)
    q.require(q.digest(q.canonical(row)) == review_pin, 'REVIEW_BYTES_CHANGED')
    env_id = environment(row)
    q.require(q.digest(q.canonical(env_id)) == row['environment_sha256'], 'ENVIRONMENT_DRIFT')
    root, out = Path(root).resolve(strict=True), Path(out).absolute()
    q.require(not out.is_relative_to(root), 'EVIDENCE_INSIDE_SOURCE')
    q.private(out, create=True)
    q.publish(out / 'plan.json', reviewed)
    q.publish(out / 'environment.json', env_id)
    records = []
    with tempfile.TemporaryDirectory(prefix='worker-', dir=out) as tmp:
        private = Path(tmp)
        env = q.isolated_env(row['path'], private)
        checkout = private / 'source'
        # Node resolves bare imports through ancestor node_modules directories.
        # Refuse inherited package installations even in an otherwise clean
        # private Git checkout. The reviewed route never installs dependencies.
        q.require(not any((p / 'node_modules').exists() or (p / 'node_modules').is_symlink()
                          for p in checkout.parents), 'AMBIENT_NODE_MODULES_REFUSED')
        q.checkout(root, checkout, row, env)
        source(checkout, row, env, worker=True)
        for step in reviewed['javascript_steps']:
            argv = step['argv']; log = out / (step['id'] + '.log')
            binary = shutil.which(argv[0], path=env['PATH'])
            q.require(binary is not None, 'REQUIRED_TOOL_UNAVAILABLE')
            with log.open('xb') as f:
                proc = subprocess.Popen(argv, cwd=checkout, env=env, stdin=subprocess.DEVNULL,
                                        stdout=f, stderr=subprocess.STDOUT, start_new_session=True,
                                        umask=0o022)
                try:
                    rc = proc.wait(timeout=row['timeout'])
                except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    proc.wait()
                    rc = 124 if isinstance(exc, subprocess.TimeoutExpired) else 130
                f.flush(); os.fsync(f.fileno())
            raw = q.read(log)
            records.append({'id': step['id'], 'argv': argv, 'exit_code': rc,
                            'executable': str(Path(binary).resolve(strict=True)),
                            'executable_sha256': q.file_hash(binary)[0],
                            'log_sha256': q.digest(raw), 'log': log.name,
                            'worker': str(checkout),
                            'status': 'PASS' if semantic(row, step['id'], raw, rc, checkout) else 'FAIL'})
            q.publish(out / (step['id'] + '.json'), records[-1])
            source(checkout, row, env, worker=True)
            if rc in (124, 130):
                break
    q.require(environment(row) == env_id and plan(root, row, qualifier_path) == reviewed,
              'SOURCE_OR_ENVIRONMENT_DRIFT')
    result = {'schema': SCHEMA, 'review_sha256': review_pin,
              'plan_sha256': q.digest(q.canonical(reviewed)), 'steps': records,
              'status': 'COMPLETE_JS_EVIDENCE' if len(records) == len(reviewed['javascript_steps']) and all(r['status'] == 'PASS' for r in records) else 'FAIL',
              'source_admitted': False, 'hosted_ci24_qualified': False, 'release_qualified': False}
    q.publish(out / 'receipt.json', result)
    return result


def verify(root, out, row, review_pin, qualifier_path):
    q.agent_only()
    reviewed = plan(root, row, qualifier_path)
    q.require(q.digest(q.canonical(row)) == review_pin, 'REVIEW_BYTES_CHANGED')
    env = environment(row)
    out = q.private(Path(out))
    q.require(q.load(out / 'plan.json') == reviewed and q.load(out / 'environment.json') == env and
              q.digest(q.canonical(env)) == row['environment_sha256'], 'PLAN_OR_ENVIRONMENT_CHANGED')
    rec = q.load(out / 'receipt.json')
    q.require(rec['schema'] == SCHEMA and rec['review_sha256'] == review_pin and
              rec['plan_sha256'] == q.digest(q.canonical(reviewed)) and
              rec['source_admitted'] is rec['hosted_ci24_qualified'] is rec['release_qualified'] is False and
              len(rec['steps']) == len(reviewed['javascript_steps']), 'RECEIPT_BINDING_CHANGED')
    for result, step in zip(rec['steps'], reviewed['javascript_steps']):
        name = step['id']
        binary = shutil.which(step['argv'][0], path=env['env']['PATH'])
        q.require(binary is not None and result['id'] == name and result['argv'] == step['argv'] and
                  type(result['exit_code']) is int and result['executable'] == str(Path(binary).resolve()) and
                  result['executable_sha256'] == q.file_hash(binary)[0] and
                  result['log'] == name + '.log' and q.load(out / (name + '.json')) == result,
                  'STEP_BINDING_CHANGED')
        raw = q.read(out / result['log'])
        q.require(q.digest(raw) == result['log_sha256'] and result['status'] == 'PASS' and
                  isinstance(result['worker'], str) and Path(result['worker']).is_absolute() and
                  semantic(row, name, raw, result['exit_code'], result['worker']), 'REQUIRED_JS_GATE_FAILED')
    q.require(rec['status'] == 'COMPLETE_JS_EVIDENCE', 'JS_EVIDENCE_INCOMPLETE')
    return rec


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('plan', 'observe', 'verify'))
    for name in ('repo', 'review', 'qualifier'):
        parser.add_argument('--' + name, required=True, type=Path)
    parser.add_argument('--review-sha256', required=True)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args(argv)
    try:
        row = q.load(args.review, args.review_sha256)
        if args.action == 'plan':
            result = plan(args.repo, row, args.qualifier)
        else:
            q.require(args.output is not None, 'EVIDENCE_OUTPUT_REQUIRED')
            result = (observe if args.action == 'observe' else verify)(
                args.repo, args.output, row, args.review_sha256, args.qualifier)
        print(q.canonical(result).decode(), end='')
        return 1 if result.get('status') == 'FAIL' else 0
    except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        reason = str(exc) if isinstance(exc, q.Refusal) else type(exc).__name__
        print(q.canonical({'schema': SCHEMA, 'status': 'REFUSED', 'reason': reason,
                           'source_admitted': False}).decode(), end='')
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
