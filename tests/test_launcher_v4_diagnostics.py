"""Shared Launcher refusal reporting: exact codes, native binding and redaction."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import subprocess
import sys

import pytest

from devtool import launcher_v4 as ui, launcher_v4_native as native, launcher_v4_package as p
from devtool.native_repository import PreparationError, candidate_worktree
from devtool.native_runtime_preflight import NativePreflightError
from devtool.launcher_v4_install import build, verify_build
from tests.test_launcher_v4_declarative import manifest, members, profile

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(('error', 'code'), [
    (p.PackageError('input SHA-256 or identity mismatch'), 'PACKAGE_IDENTITY_MISMATCH'),
    (p.PackageError('authorized native runtime changed'), 'RUNTIME_PIN_MISMATCH'),
    (PreparationError('CANDIDATE_BRANCH_OCCUPIED'), 'CANDIDATE_BRANCH_OCCUPIED'),
    (PreparationError('DIRTY_WORKTREE_REFUSED; no reset performed'), 'DIRTY_WORKTREE_REFUSED'),
    (p.PackageError('candidate outside exact preimage/postimage; never reset or reapply'), 'CANDIDATE_SOURCE_MISMATCH'),
    (NativePreflightError('NATIVE_M2_REFUSED worktree dirty or contains untracked files'), 'WORKTREE_DIRTY'),
    (NativePreflightError('NATIVE_M2_REFUSED native runtime is missing or is a symlink'), 'WORKTREE_MISSING_OR_UNSAFE'),
    (NativePreflightError('NATIVE_M2_REFUSED Git identity command refused: rev-parse private-token'), 'GIT_IDENTITY_REFUSED'),
    (NativePreflightError('Runtime working bytes differ from committed blob: private-token'), 'RUNTIME_INVENTORY_MISMATCH'),
    (RuntimeError('PREALLOCATION_RECEIPT_EFFECT_UNPROVEN'), 'PREALLOCATION_RECEIPT_EFFECT_UNPROVEN'),
    (RuntimeError('PREALLOCATION_PRIVATE_TOKEN'), 'UNCLASSIFIED_REFUSAL'),
    (RuntimeError('CANDIDATE_PRIVATE_TOKEN'), 'UNCLASSIFIED_REFUSAL'),
    (ValueError('private-token\x1b[31m'), 'UNCLASSIFIED_REFUSAL'),
    (KeyError('private-token'), 'UNCLASSIFIED_REFUSAL'),
    (OSError('private-token'), 'UNCLASSIFIED_REFUSAL'),
])
def test_reviewed_codes_only(error, code):
    result = p.refusal_details(error, 'test')
    assert result['refusal_code'] == code
    assert 'private-token' not in json.dumps(result)
    assert 'PRIVATE_TOKEN' not in p.refusal_line(result)


def test_real_dependency_refusal(monkeypatch, tmp_path):
    conf = profile(); conf['dependencies'] = ['rich', 'pytest']
    m = manifest(config=conf)
    payload = {'tests/test_value.py': b'def test_ok(): pass\n'}
    original = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, 'find_spec', lambda name: None if name == 'rich' else original(name))
    with pytest.raises(p.PackageError) as error:
        native.verify_profile_source(tmp_path, m, payload, conf)
    result = p.refusal_details(error.value, 'native-preflight')
    assert result['refusal_stage'] == 'validation-preflight'
    assert result['refusal_code'] == 'VALIDATION_DEPENDENCIES_MISSING'
    assert result['missing_dependencies'] == ['rich']
    assert 'rich' in p.refusal_line(result)
    with pytest.raises(p.PackageError): p.MissingValidationDependencies(['private-token'])


def test_real_candidate_collision(tmp_path):
    root = tmp_path/'repo'; root.mkdir()
    def git(*args):
        return subprocess.check_output(['git', '-C', str(root), *args], text=True).strip()
    git('init', '-b', 'main'); git('config', 'user.name', 'Fixture'); git('config', 'user.email', 'fixture@example.invalid')
    git('remote', 'add', 'origin', 'https://github.com/Mikeyphw/devtool.git')
    (root/'file').write_text('source'); git('add', '.'); git('commit', '-m', 'base')
    source = dict(repository='Mikeyphw/devtool', branch='feature/refusal', source_sha=git('rev-parse', 'HEAD'), source_tree=git('rev-parse', 'HEAD^{tree}'))
    other = tmp_path/'occupied'; git('worktree', 'add', '-b', source['branch'], str(other))
    before = git('worktree', 'list', '--porcelain')
    with pytest.raises(PreparationError) as error:
        candidate_worktree(root, tmp_path/'missing', source, approved=False)
    details = p.refusal_details(error.value, 'native-preflight')
    assert details['refusal_code'] == 'CANDIDATE_BRANCH_OCCUPIED'
    assert details['refusal_stage'] == 'candidate-preparation'
    assert not (tmp_path/'missing').exists()
    assert git('worktree', 'list', '--porcelain') == before


@pytest.mark.parametrize('error', [p.PackageError('primary repository differs'), p.MissingValidationDependencies(['pytest']), RuntimeError('unstructured-private-secret')])
def test_native_receipt_error_binding(monkeypatch, tmp_path, capsys, error):
    raw = p.build_data(members(), protocol=p.PROJECT_SCHEMA); pkg = tmp_path/'data.zip'; pkg.write_bytes(raw)
    result = tmp_path/'result.json'
    def refuse(*args): raise error
    monkeypatch.setattr(native, 'execute', refuse)
    rc = native.main(['diagnose', '--package', str(pkg), '--sha256', p.sha(raw), '--repo', str(tmp_path/'target'), '--runtime', str(tmp_path/'runtime'), '--runtime-commit', '1'*40, '--runtime-tree', '2'*40, '--result', str(result)])
    out = capsys.readouterr()
    receipt = json.loads(result.read_bytes())
    assert rc == receipt['exit_code'] == 2 and not receipt['ok']
    assert receipt['package_sha256'] == p.sha(raw) and receipt['action'] == 'diagnose'
    assert receipt['data']['recovery_required'] is False
    assert receipt['data']['refusal_code'] in out.err
    assert 'unstructured-private-secret' not in out.err + result.read_text()
    args = ui.parser().parse_args(['diagnose','--package',str(pkg),'--sha256',p.sha(raw),'--repo',str(tmp_path/'target'),'--runtime',str(tmp_path/'runtime'),'--runtime-commit','1'*40,'--runtime-tree','2'*40])
    assert ui._read_result(result, args, rc) == receipt


def test_exact_shared_build_frontend(tmp_path):
    raw = build(ROOT); assert raw == build(ROOT)
    assert verify_build(raw)['version'] == p.VERSION
    exe = tmp_path/'launcher.pyz'; exe.write_bytes(raw)
    data = tmp_path/'data.zip'; data.write_bytes(p.build_data(members(), protocol=p.PROJECT_SCHEMA))
    args = [sys.executable, '-I', '-B', str(exe), 'diagnose', '--package', str(data), '--sha256', p.sha(data.read_bytes()), '--repo', str(tmp_path/'target'), '--runtime', str(tmp_path/'missing-runtime'), '--runtime-commit', '1'*40, '--runtime-tree', '2'*40, '--json']
    cp = subprocess.run(args, capture_output=True, text=True, check=False)
    receipt = json.loads(cp.stdout)
    assert cp.returncode == receipt['exit_code'] == 2
    assert receipt['refusal_code'] == 'WORKTREE_MISSING_OR_UNSAFE'
    assert receipt['refusal_code'] in cp.stderr and str(tmp_path) not in cp.stderr
    assert not (tmp_path/'target').exists()
    args[args.index('--sha256')+1] = '0'*64
    cp = subprocess.run(args, capture_output=True, text=True, check=False)
    assert cp.returncode == 2 and json.loads(cp.stdout)['refusal_code'] == 'PACKAGE_IDENTITY_MISMATCH'
