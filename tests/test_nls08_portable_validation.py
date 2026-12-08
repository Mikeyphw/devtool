"""Host capabilities are observed, not inferred from discovery or a cached PASS."""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import stat
import subprocess
import sys
from types import SimpleNamespace
import venv

import pytest

from devtool import host_capabilities as host
from devtool import launcher_v4_native as native
from devtool import launcher_v4_package as package
from tests.test_launcher_v4_migrate import profile as recipe_profile


@pytest.fixture
def isolated_python(tmp_path, monkeypatch):
    # No pip, network, or dependence on system third-party packages. Use an
    # actual separate interpreter environment and ordinary installed modules.
    root = tmp_path / 'isolated'
    venv.EnvBuilder(with_pip=False).create(root)
    bin_dir = root / ('Scripts' if os.name == 'nt' else 'bin')
    python = bin_dir / ('python.exe' if os.name == 'nt' else 'python3')
    site = Path(subprocess.check_output([str(python), '-I', '-B', '-c',
                                        'import sysconfig; print(sysconfig.get_path("purelib"))'], text=True).strip())
    assert site.is_relative_to(root)
    # Windows python3 executable may not be installed. The fixture models
    # the reviewed POSIX/Termux runner, not Windows acceptance.
    monkeypatch.setattr(host.shutil, 'which', lambda name: str(python))
    return site


def test_real_python_import_and_missing_dependency(isolated_python, tmp_path, monkeypatch):
    shadow = tmp_path / 'shadow'; shadow.mkdir()
    (shadow / 'pytest.py').write_text('raise AssertionError("unreviewed project module")\n')
    monkeypatch.setenv('PYTHONPATH', str(shadow))
    monkeypatch.chdir(shadow)
    assert host.probe_validation_python([]) == {'missing': [], 'broken': []}
    assert host.probe_validation_python(['pytest']) == {'missing': ['pytest'], 'broken': []}
    with pytest.raises(package.MissingValidationDependencies) as error:
        native.verify_validation_dependencies({'dependencies': ['pytest']})
    assert package.refusal_details(error.value, 'unknown')['missing_dependencies'] == ['pytest']
    installed = isolated_python / 'pytest.py'
    installed.write_text('raise RuntimeError("sensitive import detail")\n')
    assert host.probe_validation_python(['pytest']) == {'missing': [], 'broken': ['pytest']}
    with pytest.raises(package.PackageError) as error:
        native.verify_validation_dependencies({'dependencies': ['pytest']})
    details = package.refusal_details(error.value, 'unknown')
    assert details['refusal_code'] == 'VALIDATION_DEPENDENCY_IMPORT_FAILED'
    assert details['refusal_stage'] == 'validation-preflight'
    assert 'sensitive' not in str(details)
    installed.write_text('import missing_transitive_dependency\n')
    assert host.probe_validation_python(['pytest']) == {'missing': [], 'broken': ['pytest']}
    installed.write_text('print("noise that must not leak")\n')
    assert host.probe_validation_python(['pytest']) == {'missing': [], 'broken': []}
    native.verify_validation_dependencies({'dependencies': ['pytest']})


@pytest.mark.parametrize('path', [None, 'relative/python3'])
def test_unavailable_or_relative_python_refused(monkeypatch, path):
    monkeypatch.setattr(host.shutil, 'which', lambda name: path)
    with pytest.raises(host.ValidationPythonUnavailable) as error:
        native.verify_validation_dependencies({'dependencies': []})
    assert package.refusal_details(error.value, 'unknown')['refusal_code'] == 'VALIDATION_PYTHON_UNAVAILABLE'


@pytest.mark.parametrize('result', [
    SimpleNamespace(returncode=3, stdout=b''),
    SimpleNamespace(returncode=0, stdout=b'private secret'),
    SimpleNamespace(returncode=0, stdout=b'{"missing":[],"missing":[],"broken":[]}'),
    SimpleNamespace(returncode=0, stdout=b'{"missing":["other"],"broken":[]}'),
    SimpleNamespace(returncode=0, stdout=b'{"missing":["pytest"],"broken":["pytest"]}'),
    SimpleNamespace(returncode=0, stdout=b' ' * 4097),
])
def test_probe_result_must_be_strict_and_reviewed(monkeypatch, result):
    monkeypatch.setattr(host.shutil, 'which', lambda name: sys.executable)
    calls = []
    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return result
    monkeypatch.setattr(host.subprocess, 'run', run)
    with pytest.raises(host.ValidationPythonUnavailable) as error:
        native.verify_validation_dependencies({'dependencies': ['pytest']})
    details = package.refusal_details(error.value, 'unknown')
    assert details['refusal_code'] == 'VALIDATION_PYTHON_PROBE_FAILED'
    assert details['refusal_stage'] == 'validation-preflight'
    assert 'secret' not in str(details)
    assert len(calls) == 1
    argv, kwargs = calls[0]
    assert argv[:4] == [sys.executable, '-I', '-B', '-c'] and argv[5:] == ['pytest']
    assert kwargs['timeout'] == 15 and kwargs['stderr'] == subprocess.DEVNULL


