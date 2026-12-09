"""Observe native lifecycle execution in the existing EXO stream (M34).

No operation is dispatched, retried or authorized by this module. Parent
boundary observations and child CLI runs are distinct attempts. Only native
receipts can resolve native-owned stages; absent evidence stays unobserved.
"""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import subprocess
import time

from .core.events import (GraphSealed, NodeDiscovered, NodeFinished, NodeStarted,
                          ProcessExited, ProcessStarted, RunFinished, RunStarted,
                          get_event_bus)
from .core.execution_contract import NodeId, RunId
from .core.execution_subscribers import ExecutionProjectionSubscriber
from .logstore import redact_sensitive_text
from .execution_identity import current as execution_identity

_ACTIVE: ContextVar[LifecycleObservation | None] = ContextVar('native_lifecycle_observation', default=None)
_BOUNDARY: ContextVar[str] = ContextVar('native_lifecycle_boundary', default='')
_COMMAND: ContextVar[NativeProcess | None] = ContextVar('native_lifecycle_process', default=None)
_ID = re.compile(r'[A-Za-z0-9_.:@/-]{1,240}\Z')
_TERMINAL = {'succeeded', 'failed', 'blocked', 'cancelled', 'skipped'}


def _id(value: object) -> str | None:
    return value if isinstance(value, str) and _ID.fullmatch(value) else None


def _exit(exc: BaseException) -> tuple[int, str]:
    if isinstance(exc, KeyboardInterrupt):
        return 130, 'cancelled'
    code = exc.code if isinstance(exc, SystemExit) else getattr(exc, 'returncode', None)
    if type(code) is int:
        return code, 'cancelled' if code in (129, 130, 143, -1, -2, -15) else 'failed'
    return 2, 'blocked'


def _session_metadata(session: dict) -> dict:
    apply = session.get('native_apply') or {}
    return {k: v for k, v in {
        'session_id': _id(session.get('id')), 'commit': _id(session.get('head_sha')),
        'transaction_id': _id(apply.get('transaction_id')),
        'history_id': _id(apply.get('history_id')), 'operation_id': _id(apply.get('operation_id')),
        'artifact_sha256': _id(apply.get('artifact_sha256')),
        'validation_status': _id(apply.get('validation_status')),
        'transaction_status': _id(apply.get('transaction_status')),
        'native_apply_state': _id(apply.get('state')),
    }.items() if v is not None}


def required_ci_metadata(record: dict, sid: str) -> dict:
    """Project exact native evidence only; no provider call or inferred attempts."""
    meta = {'session_id': sid, 'provider_observation': True}
    ci = record.get('ci')
    head = record.get('head_sha')
    if not isinstance(ci, dict) or not isinstance(head, str) or not re.fullmatch(r'[0-9a-f]{40}', head) or ci.get('source_sha') != head:
        return meta
    meta.update(head_sha=head, provider_state=_id(ci.get('state')))
    exact = ci.get('exact_run_evidence')
    runs = exact.get('runs') if isinstance(exact,dict) else None
    rows = []
    for row in runs[:25] if isinstance(runs,list) else []:
        if (isinstance(row,dict) and row.get('source_sha')==head and row.get('source_bound') is True
            and row.get('jobs_scope')=='exact-run-attempt' and all(type(row.get(k)) is int and row[k]>0 for k in ('run_id','attempt','workflow_id'))):
            rows.append({'run_id':row['run_id'],'run_attempt':row['attempt'],'workflow_id':row['workflow_id'],'head_sha':head})
    if rows:
        meta['provider_runs'] = rows
    return meta


def ci24_metadata(receipt: dict, sid: str) -> dict:
    meta = {'session_id':sid,'provider_observation':True}
    for key in ('head_sha','source_sha','source_tree'):
        value = receipt.get(key)
        if isinstance(value,str) and re.fullmatch(r'[0-9a-f]{40}',value):
            meta[key]=value
    run = receipt.get('run_id')
    if type(run) is int and run>0:
        meta['run_id']=run
        proof=receipt.get('verification')
        if isinstance(proof,dict) and proof.get('run_id')==run and type(proof.get('run_attempt')) is int and proof['run_attempt']>0:
            meta['run_attempt']=proof['run_attempt']
    return meta


