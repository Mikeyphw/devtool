"""Native-owned Git advertisement guard for a non-force reviewed successor push.

The hook compares the actual receive-pack advertisement used by Git to the
reviewed old object. Git then sends that old object in its normal ref update;
its server-side compare-and-swap and fast-forward rules remain authoritative.
No repository/user/package hook is executed and no force/lease flag is used.
"""
from __future__ import annotations

from pathlib import Path
import os
import re
import sys

from .native_refusal import NativeValueRefusal


def install(directory: Path, branch: str, old: str, new: str) -> Path:
    ref = 'refs/heads/'+branch
    if (not all(re.fullmatch(r'[0-9a-f]{40}', x) for x in (old, new)) or old == new
            or not re.fullmatch(r'refs/heads/[A-Za-z0-9._/-]+', ref)):
        raise NativeValueRefusal('Invalid reviewed successor push binding', code='REVIEWED_SUCCESSOR_RECONCILIATION_REQUIRED')
    interpreter = os.path.realpath(sys.executable)
    if (not os.path.isabs(interpreter) or not os.path.isfile(interpreter)
            or not os.access(interpreter, os.X_OK) or any(c.isspace() for c in interpreter)
            or len(os.fsencode(interpreter)) > 120):
        raise NativeValueRefusal('Reviewed successor hook interpreter unavailable', code='REVIEWED_SUCCESSOR_RECONCILIATION_REQUIRED')
    directory.mkdir(mode=0o700)
    hook = directory/'pre-push'
    # Constants originate only from validated native session identities; the
    # source is fixed and does not import from the target or execute commands.
    hook.write_text('#!'+interpreter+' -I\nimport sys\n'
                    'rows = sys.stdin.buffer.read(4097).splitlines()\n'
                    f'expected = {tuple(x.encode() for x in (new, ref, old))!r}\n'
                    'fields = rows[0].split() if len(rows) == 1 else []\n'
                    'if len(fields) != 4 or tuple(fields[1:]) != expected:\n'
                    '    sys.stderr.write("Reviewed successor remote advertisement differs; no push\\n")\n'
                    '    sys.exit(1)\n', encoding='utf-8')
    hook.chmod(0o700)
    return directory
