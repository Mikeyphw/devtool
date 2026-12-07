import json
import os

import pytest

from devtool.delivery_merge_result import RESULT_ENV, RESULT_NAME, merge_exit, publish_merge_result


@pytest.mark.parametrize('action,state,qualified,rc', [
    ('merge-plan', 'MERGE_PLAN_REQUIRES_FRESH_QUALIFICATION', False, 0),
    ('merge-plan', 'MERGE_RECONCILIATION_REQUIRED', False, 2),
    ('merge', 'MERGED_VERIFIED', False, 0),
    ('merge', 'MERGE_RECONCILIATION_REQUIRED', False, 2),
    ('merge-status', 'MERGED_VERIFIED', False, 0),
    ('postmerge', 'POSTMERGE_PUSH_OBSERVED', False, 2),
    ('postmerge', 'POSTMERGE_PUSH_OBSERVED', True, 0),
])
def test_result_exact_exit_and_single_write(tmp_path, monkeypatch, action, state, qualified, rc):
    root = tmp_path / 'repo'; root.mkdir()
    parent = tmp_path / 'ordenator-fixture'; parent.mkdir(mode=0o700)
    path = parent / RESULT_NAME
    payload = {'state': state, 'postmerge_policy_qualified': qualified}
    assert merge_exit(action, payload) == rc
    monkeypatch.setenv(RESULT_ENV, str(path))
    assert publish_merge_result(action, root, payload, rc)
    assert json.loads(path.read_bytes()) == {'schema': 'devtool.native-merge-result.v1',
        'action': action, 'repo': str(root), 'exit_code': rc, 'data': payload}
    assert path.stat().st_mode & 0o777 == 0o600
    before = path.read_bytes()
    monkeypatch.setenv(RESULT_ENV, str(path))
    assert not publish_merge_result(action, root, {}, 2)
    assert path.read_bytes() == before


@pytest.mark.parametrize('creation_umask', [0o022, 0o077])
@pytest.mark.parametrize('fault', ['shared', 'symlink', 'overlap', 'filename', 'oversized', 'absent'])
def test_result_refuses_unsafe_or_absent_channel(tmp_path, monkeypatch, fault, creation_umask):
    root = tmp_path / 'repo'; root.mkdir()
    parent = (root if fault == 'overlap' else tmp_path) / 'ordenator-fixture'
    mode = 0o755 if fault == 'shared' else 0o700
    previous_umask = os.umask(creation_umask)
    try:
        parent.mkdir(mode=mode)
    finally:
        os.umask(previous_umask)
    # mkdir applies the process umask; explicitly construct the intended fault.
    parent.chmod(mode)
    assert parent.stat().st_mode & 0o777 == mode
    path = parent / (RESULT_NAME if fault != 'filename' else 'wrong.json')
    payload = {'x': 'x' * (1024 * 1024) if fault == 'oversized' else 'x'}
    if fault == 'symlink':
        target = tmp_path / 'target'; target.write_text('untouched'); path.symlink_to(target)
    if fault != 'absent':
        monkeypatch.setenv(RESULT_ENV, str(path))
    else:
        monkeypatch.delenv(RESULT_ENV, raising=False)
    assert not publish_merge_result('merge', root, payload, 2)
    if fault == 'symlink':
        assert target.read_text() == 'untouched'
    else:
        assert not path.exists()