def presentation_snapshot(snapshot, *, limit: int = 60) -> dict:
    """Bounded, replay-derived presentation, not a second execution store."""
    limit = max(1, min(int(limit), 60))
    rows = []
    for node in snapshot.nodes[-limit:]:
        selected = node.metadata.get('applicability')
        status = node.status
        if status == 'planned':
            status = 'not-selected' if selected == 'not-selected' else 'unknown'
        rows.append({'node_id': node.node_id, 'parent_id': node.parent_id,
                     'name': redact_sensitive_text(node.label)[:160], 'status': status,
                     'exit_code': node.exit_code if node.metadata.get('exit_code_known', True) else None, 'started_at': node.started_at or None,
                     'finished_at': node.finished_at or None,
                     'progress': node.progress.percent,
                     'attempt': node.metadata.get('attempt_id'),
                     'child_run_id': node.metadata.get('child_run_id'),
                     'child_binding': node.metadata.get('child_binding'),
                     'child_journal_sha256': node.metadata.get('child_journal_sha256'),
                     'child_journal_sequence': node.metadata.get('child_journal_sequence'),
                     'time_origin': node.metadata.get('time_origin'),
                     'receipt': {k: node.metadata[k] for k in ('session_id', 'commit', 'transaction_id',
                                  'history_id', 'operation_id', 'run_id', 'run_attempt', 'head_sha', 'validation_step', 'source_tree', 'artifact_sha256', 'provider_runs', 'provider_state', 'source_sha', 'native_apply_state', 'transaction_status', 'validation_status', 'reviewed_merge', 'merge_intent_id', 'merge_plan_sha256')
                                 if k in node.metadata}})
    return {'schema': 'devtool.native-execution-view.v1', 'run_id': snapshot.run_id,
            'sequence': snapshot.last_sequence, 'status': snapshot.status,
            'node_count': len(snapshot.nodes), 'nodes_omitted': max(0, len(snapshot.nodes)-limit),
            'nodes': rows, 'process_count': len(snapshot.processes),
            'processes': [{'process_id': p.process_id, 'node_id': p.node_id, 'pid': p.pid,
                           'status': p.status, 'exit_code': p.exit_code,
                           'started_at': p.started_at or None, 'finished_at': p.finished_at or None,
                           'child_run_id': p.provenance.get('child_run_id')}
                          for p in snapshot.processes[-limit:]]}


