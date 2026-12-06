"""Rich, in-terminal projection of *native* delivery/Actions observations.

Presentation only: no GitHub calls, source selection, CI qualification, process
execution, artifact writes, clipboard calls or remote mutations happen here.
Rich Live is inline (never alternate-screen / Textual). Native CLI remains the
sole producer of the verdict; a renderer exception must never turn CI green.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import os
import shutil
import sys
import time
import threading
from copy import deepcopy
from datetime import datetime, timezone
from .detail_reads import DetailFlight, ReadBudget
from typing import Any, Mapping, Callable

from rich.box import SIMPLE
from rich.console import Console, Group
from rich.panel import Panel
from rich.table import Table
from rich.text import Text
from .live_controller import ForegroundLiveController
from .output_view import OutputFilter
from .host_context import display_home
from .presentation_status import observed_status, observed_row_state
from .posix_input import KeyboardWorker as _Keyboard




def terminal_rich_enabled(*, env: Mapping[str, str] | None = None,
                          stdout: Any = None, stdin: Any = None) -> bool:
    """True only with an actual interactive terminal or launcher-verified relay.

    Never trust FORCE_COLOR alone as proof of a TTY: redirected stdout must
    stay plain, even if the operator or an ancestor process exports it.
    This is independent of Textual/plain-host selectors.
    """
    e = os.environ if env is None else env
    output = sys.stdout if stdout is None else stdout
    input_stream = sys.stdin if stdin is None else stdin
    if (str(e.get('DEVTOOL_EXECUTION_PRESENTATION', '')).strip().lower() == 'plain'
            or str(e.get('DEVTOOL_JOB_UI', '')).strip().lower() == 'plain'
            or 'NO_COLOR' in e or e.get('CLICOLOR') == '0' or e.get('TERM') == 'dumb'
            or str(e.get('CI', '')).lower() in ('1', 'true', 'yes', 'on')):
        return False
    try:
        input_tty = bool(input_stream.isatty())
        output_tty = bool(output.isatty())
    except (OSError, AttributeError, ValueError):
        return False
    return input_tty and output_tty


def _truncate(value: object, limit: int) -> str:
    value = display_home(''.join(' ' if ord(c) < 32 or ord(c) == 127 else c for c in str(value or '')))
    return value if len(value) <= limit else value[:max(1,limit-1)] + '…'


def _mark(status: object, conclusion: object) -> Text:
    state = str(observed_row_state({'status': status, 'conclusion': conclusion}) or 'neutral')
    display = observed_status(state)
    symbol = {'done': '✓', 'failed': '✕', 'active': '●', 'pending': '○'}[display.icon]
    return Text(symbol + ' ' + (state.replace('_',' ')).upper(), style=display.style)


def _width(console: Console | None = None) -> int:
    if console is not None:
        try: return max(1, int(console.width))
        except (ValueError, TypeError): pass
    return max(1, shutil.get_terminal_size((80, 24)).columns)


def ci_snapshot_view(snapshot: Mapping[str, Any], *, width: int = 80,
                     selected: int = 0, verbose: bool = False,
                     detail: bool = False, logs: bool = False,
                     log_lines: tuple[str,...] = (), log_page: int = 0,
                     log_error: str = "", focus: str = "overview",
                     focus_page: int = 0, height: int | None = None,
                     viewport: Any = None, reveal_selection: bool = False,
                     output_filter: OutputFilter | None = None) -> Group:
    """Shared M6 vertical Rich projection of existing CI evidence."""
    from .m6_live import build_live_view
    return build_live_view("ci", snapshot, width=width, selected=selected,
        detail=detail, verbose=verbose, logs=logs, log_lines=log_lines,
        log_page=log_page, log_error=log_error,
        focus=focus, focus_page=focus_page, height=height,
        viewport=viewport, reveal_selection=reveal_selection, output_filter=output_filter)


def actions_run_view(observation: Mapping[str, Any], *, width: int = 80,
                     selected: int = 0, verbose: bool = False,
                     detail: bool = False, logs: bool = False,
                     log_lines: tuple[str,...] = (), log_page: int = 0,
                     log_error: str = "", focus: str = "overview",
                     focus_page: int = 0, height: int | None = None,
                     viewport: Any = None, reveal_selection: bool = False,
                     output_filter: OutputFilter | None = None) -> Group:
    """Shared M6 vertical Rich projection of an exact provider run."""
    from .m6_live import build_live_view
    return build_live_view("run", observation, width=width, selected=selected,
        detail=detail, verbose=verbose, logs=logs, log_lines=log_lines,
        log_page=log_page, log_error=log_error,
        focus=focus, focus_page=focus_page, height=height,
        viewport=viewport, reveal_selection=reveal_selection, output_filter=output_filter)


def _log_panel(lines: tuple[str,...], page: int, *, width: int, error: str = "") -> Panel:
    """Only show sanitized, bounded log lines provided by the native read adapter."""
    output = [Text('Remote GitHub logs · read-only', style='bold')]
    if error:
        output.append(Text(_truncate(error, width-6), style='bold yellow'))
    elif lines:
        offset = min(max(0,page)*18, max(0,len(lines)-1))
        shown = lines[offset:offset+18]
        output.append(Text(f'Lines {offset+1}–{offset+len(shown)} of {len(lines)}',style='dim'))
        for line in shown:
            output.append(Text(_truncate(line,width-6),style='dim'))
        output.append(Text('[ / ] pages  ·  l close  ·  q exit',style='dim'))
    else:
        output.append(Text('Press l to fetch the selected run logs; no background downloads.',style='yellow'))
    return Panel(Group(*output),border_style='yellow',padding=(0,1),expand=False)


class MonitorDetached(RuntimeError):
    """Operator left the foreground observer; CI qualification remains pending."""


class NativeRichMonitor(ForegroundLiveController):
    """Bounded inline Rich Live adapter, not an executor or external UI host."""
    def __init__(self, *, kind: str = 'ci', enabled: bool | None = None,
                 console: Console | None = None, env: Mapping[str,str] | None = None,
                 log_fetcher: Callable[[Mapping[str,Any]],tuple[str,...]] | None = None,
                 run_fetcher: Callable[[Mapping[str,Any]],Mapping[str,Any]] | None = None,
                 job_log_fetcher: Callable[[Mapping[str,Any],Mapping[str,Any]],tuple[str,...]] | None = None):
        self.kind=kind
        self.enabled=terminal_rich_enabled(env=env) if enabled is None else enabled
        self.console=console or Console(force_terminal=bool(self.enabled),
                                        width=shutil.get_terminal_size((80,24)).columns,
                                        no_color=('NO_COLOR' in (env or os.environ)))
        super().__init__(self.console)
        self.last: dict[str,Any]={}
        self.selected=0
        self.verbose=False
        self.detail=False
        self.detached=False
        self.refresh_requested=False
        self.ui_feedback=''
        self.log_requested=False
        self.focus='overview'
        self.focus_before_logs='overview'
        self.focus_page=0
        from .workspace_viewport import FocusViewport
        self._viewports={page:FocusViewport() for page in ('overview','identity','stages','events','output','evidence')}
        self._focus_pages={}
        self._reveal_selection=False
        self._follow_stage=True
        self._help_open=False
        self._help_viewport=FocusViewport()
        self._feedback_deadline=0.0
        self._monitor_started=time.monotonic()
        self.log_fetcher=log_fetcher
        self.log_lines:tuple[str,...]=()
        self._output_filter=OutputFilter()
        self._job_output_filter=OutputFilter()
        self.log_page=0
        self.log_error=''
        self._pending_log_fetch=None
        self._ui_dirty=False
        self._log_identity=None
        self._log_generation=0
        self._state_lock=threading.RLock()
        self.run_fetcher=run_fetcher
        self.job_log_fetcher=job_log_fetcher
        self._drill_run=None
        self._drill_binding=None
        self._drill_jobs=[]
        self._drill_page='jobs'
        self._drill_job=0
        self._drill_step=0
        self._drill_detail=False
        self._drill_back='jobs'
        self._drill_identity_back='jobs'
        self._drill_identity_scope='run'
        self._drill_lines=()
        self._drill_error=''
        self._drill_generation=0
        self._drill_request=None
        self._drill_loading=False
        self._drill_viewport=FocusViewport()
        # Bounded per-depth cursors for the current run/job/step only.
        # Logs and identity are transient; no cross-run cache is retained.
        self._drill_viewports={'jobs':self._drill_viewport}
        self._drill_context_notice=''
        self._drill_reveal=True
        self._drill_focus_before='overview'
        self._drill_notice=''
        self._drill_observed_at=''
        self._drill_logs_observed_at=''
        self._drill_jobs_error=''
        self._drill_last_start=0.0
        self._read_flight=None
        self._read_closed=False
        self._detail_deadline=45.0
        self._automatic_detail_interval=1.0
        self._detail_retry_not_before=0.0

    def render(self) -> Group:
        with self._state_lock:
            return self._render_locked()

    def _presentation_snapshot(self):
        # This is observation-session elapsed time, never provider run duration.
        return {**self.last, 'monitor_elapsed': f'{max(0,time.monotonic()-self._monitor_started):.1f}s'}

    def _render_locked(self) -> Group:
        if self._help_open:
            from .m6_live import BoundedLiveFrame, _compact_live_view
            from rich.text import Text
            lines=('0–5: overview, identity, stages, events, output, evidence',
                   'Tab / Shift-Tab: change page; Up / Down: select or scroll',
                   'Enter / Right: inspect; Left / b: back',
                   '[ / ]: previous / next page; g / G: start / follow end',
                   'a: follow active stage; l: explicit verified logs',
                   '/: literal log filter; Enter apply; Esc cancel; Ctrl+U clear',
                   'r: native refresh; v: detail; ?: close help; q: detach')
            if self._drill_run is not None:
                lines=('Up / Down: select or scroll; Right / Enter: open child',
                       'Left / Backspace / b: back; v: exact identity; l: job log',
                       '[ / ]: previous / next content; g/G: start/end; r: explicit refresh',
                       '/: literal job-log filter; Enter apply; Esc cancel; Ctrl+U clear',
                       '0–5: leave drill-down; ?: close help; q: detach')
            return BoundedLiveFrame(_compact_live_view(title=Text('NATIVE LIVE · HELP',style='bold cyan'),
                label='HELP',entries=[Text(x) for x in lines],viewport=self._help_viewport,
                width=_width(self.console),height=self.console.height,controls='? back · [] · q detach',
                short_controls='? back · q detach'))
        if self.kind=='ci' and self.run_fetcher is not None and self.enabled and (
                self._drill_run is not None or (self.focus=='stages' and not self.log_requested)):
            from .m6_live import BoundedLiveFrame
            primary=self._render_drilldown()
            return BoundedLiveFrame(primary) if self.enabled else primary
        kwargs={'width':_width(self.console),'selected':self.selected,
                'verbose':self.verbose,'detail':self.detail,'logs':self.log_requested,
                'log_lines':self.log_lines,'log_page':self.log_page,
                'log_error':self.log_error,
                'focus':self.focus,'focus_page':self.focus_page,'height':self.console.height if self._live is not None else None}
        if self._live is not None:
            kwargs.update(output_filter=self._output_filter if self.log_requested else None,
                          viewport=self._viewports[self.focus], reveal_selection=self._reveal_selection or (self._follow_stage and self.focus in ('overview','stages') and not self.log_requested))
            self._reveal_selection=False
        presentation = self._presentation_snapshot()
        if self.run_fetcher is not None:
            presentation['m6_drilldown_available']=True
        if self.ui_feedback:
            presentation['m6_ui_feedback'] = self.ui_feedback
        primary = actions_run_view(presentation,**kwargs) if self.kind=='run' else ci_snapshot_view(presentation,**kwargs)
        if self.enabled:
            from .m6_live import BoundedLiveFrame
            return BoundedLiveFrame(primary)
        return primary

    def __enter__(self):
        if self.enabled:
            self._read_closed=False
            try:
                self.start_live(self.render, key_owner=self)
            except Exception as exc:
                self._presentation_failed(exc)
        return self

    def _close(self):
        with self._state_lock:
            self._read_closed=True
            self._clear_drill_request()
            self._pending_log_fetch=None
            self._log_generation+=1
            if self._read_flight is not None:
                self._read_flight.cancel()
        self.close_live()

    def _presentation_failed(self, exc):
        self.enabled=False
        try:self._close()
        except Exception:pass
        print('M6_PRESENTATION_WARNING '+type(exc).__name__+'; native execution/result unaffected',file=sys.stderr,flush=True)

    def __exit__(self,ex_type,exc,tb):
        try:self._close()
        except Exception as error:self._presentation_failed(error)
        return False

    def observe(self,source:Mapping[str,Any]) -> None:
        with self._state_lock:
            if self.ui_feedback in ('REFRESH_REQUESTED','REFRESH_CONSUMED'):
                self.ui_feedback='NATIVE_OBSERVATION_RENDERED'
                self._feedback_deadline=time.monotonic()+1.0
            elif self.ui_feedback == 'NATIVE_OBSERVATION_RENDERED':
                self.ui_feedback=''
            prior=self._selection_identity()
            prior_index=self.selected
            context_before=self._drill_context()
            log_before=self._selected_log_identity()
            self.last=dict(source)
            if self.detached:
                raise MonitorDetached('Foreground UI detached; native session retained; CI NOT qualified')
            if context_before!=self._drill_context():
                for viewport in self._viewports.values():viewport.reset()
                self._focus_pages.clear();self.focus_page=0
                prior=None
            rows=self._selection_rows()
            matches=[i for i,row in enumerate(rows) if self._row_selection_identity(row)==prior]
            self.selected=matches[0] if prior is not None and len(matches)==1 else max(0,min(self.selected,len(rows)-1))
            if self.selected!=prior_index:
                self._reveal_selection=True
            if self._follow_stage and self.focus in ('overview','stages') and not self.log_requested and self._drill_run is None:
                active=[i for i,row in enumerate(rows) if row.get('status') in ('in_progress','running')]
                if active and self.selected!=active[0]:
                    self.selected=active[0]
                    self._reveal_selection=True
            if self._selected_log_identity()!=log_before:
                self._invalidate_logs('Source or attempt changed; close and reopen logs to request this run')
            if self._drill_run is not None and not self._drill_current():
                self._close_drilldown('Run identity changed; select the current run again')
            elif self.enabled and self._drill_run is not None:
                # Only real native observations authorize automatic metadata reads.
                self._drill_run=deepcopy(next(row for row in rows if self._exact_run_key(row)==self._drill_binding[1]))
                if self._drill_page!='logs' and (not self._drill_last_start or time.monotonic()-self._drill_last_start>=self._automatic_detail_interval):
                    self._queue_drill('jobs')
        self._poll_detail_reads()
        self.refresh()

    def _selection_rows(self):
        return (self.last.get('jobs') if self.kind=='run' else self.last.get('runs')) or []

    def _row_selection_identity(self,row):
        identity=self._exact_run_key(row)
        if self.kind=='ci' and identity is not None:
            # Provider display names may change without changing the run.
            return ('run',*identity)
        return (row.get('id'),row.get('name'),row.get('attempt',row.get('run_attempt')),row.get('head_sha'))

    def _selection_identity(self):
        rows=self._selection_rows()
        return self._row_selection_identity(rows[self.selected]) if 0<=self.selected<len(rows) else None

    def _selected_log_row(self):
        if self.kind=='run':
            return self.last.get('remote') or {}
        rows=self.last.get('runs') or []
        return rows[self.selected] if 0<=self.selected<len(rows) else {}

    def _selected_log_identity(self):
        row=self._selected_log_row()
        return (row.get('id'),row.get('attempt',row.get('run_attempt')),
                row.get('head_sha'),row.get('workflow_id'),row.get('event'),
                self.last.get('source_sha'),self.last.get('head_sha'),self.last.get('repository'),self.last.get('session_id'))

    def _invalidate_logs(self,reason=''):
        # Called under state lock; revokes queued and in-flight publication.
        self._log_generation+=1
        self._pending_log_fetch=None
        if self._read_flight is not None and self._read_flight.route=='log':
            self._read_flight.cancel()
        self._log_identity=None
        self.log_lines=();self.log_page=0;self.log_error=reason
        self._output_filter.reset()
        self._viewports['output'].reset()

    @staticmethod
    def _run_key(row: Mapping[str,Any]):
        return (row.get('id'),row.get('attempt',row.get('run_attempt')),
                row.get('head_sha'),row.get('workflow_id'),row.get('event'))

    @classmethod
    def _exact_run_key(cls,row):
        import re
        rid,attempt,sha,workflow,event=cls._run_key(row)
        if (any(type(x) is not int or x<=0 for x in (rid,attempt,workflow))
                or not isinstance(sha,str) or not re.fullmatch(r'[0-9a-f]{40}',sha)
                or not isinstance(event,str) or not event
                or ('attempt' in row and 'run_attempt' in row and
                    (type(row['run_attempt']) is not int or row['run_attempt']!=attempt))):
            return None
        return rid,attempt,sha,workflow,event

    def _drill_context(self):
        return (self.last.get('repository'),self.last.get('source_sha'),
                self.last.get('head_sha'),self.last.get('session_id'))

    def _drill_current(self):
        if self._drill_run is None or self._drill_binding is None:
            return False
        context,identity=self._drill_binding
        matches=[row for row in self._selection_rows() if row.get('id')==identity[0]]
        return context==self._drill_context() and len(matches)==1 and self._exact_run_key(matches[0])==identity

    def _clear_drill_request(self):
        self._drill_generation+=1
        self._drill_request=None
        self._drill_loading=False
        if self._read_flight is not None and self._read_flight.route=='drill':
            self._read_flight.cancel()

    def _drill_step_context(self):
        return (self._drill_page=='steps' or
                self._drill_page=='logs' and self._drill_back=='steps' or
                self._drill_page=='identity' and self._drill_identity_scope=='step')

    def _drill_view_key(self):
        job=self._drill_selected_job()
        if self._drill_page=='identity' and self._drill_identity_scope=='run':
            job=None
        step=self._drill_selected_step() if self._drill_step_context() else None
        return (self._drill_binding,self._drill_page,job.get('id') if job else None,
                step.get('number') if step else None,self._drill_detail)

    def _drill_request_current(self,request):
        return (request[0]==self._drill_generation and request[1]==self._drill_binding
                and request[5]==self._drill_view_key() and self._drill_current())

    def _revoke_changed_drill_view(self):
        if self._drill_request is not None and not self._drill_request_current(self._drill_request):
            self._clear_drill_request()
        flight=self._read_flight
        if flight is not None and flight.route=='drill' and not self._drill_request_current(flight.request):
            flight.cancel()
            if self._drill_request is None:
                self._drill_loading=False

    def _reset_drill_cursor(self):
        self._drill_viewports.clear()
        self._job_output_filter.reset()
        self._activate_drill_cursor()

    def _activate_drill_cursor(self):
        from .workspace_viewport import FocusViewport
        depth='step-detail' if self._drill_page=='steps' and self._drill_detail else self._drill_page
        if depth not in self._drill_viewports:
            self._drill_viewports[depth]=FocusViewport()
        self._drill_viewport=self._drill_viewports[depth]
        self._drill_reveal=True

    def _discard_drill_cursors(self,*depths):
        for depth in depths:
            self._drill_viewports.pop(depth,None)
        if 'logs' in depths:
            self._job_output_filter.reset()

    def _drill_select(self,index):
        # A different job/step must never inherit the previous child's cursor
        # or selection. Re-entering the SAME child restores its parent state.
        if self._drill_page=='jobs' and index!=self._drill_job:
            self._drill_job=index
            self._drill_step=0
            self._discard_drill_cursors('steps','step-detail','identity','logs')
        elif self._drill_page=='steps' and index!=self._drill_step:
            self._drill_step=index
            self._discard_drill_cursors('step-detail','identity','logs')
        self._drill_viewport.follow_tail=False
        self._drill_reveal=True

    def _close_drilldown(self,notice=''):
        self._clear_drill_request()
        self._drill_run=None
        self._drill_binding=None
        self._drill_jobs=[]
        self._drill_lines=()
        self._drill_error=''
        self._drill_notice=notice
        self._drill_context_notice=''
        self._drill_page='jobs'
        self._drill_detail=False
        self._drill_identity_scope='run'
        self._drill_observed_at=self._drill_logs_observed_at=self._drill_jobs_error=''
        self._drill_last_start=0.0
        self.focus='stages' if notice else self._drill_focus_before
        self._reset_drill_cursor()

    def _queue_drill(self,kind):
        if not self.enabled or self.detached or self._read_closed or not self._drill_current():
            return
        if time.monotonic()<self._detail_retry_not_before:
            stamp=self._drill_observed_at if kind=='jobs' else self._drill_logs_observed_at
            self._drill_error=(('STALE · last verified '+stamp+' · ') if stamp else '')+'Read deferred: provider cooldown'
            if kind=='jobs':self._drill_jobs_error=self._drill_error
            return
        key=self._drill_view_key()
        pending=self._drill_request
        flight=self._read_flight
        if ((pending is not None and pending[2]==kind and pending[5]==key) or
                (flight is not None and flight.route=='drill' and not flight.budget.cancelled.is_set()
                 and flight.request[2]==kind and flight.request[5]==key)):
            return  # Manual and native observation intents share the same slot.
        self._clear_drill_request()
        self._drill_loading=True
        self._drill_request=(self._drill_generation,self._drill_binding,kind,
                             deepcopy(self._drill_run),
                             deepcopy(self._drill_selected_job()) if kind=='logs' else None,key,time.monotonic()+self._detail_deadline)

    def _open_drilldown(self):
        row=self._selected_log_row()
        if not row:
            self._drill_notice='No observed workflow run selected'
            return
        identity=self._exact_run_key(row)
        import re
        if (identity is None
                or not isinstance(self._drill_context()[0],str)
                or not isinstance(self._drill_context()[1],str)
                or not re.fullmatch(r'[0-9a-f]{40}',self._drill_context()[1])
                or not isinstance(self._drill_context()[3],str)
                or not re.fullmatch(r'[0-9a-f]{32}',self._drill_context()[3])
                or sum(x.get('id')==identity[0] for x in self._selection_rows())!=1):
            self._drill_notice='Selected run lacks exact source/attempt identity';return
        self._drill_run=deepcopy(row)
        self._drill_binding=(self._drill_context(),identity)
        self._follow_stage=False
        self._drill_focus_before=self.focus
        self._drill_notice=''
        self._drill_context_notice=''
        self._drill_error=''
        self._drill_identity_scope='run'
        self._drill_jobs=[]
        self._drill_job=0
        self._drill_step=0
        self._drill_detail=False
        self._drill_page='jobs'
        self._drill_lines=()
        self._drill_observed_at=self._drill_logs_observed_at=self._drill_jobs_error=''
        self._drill_last_start=0.0
        self._reset_drill_cursor()
        self._queue_drill('jobs')

    def _drill_selected_job(self):
        return self._drill_jobs[self._drill_job] if 0<=self._drill_job<len(self._drill_jobs) else None

    def _drill_steps(self):
        return (self._drill_selected_job() or {}).get('steps') or []

    def _drill_selected_step(self):
        steps=self._drill_steps()
        return steps[self._drill_step] if 0<=self._drill_step<len(steps) else None

    @staticmethod
    def _bounded_logs(value):
        if not isinstance(value,tuple) or len(value)>50000 or any(not isinstance(x,str) for x in value):
            raise ValueError('Invalid bounded logs')
        if sum(len(x.encode('utf-8')) for x in value)>32*1024*1024:
            raise ValueError('Log text exceeds bound')
        from .m6_live import safe
        from .logstore import StreamingLogRedactor
        redactor = StreamingLogRedactor()
        # Preserve already-verified native evidence; stateful redaction here
        # protects the preview even if a provider supplies split key blocks.
        rows = []
        for line in value:
            cleaned = redactor.redact(line + '\n')
            rows.append(safe(cleaned.rstrip('\n'),limit=max(len(cleaned),1)))
        return tuple(rows)

    def _read_drill(self,request,fetch):
        generation,binding,kind,run,job,key,deadline=request
        if fetch is None:
            raise ValueError('Read-only provider unavailable')
        value=fetch(run) if kind=='jobs' else fetch(run,job)
        if kind=='jobs':
            # The native workspace adapter has already independently
            # checked repository, workflow, source, attempt and membership.
            if (not isinstance(value,Mapping) or value.get('kind')!='run-jobs'
                    or value.get('read_only') is not True or value.get('qualified_release') is not False
                    or not isinstance(value.get('run'),Mapping)
                    or self._exact_run_key(value['run'])!=self._exact_run_key(run)
                    or not isinstance(value.get('items'),list)):
                raise ValueError('Run detail identity mismatch')
            expected_repo=binding[0][0]
            if (not isinstance(expected_repo,str) or not isinstance(value.get('repository'),str)
                    or value['repository'].casefold()!=expected_repo.casefold()):
                raise ValueError('Run detail repository mismatch')
            jobs=value['items'];seen=set()
            if len(jobs)>200:raise ValueError('Job inventory exceeds native bound')
            for item in jobs:
                if (not isinstance(item,Mapping) or type(item.get('id')) is not int or item['id']<=0
                        or item['id'] in seen or type(item.get('run_id')) is not int
                        or item.get('run_id')!=run['id']
                        or type(item.get('run_attempt')) is not int
                        or item.get('run_attempt')!=self._run_key(run)[1]
                        or not isinstance(item.get('steps'),list)):
                    raise ValueError('Invalid job membership')
                seen.add(item['id'])
                steps=set()
                for step in item['steps']:
                    if (not isinstance(step,Mapping) or type(step.get('number')) is not int
                            or step['number']<=0 or step['number'] in steps):
                        raise ValueError('Invalid step membership')
                    steps.add(step['number'])
            if sum(len(item['steps']) for item in jobs)>20000:
                raise ValueError('Step inventory exceeds bound')
            import json
            if len(json.dumps(jobs,ensure_ascii=False).encode('utf-8'))>8*1024*1024:
                raise ValueError('Detail metadata exceeds bound')
            value=deepcopy(jobs)
        else:
            value=self._bounded_logs(value)
        return value

    def _publish_drill(self,request,value,error):
        if not self._drill_request_current(request) or self.detached or not self.enabled or self._read_closed:
            return
        kind=request[2]
        self._drill_loading=False
        stamp=self._drill_observed_at if kind=='jobs' else self._drill_logs_observed_at
        self._drill_error=(('STALE · last verified '+stamp+' · ' if stamp else '')+
                           'Read refused: '+error+' · verify source/permissions') if error else ''
        if kind=='jobs':
            self._drill_jobs_error=self._drill_error
            if error:
                return
            old=self._drill_selected_job()
            old_index=self._drill_job
            old_step=self._drill_step
            steps=self._drill_steps()
            prior_step=steps[old_step].get('number') if 0<=old_step<len(steps) else None
            self._drill_jobs=value
            self._drill_observed_at=datetime.now(timezone.utc).isoformat(timespec='seconds')
            matches=[i for i,x in enumerate(self._drill_jobs) if old and x['id']==old['id']]
            self._drill_job=matches[0] if len(matches)==1 else 0
            steps=self._drill_steps()
            matched=[i for i,x in enumerate(steps) if x.get('number')==prior_step]
            self._drill_step=matched[0] if len(matches)==1 and len(matched)==1 else 0
            if old is not None and len(matches)!=1:
                # Fall back to a roster, never silently open another job. A
                # run-only identity view does not depend on job membership.
                run_only=self._drill_page=='identity' and self._drill_identity_scope=='run'
                self._discard_drill_cursors('steps','step-detail','logs')
                if not run_only:
                    self._discard_drill_cursors('identity')
                    self._drill_page='jobs';self._drill_detail=False
                    self._drill_context_notice='Selected job removed; select a job again'
                    self._activate_drill_cursor()
            elif prior_step is not None and len(matched)!=1:
                # The step may disappear while its identity drawer is open.
                # Revoke the child context, not the surviving job's identity.
                self._discard_drill_cursors('step-detail','logs')
                if self._drill_step_context():
                    self._discard_drill_cursors('identity')
                    self._drill_page='steps';self._drill_detail=False
                    self._drill_context_notice='Selected step removed; select a step again'
                    self._activate_drill_cursor()
            if old_index!=self._drill_job or old_step!=self._drill_step:
                # Parent rosters may be inactive while the child refreshes.
                # Reveal their exact selected rows when returning to them.
                self._drill_reveal=True
        elif not error:
            self._drill_lines=value
            self._drill_logs_observed_at=datetime.now(timezone.utc).isoformat(timespec='seconds')

    def _consume_drill_fetch(self):
        self._poll_detail_reads()

    def _poll_detail_reads(self):
        # Only the existing observer/wait loop starts or admits a read. The
        # worker never touches UI, native CI verdict, or monitor state.
        changed=False
        with self._state_lock:
            flight=self._read_flight
            if flight is not None:
                result=flight.take()
                expired=time.monotonic()>=flight.budget.deadline
                if expired and not flight.reported_timeout and not flight.budget.cancelled.is_set():
                    flight.reported_timeout=True
                    publish=self._publish_drill if flight.route=='drill' else self._publish_log
                    publish(flight.request,None,'Deadline exceeded')
                    flight.cancel();changed=True
                if result is not None:
                    self._read_flight=None
                    if not flight.budget.cancelled.is_set():
                        if result[1]=='Provider permission/rate limit':
                            self._detail_retry_not_before=time.monotonic()+60.0
                        publish=self._publish_drill if flight.route=='drill' else self._publish_log
                        publish(flight.request,*result);changed=True
            if self._drill_request is not None and time.monotonic()>=self._drill_request[6]:
                request=self._drill_request;self._drill_request=None
                self._publish_drill(request,None,'Queue deadline exceeded');changed=True
            if self._pending_log_fetch is not None and time.monotonic()>=self._pending_log_fetch[3]:
                request=self._pending_log_fetch;self._pending_log_fetch=None
                self._publish_log(request,None,'Queue deadline exceeded');changed=True
            if self._read_flight is None and self.enabled and not self.detached and not self._read_closed:
                request=self._drill_request
                self._drill_request=None
                route='drill'
                if request is not None and self._drill_request_current(request):
                    fetch=self.run_fetcher if request[2]=='jobs' else self.job_log_fetcher
                    if request[2]=='jobs':self._drill_last_start=time.monotonic()
                    read=lambda request=request,fetch=fetch:self._read_drill(request,fetch)
                else:
                    route='log'
                    request=self._pending_log_fetch
                    self._pending_log_fetch=None
                    if request is not None and self._log_request_current(request):
                        fetch=self.log_fetcher
                        read=lambda request=request,fetch=fetch:self._read_log(request,fetch)
                    else:request=None
                if request is not None:
                    deadline=request[6] if route=='drill' else request[3]
                    if time.monotonic()<self._detail_retry_not_before:
                        publish=self._publish_drill if route=='drill' else self._publish_log
                        publish(request,None,'Provider cooldown');self._ui_dirty=True
                        return
                    flight=DetailFlight(route,request,ReadBudget(deadline))
                    self._read_flight=flight
                    try:flight.start(read)
                    except RuntimeError:
                        self._read_flight=None
                        publish=self._publish_drill if route=='drill' else self._publish_log
                        publish(request,None,'Worker unavailable')
                    changed=True
        if changed:self.refresh()

    def _drill_dimensions(self):
        return _width(self.console),max(1,self.console.height-3)

    @property
    def _drill_cursor(self):
        return self._drill_viewport.cursor

    def _render_drilldown(self):
        # Adapt the already admitted native observations to the *same* M6
        # projection, rather than switching into the standalone workspace UI.
        from .m6_live import WorkflowDetail, build_live_view, safe
        from .workspace_viewport import detail_lines
        width=_width(self.console)
        height=self.console.height
        if self._drill_run is None:
            page=WorkflowDetail('WORKFLOW RUNS',tuple(self._selection_rows()),
                selected=self.selected,warning=self._drill_notice or self.ui_feedback.replace('_',' '),
                message='No observed workflow runs',reveal_selection=True,
                controls='↑↓ select · →/Enter open · 0 home · r · q',
                short_controls='↑↓ → Enter 0 r q ?')
            self._reveal_selection=False
            viewport=self._viewports['stages']
        else:
            run=self._drill_run
            attempt=self._run_key(run)[1]
            label=self._drill_page.upper()
            job=self._drill_selected_job()
            if self._drill_page=='identity' and self._drill_identity_scope=='run':
                job=None
            if job is not None and self._drill_page!='jobs':
                label+=f' · JOB {safe(job.get("id"))}'
            label+=f' · RUN {safe(run.get("id"))} / #{safe(attempt)}'
            stamp=self._drill_logs_observed_at if self._drill_page=='logs' else self._drill_observed_at
            warning=self._drill_error or self._drill_context_notice or (
                'Refreshing · last verified '+stamp if self._drill_loading and stamp else
                'Reading exact run attempt…' if self._drill_loading else '')
            rows=();lines=None;selected=0;message='No observed records'
            if self._drill_page=='jobs':
                if len(self._drill_jobs)>=200 and not warning:
                    warning='Native 200-job limit reached; additional jobs possible'
                rows=tuple(self._drill_jobs)
                selected=self._drill_job
                message='No jobs observed for this attempt'
            elif self._drill_page=='steps':
                steps=self._drill_steps();selected=self._drill_step
                if self._drill_detail and steps:
                    lines=detail_lines(steps[selected])
                    label=f'STEP DETAIL · #{safe(steps[selected].get("number"))} · JOB {safe(job.get("id"))}'
                else:
                    rows=tuple(steps)
                message='No steps observed for this job'
            elif self._drill_page=='identity':
                lines=self._drill_identity_lines()
            else:
                lines=self._drill_lines
                message='No verified log lines observed'
            # Only advertise child activation on a roster; text pages use
            # the same arrows to scroll/back, not to open a hidden selection.
            if self._drill_page=='jobs' or self._drill_page=='steps' and not self._drill_detail:
                controls='↑↓ select · →/Enter open · ← back · v identity · l log · r · q'
                short='↑↓ → Enter ← v l r q ?'
            elif self._drill_page=='steps' and self._drill_detail:
                controls='↑↓ scroll · ← back · v identity · l job log · [] page · g/G · r · q'
                short='↑↓ ← v l [] r q ?'
            else:
                controls='↑↓ scroll · ← back · [] page · g/G · r refresh · q detach'
                short='↑↓ ← [] r q ?'
            if self._drill_page=='logs':
                controls += ' · / filter'
                short = '↑↓ ← [] / r q ?'
            page=WorkflowDetail(label,rows,lines,selected,warning,message,self._drill_reveal,
                                controls=controls,short_controls=short,
                                output_filter=self._job_output_filter if self._drill_page=='logs' else None)
            self._drill_reveal=False
            viewport=self._drill_viewport
        return build_live_view('ci',self._presentation_snapshot(),width=width,height=height,
            viewport=viewport,workflow_detail=page)

    def _drill_identity_lines(self):
        from .m6_live import safe
        run=self._drill_run or {}
        lines=[f'Repository: {safe(self._drill_context()[0])}',
               f'PR source: {safe(self._drill_context()[1])}',
               f'Session: {safe(self._drill_context()[3])}',
               f'Run source: {safe(run.get("head_sha"))}',
               f'Workflow: {safe(run.get("workflow_id"))}',
               f'Run: {safe(run.get("id"))}',
               f'Attempt: {safe(self._run_key(run)[1])}',
               f'Event: {safe(run.get("event"))}',
               f'Name: {safe(run.get("name"),limit=300)}',
               f'Run status: {safe(run.get("status"))}',
               f'Run conclusion: {safe(run.get("conclusion"))}']
        job=self._drill_selected_job() if self._drill_identity_scope!='run' else None
        if job:
            lines.extend(f'Job {k}: {safe(job.get(k),limit=300)}' for k in ('id','name','status','conclusion','started_at','completed_at'))
        step=self._drill_selected_step() if job and self._drill_identity_scope=='step' else None
        if step:
            lines.extend(f'Step {k}: {safe(step.get(k),limit=300)}' for k in ('number','name','status','conclusion','started_at','completed_at'))
        return tuple(lines)

    def _drill_page_move(self,forward):
        if self._drill_page in ('logs','identity') or self._drill_detail:
            # Move against the last displayed source and geometry. Only the
            # foreground owner builds the next frame, never the input worker.
            self._drill_viewport.move(forward)
            return
        count=len(self._drill_jobs if self._drill_page=='jobs' else self._drill_steps())
        field='_drill_job' if self._drill_page=='jobs' else '_drill_step'
        step=max(1,self._drill_viewport.capacity-1)
        self._drill_select(max(0,min(count-1,getattr(self,field)+(step if forward else -step))))

    def _drill_key(self,key):
        if key in ('b','\x1b','\x7f','\b','h','left'):
            self._drill_context_notice=''
            if self._drill_page=='logs':
                self._clear_drill_request();self._drill_lines=();self._drill_logs_observed_at='';self._drill_error=self._drill_jobs_error;self._drill_page=self._drill_back
                self._discard_drill_cursors('logs')
            elif self._drill_page=='identity':
                self._drill_page=self._drill_identity_back
                self._discard_drill_cursors('identity')
            elif self._drill_detail:self._drill_detail=False
            elif self._drill_page=='steps':self._drill_page='jobs'
            else:self._close_drilldown()
            self._activate_drill_cursor()
        elif key in ('j','down','k','up') and (self._drill_page in ('logs','identity') or self._drill_detail):
            self._drill_page_move(key in ('j','down'))
        elif key in ('j','down','k','up') and self._drill_page in ('jobs','steps'):
            field='_drill_job' if self._drill_page=='jobs' else '_drill_step'
            count=len(self._drill_jobs if self._drill_page=='jobs' else self._drill_steps())
            self._drill_select(max(0,min(count-1,getattr(self,field)+(1 if key in ('j','down') else -1))))
        elif key in ('\r','\n','enter','right') and self._drill_jobs:
            if self._drill_page=='jobs' and self._drill_selected_job() is not None:
                self._drill_page='steps';self._drill_detail=False
                self._drill_context_notice='';self._activate_drill_cursor()
            elif self._drill_page=='steps' and self._drill_steps() and not self._drill_detail:
                self._drill_detail=True;self._drill_context_notice='';self._activate_drill_cursor()
        elif key=='v':
            if self._drill_page=='identity':self._drill_key('b')
            elif self._drill_page in ('jobs','steps'):
                self._drill_identity_scope=('step' if self._drill_page=='steps' and self._drill_selected_step() is not None
                                            else 'job' if self._drill_selected_job() is not None else 'run')
                self._drill_identity_back=self._drill_page;self._drill_page='identity'
                self._drill_context_notice='';self._discard_drill_cursors('identity');self._activate_drill_cursor()
        elif key=='l':
            if self._drill_page=='logs':self._drill_key('b')
            elif self._drill_page in ('jobs','steps') and self._drill_selected_job() is not None and not self._drill_error:
                self._drill_back=self._drill_page;self._drill_page='logs';self._drill_lines=();self._drill_error='';self._drill_logs_observed_at=''
                self._drill_context_notice='';self._discard_drill_cursors('logs');self._activate_drill_cursor();self._queue_drill('logs')
        elif key=='r':
            if self._drill_page=='logs':
                self._queue_drill('logs')
            else:
                self._queue_drill('jobs')
        elif key in ('g','G') and (self._drill_page in ('logs','identity') or self._drill_detail):
            from .workspace_viewport import LogCursor
            self._drill_viewport.follow_tail=key=='G'
            if key=='g':self._drill_viewport.cursor=LogCursor()
        elif key in ('[',']'):self._drill_page_move(key==']')
        elif key=='q':
            self.detached=True;self._close_drilldown();self._invalidate_logs()
        self._revoke_changed_drill_view()
        self._ui_dirty=True

    def _log_request_current(self,request):
        return (request[0]==self._log_generation and request[1]==self._selected_log_identity()
                and self.log_requested and not self.detached and self.enabled and not self._read_closed)

    def _read_log(self,request,fetch):
        if not request[2].get('id') or fetch is None:
            raise ValueError('No verified run or log provider is available')
        return self._bounded_logs(fetch(request[2]))

    def _publish_log(self,request,value,error):
        if not self._log_request_current(request):return
        self._log_identity=request[1] if not error else None
        self.log_lines=value if not error else ()
        self.log_error='Log fetch refused: '+error+' · check exact source/permissions' if error else ''

    def _consume_log_fetch(self)->None:
        self._poll_detail_reads()

    def review_failed(self) -> None:
        """Leave a failed foreground monitor available for explicit log review.

        No CI polling occurs here; explicit drill-down reads may finish.
        A completed success only waits if the operator already opened a run.
        q/back leave the native result untouched.
        """
        if (not self.enabled or self._live is None or self._keyboard is None or
                self._keyboard.thread is None or not self._keyboard.thread.is_alive()):
            return
        state = (self.last.get('remote') or {}).get('conclusion') if self.kind=='run' else self.last.get('state')
        failed=state in ('failure','timed_out','CHECKS_FAILED')
        if not failed and self._drill_run is None:
            return
        while not self.detached and self._keyboard.thread.is_alive() and (failed or self._drill_run is not None):
            self._poll_detail_reads()
            self.refresh()
            time.sleep(0.12)

    def refresh(self)->None:
        if self.enabled and self._live is not None:
            try:
                fd=sys.stdin.fileno()
            except (OSError,AttributeError,ValueError):
                fd=None
            try:
                self.refresh_live(self.render, fd=fd)
            except Exception as exc:
                self._presentation_failed(exc)

    def wait_interval(self,seconds:float)->None:
        """Native observe_ci sleep callback: bounded manual refresh/detach.

        Does NOT poll GitHub, fabricate an observation or alter the CI verdict.
        The native registrar retains its original bounded poll count.
        """
        if not self.enabled:
            time.sleep(seconds)
            return
        deadline=time.monotonic()+max(0.0,float(seconds))
        while time.monotonic()<deadline:
            self._poll_detail_reads()
            if self._live is not None:
                try:
                    if self._live.resize():self.refresh()
                except Exception as exc:self._presentation_failed(exc)
            if self._ui_dirty:
                # Only the native main observer renders to the PTY.
                self._ui_dirty=False
                self.refresh()
            if (self.ui_feedback and self._feedback_deadline and
                    time.monotonic() >= self._feedback_deadline):
                self.ui_feedback=''
                self._feedback_deadline=0.0
                self.refresh()
            if self.detached:
                raise MonitorDetached('Foreground UI detached; native session retained; CI NOT qualified')
            if self.refresh_requested:
                self.refresh_requested=False
                self.ui_feedback='REFRESH_CONSUMED'
                self._feedback_deadline=time.monotonic()+1.0
                self.refresh()
                return
            time.sleep(min(0.15,max(0.0,deadline-time.monotonic())))
        if self.detached:
            raise MonitorDetached('Foreground UI detached; native session retained; CI NOT qualified')

    def key(self,key:str)->None:
        with self._state_lock:
            self._key_locked(key)
        # Never render while holding the input state lock.
        if self._keyboard is None or threading.current_thread() is not self._keyboard.thread:
            self._ui_dirty=False
            self.refresh()

    def _key_locked(self,key:str)->None:
        if not self._help_open:
            job_logs = self._drill_run is not None and self._drill_page=='logs'
            run_logs = self.log_requested and self.focus=='output' and self._live is not None
            if job_logs or run_logs:
                view = self._drill_viewport if job_logs else self._viewports['output']
                filter_state = self._job_output_filter if job_logs else self._output_filter
                consumed, changed = filter_state.handle(key)
                if consumed:
                    if changed:
                        view.reset()
                        self.log_page=0
                    self._ui_dirty=True
                    return
                if key in ('j','down','k','up') and (job_logs or self._live is not None):
                    view.step(key in ('j','down'))
                    self._ui_dirty=True
                    return
        if key=='?':
            self._help_open=not self._help_open
            self._ui_dirty=True
            return
        if self._help_open:
            if key in ('b','left','\x1b'):
                self._help_open=False
            elif key in ('j','down',']','k','up','['):
                self._help_viewport.move(key in ('j','down',']'))
            elif key in ('q','0','1','2','3','4','5','\t','shift-tab'):
                self._help_open=False
                self._key_locked(key)
            self._ui_dirty=True
            return
        pages=('overview','identity','stages','events','output','evidence')
        # Explicit page keys leave a detail view, revoke pending detail reads,
        # and select the requested native page. Up/down never select a page.
        if key in ('0','1','2','3','4','5','\t','shift-tab'):
            current = 'stages' if self._drill_run is not None else self.focus
            target = (pages[int(key)] if key in '012345' and len(key)==1 else
                      pages[(pages.index(current)+(1 if key=='\t' else -1))%len(pages)])
            if self._drill_run is not None:
                self._close_drilldown()
            if target != self.focus:
                if target=='stages':self._reveal_selection=True
                self._focus_pages[self.focus]=self.focus_page
                if self.log_requested:
                    self.log_requested=False
                    # Revoke unfinished reads, but retain verified content
                    # under its exact identity for an explicit return.
                    self._log_generation+=1
                    self._pending_log_fetch=None
                    if self._read_flight is not None and self._read_flight.route=='log':self._read_flight.cancel()
                self.focus=target
                self.focus_page=self._focus_pages.get(target,0)
                if target=='output' and self._log_identity==self._selected_log_identity():
                    self.log_requested=True
                    self.focus_before_logs=current
            self._ui_dirty=True
            return
        if self._drill_run is not None:
            self._drill_key(key)
            return
        interactive_runs=self.kind=='ci' and self.run_fetcher is not None and self.enabled
        if interactive_runs and key in ('\r','\n','enter','right') and not self.log_requested:
            if self.focus in ('overview','stages'):
                self._open_drilldown();self._ui_dirty=True
            return
        if key in ('left','\x7f','\b'):
            if self.log_requested:
                self._key_locked('b')
            elif self.detail:
                self.detail=False;self._ui_dirty=True
            return
        if key=='\x00':return
        old_identity=self._selected_log_identity()
        size=len((self.last.get('jobs') if self.kind=='run' else self.last.get('runs')) or [])
        if key in ('j','down','k','up') and (self.log_requested or self.focus in ('identity','events','output','evidence')):
            # Text pages scroll in their existing bounded pagination model.
            self._key_locked(']' if key in ('j','down') else '[');return
        if key in ('j','down','k','up'):
            self.selected=max(0,min(max(0,size-1),self.selected+(1 if key in ('j','down') else -1)))
            self._follow_stage=False
            self._reveal_selection=True
        elif key=='a':
            self._follow_stage=True
            active=[i for i,row in enumerate(self._selection_rows()) if row.get('status') in ('in_progress','running')]
            if active and self.focus in ('overview','stages'):
                self.selected=active[0];self._reveal_selection=True
        elif key in ('g','G') and self.focus in ('events','output','evidence','identity'):
            view=self._viewports[self.focus]
            view.follow_tail=key=='G'
            if key=='g':
                from .workspace_viewport import LogCursor
                view.cursor=LogCursor()
            self.focus_page=0
        elif key in ('\r','\n','enter'):self.detail=not self.detail
        elif key=='right' and self.focus in ('overview','stages') and size:self.detail=True
        elif key=='v':self.verbose=not self.verbose
        elif key in ('h','b','\x1b'):
            if self.log_requested:
                self.log_requested=False
                self._log_generation+=1;self._pending_log_fetch=None
                if self._read_flight is not None and self._read_flight.route=='log':self._read_flight.cancel()
                self.focus=self.focus_before_logs
                self.focus_page=self._focus_pages.get(self.focus,0)
                self._ui_dirty=True
                return
            self._focus_pages[self.focus]=self.focus_page
            self.focus='overview';self.focus_page=self._focus_pages.get('overview',0)
        elif key=='l':
            self.detail=True
            self.log_requested=not self.log_requested
            if self.log_requested:
                self.focus_before_logs=self.focus
                self._focus_pages[self.focus]=self.focus_page
                self.focus='output';self.focus_page=self._focus_pages.get('output',0)
                if self._log_identity!=self._selected_log_identity():
                    self._invalidate_logs()
                    self._pending_log_fetch=(self._log_generation,self._selected_log_identity(),dict(self._selected_log_row()),time.monotonic()+self._detail_deadline)
            else:
                self._invalidate_logs()
                self.focus=self.focus_before_logs
                self.focus_page=self._focus_pages.get(self.focus,0)
        elif key=='[':
            if self._live is not None and not (interactive_runs and self.focus=='stages' and not self.log_requested):
                self._follow_stage=False
                self._reveal_selection=False
                self._viewports[self.focus].move(False)
            elif interactive_runs and self.focus=='stages' and not self.log_requested:
                self._follow_stage=False;self.selected=max(0,self.selected-max(1,self.console.height-9));self._reveal_selection=True
            elif self.log_requested:self.log_page=max(0,self.log_page-1)
            else:self.focus_page=max(0,self.focus_page-1)
        elif key==']':
            if self._live is not None and not (interactive_runs and self.focus=='stages' and not self.log_requested):
                self._follow_stage=False
                self._reveal_selection=False
                self._viewports[self.focus].move(True)
            elif interactive_runs and self.focus=='stages' and not self.log_requested:
                self._follow_stage=False;self.selected=min(max(0,size-1),self.selected+max(1,self.console.height-9));self._reveal_selection=True
            elif self.log_requested:
                from .m6_live import log_page_size, log_display_rows
                width=_width(self.console)
                fragments=log_display_rows(self.log_lines,width)
                self.log_page=min(max(0,(len(fragments)-1)//log_page_size(width,self.console.height if self._live is not None else None)),self.log_page+1)
            else:
                self.focus_page=min(1000,self.focus_page+1)
        elif key=='r':self.refresh_requested=True;self.ui_feedback='REFRESH_REQUESTED'
        elif key=='q':
            self.detached=True;self._invalidate_logs()
        if old_identity!=self._selected_log_identity():
            self._invalidate_logs('Selection changed; close and reopen logs to request this run' if self.log_requested else '')
        # Keyboard worker updates state only; never prints/repositions Live.
        # The next bounded native wait/observer cycle owns redrawing.
        self._ui_dirty=True


__all__=['NativeRichMonitor','MonitorDetached','terminal_rich_enabled',
         'ci_snapshot_view','actions_run_view']
