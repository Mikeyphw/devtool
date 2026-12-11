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
                elif (node['name']=='session' and proof.get('reviewed_merge') is True
                      and proof.get('session_id') and proof.get('commit') == self.observation.binding.get('merge_commit')):
                    self.data.update(session_id=proof['session_id'], commit=proof['commit'], reviewed_merge=True)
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
        # The same bounded native frame owns both events and output preview.
        return view.live_active and not view._broken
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


@contextmanager
def ci24_display(*, repository, source_sha, pr_number=None, session_id=None):
    """Retain the parent M6 lease; standalone tracking uses the same projection.

    The native tracker is synchronous and owns the only polling loop. No GET,
    dispatch, credential access or qualification decision is reachable here.
    """
    from .ci24_presentation import project
    from .delivery_rich import terminal_rich_enabled
    from .live_controller import ForegroundLiveController
    from .m6_live import safe
    observation = active_observation()
    view = observation.presentation if observation is not None else None
    owned = False
    if view is None and ForegroundLiveController._active is None and terminal_rich_enabled():
        view = OverlayLiveProjection(source={'repository': repository, 'source_sha': source_sha,
                                             'ci24_tracking': True}, enabled=True)
        view.start()
        owned = True
    if view is None or not view.live_active:
        yield
        return
    context = (repository.casefold(), source_sha, pr_number)
    snapshot = {}
    candidate_verified = False
    view.data['ci24_observation'] = snapshot
    view._ci24_rows = []

    def update(data):
        nonlocal candidate_verified
        if not view.live_active or view._broken:
            return False
        if data.get('redraw') is True:
            view._refresh(force=False)
            return True
        if 'message' in data:
            view.notice(safe(data['message']))
            return True
        if (str(data.get('repository')).casefold(), data.get('source_sha'), data.get('pr_number')) != context:
            return False
        with view._state_lock:
            run = data.get('run_id')
            attempt = data.get('attempt')
            if run != snapshot.get('run_id') or (attempt is not None and snapshot.get('attempt') != attempt):
                snapshot.clear()
                candidate_verified = False
                view._ci24_rows = []
            if 'provider_state' in data and 'jobs' not in data and 'archives' not in data:
                # A fresh native run observation revokes prior qualification display.
                snapshot.pop('receipt_state', None)
                snapshot.pop('archive_progress', None)
                snapshot.pop('provider_conclusion', None)
                for key in tuple(snapshot):
                    if key.startswith('efficiency_'):
                        snapshot.pop(key, None)
                snapshot['exact_verified'] = False
                candidate_verified = False
                view._ci24_rows = []
            if 'receipt_state' in data:
                # Every new receipt supersedes every earlier telemetry projection.
                for key in tuple(snapshot):
                    if key.startswith('efficiency_'):
                        snapshot.pop(key, None)
            snapshot.update({k: v for k, v in data.items() if k not in ('jobs', 'repository', 'archives') and v is not None})
            snapshot['session_id'] = session_id
            if 'exact_verified' in data:
                candidate_verified = data['exact_verified'] is True
                if session_id is not None and candidate_verified:
                    # The tracker receipt is not yet the parent session's
                    # exact-source acceptance. Its final guard must return.
                    snapshot['exact_verified'] = False
                    snapshot['receipt_state'] = 'TRACKER_VERIFIED_SESSION_RECHECK_PENDING'
            if 'jobs' in data:
                view._ci24_rows = [{'name': 'CI24 · ' + safe(j['name'], limit=150),
                    'id': ('ci24-job', run, attempt, j['id']),
                    'status': 'observed', 'provider_status': safe(j.get('conclusion') or j.get('status')),
                    'attempt': attempt, 'provider_job_id': j['id']} for j in data['jobs']]
            if 'archives' in data:
                done, total = data['archives']
                if type(done) is int and type(total) is int and 0 <= done <= total:
                    snapshot['archive_progress'] = f'{done}/{total}'
            view._event('CI24 native observation', 'observed')
        view._refresh()
        return True

    try:
        with project(update), view.file_navigation():
            yield
        if session_id is not None and candidate_verified:
            with view._state_lock:
                snapshot['exact_verified'] = True
                snapshot['receipt_state'] = 'PASS_CI24_VERIFIED'
            view._refresh()
    except BaseException:
        with view._state_lock:
            snapshot['exact_verified'] = False
            snapshot['receipt_state'] = 'OBSERVATION_INTERRUPTED_OR_FAILED'
            for key in tuple(snapshot):
                if key.startswith('efficiency_'):
                    snapshot.pop(key, None)
        view._refresh()
        raise
    finally:
        if owned:
            view.close()
