"""QRE21 real Git, Node and ESLint compatibility controls."""
from __future__ import annotations

import copy
import os
from pathlib import Path
import subprocess
import sys

import pytest

from devtool import standalone_js_qualification as s
from devtool import local_source_qualification as q


def git(root, *args):
    return subprocess.check_output(['git', '-C', str(root), *args], text=True).strip()


def write(root, path, raw):
    file = root / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(raw)


def make_repo(tmp_path, *, name='fixture/standalone', base_extra=None, post_extra=None):
    root = tmp_path / 'source'
    root.mkdir()
    git(root, 'init', '-q')
    git(root, 'config', 'user.name', 'QRE21 fixture')
    git(root, 'config', 'user.email', 'fixture@example.invalid')
    git(root, 'remote', 'add', 'origin', f'https://github.com/{name}.git')
    write(root, 'math.mjs', 'export function sum(a,b) { return a + b; }\n')
    write(root, 'math.test.mjs', "import test from 'node:test';\nimport assert from 'node:assert/strict';\nimport { sum } from './math.mjs';\ntest('sum', () => assert.equal(sum(2,3),5));\n")
    write(root, 'test_math.py', 'def test_sum(): assert 2+3 == 5\n')
    for path, raw in (base_extra or {}).items():
        write(root, path, raw)
    git(root, 'add', '.'); git(root, 'commit', '-qm', 'base')
    base = git(root, 'rev-parse', 'HEAD')
    write(root, 'math.mjs', 'export function sum(a,b) { return a + b + 0; }\n')
    write(root, 'test_math.py', 'def test_sum(): assert 2+3 == 5 and 1 == 1\n')
    for path, raw in (post_extra or {}).items():
        if raw is None:
            (root / path).unlink()
        else:
            write(root, path, raw)
    git(root, 'add', '-A'); git(root, 'commit', '-qm', 'post')
    return root, base


def row_for(root, base, *, paths, python, extra, env_pin):
    base_paths = git(root, 'ls-tree', '-r', '--name-only', base).splitlines()
    post_paths = git(root, 'ls-tree', '-r', '--name-only', 'HEAD').splitlines()
    post = s.layout(post_paths)
    return {'schema': s.REVIEW, 'repository': git(root, 'remote', 'get-url', 'origin').split('github.com/')[1][:-4],
            'base_commit': base, 'base_tree': git(root, 'rev-parse', base + '^{tree}'),
            'post_commit': git(root, 'rev-parse', 'HEAD'), 'post_tree': git(root, 'rev-parse', 'HEAD^{tree}'),
            'qualifier_sha256': s.QUALIFIER_SHA256, 'adapter_sha256': q.file_hash(s.RUNNER)[0],
            'base_layout': s.layout(base_paths), 'post_layout': post,
            'inputs': {p: q.file_hash(root / p)[0] for p in post['scripts']},
            'tests': ['math.test.mjs'], 'mode': 'node-test', 'globals': [], 'expected_tests': 1,
            'browser_harness_sha256': None, 'node_harness_sha256': None,
            'python': python, 'path': paths, 'extra_inputs': extra,
            'environment_sha256': env_pin, 'timeout': 15}


@pytest.fixture(scope='module')
def native_env(tmp_path_factory):
    raw = os.environ.get('QRE21_TEST_TOOLCHAIN')
    pinned = os.environ.get('QRE21_TEST_QUALIFIER')
    if (not raw or not pinned or os.environ.get('TERMUX_VERSION') or os.environ.get('GITHUB_ACTIONS') or
            os.environ.get('CI24_SHARD') or not sys.platform.startswith('linux')):
        pytest.skip('actual reviewed Linux Node/ESLint and shared qualifier fixture required')
    tool = Path(raw).resolve(strict=True)
    root = tmp_path_factory.mktemp('qre21-tools')
    for name in ('git', 'dirname'):
        (root / name).symlink_to(Path('/usr/bin') / name)
    paths = [str(root), str(tool / 'runtime/bin'), str(tool / 'bin')]
    extra = [str(tool)]
    interpreter = os.environ.get('QRE21_TEST_PYTHON', sys.executable)
    env = s.environment({'python': interpreter, 'path': paths, 'extra_inputs': extra})
    return {'python': interpreter, 'paths': paths, 'extra': extra, 'env_pin': q.digest(q.canonical(env))}, Path(pinned)