class LifecycleObservation:
    def __init__(self, plan, *, directory: Path | None = None, history: Path | None = None, bus=None):
        self.plan = plan
        self.bus = bus or get_event_bus()
        self.run_id = str(RunId.new(prefix='native-lifecycle'))
        self.binding = plan.binding
        self.execution_identity = execution_identity()
        self.nodes = {n.ref.name: n for n in plan.graph.nodes}
        self.start_time = time.monotonic()
        self.degraded = False
        self.command_count = 0
        self.presentation = None
        self.directory = directory
        self.subscriber = (ExecutionProjectionSubscriber(store=self.bus.execution_store,
                            run_id=self.run_id, directory=directory, history_directory=history)
                           if directory is not None else None)

    def emit(self, event) -> None:
        # Telemetry cannot replace native authority or mask an original error.
        try:
            self.bus.publish(event)
        except Exception:
            self.degraded = True
        if self.presentation is not None:
            try:
                self.presentation.refresh_observation()
            except Exception:
                # Rendering failures cannot change the native outcome.
                pass

    def _metadata(self, **extra) -> dict:
        return {'source_commit': self.binding['source_sha'], 'source_tree': self.binding['source_tree'],
                'expected_post_tree': self.binding['expected_post_tree'],
                'runtime_commit': self.binding['runtime_sha'], 'package_sha256': self.binding['package_sha256'],
                'attempt_id': self.run_id,
                **({'execution_identity':self.execution_identity} if self.execution_identity is not None else {}), **extra}

    def __enter__(self):
        self.token = _ACTIVE.set(self)
        if self.subscriber is not None:
            self.bus.subscribe_all(self.subscriber)
        self.emit(RunStarted(run_id=self.run_id, command='native-lifecycle', project=self.binding['repository'],
                             source='native-lifecycle', metadata={
                                 'repository_identity': {'repository': self.binding['repository'],
                                                         'commit': self.binding['source_sha'],
                                                         'tree': self.binding['source_tree']},
                                 'invocation_metadata': self._metadata()}))
        for name, node in self.nodes.items():
            self.emit(NodeDiscovered(run_id=self.run_id, node_id=node.key, label=name,
                       kind='native-lifecycle-stage', depends_on=node.depends_on, source='native-lifecycle',
                       metadata=self._metadata(applicability=node.metadata['applicability'],
                                              stage=name, native_authority=node.metadata['authority'])))
        return self

    def __exit__(self, typ, exc, tb):
        if exc is not None:
            rc, status = _exit(exc)
            self.finish(rc, status=status)
            # Native exceptions still carry their original type, code and cause.
            try:
                exc.execution_ref = self.reference()
            except Exception:
                pass
        elif not self.finished:
            self.finish(2, status='blocked')
        _ACTIVE.reset(self.token)
        if self.subscriber is not None:
            self.bus.unsubscribe_all(self.subscriber)
            self.subscriber.close()
        return False

    finished = False

    def finish(self, rc: int, *, status: str | None = None):
        if self.finished:
            return
        self.emit(GraphSealed(run_id=self.run_id, reason='native observation ended', source='native-lifecycle'))
        self.emit(RunFinished(run_id=self.run_id, status=status or ('succeeded' if rc == 0 else 'failed'),
                              exit_code=rc, duration_seconds=time.monotonic()-self.start_time,
                              source='native-lifecycle'))
        self.finished = True

    def observed(self, stage: str, *, status: str = 'succeeded', rc: int = 0,
                 metadata: dict | None = None, duration: float = 0.0, time_origin: str = 'observed-after-proof'):
        node = self.nodes[stage]
        current = self.bus.execution_store.snapshot(self.run_id)
        existing = current.node(node.key) if current else None
        if existing is not None and existing.status in _TERMINAL:
            # Same node is never completed twice. New attempts have fresh run IDs.
            if existing.status != status or existing.exit_code != rc:
                self.degraded = True
            return
        self.emit(NodeFinished(run_id=self.run_id, node_id=node.key, status=status,
                               exit_code=rc, duration_seconds=duration, source='native-lifecycle',
                               metadata=self._metadata(time_origin=time_origin, **(metadata or {}))))

    @contextmanager
    def boundary(self, stage: str):
        node = self.nodes[stage]
        start = time.monotonic()
        self.emit(NodeStarted(run_id=self.run_id, node_id=node.key, label=stage,
                              kind='native-lifecycle-stage', source='native-lifecycle',
                              metadata=self._metadata(time_origin='observed-call')))
        token = _BOUNDARY.set(node.key)
        try:
            yield lambda **kw: self.observed(stage, duration=time.monotonic()-start,
                                              time_origin='observed-call', **kw)
        except BaseException as exc:
            rc, status = _exit(exc)
            self.observed(stage, status=status, rc=rc, duration=time.monotonic()-start,
                          metadata={'error_type': type(exc).__name__, 'exit_code_known': isinstance(exc, KeyboardInterrupt) or type(getattr(exc, 'returncode', None)) is int}, time_origin='observed-call')
            raise
        finally:
            _BOUNDARY.reset(token)

    def session(self, session: dict, *, applied: bool):
        """Call only after the native session verifier accepts the record."""
        metadata = _session_metadata(session)
        operation = metadata.get('operation_id')
        snap = self.bus.execution_store.snapshot(self.run_id)
        if operation and snap and any(p.provenance.get('child_run_id') == operation for p in snap.processes):
            metadata.update(child_run_id=operation, child_binding='native-receipt')
            if self.directory is not None and re.fullmatch(r'[0-9a-f]{32}',operation):
                child = self.directory.parent/operation
                try:
                    from .core.execution_recovery import recover_event_bus, load_execution_journal
                    journal=child/'execution-events.jsonl'
                    if any(p.is_symlink() for p in (child,journal)) or journal.stat().st_size>64*1024*1024:
                        raise ValueError('unsafe child journal')
                    events, skipped=load_execution_journal(child,run_id=operation)
                    replay, report=recover_event_bus(child,run_id=operation)
                    child_snapshot=replay.execution_store.snapshot(operation)
                    if (skipped or report.unknown_events or child_snapshot is None or
                        [e.sequence for e in events]!=list(range(1,report.last_sequence+1)) or
                        child_snapshot.status!='succeeded' or child_snapshot.exit_code!=0):
                        raise ValueError('unverified child journal')
                    metadata.update(child_journal_sha256=hashlib.sha256(journal.read_bytes()).hexdigest(),
                                    child_journal_sequence=report.last_sequence,child_binding='native-receipt-and-journal')
                except Exception:
                    # Original native receipt still owns the qualification;
                    # absence of telemetry is not evidence of a failure.
                    pass
        if applied:
            # These are receipts of native resolution, not reconstructed start
            # times, test counts, extraction progress, or unobserved hook results.
            if metadata.get('transaction_status') == 'completed' and metadata.get('transaction_id'):
                self.observed('transaction', metadata=metadata)
            if metadata.get('validation_status') in ('ok', 'passed', 'success'):
                self.observed('validate', metadata=metadata)
            if metadata.get('native_apply_state') == 'COMMITTED' and metadata.get('commit'):
                self.observed('commit', metadata=metadata)
            if metadata.get('session_id') and metadata.get('commit') and metadata.get('artifact_sha256'):
                self.observed('publish-result', metadata=metadata)
        self.observed('session', metadata=metadata)
        # Native validation receipts enumerate actual configured steps, even
        # when a legacy child has no execution journal. Keep their own identity
        # and outcome; they do not prove an unobserved PID or start time.
        steps = (session.get('native_apply') or {}).get('validation_steps')
        if applied and isinstance(steps, list):
            parent = self.nodes['validate'].key
            for index, step in enumerate(steps[:64]):
                if not isinstance(step, dict) or type(step.get('returncode')) is not int or type(step.get('skipped')) is not bool:
                    continue
                name = redact_sensitive_text(str(step.get('name') or 'configured validation'))[:160]
                node_id = str(NodeId.dynamic(parent_id=parent, kind='native-validation-receipt', key=name, instance=index))
                meta = {**self._metadata(), **metadata, 'validation_step':index, 'time_origin':'observed-after-proof'}
                if (current := self.bus.execution_store.snapshot(self.run_id)) is not None and current.node(node_id) is not None:
                    continue
                self.emit(NodeDiscovered(run_id=self.run_id,node_id=node_id,parent_id=parent,label=name,
                                         kind='native-validation-receipt',source='native-lifecycle',metadata=meta))
                code = step['returncode']
                status = 'skipped' if step['skipped'] else 'succeeded' if step.get('outcome')=='passed' and code==0 else 'failed'
                self.emit(NodeFinished(run_id=self.run_id,node_id=node_id,parent_id=parent,status=status,
                                       exit_code=code,source='native-lifecycle',metadata=meta))

    def reference(self) -> dict:
        snap = self.bus.execution_store.snapshot(self.run_id)
        if snap is None:
            return {'run_id': self.run_id, 'status': 'UNAVAILABLE'}
        result = {'run_id': self.run_id, 'status': 'DEGRADED' if self.degraded else 'OBSERVED',
                  'view': presentation_snapshot(snap),
                  **({'execution_identity':self.execution_identity} if self.execution_identity is not None else {})}
        if self.directory is not None:
            # The subscriber contains its own failures; never advertise an
            # incomplete or absent projection as a durable replayable stream.
            try:
                path = self.directory/'execution.json'
                if path.stat().st_size > 16*1024*1024:
                    raise ValueError('oversized projection')
                document = json.loads(path.read_bytes())
                journal = self.directory/'execution-events.jsonl'
                if journal.stat().st_size > 64*1024*1024:
                    raise ValueError('oversized journal')
                from .core.execution_recovery import recover_event_bus, load_execution_journal
                events, skipped = load_execution_journal(self.directory, run_id=self.run_id)
                if skipped or [e.sequence for e in events] != list(range(1, snap.last_sequence + 1)):
                    raise ValueError('journal sequence gap')
                replay, report = recover_event_bus(self.directory, run_id=self.run_id)
                restored = replay.execution_store.snapshot(self.run_id)
                if (document['sequence'] != snap.last_sequence or document['execution'] != snap.to_dict() or
                        report.skipped_lines or report.unknown_events or
                        restored is None or restored.to_dict() != snap.to_dict()):
                    raise ValueError('journal replay differs')
                result['journal'] = {'directory': str(self.directory), 'sequence': snap.last_sequence,
                                     'sha256': hashlib.sha256(journal.read_bytes()).hexdigest()}
            except Exception:
                result['status'] = 'DEGRADED'
        return result