@pytest.mark.parametrize('failure', [OSError('private'), subprocess.TimeoutExpired('private', 15)])
def test_probe_execution_failure_is_bounded(monkeypatch, failure):
    monkeypatch.setattr(host.shutil, 'which', lambda name: sys.executable)
    def fail(*args, **kwargs):
        raise failure
    monkeypatch.setattr(host.subprocess, 'run', fail)
    with pytest.raises(host.ValidationPythonUnavailable) as error:
        host.probe_validation_python([])
    assert package.refusal_details(error.value, 'unknown')['refusal_code'] == 'VALIDATION_PYTHON_PROBE_FAILED'
    assert 'private' not in str(error.value)


@pytest.mark.parametrize('dependencies', [['unknown'], ['pytest', 'pytest'], ['pytest', []], 'pytest'])
def test_reject_unreviewed_dependencies_before_process(monkeypatch, dependencies):
    monkeypatch.setattr(host.subprocess, 'run', lambda *args, **kw: pytest.fail('unexpected child'))
    with pytest.raises(host.ValidationPythonUnavailable):
        host.probe_validation_python(dependencies)


def test_recipe_has_interpreter_gate_without_extra_test(monkeypatch, tmp_path):
    profile = recipe_profile()
    manifest = {'source': {'repository': 'Mikeyphw/IceravenX', 'source_sha': 'a'*40},
                'plan': package.validation_profile(profile, 'Mikeyphw/IceravenX', [])}
    # Exact required recipe files, no actual git execution needed here.
    payload = {'tools/qa.py': b'pass\n', 'tests/test_value.py': b'pass\n'}
    from devtool import launcher_v4_author
    monkeypatch.setattr(launcher_v4_author, '_git_bytes', lambda *args, **kw: b'')
    calls = []
    monkeypatch.setattr(host, 'probe_validation_python', lambda names: calls.append(names) or {'missing': [], 'broken': []})
    result = native.verify_profile_source(tmp_path, manifest, payload, profile, dependencies=False)
    assert not calls and result['local_required'] == len(package.recipe_tests(profile, 'Mikeyphw/IceravenX'))
    assert native.verify_profile_source(tmp_path, manifest, payload, profile) == result
    assert calls == [[]]


def test_observation_discovery_is_not_import_proof(monkeypatch):
    original = importlib.util.find_spec
    def broken(name):
        if name == 'rich':
            raise ValueError('unavailable discovery')
        return original(name)
    monkeypatch.setattr(importlib.util, 'find_spec', broken)
    monkeypatch.setattr(host, 'probe_validation_python', lambda *args: pytest.fail('read-only discovery started a child'))
    result = host.observe()
    assert result['dependencies']['rich'] is False
    assert result['dependency_observation'] == 'MODULE_DISCOVERY_ONLY'
    assert result['device_qualified'] is False


def test_filesystem_probe_reports_independent_negative_capabilities(tmp_path, monkeypatch):
    private = tmp_path / 'private'; private.mkdir(mode=0o700)
    real_fsync = os.fsync
    def deny_directory(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError('directory fsync unsupported')
        return real_fsync(fd)
    def deny(*args):
        raise PermissionError('unsupported')
    monkeypatch.setattr(os, 'fsync', deny_directory)
    monkeypatch.setattr(os, 'replace', deny)
    monkeypatch.setattr(os, 'link', deny, raising=False)
    result = host.probe_publication(private)
    assert result == {'hardlink': 'REFUSED', 'atomic_replace': False,
                      'exclusive_publication': False, 'directory_fsync': False}
    assert not list(private.iterdir())
    # Negative observation is not permission to publish without durability.
    source = private/'original'; source.write_bytes(b'original')
    destination = private/'output'
    with pytest.raises(OSError):
        host.publish_exclusive(source, destination, host.file_digest(source))
    assert source.read_bytes() == b'original' and not destination.exists()
