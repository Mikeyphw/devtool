"""Regression for exact terminal JSON framing after native Rich Live cleanup."""
import json
import os
from pathlib import Path
import sys

import pexpect
import pytest


@pytest.mark.parametrize("exit_code", [0, 2, 7])
def test_real_lifecycle_terminal_result_starts_on_a_clean_line(tmp_path, exit_code):
    root = Path(__file__).resolve().parents[1]
    code = r'''
import json, sys, termios
from pathlib import Path
from devtool.core.events.bus import EventBus
from devtool.lifecycle_live import lifecycle_display
from devtool.live_controller import ForegroundLiveController
from devtool.native_lifecycle_events import LifecycleObservation
from tests.test_tlo_m33_lifecycle_plan import plan, flags
fd=sys.stdin.fileno(); before=termios.tcgetattr(fd)
obs=LifecycleObservation(plan(Path(sys.argv[1]),args=flags(action='lifecycle',approve_apply=True,approve_remote=True)),bus=EventBus())
rc=int(sys.argv[2])
with lifecycle_display(obs), obs:
    assert obs.presentation is not None and obs.presentation.live_active
    obs.observed('apply')
    obs.finish(rc)
assert ForegroundLiveController._active is None
assert obs.presentation is None and termios.tcgetattr(fd)==before
print(json.dumps({'exit_code':rc,'schema':'terminal-framing-fixture'}),flush=True)
raise SystemExit(rc)
'''
    env = {**os.environ, "PYTHONPATH": str(root), "HOME": str(tmp_path),
           "TERM": "xterm-256color", "COLORTERM": "truecolor", "PYTHONDONTWRITEBYTECODE": "1"}
    for key in ("CI", "NO_COLOR", "CLICOLOR", "DEVTOOL_EXECUTION_PRESENTATION", "DEVTOOL_JOB_UI", "DEVTOOL_RICH_LIVE"):
        env.pop(key, None)
    child = pexpect.spawn(sys.executable, ["-B", "-c", code, str(tmp_path), str(exit_code)],
                          env=env, encoding=None, timeout=20, dimensions=(30, 100))
    try:
        child.expect(pexpect.EOF)
        log = child.before
        child.close()
        assert child.exitstatus == exit_code
        assert b"\x1b[?25l" in log and b"\x1b[?25h" in log and b"\x1b[2K" in log
        # Do not strip escape bytes, search for a JSON suffix, or reinterpret a bad result.
        line = [row.rstrip(b"\r") for row in log.split(b"\n") if row.strip()][-1]
        assert json.loads(line) == {"exit_code": exit_code, "schema": "terminal-framing-fixture"}
    finally:
        if child.isalive():
            child.close(force=True)
