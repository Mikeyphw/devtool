"""DS01/DS02 local operation identity and bounded fallback evidence."""
import ast
import json
import os
from pathlib import Path
import signal
import subprocess
import sys

import pytest
from devtool import launcher_contract_v3 as legacy, launcher_v4 as ui
from devtool import launcher_v4_native as native, launcher_v4_package as package
from devtool import native_refusal as diag
from tests.test_launcher_v4_declarative import members

ROOT = Path(__file__).resolve().parents[1]


def receipt(tmp_path, monkeypatch, dispatch):
    raw = package.build_data(members(), protocol=package.PROJECT_SCHEMA)
    archive = tmp_path / 'data.zip'
    archive.write_bytes(raw)
    result = tmp_path / 'result.json'
    args = ['diagnose', '--package', str(archive), '--sha256', package.sha(raw),
            '--repo', str(tmp_path), '--runtime', str(ROOT),
            '--runtime-commit', '1'*40, '--runtime-tree', '2'*40]
    monkeypatch.setattr(native, 'execute', dispatch)
    rc = native.main([*args, '--result', str(result)])
    return rc, ui._read_result(result, ui.parser().parse_args(args), rc)


@pytest.mark.parametrize('stage,code', [('native-push', 'NATIVE_PUSH_CHILD_FAILED'),
                                       ('native-pr', 'NATIVE_PR_CHILD_FAILED')])
@pytest.mark.parametrize('mode', ['capture', 'live', 'relay'])
@pytest.mark.parametrize('exit_kind', ['exit', 'signal'])
def test_real_child_stage(tmp_path, monkeypatch, capsys, stage, code, mode, exit_kind):
    script = 'import os,signal,sys; print("stage=secret-injected-stage", flush=True); '
    script += 'sys.exit(7)' if exit_kind == 'exit' else 'os.kill(os.getpid(), signal.SIGTERM)'
    expected_rc = 7 if exit_kind == 'exit' else 128 + signal.SIGTERM
    transcript = None
    if mode == 'relay':
        path = tmp_path / 'private.log'
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        transcript = legacy._FailureTranscript(path, fd)
        monkeypatch.setattr(legacy, '_ACTIVE_TRANSCRIPT', transcript)
    def run(*_):
        legacy.exec_cmd([sys.executable, '-B', '-c', script], stage=stage,
                        cwd=tmp_path, devtool_root=ROOT, live=mode != 'capture')
    try:
        rc, result = receipt(tmp_path, monkeypatch, run)
    finally:
        if transcript is not None:
            transcript.close()
    assert rc == expected_rc and result['exit_code'] == expected_rc
    assert result['ok'] is False and result['release_qualified'] is False
    data = result['data']
    assert data['native_exit'] == expected_rc and data['recovery_required'] is True
    assert data['native_child_operation'] == stage
    assert data['native_child_failure'] == diag.describe(code, causes=['NATIVE_CHILD_FAILED'])
    assert data['diagnostic'] == diag.describe('NATIVE_CHILD_FAILED')
    assert diag.result_diagnostic(result) == data['native_child_failure']
    assert data['native_child_failure']['replay_authorized'] is False
    assert 'secret-injected-stage' not in json.dumps(result)
    assert f'[{stage}/{code}]' in capsys.readouterr().err


@pytest.mark.parametrize('kind', ['missing', 'generic', 'unclassified', 'specific', 'malformed'])
def test_child_projection_precedence(tmp_path, monkeypatch, kind):
    exc = legacy.NativeCommandRefused('stage=native-pr secret', 2, operation_stage='native-push')
    if kind == 'generic':
        exc.child_diagnostic = diag.describe('NATIVE_CHILD_FAILED')
    elif kind == 'unclassified':
        exc.child_diagnostic = diag.describe('UNCLASSIFIED_REFUSAL')
    elif kind == 'specific':
        exc.child_diagnostic = diag.describe('REMOTE_APPROVAL_REQUIRED')
    elif kind == 'malformed':
        exc.child_diagnostic = {**diag.describe('REMOTE_APPROVAL_REQUIRED'), 'replay_authorized': True}
    def run(*_):
        raise exc
    rc, result = receipt(tmp_path, monkeypatch, run)
    assert rc == 2
    data = result['data']
    assert data['native_child_operation'] == 'native-push'
    if kind == 'specific':
        assert data['diagnostic'] == diag.describe('REMOTE_APPROVAL_REQUIRED', causes=['NATIVE_CHILD_FAILED'])
        assert 'native_child_failure' not in data
    else:
        assert data['native_child_failure'] == diag.child_failure('native-push')
    assert 'secret' not in json.dumps(result)


@pytest.mark.parametrize('stage', [None, 'unknown-private-stage', 'native-push\nsecret', {}, True])
def test_unknown_stage_never_projected(tmp_path, monkeypatch, stage):
    def run(*_):
        raise legacy.NativeCommandRefused('stage=native-push secret', 7, operation_stage=stage)
    rc, result = receipt(tmp_path, monkeypatch, run)
    assert rc == 7
    assert 'native_child_operation' not in result['data']
    assert 'native_child_failure' not in result['data']
    assert result['data']['diagnostic'] == diag.describe('NATIVE_CHILD_FAILED')
    assert 'secret' not in json.dumps(result)


def test_all_reviewed_native_call_sites():
    calls = ast.parse((ROOT / 'devtool/launcher_contract_v3.py').read_text())
    expected = {kw.value.value for node in ast.walk(calls) if isinstance(node, ast.Call)
                for kw in node.keywords if kw.arg == 'stage' and isinstance(kw.value, ast.Constant)
                and isinstance(kw.value.value, str) and (kw.value.value.startswith('native-') or kw.value.value == 'session-status')}
    assert expected == set(diag._CHILD_OPERATIONS)
    for stage in expected:
        fallback = diag.child_failure(stage)
        assert fallback['stage'] == stage
        assert fallback['classification'] == 'operational-failure'
        assert fallback['required_approval'] is None and fallback['replay_authorized'] is False
        assert diag.verified_projection(fallback) == fallback
    assert len({diag.child_failure(stage)['code'] for stage in expected}) == len(expected)


def test_true_tty_preserves_stage():
    script = '''import sys
from devtool import launcher_contract_v3 as legacy
assert all(stream.isatty() for stream in (sys.stdin,sys.stdout,sys.stderr))
try:
 legacy.exec_cmd([sys.executable,'-B','-c','raise SystemExit(7)'],stage='native-pr',live=True,tty_live=True)
except legacy.NativeCommandRefused as exc:
 assert exc.operation_stage=='native-pr'
 print('DS01_TTY_STAGE='+exc.operation_stage,flush=True)
 raise SystemExit(exc.returncode)
raise SystemExit(99)
'''
    driver = '''import pexpect,sys
child=pexpect.spawn(sys.executable,['-B','-c',sys.argv[1]],encoding='utf-8',timeout=30)
try:
 child.expect_exact('DS01_TTY_STAGE=native-pr')
 child.expect(pexpect.EOF)
 child.close()
 assert child.exitstatus==7
finally:
 if child.isalive():child.close(force=True)
'''
    env = dict(os.environ, TERM='xterm-256color')
    for key in ('NO_COLOR', 'CLICOLOR', 'CI'):
        env.pop(key, None)
    cp = subprocess.run([sys.executable, '-B', '-c', driver, script], cwd=ROOT,
                        env=env, capture_output=True, text=True, timeout=45)
    assert cp.returncode == 0, cp.stdout + cp.stderr
