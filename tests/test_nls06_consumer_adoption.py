"""Forward deletion adoption must follow reviewed common-carrier successors."""
from __future__ import annotations

import json
import shlex
from dataclasses import replace

import pytest

from devtool import launcher_v4_carrier_author as carrier, launcher_v4_package as package
from devtool.launcher_v4_install import build
from tests.test_tlo_m45_carrier_author import assets  # noqa: F401
from tests.test_launcher_v4_declarative import reference, runtime  # noqa: F401


@pytest.fixture
def successor_assets(assets):
    _, _, _, _, path, showcase, _, rt = assets
    baseline = json.loads(path.read_bytes())

    def put(name, raw):
        (showcase / name).write_bytes(raw)
        return {'file': name, **carrier._pin(raw)}

    def receipt(name, value):
        return put(name, package.canonical(value))

    previous = {name: put('previous-' + name, ('old ' + name).encode())
                for name in ('builder', 'foundation', 'runner')}
    previous['runner_qualification'] = put('previous-qualification.zip', b'old exact qualification')
    baseline['runner_qualification'] = put('current-qualification.zip', b'new exact qualification')
    shared = build(rt)
    runtime_pin = {'runtime_commit': '1' * 40, 'runtime_tree': '2' * 40,
                   'runtime_inventory_sha256': '3' * 64}
    historical = {'schema': 'agent.ordenator.deletion-compatibility.v1', 'status': 'PASS',
                  'standard_protocol_unchanged': True, 'shared': carrier._pin(shared),
                  'qualification_archive': previous['runner_qualification'], **runtime_pin}
    for key in ('builder', 'foundation', 'runner'):
        historical[key] = carrier._pin((showcase / previous[key]['file']).read_bytes())
    baseline['deletion_compatibility'] = {'protocol': package.DELETE_CONTRACT,
        'standard_protocol_unchanged': True, 'shared_file': put('deletion.pyz', shared),
        'qualification': receipt('deletion-proof.json', historical), **runtime_pin}
    successor = {'runtime_commit': '4' * 40, 'runtime_tree': '5' * 40,
                 'runtime_inventory_sha256': '6' * 64, 'behavioral_scope': {'runner_cases': 55},
                 'previous': previous}
    review = {'schema': 'agent.ordenator.hf01-compatibility.v1', 'status': 'PASS',
              'historical_profiles_unchanged': True, 'outer_protocol_unchanged': True,
              'assets': {key: carrier._pin((showcase / baseline[key]['file']).read_bytes())
                         for key in ('builder', 'foundation', 'runner')},
              'qualification_archive': baseline['runner_qualification'], **successor}
    baseline['hf01_compatibility'] = {**successor, 'qualification': receipt('successor.json', review)}
    baseline['runner_version'] = '4.1.5'
    baseline['approval_compatibility'] = {'outer_protocol_unchanged': True}
    return baseline, review, historical, path, showcase, receipt


def read_authority(case):
    baseline, _, _, path, showcase, _ = case
    path.write_bytes(package.canonical(baseline))
    return carrier.authority(path, package.sha(path.read_bytes()), showcase)


def test_successor_keeps_exact_deletion_reader(successor_assets):
    baseline, _, _, _, _, _ = successor_assets
    authority = read_authority(successor_assets)
    assert authority.delete_shared_sha256 == baseline['deletion_compatibility']['shared_file']['sha256']
    assert authority.default_lifecycle_approvals is True
    assert package.sha(authority.builder) == baseline['builder']['sha256']
    assert package.sha(authority.foundation) == baseline['foundation']['sha256']


def test_historical_deletion_pair_still_supported(successor_assets):
    baseline, review, _, _, _, _ = successor_assets
    baseline.update({key: review['previous'][key] for key in ('builder', 'foundation', 'runner')})
    baseline.pop('hf01_compatibility')
    assert read_authority(successor_assets).delete_shared_sha256 == baseline['deletion_compatibility']['shared_file']['sha256']


@pytest.mark.parametrize('fault', ['missing', 'not-passed', 'history', 'protocol', 'current-asset', 'previous-asset',
                                  'runtime', 'old-bytes', 'old-archive', 'new-archive', 'deletion-runtime',
                                  'unreviewed-runner', 'approval-policy'])
