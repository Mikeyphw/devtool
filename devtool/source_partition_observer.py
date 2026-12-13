"""Pytest observer for QRE20. Loaded explicitly, never as an auto-loaded plugin."""
from __future__ import annotations

import json
from pathlib import Path


class Observer:
    def __init__(self, output):
        self.output = Path(output)
        self.stream = (self.output / 'events.jsonl').open('x', encoding='utf-8')

    def emit(self, kind, **fields):
        self.stream.write(json.dumps({'kind': kind, **fields}, sort_keys=True,
                                     allow_nan=False) + '\n')
        self.stream.flush()

    def pytest_collection_finish(self, session):
        # This hook runs after all collection modification hooks. Use its
        # actual selected roster, not names parsed from terminal output.
        self.emit('collection', nodes=[item.nodeid for item in session.items])
        for item in session.items:
            item.user_properties.append(('qre20.nodeid', item.nodeid))

    def pytest_deselected(self, items):
        self.emit('deselected', nodes=[item.nodeid for item in items])

    def pytest_collectreport(self, report):
        if report.failed or report.skipped:
            self.emit('collect-report', node=report.nodeid, outcome=report.outcome,
                      reason=str(report.longrepr))

    def pytest_runtest_logreport(self, report):
        # pytest-subtests and the native pytest 9 subtest plugin emit separate
        # reports. Do not let these count as primary test-case calls.
        subtest = type(report).__name__ == 'SubtestReport'
        self.emit('subtest' if subtest else 'phase', node=report.nodeid,
                  phase=report.when, outcome=report.outcome,
                  duration=report.duration,
                  reason=str(report.longrepr) if report.outcome != 'passed' else None,
                  xfail=getattr(report, 'wasxfail', None),
                  context=str(getattr(report, 'context', '')) if subtest else None)

    def pytest_sessionfinish(self, session, exitstatus):
        self.emit('finish', exit_code=int(exitstatus))
        self.stream.close()
