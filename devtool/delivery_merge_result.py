"""Private result channel for the installed native merge continuation.

The terminal remains native-owned. This channel is optional evidence, never an
approval, a transaction journal, or a second mutation/qualification authority.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat

RESULT_ENV = 'DEVTOOL_NATIVE_MERGE_RESULT_PATH'
RESULT_NAME = 'native-merge-result.json'
MAX_RESULT = 1024 * 1024


def merge_exit(operation: str, payload: dict) -> int:
    if operation == 'merge-plan':
        return 0 if payload['state'] in ('MERGED_VERIFIED', 'MERGE_PLAN_REQUIRES_FRESH_QUALIFICATION') else 2
    if operation in ('merge', 'merge-status'):
        return 0 if payload['state'] == 'MERGED_VERIFIED' else 2
    if operation == 'postmerge':
        return 0 if payload.get('postmerge_policy_qualified') is True else 2
    raise ValueError('Unknown merge result operation')


def publish_merge_result(operation: str, root: Path, payload: dict, rc: int) -> bool:
    """Publish once to a fresh, private runner directory; never mask native rc."""
    raw_path = os.environ.pop(RESULT_ENV, None)
    if not raw_path:
        return False
    try:
        path = Path(raw_path)
        parent = path.parent
        if (not path.is_absolute() or '..' in path.parts or path.name != RESULT_NAME
                or not parent.name.startswith('ordenator-')
                or any(p.is_symlink() for p in (path, *path.parents))
                or parent.resolve(strict=True) != parent
                or parent.is_relative_to(root.resolve()) or root.resolve().is_relative_to(parent)):
            return False
        info = parent.stat()
        if info.st_uid != os.geteuid() or not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077:
            return False
        raw = json.dumps({'schema': 'devtool.native-merge-result.v1', 'action': operation,
                          'exit_code': rc, 'repo': str(root), 'data': payload},
                         sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')
        if len(raw) > MAX_RESULT:
            return False
        # Do not follow a substituted parent or overwrite another result.
        directory = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            opened = os.fstat(directory)
            if (opened.st_dev, opened.st_ino, opened.st_uid, opened.st_mode) != (info.st_dev, info.st_ino, info.st_uid, info.st_mode):
                return False
            fd = os.open(path.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=directory)
            with os.fdopen(fd, 'wb') as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            return True
        finally:
            os.close(directory)
    except (OSError, ValueError, TypeError):
        return False
