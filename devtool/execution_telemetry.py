"""Bounded read-only projection of native tracker and EXO execution evidence.

The runner still owns command results, the report parser owns test acceptance,
and the existing execution store owns node/process identities.  This module
never starts a renderer, reads a remote provider, or writes execution state.
"""
from __future__ import annotations

import math
from typing import Any, Mapping

from .core.execution_state import ExecutionSnapshot
from .m6_live import safe

_TEXT = ('command', 'target', 'phase_name', 'phase_label', 'unit_label',
         'current_task', 'current_test', 'failed_task', 'detail', 'startup_state')
_NUMBERS = ('completed', 'total', 'percent', 'tests_passed', 'tests_failed',
            'tests_skipped', 'tests_total', 'test_assemblies', 'warnings', 'errors',
            'requested_task_count', 'dependency_task_count', 'task_execution_count',
            'task_completed_count', 'task_resume_count', 'rejected_events',
            'phase_index', 'phase_total', 'target_phase_index', 'target_phase_total')


def _count(value: Any) -> int | float | None:
    # bool is not a count. Do not invent a zero for absent/nonfinite evidence.
    if type(value) is int and 0 <= value <= 2**63 - 1:
        return value
    if type(value) is float and math.isfinite(value) and 0 <= value <= 2**63 - 1:
        return int(value) if value.is_integer() else value
    return None


def tracker_projection(snapshot: Mapping[str, Any], *, output_detail: str | None = None,
                       output_observed: bool = False) -> dict[str, Any]:
    value = {k: safe(snapshot[k], limit=240) for k in _TEXT
             if isinstance(snapshot.get(k), str) and snapshot[k]}
    value.update({k: n for k in _NUMBERS if (n := _count(snapshot.get(k))) is not None})
    if type(snapshot.get('returncode')) is int:
        value['returncode'] = snapshot['returncode']
    # Compatibility progress may finalize a known count on process exit.
    # Keep measured work distinct from that synthetic terminal presentation.
    if snapshot.get('progress_finalization') == 'process-exit':
        value.pop('completed', None)
        value.pop('percent', None)
        for key in ('completed', 'percent'):
            if (n := _count(snapshot.get('measured_' + key))) is not None:
                value[key] = n
    if value.get('total', 0) <= 0:
        value.pop('total', None)
    if value.get('percent', 0) > 100:
        value.pop('percent', None)
    if value.get('total') is not None and value.get('completed', 0) > value['total']:
        # A changing denominator or malformed input is not measured completion.
        value.pop('total', None)
        value.pop('percent', None)
    if output_observed:
        # Tracker detail/task strings can originate from raw stdout. A private
        # key body must not reappear through a second, stateless view channel.
        value['detail'] = output_detail or 'Output redacted'
        for key in ('current_task', 'current_test', 'failed_task'):
            if output_detail is None:
                value.pop(key, None)
    return value


def execution_projection(snapshot: ExecutionSnapshot | None, *, run_id: str,
                         node_id: str, process_id: str) -> dict[str, Any]:
    """Select the current command's actual node, children and process attempt."""
    if snapshot is None or snapshot.run_id != run_id:
        return {}
    node = snapshot.node(node_id)
    if node is None:
        return {}
    # Limit rows to the actual current parent, not another parallel target or
    # historical attempt. Retain active rows first; no unbounded view copies.
    children = [n for n in snapshot.nodes if n.parent_id == node_id]
    children.sort(key=lambda n: n.status != 'running')
    rows = []
    for child in children[:12]:
        row = {'name': safe(child.label, limit=140), 'status': child.status,
               'id': child.node_id}
        for key, count in (('completed', child.progress.current), ('total', child.progress.total)):
            if (n := _count(count)) is not None:
                row[key] = n
        rows.append(row)
    result: dict[str, Any] = {'run_id': run_id, 'node_id': node_id,
                             'child_stages': rows, 'observed_children': len(children)}
    proc = next((p for p in snapshot.processes
                 if p.process_id == process_id and p.node_id == node_id), None)
    if proc is not None:
        result.update(process_id=proc.process_id, pid=proc.pid,
                      process_status=proc.status, process_started_at=proc.started_at)
        if proc.exit_code is not None:
            result['process_exit_code'] = proc.exit_code
        if proc.log_path:
            result['log_path'] = safe(proc.log_path, limit=240)
    return result