def test_complete_layout_includes_deleted_markers_and_unsupported_languages():
    assert s.layout(['a.mjs', 'x/tsconfig.prod.json', 'a.ts', 'nested/package.json', 'x/yarn.lock', 'README.md']) == {
        'scripts': ['a.mjs', 'a.ts'], 'markers': ['nested/package.json', 'x/tsconfig.prod.json', 'x/yarn.lock']}


@pytest.mark.parametrize('path', ['../a.js', '/a.js', '--fix.js', 'dir/../x.js', 'a\nb.js', 'dir/-x.js'])
def test_unsafe_paths(path):
    with pytest.raises(q.Refusal, match='UNSAFE_REVIEW_PATH'):
        s.safe_path(path)


@pytest.mark.parametrize('extra', ['nested/package.json', 'node_modules/pkg/index.js', 'a.ts', 'a.jsx', 'tsconfig.foo.json'])
def test_review_refuses_unknown_layout(tmp_path, extra):
    root, base = make_repo(tmp_path, post_extra={extra: '{}'})
    row = row_for(root, base, paths=['/usr/bin'], python=sys.executable, extra=[], env_pin='a'*64)
    with pytest.raises(q.Refusal):
        s.review_model(row)


def test_removed_package_marker_not_silently_admitted(tmp_path):
    root, base = make_repo(tmp_path, base_extra={'nested/package.json': '{}'}, post_extra={'nested/package.json': None})
    row = row_for(root, base, paths=['/usr/bin'], python=sys.executable, extra=[], env_pin='a'*64)
    with pytest.raises(q.Refusal, match='PACKAGE_OR_BUILD_LAYOUT'):
        s.review_model(row)


def test_test_roster_required_and_global_arguments_are_not_arbitrary(tmp_path):
    root, base = make_repo(tmp_path)
    row = row_for(root, base, paths=['/usr/bin'], python=sys.executable, extra=[], env_pin='a'*64)
    for field, value in [('tests', []), ('tests', ['math.mjs']), ('globals', ['--fix']),
                         ('expected_tests', 0), ('mode', 'arbitrary-command')]:
        with pytest.raises(q.Refusal):
            s.review_model({**row, field: value})


def test_empty_and_incomplete_test_success_not_accepted():
    row = {'mode': 'node-test', 'expected_tests': 1}
    raw = b'# tests 1\n# pass 1\n# fail 0\n# cancelled 0\n# skipped 0\n# todo 0\n'
    assert s.semantic(row, 'javascript-tests', raw, 0)
    for broken in (b'', raw.replace(b'pass 1', b'pass 0'), raw + b'# tests 1\n',
                   raw.replace(b'skipped 0', b'skipped 1')):
        assert not s.semantic(row, 'javascript-tests', broken, 0)
    assert not s.semantic(row, 'javascript-tests', raw, 124)


def test_complete_lint_roster_required(tmp_path):
    row = {'post_layout': {'scripts': ['x.js']}}
    result = {'filePath': str(tmp_path / 'x.js'), 'messages': [], 'suppressedMessages': [],
              'errorCount': 0, 'warningCount': 0, 'fatalErrorCount': 0}
    assert s.semantic(row, 'javascript-lint', q.canonical([result]), 0, tmp_path)
    assert not s.semantic(row, 'javascript-lint', b'[]', 0, tmp_path)
    assert not s.semantic(row, 'javascript-lint', q.canonical([{**result, 'suppressedMessages': [{}]}]), 0, tmp_path)


def test_actual_pinned_plan_preserves_python_and_existing_refusal(tmp_path, native_env):
    config, qualifier_path = native_env
    root, base = make_repo(tmp_path)
    row = row_for(root, base, **config)
    original = s.qualifier(qualifier_path)
    _, _, tracked, changed = original.inventory(root, base, row['post_commit'])
    profiles = original.detect(root, tracked, changed, row['repository'])
    with pytest.raises(ValueError, match='standalone ObtainX JS layout required'):
        original.plan(root, tracked, changed, profiles, row['repository'])
    plan = s.plan(root, row, qualifier_path)
    assert plan['profiles'] == ['javascript', 'python']
    assert plan['retained_non_javascript_steps'] == original.plan(root, tracked, changed, ['python'], row['repository'])
    assert any(x['id'] == 'python-tests' for x in plan['retained_non_javascript_steps'])
    assert not plan['source_admitted']
    assert '--no-inline-config' in next(x['argv'] for x in plan['javascript_steps'] if x['id'] == 'javascript-lint')