def active_observation():
    return _ACTIVE.get()


def boundary(stage: str):
    observer = _ACTIVE.get()
    return observer.boundary(stage) if observer else nullcontext(lambda **kw: None)


@dataclass
class NativeProcess:
    observer: LifecycleObservation
    node_id: str
    stage: str
    child_run_id: str | None
    pid: int | None = None
    process_id: str = ''
    started: float = 0.0
    exited: bool = False
    returncode: int | None = None

    def begin(self, proc):
        self.pid = proc.pid
        self.process_id = f'{self.node_id}:pid:{proc.pid}'
        self.started = time.monotonic()
        self.observer.emit(ProcessStarted(run_id=self.observer.run_id, node_id=self.node_id,
                            process_id=self.process_id, pid=proc.pid, source='native-lifecycle',
                            metadata={'provenance': {'child_run_id': self.child_run_id,
                                                     'stage': self.stage}}))

    def end(self, proc):
        if self.exited or proc.returncode is None:
            return
        self.exited = True
        self.returncode = proc.returncode
        self.observer.emit(ProcessExited(run_id=self.observer.run_id, node_id=self.node_id,
                            process_id=self.process_id, exit_code=proc.returncode,
                            duration_seconds=time.monotonic()-self.started, source='native-lifecycle'))


