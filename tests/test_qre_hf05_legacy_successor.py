"""Historical unpinned delivery journals must remain immutable and verifiable."""
import hashlib

import pytest

from devtool import delivery_session as ds, launcher_v4_merge as route
from devtool import reviewed_merge_successor as successor
from tests.test_qre_hf04_reviewed_successor import advance, _admit  # noqa: F401
from tests.test_launcher_v4_reviewed_merge import args, attested, carrier  # noqa: F401
from tests.test_native_merge_delivery import git, merge  # noqa: F401


def legacy_session(c):
    m = c.m
    root = c.dest.parent / 'legacy' / 'devtool' / 'delivery' / 'sessions'
    old = ds.start(c.dest, base='main', state_root=root)
    assert old['base_sha'] is None
    sid = old['id']
    push_key = f"{m['repository']}:refs/heads/{m['branch']}:{m['upstream_commit']}"
    pr_key = hashlib.sha256(f"{m['repository']}:main:{m['repository']}:{m['branch']}:{m['upstream_commit']}".encode()).hexdigest()
    # Native journal creation/confirmation, controlled provider evidence only.
    ds.record_intent(sid, 'push', push_key, approved=True, state_root=root)
    ds.confirm_intent(sid, 'push', push_key, {'head_sha':m['upstream_commit']}, state_root=root)
    ds.record_intent(sid, 'pr_create', pr_key, approved=True, state_root=root)
    ds.confirm_intent(sid, 'pr_create', pr_key, {'head_sha':m['upstream_commit'],'pr_number':85}, state_root=root)
    historical = git(c.dest, 'merge-base', m['base_commit'], m['upstream_commit'])
    ds.record_pr_observation(sid, {'number':85, 'head_sha':m['upstream_commit'], 'head':m['branch'],
        'base':'main', 'base_sha':historical, 'url':f"https://github.com/{m['repository']}/pull/85",
        'head_repository':m['repository'], 'base_repository':m['repository']}, state_root=root)
    return ds._path(root,sid)


def test_legacy_null_pin_native_lifecycle(advance):
    c = advance
    journal = legacy_session(c)
    before = journal.read_bytes()
    original = ds._read(journal)
    assert original['base_sha'] is None and original['pr']['base_sha']
    assert successor.preview(c.dest,c.m) is None
    assert route.execute_merge(args(c,'diagnose','--primary',str(c.primary)),c.pkg)[1]['snapshot_only']
    with pytest.raises(ValueError,match='approval'):
        route.execute_merge(args(c,'lifecycle','--primary',str(c.primary),'--approve-apply'),c.pkg)
    assert journal.read_bytes() == before
    assert git(c.dest,'rev-parse','HEAD') == c.m['upstream_commit']
    admitted = _admit(c)
    assert admitted['reviewed_predecessor'] == {'session_id':original['id'],
        'sha256':original['integrity_sha256'],'head_sha':original['head_sha']}
    assert admitted['base_sha'] == c.m['base_commit']
    assert admitted['remote_verified'] is False and admitted['release_qualified'] is False
    assert journal.read_bytes() == before
    again = route.execute_merge(args(c,'lifecycle'),c.pkg)[1]
    assert again['session']['id'] == admitted['id'] and not again['operation_replayed']
    assert journal.read_bytes() == before


@pytest.mark.parametrize('case', ['no-pr','null-base','bad-base','main-only','source-only',
    'wrong-head','wrong-pr','wrong-branch','wrong-url','wrong-repo','unverified-push',
    'wrong-push-proof','wrong-push-key','wrong-pr-proof','wrong-pr-key','unresolved','bad-top-pin'])
def test_legacy_null_pin_refuses_unproven_identity(advance, case):
    c = advance
    path = legacy_session(c)
    row = ds._read(path)
    pr = row['pr']
    if case == 'no-pr': row.pop('pr')
    elif case == 'null-base': pr['base_sha'] = None
    elif case == 'bad-base': pr['base_sha'] = 'HEAD'
    elif case == 'main-only': pr['base_sha'] = c.m['base_commit']
    elif case == 'source-only': pr['base_sha'] = c.m['upstream_commit']
    elif case == 'wrong-head': pr['head_sha'] = c.m['base_commit']
    elif case == 'wrong-pr': pr['number'] = 86
    elif case == 'wrong-branch': pr['head'] = 'other'
    elif case == 'wrong-url': pr['url'] += '/other'
    elif case == 'wrong-repo': pr['base_repository'] = 'other/repo'
    elif case == 'unverified-push': row['remote_verified'] = False
    elif case == 'wrong-push-proof': row['intents'][0]['evidence']['head_sha'] = c.m['base_commit']
    elif case == 'wrong-push-key': row['intents'][0]['key_sha256'] = '1'*64
    elif case == 'wrong-pr-proof': row['intents'][1]['evidence']['pr_number'] = 86
    elif case == 'wrong-pr-key': row['intents'][1]['key_sha256'] = '2'*64
    elif case == 'unresolved': row['intents'][1]['state'] = 'unresolved'
    elif case == 'bad-top-pin': row['base_sha'] = '1'*40
    ds._write(path,row)
    before = path.read_bytes()
    with pytest.raises(ValueError): successor.preview(c.dest,c.m)
    assert path.read_bytes() == before
    assert git(c.dest,'rev-parse','HEAD') == c.m['upstream_commit']
