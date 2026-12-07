"""Native failure diagnosis is read-only, source bound and never approves replay."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from devtool import launcher_v4_author as author, launcher_v4_package as p
from devtool.launcher_v4_install import build
from test_launcher_v4_declarative import ROOT, git, target_for, runtime  # noqa: F401
from test_nls02_native_deletion import candidate


@pytest.mark.parametrize('mask', [0o022, 0o077])
def test_native_failure_doctor(tmp_path, runtime, mask):  # noqa: F811
    repo, config, gone, _ = candidate(tmp_path, runtime, fail=True)
    raw = author.author(repo, runtime, config)
    archive = tmp_path / 'package.zip'; archive.write_bytes(raw)
    executable = tmp_path / 'launcher.pyz'; executable.write_bytes(build(ROOT))
    target = target_for(tmp_path, repo, config)
    env = dict(os.environ, DEVTOOL_XDG_DIR=str(tmp_path/'native-state'),
               XDG_STATE_HOME=str(tmp_path/'state'), XDG_DATA_HOME=str(tmp_path/'data'),
               PATH=str(Path(sys.executable).parent)+os.pathsep+os.environ['PATH'],
               PYTEST_ADDOPTS='--color=yes')
    common = ['--package',str(archive),'--sha256',p.sha(raw),'--repo',str(target),
              '--runtime',str(runtime),'--runtime-commit',config['runtime_commit'],
              '--runtime-tree',config['runtime_tree'],'--json']
    def run(action, *flags):
        result = subprocess.run([sys.executable,'-I','-B',str(executable),action,*common,*flags],
                                env=env,capture_output=True,text=True,timeout=240,umask=mask)
        return result.returncode, json.loads(result.stdout)['native']['data']
    rc, result = run('lifecycle','--approve-apply')
    assert rc == 1, result
    assert git(target,'rev-parse','HEAD') == config['base_commit']
    assert not git(target,'status','--porcelain')
    diag = result['apply_failure']
    assert diag['status'] == 'NATIVE_FAILURE_OBSERVED', diag
    assert diag['failure_kind'] == 'test_failure', diag
    assert diag['tests_failed'] == 1 and diag['tests_passed'] == 0, diag
    assert diag['failed_test'] == 'tests/test_value.py::test_value', diag
    assert diag['rollback_receipt_recorded'] and diag['rollback_current_verified'], diag
    assert diag['retry_preflight_ready'] and diag['retry_authorized'] is False, diag
    assert 'intentional rollback fixture' not in json.dumps(diag)
    rc, result = run('diagnose')
    assert rc == 0 and result['apply_failure'] == diag, result
    (target/gone[0]).write_bytes(b'owner edit')
    rc, result = run('diagnose')
    dirty = result['apply_failure']
    assert dirty['history_id'] == diag['history_id'] and dirty['transaction_id'] == diag['transaction_id'], dirty
    assert dirty['failed_test'] == diag['failed_test'] and dirty['tests_failed'] == 1, dirty
    assert dirty['rollback_receipt_recorded'] and not dirty['rollback_current_verified'], dirty
    assert not dirty['retry_preflight_ready'] and not dirty['retry_authorized'], dirty
    assert (target/gone[0]).read_bytes() == b'owner edit'
    # Tampered, unreviewed names cannot become a trusted testcase identity.
    log, = (tmp_path/'native-state'/'logs').glob('*.log')
    from devtool.launcher_v4_failure import _ANSI
    original = _ANSI.sub('', log.read_text())
    forged = original.replace('tests/test_value.py::test_value', 'tests/test_value.py::test_unreviewed')
    assert original != forged
    log.write_text(forged)
    _, result = run('diagnose')
    assert result['apply_failure']['tests_failed'] == 1
    assert 'failed_test' not in result['apply_failure']
    assert not result['apply_failure']['retry_preflight_ready']