@contextmanager
def native_command(stage: str, argv: list[str], env: dict[str, str]):
    obs = _ACTIVE.get()
    # Only actual native Python subprocesses are linked; ordinary git probes
    # are not represented as configured jobs or provider runs.
    if obs is None or '-m' not in argv or argv[argv.index('-m')+1:argv.index('-m')+2] not in (['devtool'], ['devtool.native_overlay_delivery']):
        yield
        return
    obs.command_count += 1
    parent = _BOUNDARY.get() or obs.nodes['reconcile'].key
    node_id = str(NodeId.dynamic(parent_id=parent, kind='native-command', key=stage, instance=obs.command_count))
    child_run = None
    handoff = None
    # Use the existing one-shot parent-bound managed RUN capability; never
    # use a shared DEVTOOL_RUN_ID or let ambient shell metadata choose identity.
    if argv[argv.index('-m')+1] == 'devtool':
        from .invocation_origin import create_managed_run_handoff
        try:
            child_run = str(RunId.new())
            handoff = Path(create_managed_run_handoff(child_run))
            env['DEVTOOL_MANAGED_RUN_HANDOFF'] = str(handoff)
        except (OSError, ValueError):
            obs.degraded = True
            child_run = None
    meta = obs._metadata(child_run_id=child_run, child_binding='allocated' if child_run else None, time_origin='observed-call')
    obs.emit(NodeStarted(run_id=obs.run_id, node_id=node_id, parent_id=parent, label=stage,
                         kind='native-command', source='native-lifecycle', metadata=meta))
    command = NativeProcess(obs, node_id, stage, child_run)
    token = _COMMAND.set(command)
    start = time.monotonic()
    try:
        yield
    except BaseException as exc:
        rc, status = _exit(exc)
        obs.emit(NodeFinished(run_id=obs.run_id, node_id=node_id, status=status, exit_code=rc,
                              duration_seconds=time.monotonic()-start, source='native-lifecycle',
                              metadata={**meta, 'error_type': type(exc).__name__, 'exit_code_known': command.exited or isinstance(exc, KeyboardInterrupt) or type(getattr(exc, 'returncode', None)) is int}))
        raise
    else:
        # This is command exit only, never commit/session/CI qualification.
        if not command.exited:
            obs.degraded = True
            meta['exit_code_known'] = False
        rc = command.returncode
        status = 'blocked' if rc is None else 'succeeded' if rc == 0 else 'failed'
        obs.emit(NodeFinished(run_id=obs.run_id, node_id=node_id, status=status, exit_code=2 if rc is None else rc,
                              duration_seconds=time.monotonic()-start, source='native-lifecycle', metadata=meta))
    finally:
        _COMMAND.reset(token)
        if handoff is not None:
            try:
                handoff.unlink(missing_ok=True)
                handoff.parent.rmdir()
            except OSError:
                pass


