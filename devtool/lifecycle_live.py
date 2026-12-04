"""Invocation-scoped M6 projection of the existing native lifecycle journal.

Native children keep exclusive real terminal ownership during handoff. The
parent retains its viewport and exact native attempt across every return. No
new scheduler, provider reads, polling, replay, or qualification authority.
"""
from __future__ import annotations

from contextlib import contextmanager
import sys

from .m6_live import OverlayLiveProjection
from .native_lifecycle_events import active_observation, presentation_snapshot


class LifecycleLiveProjection(OverlayLiveProjection):
    def __init__(self, observation, **kwargs):
        self.observation = observation
        binding = observation.binding
        super().__init__(source={**{key: binding[key] for key in
                                    ('repository', 'branch', 'source_sha', 'runtime_sha')},
                                 'artifact_sha256': binding['package_sha256'],
                                 'run_id': observation.run_id,
                                 'lifecycle_observation': True}, **kwargs)
        self._last_sequence = -1
        self._handoff_depth = 0
        self._node_states = {}

    def _native_rows(self):
        snapshot = self.observation.bus.execution_store.snapshot(self.observation.run_id)
        if snapshot is None or snapshot.run_id != self.observation.run_id:
            return []
        projection = presentation_snapshot(snapshot)
        self.data['execution_sequence'] = projection['sequence']
        rows = []
        for node in projection['nodes']:
            row = {**node, 'id': ('lifecycle', snapshot.run_id, node['node_id']),
                   'run_id': snapshot.run_id}
            rows.append(row)
            if node['status'] == 'succeeded':
                proof = node['receipt']
                if (node['name'] == 'session' and proof.get('session_id') and proof.get('commit')
                        and proof.get('native_apply_state') == 'COMMITTED'
                        and proof.get('transaction_status') == 'completed'
                        and proof.get('validation_status') in ('ok', 'passed', 'success')):
                    self.data.update(session_id=proof['session_id'], commit=proof['commit'],
                                     native_apply_state='COMMITTED')
                    if proof.get('transaction_id'):
                        self.data['transaction_id'] = proof['transaction_id']
            state = node['status']
            if self._node_states.get(node['node_id']) != state:
                self._node_states[node['node_id']] = state
                if node['started_at'] or node['finished_at']:
                    self._event(node['name'], state, {'at': node['finished_at'] or node['started_at']})
            if node['name'] in ('deliver', 'required-ci', 'ci24') and not node['parent_id']:
                key = {'deliver': 'remote_state', 'required-ci': 'required_ci_state', 'ci24': 'ci24_state'}[node['name']]
                self.data[key] = node['status']
        if snapshot.status in ('succeeded', 'failed', 'cancelled', 'blocked'):
            self.data['native_exit'] = snapshot.exit_code
            self.data['completion_status'] = snapshot.status
            if not self._finished:
                self._finished = True
                self.focus = 'evidence'
        return rows

    def refresh_observation(self):
        if not self.enabled or self._broken or not self.foreground() or self._handoff_depth:
            return
        try:
            snapshot = self.observation.bus.execution_store.snapshot(self.observation.run_id)
            if snapshot is not None and snapshot.last_sequence != self._last_sequence:
                self._last_sequence = snapshot.last_sequence
                # After an exceptional child return, the next observed native
                # boundary (including terminal failure) may reacquire safely.
                if not self.live_active:
                    from .live_controller import ForegroundLiveController
                    if ForegroundLiveController._active is None:
                        self.start()
                self._refresh(force=snapshot.status in ('succeeded', 'failed', 'cancelled', 'blocked'))
        except Exception as exc:
            self._warn(exc)


@contextmanager
def lifecycle_display(observation):
    """Only admitted interactive invocations acquire the parent Live lease."""
    view = None
    try:
        from .delivery_rich import terminal_rich_enabled
        if terminal_rich_enabled():
            view = LifecycleLiveProjection(observation, enabled=True)
            observation.presentation = view
            view.start()
    except Exception as exc:
        print('M6_PRESENTATION_WARNING '+type(exc).__name__+'; native execution/result unaffected', file=sys.stderr, flush=True)
    try:
        yield
    finally:
        observation.presentation = None
        if view is not None:
            view.close()


def lifecycle_notice(message):
    observation = active_observation()
    view = observation.presentation if observation is not None else None
    if view is None or not view.live_active or view._broken:
        return False
    try:
        view.notice(message)
        # Use the same console so Rich can preserve the native status line
        # above the existing frame instead of overwriting it.
        from rich.text import Text
        view.console.print(Text(message))
        return True
    except Exception as exc:
        view._warn(exc)
        return False


@contextmanager
def native_terminal_handoff():
    """Yield to existing native terminal consumers, preserving the parent view."""
    observation = active_observation()
    view = observation.presentation if observation is not None else None
    if view is None:
        yield
    else:
        view._refresh()
        view._handoff_depth += 1
        try:
            with view.suspended():
                yield
        finally:
            view._handoff_depth -= 1