def test_real_node_eslint_execution_and_receipt_verification(tmp_path, native_env):
    config, qualifier_path = native_env
    root, base = make_repo(tmp_path)
    row = row_for(root, base, **config); pin = q.digest(q.canonical(row)); output = tmp_path / 'evidence'
    receipt = s.observe(root, output, row, pin, qualifier_path)
    assert receipt['status'] == 'COMPLETE_JS_EVIDENCE', receipt
    assert not receipt['source_admitted'] and not receipt['hosted_ci24_qualified']
    assert s.verify(root, output, row, pin, qualifier_path) == receipt
    assert not git(root, 'status', '--porcelain=v1', '--untracked-files=all')
    with (output / 'javascript-tests.log').open('ab') as f:
        f.write(b'tamper\n')
    with pytest.raises(q.Refusal, match='REQUIRED_JS_GATE_FAILED'):
        s.verify(root, output, row, pin, qualifier_path)


@pytest.mark.parametrize('source', ['export const x = missing;\n', '/* eslint-disable no-undef */\nexport const x = missing;\n',
                                    'export function sum(a,b) { return a - b; }\n'])
def test_real_failure_never_qualified(tmp_path, native_env, source):
    config, qualifier_path = native_env
    root, base = make_repo(tmp_path, post_extra={'math.mjs': source})
    row = row_for(root, base, **config); pin = q.digest(q.canonical(row)); output = tmp_path / 'evidence'
    receipt = s.observe(root, output, row, pin, qualifier_path)
    assert receipt['status'] == 'FAIL'
    assert not receipt['source_admitted']
    with pytest.raises(q.Refusal):
        s.verify(root, output, row, pin, qualifier_path)


def test_refuses_origin_harness_and_inventory_drift(tmp_path, native_env):
    config, qualifier_path = native_env
    root, base = make_repo(tmp_path)
    row = row_for(root, base, **config)
    wrong = copy.deepcopy(row); wrong['inputs']['math.mjs'] = 'a'*64
    with pytest.raises(q.Refusal, match='REVIEWED_SOURCE_OR_HARNESS_DRIFT'):
        s.plan(root, wrong, qualifier_path)
    wrong = copy.deepcopy(row); wrong['post_layout']['scripts'].remove('math.mjs')
    with pytest.raises(q.Refusal):
        s.plan(root, wrong, qualifier_path)
    git(root, 'remote', 'set-url', '--push', 'origin', 'https://github.com/fixture/foreign.git')
    with pytest.raises(q.Refusal, match='CANONICAL_ORIGIN_REQUIRED'):
        s.plan(root, row, qualifier_path)


def test_environment_drift_refused_before_output(tmp_path, native_env):
    config, qualifier_path = native_env
    root, base = make_repo(tmp_path)
    row = row_for(root, base, **config); row['environment_sha256'] = 'a'*64
    output = tmp_path / 'evidence'
    with pytest.raises(q.Refusal, match='ENVIRONMENT_DRIFT'):
        s.observe(root, output, row, q.digest(q.canonical(row)), qualifier_path)
    assert not output.exists()


def test_omitted_additional_test_refused(tmp_path):
    root, base = make_repo(tmp_path, post_extra={'extra.test.mjs': 'import test from "node:test"; test("extra", () => {});\n'})
    row = row_for(root, base, paths=['/usr/bin'], python=sys.executable, extra=[], env_pin='a'*64)
    with pytest.raises(q.Refusal, match='REAL_NODE_TEST_ROSTER_REQUIRED'):
        s.review_model(row)


def test_unreviewed_document_refused(tmp_path, native_env):
    config, qualifier_path = native_env
    root, base = make_repo(tmp_path, post_extra={'index.html': '<script src="math.mjs"></script>'})
    row = row_for(root, base, **config)
    with pytest.raises(q.Refusal, match='UNREVIEWED_HTML_INPUT'):
        s.plan(root, row, qualifier_path)
    row['inputs']['index.html'] = q.file_hash(root/'index.html')[0]
    with pytest.raises(q.Refusal, match='BROWSER_LAYOUT_REQUIRES_OWN_ADAPTER'):
        s.plan(root, row, qualifier_path)