def process_started(proc):
    if (command := _COMMAND.get()) is not None:
        command.begin(proc)


def process_exited(proc):
    if (command := _COMMAND.get()) is not None:
        command.end(proc)


def observed_run(argv, **kwargs):
    """subprocess.run-equivalent for supervised native children only.

    The normal legacy path is unchanged; the observer receives actual PIDs.
    Inherited terminal descriptors remain inherited, and timeout kills/waits.
    """
    if _COMMAND.get() is None:
        return subprocess.run(argv, **kwargs)
    timeout = kwargs.pop('timeout', None)
    check = kwargs.pop('check', False)
    if kwargs.pop('capture_output', False):
        kwargs.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    with subprocess.Popen(argv, **kwargs) as proc:
        process_started(proc)
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            proc.kill()
            exc.output, exc.stderr = proc.communicate()
            raise
        except BaseException:
            proc.kill()
            proc.wait()
            raise
        finally:
            process_exited(proc)
        if check and proc.returncode:
            raise subprocess.CalledProcessError(proc.returncode, argv, output=stdout, stderr=stderr)
        return subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)


def lifecycle_observation(graph, runtime, destination, primary=None):
    """Common protected EXO journal setup for native lifecycle routes."""
    from .launcher_contract_v3 import safe_env
    from .native_source_identity import separate
    from .xdg import state_dir
    obs = LifecycleObservation(graph)
    try:
        env = safe_env(devtool_root=runtime, target_root=destination)
        root = state_dir(env)
        projection_root = Path(env.get('DEVTOOL_EXECUTION_PROJECTION_DIR') or env.get('DEVTOOL_EXEC_PROJECTION_DIR') or root/'execution').expanduser()
        history = Path(env.get('DEVTOOL_EXECUTION_HISTORY_DIR') or env.get('DEVTOOL_EXEC_HISTORY_DIR') or root/'history').expanduser()
        # Never write into a protected source root or follow a symlink.
        protected = tuple(p for p in (destination, runtime, primary) if p is not None)
        def safe_directory(path):
            return (path.is_absolute() and not any(p.is_symlink() for p in (path, *path.parents))
                    and all(separate(path, p) for p in protected))
        if safe_directory(projection_root) and safe_directory(history):
            from .core.execution_subscribers import ExecutionProjectionSubscriber
            obs.directory = projection_root / obs.run_id
            obs.subscriber = ExecutionProjectionSubscriber(store=obs.bus.execution_store, run_id=obs.run_id,
                                                            directory=obs.directory, history_directory=history)
        else:
            obs.degraded = True
    except Exception:
        obs.degraded = True
    return obs
