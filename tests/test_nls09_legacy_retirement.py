"""Forward authoring refuses implicit legacy output; historical routes remain usable."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from devtool import launcher_contract_v3 as v3
from devtool import launcher_v4_author as author, launcher_v4_package as p
from tests.test_launcher_contract_v3 import fixture, g
from tests.test_launcher_v4_declarative import reference, runtime  # noqa: F401


@pytest.fixture
def legacy(tmp_path):
    rt = fixture(tmp_path, 'devtool')
    (rt / 'devtool').mkdir()
    (rt / 'devtool/launcher_contract_v3.py').write_text('module-source\n')
    (rt / 'devtool/core_cli_schema.json').write_text('{}\n')
    g(rt, 'add', '.'); g(rt, 'commit', '-m', 'runtime')
    target = fixture(tmp_path, 'consumer')
    g(target, 'switch', '-c', 'feature/compatibility')
    folder = tmp_path / 'payload'; folder.mkdir()
    (folder / 'new.txt').write_text('payload\n')
    plan = tmp_path / 'plan.json'
    plan.write_text(json.dumps({'schema_version': 1, 'changes': [{'path': 'new.txt', 'action': 'add'}]}))
    args = argparse.Namespace(repo=str(target), devtool_repo=str(rt), plan=str(plan),
                              payload=str(folder), output=str(tmp_path / 'compat.pyz'), name='compat',
                              commit_message='fixture', pr_title='Compatibility', pr_body='', base='main',
                              allow_legacy_static=True)
    return args, rt, target


def invoke(args, *flags, root):
    argv = ['build', '--allow-legacy-static']
    for key in ('repo', 'devtool_repo', 'plan', 'payload', 'output', 'name', 'commit_message', 'pr_title', 'base', 'pr_body'):
        argv.extend(['--' + key.replace('_', '-'), getattr(args, key)])
    env = {**os.environ, 'XDG_STATE_HOME': str(root / 'state'), 'DEVTOOL_XDG_DIR': str(root / 'native-state')}
    return subprocess.run([sys.executable, '-B', '-m', 'devtool.launcher_contract_v3', *argv, *flags],
                          env=env, capture_output=True, text=True, timeout=45)


@pytest.mark.parametrize('flags', [(), ('--reproduce-sha256', '0'*64, '--reviewed-legacy-runtime', '1'*40)])
def test_real_cli_requires_exclusive_legacy_selection(legacy, tmp_path, flags):
    args, rt, target = legacy
    result = invoke(args, *flags, root=tmp_path)
    assert result.returncode == 2, (result.stdout, result.stderr)
    assert not Path(args.output).exists()
    assert not g(rt, 'status', '--porcelain') and not g(target, 'status', '--porcelain')


@pytest.mark.parametrize('selection', [{}, {'reproduce_sha256': '', 'reviewed_legacy_runtime': 'a'*40},
    {'reproduce_sha256': 'invalid'}, {'reviewed_legacy_runtime': ''}])
def test_callable_selection_refuses_before_source_processing(monkeypatch, selection):
    def unexpected(*a, **kw):
        pytest.fail('source inspected before explicit compatibility selection')
    monkeypatch.setattr(v3, 'repo_identity', unexpected)
    with pytest.raises(v3.Refused):
        v3.build_package(argparse.Namespace(**selection))


def test_real_cli_reproduction_exact_and_historical_reader(legacy, tmp_path):
    args, rt, target = legacy
    heads = [g(x, 'rev-parse', 'HEAD') for x in (rt, target)]
    result = invoke(args, '--reviewed-legacy-runtime', heads[0], root=tmp_path)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert 'LAUNCHER_V3_COMPATIBILITY_ONLY' in result.stdout
    assert 'apply --approve-remote' not in result.stdout
    original = Path(args.output); raw = original.read_bytes()
    manifest, payload = v3.read_embedded_package(original)
    assert payload == {'payload/new.txt': b'payload\n'}
    assert manifest['source']['source_sha'] == heads[1]
    args.output = str(tmp_path / 'reproduced.pyz')
    result = invoke(args, '--reproduce-sha256', v3.digest(raw), root=tmp_path)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert Path(args.output).read_bytes() == raw == original.read_bytes()
    # Neither an existing output nor changed digest may be silently replaced.
    result = invoke(args, '--reproduce-sha256', v3.digest(raw), root=tmp_path)
    assert result.returncode == 2 and Path(args.output).read_bytes() == raw
    args.output = str(tmp_path / 'mismatch.pyz')
    result = invoke(args, '--reproduce-sha256', '0'*64, root=tmp_path)
    assert result.returncode == 2 and 'LEGACY_REPRODUCTION_DIGEST_MISMATCH' in result.stdout
    assert not Path(args.output).exists()
    assert [g(x, 'rev-parse', 'HEAD') for x in (rt, target)] == heads
    assert not g(rt, 'status', '--porcelain') and not g(target, 'status', '--porcelain')


def test_runtime_drift_and_output_overlap_refused(legacy, tmp_path):
    args, rt, target = legacy
    args.reviewed_legacy_runtime = '0'*40
    with pytest.raises(v3.Refused, match='LEGACY_BOOTSTRAP_RUNTIME_DRIFT'):
        v3.build_package(args)
    assert not Path(args.output).exists()
    args.reviewed_legacy_runtime = g(rt, 'rev-parse', 'HEAD')
    for root in (rt, target):
        args.output = str(root / 'accidental.pyz')
        with pytest.raises(v3.Refused, match='OUTSIDE_SOURCE_AND_RUNTIME'):
            v3.build_package(args)
        assert not Path(args.output).exists() and not g(root, 'status', '--porcelain')


def test_immutable_runtime_parser_does_not_inherit_builder_flags():
    parser = v3.make_parser(False)
    assert parser.parse_args(['inspect']).command == 'inspect'
    args = parser.parse_args(['apply', '--approve-remote', '--watch-ci'])
    assert args.approve_remote and args.watch_ci
    assert parser.parse_args(['resume', '--session-id', 'a'*32]).session_id == 'a'*32
    with pytest.raises(SystemExit):
        parser.parse_args(['build'])


def test_forward_author_does_not_invoke_legacy_producer(reference, runtime, tmp_path, monkeypatch):
    repo, config = reference
    def forbidden(*a, **kw):
        pytest.fail('forward author invoked legacy producer')
    monkeypatch.setattr(v3, 'build_package', forbidden)
    raw = author.author(repo, runtime, config)
    package = p.load_bytes(raw, p.sha(raw))
    assert package.protocol == p.PROJECT_SCHEMA and '__main__.py' not in package.members
    conf = tmp_path / 'config.json'; conf.write_bytes(p.canonical(config))
    output = tmp_path / 'forward.zip'
    assert author.main(['--repo', str(repo), '--runtime', str(runtime), '--config', str(conf),
                        '--config-sha256', p.sha(conf.read_bytes()), '--output', str(output)]) == 0
    assert output.read_bytes() == raw
    assert not g(repo, 'status', '--porcelain') and not g(runtime, 'status', '--porcelain')