def test_successor_refuses_missing_or_inconsistent_proof(successor_assets, fault):
    baseline, review, historical, _, showcase, receipt = successor_assets
    if fault == 'missing': baseline.pop('hf01_compatibility')
    elif fault == 'not-passed': review['status'] = 'FAIL'
    elif fault == 'history': review['historical_profiles_unchanged'] = False
    elif fault == 'protocol': review['outer_protocol_unchanged'] = False
    elif fault == 'current-asset': review['assets']['builder']['sha256'] = '0' * 64
    elif fault == 'previous-asset': review['previous'] = {**review['previous'], 'builder': baseline['builder']}
    elif fault == 'runtime': review['runtime_tree'] = '0' * 40
    elif fault == 'old-bytes': (showcase / review['previous']['builder']['file']).write_bytes(b'changed')
    elif fault == 'old-archive': (showcase / review['previous']['runner_qualification']['file']).write_bytes(b'changed')
    elif fault == 'new-archive': (showcase / baseline['runner_qualification']['file']).write_bytes(b'changed')
    elif fault == 'deletion-runtime': historical['runtime_tree'] = '0' * 40
    elif fault == 'unreviewed-runner': baseline['runner_version'] = '4.9.9'
    elif fault == 'approval-policy': baseline.pop('approval_compatibility')
    if 'hf01_compatibility' in baseline:
        baseline['hf01_compatibility']['qualification'] = receipt('successor.json', review)
    baseline['deletion_compatibility']['qualification'] = receipt('deletion-proof.json', historical)
    with pytest.raises(ValueError):
        read_authority(successor_assets)


def test_default_runner_false_permissions_are_explicit(assets, tmp_path):
    data, shared, auth, scratch, _, _, _, rt = assets
    inner = carrier.build_inner(data, shared, auth, rt, scratch)
    outer = carrier.build_outer(inner, package.sha(inner), auth, rt, scratch)
    path = tmp_path / 'Local.pyz'
    path.write_bytes(outer)
    modern = replace(auth, default_lifecycle_approvals=True)
    command = carrier.guarded_invocation(path, package.sha(outer), modern, action='run',
                                          approve_prepare=True, approve_apply=True, copy_output=True)
    argv = shlex.split(command)
    assert '--approve-prepare' in argv and '--approve-apply' in argv
    assert '--no-approve-recovery' in argv and '--no-approve-remote' in argv
    assert '--approve-remote' not in argv and '--approve-recovery' not in argv
    command = carrier.guarded_invocation(path, package.sha(outer), modern, action='run')
    assert all('--no-approve-' + name in shlex.split(command) for name in ('prepare', 'apply', 'recovery', 'remote'))
    command = carrier.guarded_invocation(path, package.sha(outer), modern, action='deliver',
                                          approve_remote=True, session_id='a' * 32)
    assert [x for x in shlex.split(command) if 'approve' in x] == ['--approve-remote']
    command = carrier.guarded_invocation(path, package.sha(outer), modern, action='inspect')
    assert not any('approve' in x for x in shlex.split(command))


@pytest.mark.parametrize('case,expected', [('pass', 0), ('fail', 1), ('empty', 1), ('skip', 1)])
@pytest.mark.parametrize('nested_target', [False, True])
def test_forward_unittest_native_sibling_imports(tmp_path, monkeypatch, case, expected, nested_target):
    import os
    from devtool.artifact_tests import run_artifact_tests
    root = tmp_path / 'repo'
    root.mkdir()
    manifest = {}
    if nested_target:
        target = root / 'app' / 'Android'
        target.mkdir(parents=True)
        (root / '.devtool.toml').write_text(
            '[project]\nrunner = "python"\n[targets.mobile]\nrunner = "android"\nroot = "app/Android"\n')
        manifest['target'] = 'mobile'
        from devtool.artifact_tests import _load_validation_config
        from pathlib import Path
        assert Path(_load_validation_config(root, manifest).project_root) == target
    else:
        (root / '.devtool.toml').write_text('[project]\nrunner = "python"\n')
    qa = root / 'qa'
    qa.mkdir()
    (qa / 'local_helper.py').write_text('VALUE = 17\n')
    bodies = {'pass': ' self.assertEqual(VALUE, 17)', 'fail': ' self.assertEqual(VALUE, 18)',
              'empty': '', 'skip': ' self.skipTest("fixture")'}
    source = ('import unittest\nfrom pathlib import Path\nfrom local_helper import VALUE\n'
              'assert Path.cwd() == Path(__file__).resolve().parents[1]\n')
    if case != 'empty':
        source += 'class Test(unittest.TestCase):\n def test_value(self):\n ' + bodies[case] + '\n'
    (qa / 'test_value.py').write_text(source)
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path / 'state'))
    monkeypatch.setenv('DEVTOOL_XDG_DIR', str(tmp_path / 'native-state'))
    monkeypatch.setenv('PYTHONPATH', str(tmp_path / 'existing'))
    argv = ['python3', '-B', '-c', package.UNIT_BOOT, 'qa/test_value.py']
    declaration = {'id': 'forward-unittest-1', 'runner': 'python', 'required': True, 'command': argv}
    manifest['validation'] = {'tests': [declaration]}
    results, _ = run_artifact_tests(root, manifest)
    assert len(results) == 1 and results[0].returncode == expected, results
    assert results[0].argv == argv and not results[0].skipped
    assert os.environ['PYTHONPATH'] == str(tmp_path / 'existing')


def test_forward_import_scope_is_exact_and_refuses_links(tmp_path, monkeypatch):
    import os
    from devtool.artifact_tests import _declared_test_environment
    root = tmp_path / 'repo'
    root.mkdir()
    qa = root / 'qa'
    qa.mkdir()
    (qa / 'test_value.py').write_text('')
    command = ['python3', '-B', '-c', package.UNIT_BOOT, 'qa/test_value.py']
    declaration = {'id': 'forward-unittest-1', 'runner': 'python', 'required': True, 'command': command}
    env = {'PYTHONPATH': 'preserved'}
    assert _declared_test_environment(root, root, declaration, env)['PYTHONPATH'] == str(qa) + os.pathsep + 'preserved'
    assert env == {'PYTHONPATH': 'preserved'}
    assert _declared_test_environment(root, root, {**declaration, 'id': 'other'}, env) == env
    assert _declared_test_environment(root, root, {**declaration, 'command': command[:2]+['-c', 'pass', command[-1]]}, env) == env
    with pytest.raises(ValueError, match='exact repository root'):
        _declared_test_environment(root, qa, declaration, env)
    with pytest.raises(ValueError, match='module path'):
        _declared_test_environment(root, root, {**declaration, 'command': command[:-1]+['../test_value.py']}, env)
    (qa / 'test_value.py').unlink()
    outside = tmp_path / 'outside.py'
    outside.write_text('')
    (qa / 'test_value.py').symlink_to(outside)
    with pytest.raises(ValueError, match='non-symlink'):
        _declared_test_environment(root, root, declaration, env)


def test_forward_unittest_explicit_nested_cwd_refused_and_normal_command_preserved(tmp_path, monkeypatch):
    from devtool.artifact_tests import run_artifact_tests
    root = tmp_path / 'repo'
    target = root / 'app' / 'Android'
    target.mkdir(parents=True)
    (root / '.devtool.toml').write_text(
        '[project]\nrunner = "python"\n[targets.mobile]\nrunner = "android"\nroot = "app/Android"\n')
    (root / 'qa').mkdir()
    (root / 'qa/test_value.py').write_text('import unittest\nclass Test(unittest.TestCase):\n def test_ok(self): pass\n')
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path / 'state'))
    monkeypatch.setenv('DEVTOOL_XDG_DIR', str(tmp_path / 'native-state'))
    command = ['python3', '-B', '-c', package.UNIT_BOOT, 'qa/test_value.py']
    declaration = {'id': 'forward-unittest-1', 'runner': 'python', 'required': True,
                   'command': command, 'cwd': str(target)}
    with pytest.raises(ValueError, match='exact repository root'):
        run_artifact_tests(root, {'target': 'mobile', 'validation': {'tests': [declaration]}})
    ordinary = {'id': 'ordinary', 'runner': 'python', 'required': True,
                'command': ['python3', '-B', '-c', 'from pathlib import Path; assert Path.cwd().name == "Android"']}
    results, _ = run_artifact_tests(root, {'target': 'mobile', 'validation': {'tests': [ordinary]}})
    assert len(results) == 1 and results[0].returncode == 0 and not results[0].skipped
