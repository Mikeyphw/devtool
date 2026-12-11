"""M6 native portrait-first *projection* for overlays, CI, runs and operator data.

No GitHub client, source mutation, orchestration, clipboard, network, qualification
or guessed progress lives here. Rich Live is always inline and terminal-safe.
"""
from __future__ import annotations

from datetime import datetime, timezone
from contextlib import contextmanager
import threading
import time
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import os
import re
import sys
from typing import Any

from rich.console import Console, Group, ConsoleOptions, RenderResult
from rich.segment import Segment
from .live_controller import ForegroundLiveController
from rich.panel import Panel
from rich.text import Text
from rich.cells import cell_len
from .display_graphemes import cluster_prefix, display_clusters
from .output_view import OutputFilter
from .host_context import display_home
from .presentation_status import observed_row_state, observed_status, status_key, status_style, STATUS_ORDER

# Provider output, filenames, paths and journal fields are ALL untrusted text.
_ANSI = re.compile(r'\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-_])')
_SECRETS = (
    re.compile(r'(?i)\b(?:Bearer|Basic)\s+[^\s,;]+'),
    re.compile(r'(?i)\b(?:github_pat_[A-Za-z0-9_]{10,}|gh[pousr]_[A-Za-z0-9_]{8,})\b'),
    re.compile(r'(?i)\b(?:token|authorization|password|secret|api[_-]?key|private[_-]?key)\s*[:=]\s*[^\s,;]+'),
    re.compile(r'-----BEGIN\s+[^-]*(?:PRIVATE|SECRET)\s+KEY-----', re.I),
)
_SENSITIVE_KEYS = frozenset(('token', 'secret', 'password', 'authorization', 'credential',
                              'private_key', 'api_key', 'client_secret', 'jwt'))


def safe(value: object, *, key: str = '', limit: int = 300) -> str:
    """Remove terminal injection and credentials; Rich Text prevents markup execution."""
    if any(word in key.casefold() for word in _SENSITIVE_KEYS):
        return '[redacted]'
    if value is None:
        return 'not recorded'
    if isinstance(value, (dict, list, tuple, set)):
        return '[structured value omitted]'
    from .logstore import redact_sensitive_text
    text = redact_sensitive_text(_ANSI.sub('', str(value)))
    text = ''.join(' ' if ord(ch) < 32 or 127 <= ord(ch) < 160 or ord(ch) in (0x202a,0x202b,0x202c,0x202d,0x202e,0x2066,0x2067,0x2068,0x2069) else ch for ch in text)
    for expression in _SECRETS:
        text = expression.sub('[redacted]', text)
    text = display_home(text)
    return cluster_prefix(text, limit) + ('…' if len(text) > limit else '')


def _facts(source: Mapping[str, Any], *keys: str) -> object:
    for key in keys:
        value = source.get(key)
        if value is not None and value != '':
            return value
    return None


def _status(value: object) -> tuple[str, str]:
    state = status_key(value)
    display = observed_status(value)
    if state == 'apply_returned_commit_session_unverified':
        return 'APPLY RETURNED / DELIVERY UNVERIFIED', display.style
    raw = safe(value, limit=35).upper()
    prefix = {'PASS': 'PASS', 'FAIL': 'FAIL', 'RUN': 'ACTIVE', 'WAIT': 'WAIT',
              'BLOCK': 'BLOCK', 'CANCEL': 'CANCEL', 'TIMEOUT': 'TIMEOUT'}.get(display.label)
    return (prefix + ' / ' + raw if prefix else raw), display.style


def _icon(key: str, mode: str) -> str:
    symbols = {
        'ascii': {'repo':'#','stage':'*','events':'@','logs':'>','evidence':'=','keys':'?'},
        'unicode': {'repo':'◆','stage':'●','events':'◷','logs':'▸','evidence':'◇','keys':'?'},
        'nerd': {'repo':'\ue702','stage':'\uf0ae','events':'\uf017','logs':'\uf15c',
                 'evidence':'\uf02b','keys':'\uf11c'},
    }
    return symbols[mode].get(key, '*')


def icon_mode(env: Mapping[str,str] | None = None) -> str:
    """Use the existing Devtool user icon preference and no new CLI flags."""
    values = os.environ if env is None else env
    forced = str(values.get('DEVTOOL_UI_ICONS') or '').strip().lower()
    if forced in ('nerd','ascii','unicode'):
        return forced
    if str(values.get('DEVTOOL_ASCII') or '').lower() in ('1','yes','true'):
        return 'ascii'
    try:
        from .tui_icons import nerd_font_enabled
        if (nerd_font_enabled() if env is None else nerd_font_enabled(env=values)):
            return 'nerd'
    except (ImportError, RuntimeError, ValueError):
        pass
    return 'unicode'


def _row(label: object, value: object = None, *, key: str = '', style: str = 'default',
         label_style: str = 'dim') -> Text:
    line = Text()
    line.append(safe(label, limit=100), style=label_style)
    if value is not None:
        line.append(' ')
        line.append(safe(value, key=key, limit=140), style=style)
    line.no_wrap = True
    line.overflow = 'ellipsis'
    return line


def _header(title: str, icon: str, mode: str) -> Text:
    return Text(f'{_icon(icon,mode)}  {title}', style='bold cyan')


def _segment(title: str, icon: str, mode: str, children: Sequence[object]) -> Group:
    return Group(_header(title, icon, mode), *children)



class BoundedLiveFrame:
    """Stable, inline PTY viewport for native Rich Live.

    Render at most terminal height minus a safety margin, and always emit the
    same number of rows on successive updates. A shorter/longer focused view
    therefore cannot leave an earlier frame above the next one. Source data
    and the native stdout/stderr remain unchanged.
    """
    def __init__(self, renderable: object, *, reserve_rows: int = 3):
        self.renderable = renderable
        self.reserve_rows = reserve_rows

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        limit = max(1, options.size.height - self.reserve_rows)
        rendered = console.render_lines(self.renderable, options, pad=False)
        if len(rendered) > limit:
            # Focus pages expose the retained rows without a separate provider
            # request. Do not claim that hidden lines are absent.
            hint = Text('… view clipped · native data retained', style='yellow',
                        no_wrap=True, overflow='ellipsis')
            footer = console.render_lines(hint, options, pad=False)
            rendered = rendered[:limit - 1] + footer[:1]
        while len(rendered) < limit:
            rendered.append([Segment(' ')])
        for i, line in enumerate(rendered):
            yield from line
            if i + 1 < len(rendered):
                yield Segment.line()


def shared_panel(title: str, blocks: Sequence[object], *, color: str = 'cyan',
                 width: int = 80) -> Panel:
    """Shared inline single-column chrome for CI, overlay, and operator views."""
    return Panel(Group(*blocks), title=title, border_style=color, padding=(0,1),
                 expand=True, width=None)


def _limited(rows: Sequence[Any], *, width: int) -> list[Any]:
    # Portrait display is intentionally bounded; native journals are not.
    return list(rows[:(4 if width < 60 else 7 if width < 85 else 12)])


def _as_rows(value: Any) -> list[Mapping[str, Any]]:
    if not isinstance(value, (list, tuple)):
        return []
    return [v for v in value if isinstance(v, Mapping)]


def log_page_size(width: int, height: int | None = None) -> int:
    """Keep each paged log line reachable on portrait terminals."""
    count = 4 if width < 60 else 8
    return count if height is None else min(count,max(1,height-18))


@__import__("functools").lru_cache(maxsize=1)
def _safe_log_rows(lines: tuple[str,...]) -> tuple[str,...]:
    return tuple(safe(line, limit=len(line)) for line in lines)


@__import__("functools").lru_cache(maxsize=1)
def log_display_rows(lines: tuple[str,...], width: int) -> list[tuple[int,Text]]:
    """Fold sanitized text into individually reachable display rows.

    No provider calls; each fragment preserves its original line number.
    Existing native log sanitizer caps input length and number of lines.
    """
    rows=[]; budget=max(1,width-6)
    for number,line in enumerate(lines,1):
        fragments=[]; fragment=''; used=0
        for cluster in display_clusters(safe(line,limit=280)):
            cells=cell_len(cluster)
            if cells>budget:
                # Pathological cluster cannot fit. Never draw half of it;
                # the complete native archive remains available.
                cluster='…'; cells=1
            if used+cells>budget and fragment:
                fragments.append(fragment); fragment=''; used=0
            fragment+=cluster; used+=cells
        fragments.append(fragment)
        for fragment in fragments:
            row=Text('│ ',style='dim');row.append(fragment)
            row.no_wrap=True;row.overflow='ellipsis';rows.append((number,row))
    return rows


def _progress_evidence(item: Mapping[str,Any], width: int) -> Text | None:
    """Render *only* measured native counters. Never infer a percent."""
    done = item.get('completed')
    total = item.get('total')
    if type(done) is int and type(total) is int and 0 <= done <= total and total > 0:
        cells = max(4,min(14,width//5))
        filled = (done*cells)//total
        return _row('    ['+'#'*filled+'-'*(cells-filled)+']',f'{done}/{total}')
    if observed_row_state(item) in ('running','in_progress'):
        return _row('    activity ongoing · count unrecorded')
    return None



def _stage_status(value: object) -> tuple[str, str]:
    """Compact observed item status, never a native qualification verdict."""
    display = observed_status(value)
    return display.label, display.style


def _fit_cells(text: str, width: int) -> str:
    """Ellipsize at a display-cluster boundary, never mid-grapheme."""
    if width <= 0:
        return ''
    if cell_len(text) <= width:
        return text
    parts = []
    used = 0
    for cluster in display_clusters(text):
        cells = cell_len(cluster)
        if used + cells > width - 1:
            break
        parts.append(cluster)
        used += cells
    return ''.join(parts) + '…'


def _stage_line(label: object, state: object, *, selected: bool, width: int,
                repository: object = None) -> Text:
    """One row with a reserved status cell, even on a narrow portrait PTY."""
    caption = safe(label, limit=300)
    status, style = _stage_status(state)
    prefix = '› ' if selected else '  '
    # On physically tiny screens retain a readable name and the real status
    # where possible, rather than claiming a status that cannot fit.
    if width < 11:
        return Text(_fit_cells(prefix + caption, width), style='bold' if selected else '')
    status_width = 7
    budget = width - len(prefix) - status_width - 1
    if cell_len(caption) > budget and isinstance(repository, str):
        repo_name = repository.rsplit('/', 1)[-1]
        if repo_name and caption.casefold().startswith(repo_name.casefold() + ' '):
            caption = caption[len(repo_name)+1:]
    caption = _fit_cells(caption, budget)
    line = Text(prefix + caption, style='bold' if selected else '')
    line.append(' ' * (budget - cell_len(caption) + 1))
    line.append(status.rjust(status_width), style=style)
    line.no_wrap = True
    line.overflow = 'ellipsis'
    return line


def _observed_stage_counts(rows: Sequence[Mapping[str, Any]]) -> Text:
    """Counts refer to the observed roster, not required gates or test totals."""
    counts: dict[str, int] = {}
    for row in rows:
        status, _ = _stage_status(observed_row_state(row))
        counts[status] = counts.get(status, 0) + 1
    line = Text(f'Observed {len(rows)}', style='bold')
    for status in STATUS_ORDER:
        if counts.get(status):
            line.append(' · ')
            line.append(f'{counts[status]} {status}', style=status_style(status))
    return line


def _compact_progress(item: Mapping[str, Any], width: int) -> Text | None:
    """Display only actual measured counts or an observed percentage."""
    done, total = item.get('completed'), item.get('total')
    percent = item.get('percent')
    unit = item.get('unit_label')
    if unit != 'percent' and type(done) is int and type(total) is int and 0 <= done <= total and total > 0:
        value = f'{done}/{total}'
        if isinstance(unit, str) and unit:
            value += ' ' + safe(unit, limit=24)
        line = Text('    ' + value, style='cyan')
        budget = width - cell_len(line.plain) - 3
        if budget >= 4:
            cells = min(14, budget)
            filled = done * cells // total
            line.append(' [', style='dim')
            line.append('#' * filled, style='cyan')
            line.append('-' * (cells-filled) + ']', style='dim')
        return line
    if type(percent) in (int, float) and 0 <= percent <= 100:
        return Text(f'    Reported {percent:g}%', style='cyan')
    if unit != 'percent' and type(done) is int and done >= 0 and total is None:
        return Text(f'    {done} {safe(unit or "items", limit=24)} · total unknown', style='dim')
    return None


def _execution_telemetry_rows(source: Mapping[str, Any], width: int, *, compact: bool = False) -> list[Text]:
    """Render observed work separately from plan position and command exit."""
    rows = []
    for label, index, total in (('Pipeline phase', 'phase_index', 'phase_total'),
                                ('Target phase', 'target_phase_index', 'target_phase_total')):
        i, n = source.get(index), source.get(total)
        if type(i) is int and type(n) is int and 1 <= i <= n:
            rows.append(_row(label, f'{i}/{n} (position)'))
    positions, rows = rows, []
    done, total = source.get('completed'), source.get('total')
    percent = source.get('percent')
    unit = safe(source.get('unit_label') or 'items', limit=24)
    if unit == "percent" and type(percent) in (int, float) and 0 <= percent <= 100:
        rows.append(_row("Reported" if compact else "Reported progress",
                         f"{percent:g}%" if compact else f"{percent:g}% · work total unknown"))
    elif unit != 'percent' and type(done) is int and type(total) is int and 0 <= done <= total and total > 0:
        from .rich_progress import ThreeLineProgressState, render_three_line_progress
        state = ThreeLineProgressState(completed=done, total=total, unit_label=unit)
        _, bar, _ = render_three_line_progress(state, max(4, min(14, width // 5)))
        rows.append(_row('Measured', f'{done}/{total} {unit}' if compact else f'{done}/{total} {unit} {bar}'))
    elif type(percent) in (int, float) and 0 <= percent <= 100:
        rows.append(_row('Reported' if compact else 'Reported progress',
                         f'{percent:g}%' if compact else f'{percent:g}% · total unknown'))
    else:
        known = done is not None and unit != 'percent'
        value = f'{done} {unit} · total unknown' if known else 'indeterminate'
        rows.append(_row('Work' if compact and not known else 'Measured',
                         'unknown' if compact and not known else value))
    counters = [('passed', 'tests_passed'), ('failed', 'tests_failed'), ('skipped', 'tests_skipped')]
    if any(source.get(key, 0) for key in ('tests_total', 'tests_passed', 'tests_failed', 'tests_skipped')):
        parts = [f'{source[key]} {label}' for label, key in counters if key in source]
        if source.get('tests_total'):
            parts.append(f"{source['tests_total']} total")
        rows.append(_row('Tests observed', ' · '.join(parts)))
    if source.get('warnings') or source.get('errors'):
        parts = [f'{source[key]} {key}' for key in ('warnings', 'errors') if key in source]
        rows.append(_row('Diagnostics', ' · '.join(parts), style='red' if source.get('errors') else 'yellow'))
    for key, label in (('current_task', 'Task'), ('current_test', 'Test'), ('failed_task', 'Failed task'),
                       ('test_assemblies', 'Assemblies'), ('task_execution_count', 'Tasks started'),
                       ('task_completed_count', 'Tasks finished'), ('task_resume_count', 'Task resumes')):
        if source.get(key) is not None and source[key] != '':
            rows.append(_row(label, source[key]))
    return rows + positions if compact else positions + rows

@dataclass(frozen=True)
class WorkflowDetail:
    """Read-only, identity-bound records already admitted by the native observer."""
    label: str
    rows: tuple[Mapping[str, Any], ...] = ()
    lines: tuple[str, ...] | None = None
    selected: int = 0
    warning: str = ''
    message: str = 'No observed records'
    reveal_selection: bool = False
    controls: str = '↑↓ · Enter · b · l · v · [] · g/G · r · q'
    short_controls: str = ''
    output_filter: OutputFilter | None = None


def _compact_live_view(*, title: Text, label: str, entries: Sequence[Text],
                       viewport: Any, width: int, height: int, controls: str,
                       raw_lines: tuple[str, ...] = (), context: str = '',
                       identity: Sequence[Text] = (), feedback: str = '',
                       notice: str = '', color: str = 'cyan',
                       short_controls: str = '', supplemental: Sequence[Text] = (),
                       output_editor: OutputFilter | None = None,
                       pinned_output: Sequence[str] = ()) -> Group:
    """One height-budgeted M6 frame; identity and controls are sticky chrome."""
    limit = max(1, height-3)
    # Reserve the last usable rows for content, not borders.
    framed = width >= 24 and limit >= 7
    inner_width = max(1, width-4 if framed else width)
    inner_limit = limit-2 if framed else limit
    heading = title.copy()
    heading.no_wrap=True;heading.overflow='ellipsis'
    if short_controls and cell_len(controls) > inner_width:
        controls = short_controls
    if cell_len(controls) > inner_width:
        # Shorten existing controls without changing the native input lease.
        if 'Ctrl+C' in controls:
            controls = 'Ctrl+C interrupt' if inner_width >= 16 else 'Ctrl+C'
        elif label == 'HELP':
            controls = '? back · q'
        elif '←' in controls:
            controls = '↑↓ ← r q' if inner_width >= 8 else '← q'
        elif 'Enter' in controls:
            controls = '↑↓ ↵ b r q'
        else:
            controls = '0–5 ↑↓ r q' if 'q' in controls else '0–5 ↑↓ r'
    if output_editor is not None and output_editor.draft is not None:
        controls = output_editor.edit_footer(inner_width)
    footer = Text(controls, style='reverse', no_wrap=True, overflow='ellipsis')
    if inner_limit == 1:
        return Group(footer)
    if inner_limit == 2:
        return Group(heading, footer)
    # Reserve the title/footer and usable content before optional chrome.
    minimum_body = min(3, max(1, inner_limit-2))
    # A read refusal/stale notice is more important than optional identity.
    notice_budget = int(bool(notice) and inner_limit >= 4)
    minimum_body = min(minimum_body, max(1, inner_limit-2-notice_budget))
    optional_budget = max(0, inner_limit-2-minimum_body)
    has_location = inner_limit >= 6 and optional_budget > notice_budget
    optional_budget -= int(has_location)
    identity_limit = max(0, optional_budget-notice_budget)
    chrome = []
    if cell_len(heading.plain) > inner_width and '  ' in heading.plain:
        split = heading.plain.index('  ')
        status = heading[split+2:]
        status.no_wrap=True;status.overflow='ellipsis'
        heading = heading[:split]
        heading.no_wrap=True;heading.overflow='ellipsis'
        if identity_limit > 0:
            chrome.append(status)
        else:
            # At the smallest size the actual native state takes precedence
            # over the surface name, which would otherwise clip the status.
            status.append(' · '); status.append_text(heading)
            heading = status
    if context and len(chrome) < max(0, min(identity_limit, inner_limit-4)):
        chrome.append(Text(safe(context,limit=200),style='dim',no_wrap=True,overflow='ellipsis'))
    # Context is orientation, not another identity page. A small, stable
    # budget leaves the stage list and log body as the visual priority.
    identity_budget = max(0, min(3, identity_limit-len(chrome), inner_limit-6-len(chrome)))
    chrome.extend(row.copy() for row in identity[:identity_budget])
    notices = []
    if notice and optional_budget > len(chrome):
        text=Text(safe(notice,limit=300),style='yellow')
        available=max(0,min(3,optional_budget-len(chrome)))
        notices=text.wrap(Console(width=inner_width,color_system=None),inner_width,overflow='fold')[:available]
        for row in notices:row.no_wrap=True;row.overflow='ellipsis'
    capacity = max(1, inner_limit-2-int(has_location)-len(chrome)-len(notices))
    # Reserve actual physical rows for the latest child line(s), instead of
    # letting long stage rosters push prompts and output outside the viewport.
    # Never give a passive child a keyboard lease or change its log bytes.
    preview = []
    if pinned_output:
        from .workspace_viewport import _chunks
        preview_limit = min(3, max(1, capacity - 1))
        fragments = [fragment for line in pinned_output[-3:]
                     for fragment, _ in _chunks(line, inner_width, 0)]
        if fragments:
            if preview_limit >= 3:
                preview.append(Text('LATEST OUTPUT', style='bold cyan', no_wrap=True))
            preview.extend(Text(part, no_wrap=True, overflow='ellipsis')
                           for part in fragments[-(preview_limit-len(preview)):])
            capacity -= len(preview)
    logical = (*tuple(row.plain for row in entries), *raw_lines)
    visible = viewport.update(logical, inner_width, max(1, capacity))
    location = Text(f'{label} · row {min(viewport.cursor.line+1,max(1,len(logical)))}/{len(logical)}'
                    + (f' · {safe(feedback)}' if feedback else ''),
                    style='bold cyan', no_wrap=True, overflow='ellipsis')
    from .workspace_viewport import _chunks
    body = []
    for number in range(viewport.cursor.line, len(logical)) if capacity else ():
        offset = viewport.cursor.offset if number == viewport.cursor.line else 0
        for fragment, end in _chunks(logical[number],inner_width,offset):
            styled = entries[number][offset:end] if number<len(entries) and fragment==logical[number][offset:end] else Text(fragment)
            styled.no_wrap=True;styled.overflow='ellipsis'
            body.append(styled)
            offset=end
            if len(body)>=len(visible):break
        if len(body)>=len(visible):break
    # When a short stage list fits, use otherwise blank rows for actual
    # adjacent observations. These never alter the page's logical anchors.
    spare = capacity-len(body)
    if spare > 1:
        for row in supplemental[:spare]:
            copy = row.copy()
            copy.no_wrap=True;copy.overflow='ellipsis'
            body.append(copy)
    blocks = [heading, *chrome, *notices, *([location] if has_location else []), *body, *preview, footer]
    if framed:
        return Group(shared_panel('M6 · NATIVE LIVE',blocks,color=color,width=width))
    return Group(*blocks)


def build_live_view(kind: str, source: Mapping[str, Any], *, width: int = 80,
                    selected: int = 0, detail: bool = False, verbose: bool = False,
                    logs: bool = False, log_lines: tuple[str,...] = (),
                    log_page: int = 0, log_error: str = '',
                    icons: str | None = None, focus: str = 'overview',
                    focus_page: int = 0, height: int | None = None,
                    viewport: Any = None, reveal_selection: bool = False,
                    workflow_detail: WorkflowDetail | None = None,
                    output_filter: OutputFilter | None = None) -> Group:
    """One projection; no I/O, source inference or mutation side effects."""
    if not isinstance(source, Mapping):
        raise TypeError('M6 native view requires existing structured evidence')
    width = max(1, int(width))
    mode = icons or icon_mode()
    if mode not in ('ascii','unicode','nerd'):
        raise ValueError('Unsupported existing icon preference')
    if kind not in ('ci','run','overlay','execution'):
        raise ValueError('Unsupported M6 live evidence type')
    if focus not in ('overview','identity','stages','events','output','evidence'):
        raise ValueError('Unsupported M6 focus page')

    remote = source.get('remote') if isinstance(source.get('remote'), Mapping) else {}
    evidence = source.get('evidence') if isinstance(source.get('evidence'), Mapping) else {}
    native = source.get('native_apply') if isinstance(source.get('native_apply'), Mapping) else {}
    ci = source.get('ci') if isinstance(source.get('ci'), Mapping) else {}
    credential = source.get('credential_health') if isinstance(source.get('credential_health'), Mapping) else {}
    if credential.get('schema') is not None:
        from .m6_credential_evidence import bound as bound_health
        credential = bound_health(credential, repository=source.get('repository'),
                                  source_sha=source.get('source_sha'), session_id=source.get('session_id')) or {}
    state = (observed_row_state(remote) if kind == 'run' else
             _facts(source, 'state','completion_status','status'))
    if kind == 'overlay' and observed_status(state).label == 'PASS':
        # Apply return zero is not a committed/session-qualified delivery.
        commit = _facts(native, 'commit') or _facts(source, 'commit')
        session = _facts(source, 'session_id', 'native_delivery_session_id')
        if not (re.fullmatch(r'[0-9a-f]{40}', str(commit or '')) and
                re.fullmatch(r'[0-9a-f]{32}', str(session or '')) and
                str(native.get('state') or source.get('native_apply_state') or '') == 'COMMITTED'):
            state = 'APPLY_RETURNED_COMMIT_SESSION_UNVERIFIED'
    if (kind == 'ci' and observed_status(state).label == 'PASS'
            and not (state == 'REQUIRED_CHECKS_PASSED' and source.get('checks_qualified') is True)):
        state = 'CHECKS_EVIDENCE_PENDING'
    if kind == 'ci' and state == 'REQUIRED_CHECKS_PASSED':
        # This is the *native* qualified state, not a guess from green jobs.
        status_msg = 'Native required checks passed; release NOT qualified'
    elif kind == 'ci':
        status_msg = 'Native CI NOT QUALIFIED · release NOT qualified'
    elif kind == 'run':
        status_msg = 'Provider run observed · native qualification independent'
    elif kind == 'execution':
        status_msg = 'Command observation · native result and qualification independent'
    else:
        status_msg = 'Native commit/session evidence required · no release claim'
    name = {'ci':'PR CHECKS','run':'GITHUB RUN','overlay':'OVERLAY APPLY','execution':'EXECUTION'}[kind]
    if kind == 'overlay' and source.get('ci24_tracking') is True:
        name = 'CI24 NATIVE TRACKER'
        status_msg = 'Provider observation and native qualification independent'
    if kind == 'overlay' and source.get('lifecycle_observation') is True:
        name = 'NATIVE LIFECYCLE'
        status_msg = 'Native lifecycle receipt · owner, hosted and release gates separate'
    status_label,status_color = _status(state)
    title = Text(f'DEVTOOL · {name}', style='bold')
    title.append('  ' + status_label, style=status_color)

    sticky_identity = []
    repository = _facts(source,'repository','repo_root') or _facts(remote,'repository')
    if repository is not None:
        sticky_identity.append(_row('Repository',repository))
    elapsed = _facts(source,'elapsed')
    if elapsed is not None:
        sticky_identity.append(_row('Elapsed',elapsed))
    elif _facts(source,'monitor_elapsed') is not None:
        sticky_identity.append(_row('Monitor elapsed',source['monitor_elapsed']))
    if kind == 'execution':
        # Execution has no navigation lease. Keep command and observation age
        # in chrome, and leave diagnostic identity in its own body section.
        sticky_identity = [_row('Command',_facts(source,'command') or 'not recorded')]
        if elapsed is not None:
            sticky_identity.append(_row('Elapsed',elapsed))
        if source.get('last_output_age') is not None:
            sticky_identity.append(_row('Last output',source['last_output_age']))
    else:
        branch = _facts(source,'branch','head_branch') or _facts(remote,'head_branch')
        if kind == 'run' and _facts(remote,'id','run_id') is not None:
            sticky_identity.append(_row('Run',_facts(remote,'id','run_id')))
        elif branch is not None:
            sticky_identity.append(_row('Branch',branch))
    color='red' if observed_status(state).style == 'bold red' else 'cyan'

    live_width = max(1, width - (4 if height is not None and width >= 24 and height - 3 >= 7 else 0))

    if workflow_detail is not None:
        if kind != 'ci' or viewport is None or height is None:
            raise ValueError('Workflow details require the existing bounded CI view')
        detail_page = workflow_detail
        entries: list[Text] = []
        if detail_page.warning and not detail_page.rows and not detail_page.lines:
            viewport.reset()
        selected_detail_row = None
        for index,item in enumerate(detail_page.rows):
            if index == detail_page.selected:
                selected_detail_row = len(entries)
            label = _facts(item,'name','label','id','number')
            provider_state = observed_row_state(item)
            entries.append(_stage_line(label, provider_state, selected=index==detail_page.selected,
                                       width=live_width, repository=repository))
        if detail_page.reveal_selection and selected_detail_row is not None:
            viewport.reveal_row = selected_detail_row
        raw = _safe_log_rows(detail_page.lines) if detail_page.lines is not None else ()
        notice = detail_page.warning
        if detail_page.output_filter is not None:
            output_view = detail_page.output_filter
            original = raw
            raw = output_view.project(original)
            if output_view.query or output_view.draft is not None:
                notice = ' · '.join(filter(None, (notice, output_view.summary(len(raw), len(original)))))
            if original and not raw:
                entries.append(Text('No matching retained lines', style='yellow'))
        if not entries and not raw:
            entries.append(Text(safe(detail_page.message,limit=300),style='dim'))
        return _compact_live_view(title=title,label=safe(detail_page.label,limit=160),
            entries=entries,viewport=viewport,width=width,height=height,controls=detail_page.controls,
            raw_lines=raw,context='CI '+safe(state,limit=80),notice=notice,
            output_editor=detail_page.output_filter,
            identity=() if detail_page.label.partition(' · ')[0] == 'IDENTITY' else sticky_identity,
            color=color,short_controls=detail_page.short_controls or (
                '↑↓ Enter 0 r q ?' if detail_page.label=='WORKFLOW RUNS' else '↑↓ Enter b l r q ?'))

    identity = [
        _row('Repository', _facts(source,'repository','repo_root') or _facts(remote,'repository') or 'not recorded'),
        _row('Branch',_facts(source,'branch','head_branch') or _facts(remote,'head_branch') or 'not recorded'),
        _row('Source',_facts(source,'source_sha','head_sha') or _facts(remote,'head_sha') or 'not recorded'),
    ]
    if kind == 'execution':
        identity = [_row('Command', _facts(source,'command')),
                    _row('Target', _facts(source,'target')),
                    _row('Elapsed', _facts(source,'elapsed'))]
        if source.get('pid') is not None:
            identity.append(_row('PID',source['pid']))
        if source.get('last_output_age') is not None:
            identity.append(_row('Last output',source['last_output_age']))
        else:
            identity.append(_row('Last output','not observed'))
        for key,label in (('run_id','Run'),('node_id','Node'),('process_id','Process')):
            if source.get(key):identity.append(_row(label,source[key]))
    if kind == 'overlay':
        identity.append(_row('Artifact',_facts(source,'artifact_sha256','artifact','artifact_path')))
        if _facts(source,'runtime_sha') is not None:
            identity.append(_row('Runtime',_facts(source,'runtime_sha')))
        if source.get('elapsed') is not None:
            identity.append(_row('Elapsed',source['elapsed']))
        if source.get('run_id'):
            identity.append(_row('Run',source['run_id']))
    if kind == 'run':
        identity.append(_row('Run',_facts(remote,'id','run_id')))
        identity.append(_row('Attempt',_facts(remote,'run_attempt')))
    if kind in ('ci','run'):
        if elapsed is not None:
            identity.append(_row('Elapsed',elapsed))
        elif source.get('monitor_elapsed') is not None:
            identity.append(_row('Monitor elapsed',source['monitor_elapsed']))
        if kind == 'ci' and source.get('poll') is not None:
            identity.append(_row('Native poll',source['poll']))

    rows = (_as_rows(source.get('runs')) if kind == 'ci' else
            _as_rows(source.get('jobs')) if kind == 'run' else
            _as_rows(source.get('stages')))
    stages: list[Text] = []
    compact_roster = height is not None and (viewport is not None or kind == 'execution')
    if kind == 'ci':
        required = source.get('required') if isinstance(source.get('required'),list) else None
        missing = source.get('missing') if isinstance(source.get('missing'),list) else None
        info = []
        if source.get('poll') is not None:info.append('poll '+safe(source['poll']))
        if required is not None:info.append('required '+str(len(required)))
        if not compact_roster:
            info.append('observed '+str(len(rows)))
        if missing is not None:info.append('missing '+str(len(missing)))
        if compact_roster:
            stages.append(_observed_stage_counts(rows))
        if info:
            stages.append(_row(' · '.join(info)))
    elif kind == 'run':
        done = sum(x.get('status') == 'completed' for x in rows)
        stages.append(_observed_stage_counts(rows) if compact_roster else
                      _row(f'Jobs {done}/{len(rows)}' if rows else 'No observed jobs'))
    cap=len(_limited(rows,width=width))
    start=0 if focus=='stages' else max(0,min(selected,len(rows)-1)-max(0,cap-1))
    visible_rows=(rows if viewport is not None else rows[:80] if focus=='stages' else rows[start:start+cap])
    if viewport is not None:start=0
    selected_stage_row = None
    for i,item in enumerate(visible_rows,start=start):
        if i == selected:
            selected_stage_row = len(stages)
        label = _facts(item,'name','label','phase','kind')
        state_item = observed_row_state(item)
        indicator,style=_status(state_item)
        prefix='› ' if i==selected else '  '
        caption=prefix+safe(label,limit=180)
        if compact_roster:
            stages.append(_stage_line(label, state_item, selected=i==selected, width=live_width,
                                      repository=repository))
        elif width<60 and viewport is None:
            # Do not sacrifice workflow names to fit long status labels.
            stages.append(_row(caption))
            stages.append(_row('    '+indicator,style=style))
        else:
            stages.append(_row(caption,indicator,style=style,
                               label_style='bold' if i == selected and viewport is not None else 'default'))
        if item.get('provider_status') is not None:
            stages.append(_row('    Provider result (not qualification)', item['provider_status'],
                               style=observed_status(item['provider_status']).style))
        # The presenter marks its synthetic command row: the authoritative
        # tracker telemetry is rendered once above it. Real child-node counts
        # remain independent, even when numerically equal to the parent.
        measured = None if kind == 'execution' and item.get('command_summary') is True else (
            _compact_progress(item,live_width) if compact_roster else _progress_evidence(item,width))
        if measured is not None:
            stages.append(measured)
        if detail and i==selected:
            if compact_roster:
                stages.append(Text('    Name: ' + safe(label, limit=300)))
                stages.append(_row('    State', indicator, style=style))
            identifier = _facts(item,'id','run_id','phase_id','attempt')
            if identifier is not None:stages.append(_row('    ID',identifier))
            if kind=='overlay':
                for key,label in (('attempt','Attempt'),('node_id','Native node'),('exit_code','Native exit'),('elapsed','Observed elapsed'),('unit_label','Measured unit')):
                    if item.get(key) is not None:stages.append(_row('    '+label,item[key]))
            if kind=='run':
                for step in (_as_rows(item.get('steps'))[:100] if focus=='stages' else _limited(_as_rows(item.get('steps')),width=width)[:3]):
                    flag,stepstyle = _status(observed_row_state(step))
                    stages.append(_row('    '+safe(step.get('name')),flag,style=stepstyle))
            if kind=='ci':
                attempt = _facts(item,'attempt','run_attempt')
                if attempt is not None:stages.append(_row('    Attempt',attempt))
    if kind=='ci' and isinstance(source.get('missing'), list):
        for missing in (source['missing'] if viewport is not None else _limited(source['missing'],width=width)[:3]):
            stages.append(_row('MISSING',missing,style='yellow'))
    if kind == 'execution':
        compact_execution = height is not None and height <= 10 and viewport is None and focus == 'overview'
        telemetry = _execution_telemetry_rows(source, width, compact=compact_execution)
        if selected_stage_row is not None:
            selected_stage_row += len(telemetry)
        # This is a passive surface, not a navigable stage roster. Prefer
        # the command row immediately after measured progress when tiny.
        stages = telemetry[:1] + stages + telemetry[1:] if compact_execution else telemetry + stages
        if source.get('detail'):
            # A tracker may report the most recent stdout line as its detail.
            # Avoid printing the same observation twice on the live overview.
            # Compare complete input text, not a common truncated prefix or
            # a common redaction marker (distinct errors must remain distinct).
            if height is None or focus != 'overview' or source['detail'] not in log_lines[-3:]:
                stages.append(_row('Detail',source['detail']))
    ci24_progress = source.get('ci24_observation')
    if kind == 'overlay' and isinstance(ci24_progress, Mapping):
        if ci24_progress.get('run_id') is not None:
            stages.append(_row('CI24 observed run', ci24_progress['run_id']))
        if ci24_progress.get('archive_progress') is not None:
            stages.append(_row('CI24 verified archive bytes', ci24_progress['archive_progress']))
        if ci24_progress.get('receipt_state') is not None:
            stages.append(_row('CI24 native receipt', ci24_progress['receipt_state']))
    if not stages:stages=[_row('No native stages observed')]
    if len(rows)>len(visible_rows):
        stages.append(_row('Additional stages retained in native JSON'))

    events: list[Text]=[]
    provided = _as_rows(source.get('events'))
    for row in (provided[-80:] if viewport is not None or focus=='events' else provided[-(2 if width<60 else 4):]):
        stamp = _facts(row,'timestamp','observed_at','at')
        line = _facts(row,'message','name','phase','type','kind')
        if row.get('historical') is True:
            line = 'saved: ' + str(line or 'event')
        detail_state = _facts(row, 'state', 'status', 'conclusion')
        if detail_state is not None:
            line = str(line or 'event') + ' · ' + safe(detail_state)
        if row.get('time_origin')=='observed-callback':line='observed: '+str(line or 'event')
        events.append(_row(safe(stamp) if stamp else 'time unrecorded',safe(line)))
    if source.get('event_stream_state') == 'UNVERIFIED':
        events.insert(0, _row('Native journal readback unavailable',style='yellow'))
    if kind=='ci' and state=='CHECKS_FAILED':
        diagnosis = source.get('diagnosis') if isinstance(source.get('diagnosis'),Mapping) else {}
        failures = _as_rows(diagnosis.get('failures'))
        for failure in failures[:2]:
            for job in _as_rows(failure.get('jobs'))[:2]:
                events.append(_row('FAIL',_facts(job,'name') or 'native job failed',style='red'))
                for snippet in list(job.get('excerpt') or [])[:(3 if logs else 1)]:
                    events.append(_row('  ',snippet))
    has_events = bool(events)
    if not events:events.append(_row('No timestamped native events provided'))

    output = [_row('Original stdout/stderr and exit status remain with native command/log')]
    if kind in ('execution','overlay'):
        if kind == 'overlay':
            output.append(_row('Bounded redacted preview', f"{source.get('output_seen',0)} observed lines · {len(log_lines)} retained"))
            output.append(_row('Last child output',source.get('last_output_age') or 'not observed'))
        output.extend(_row(' ', line) for line in (log_lines[-400:] if focus == 'output' else log_lines[-3:]))
    elif logs:
        if log_error:
            output.append(_row('Log GET refused',log_error,style='yellow'))
        elif log_lines and viewport is not None:
            pass  # source paging below; do not wrap the entire archive
        elif log_lines:
            size = log_page_size(width,height)
            fragments = log_display_rows(log_lines,width)
            page_count = (len(fragments) + size - 1) // size
            current = min(max(0, log_page), page_count - 1)
            offset = current * size
            end = min(len(fragments), offset + size)
            output.append(_row(f'Log page {current+1}/{page_count}',
                               f'Lines {fragments[offset][0]}-{fragments[end-1][0]}/{len(log_lines)}'))
            output.extend(row for _,row in fragments[offset:end])
        else:
            output.append(_row('Logs not fetched; press l on a selected verified run'))
    else:
        output.append(_row('l logs (explicit GET only) · [ prev  ] next' if kind!='overlay' else
                           'Native output is not buffered or replaced by M6'))

    proof: list[Text] = []
    if kind=='ci':
        proof.append(_row('Native CI',_facts(source,'state')))
        for key in ('policy_sha256','source_binding','session_id'):
            if source.get(key) is not None:proof.append(_row(key,source[key]))
    elif kind=='run':
        proof.append(_row('Provider conclusion',_facts(remote,'conclusion','status')))
        proof.append(_row('Source binding',_facts(source,'source_binding')))
    elif kind == 'execution':
        proof.append(_row('Command exit', _facts(source,'returncode')))
        for key,label in (('process_status','Process status'),('process_exit_code','Process exit'),('log_path','Native log')):
            if source.get(key) is not None:proof.append(_row(label,source[key]))
        if source.get('observation_unavailable'):
            proof.append(_row('Native observation unavailable',style='yellow'))
    else:
        proof.append(_row('Transaction',_facts(native,'transaction_id') or _facts(source,'transaction_id') or 'not recorded'))
        proof.append(_row('Commit',_facts(native,'commit') or _facts(source,'commit') or 'not recorded'))
        proof.append(_row('Session',_facts(source,'session_id','native_delivery_session_id') or 'not recorded'))
        for key,label in (('native_exit','Native result exit'),('rollback_state','Rollback'),('validation_state','Validation'),('recovery_guidance','Recovery'),('validation_session_id','Validation session'),('validation_revision','Validation revision'),('recovered_phases','Recovered phases'),('recovery_result','Native recovery result'),('prompt_state','Last native confirmation'),('execution_sequence','EXO sequence'),('remote_state','Remote delivery'),('required_ci_state','Required CI'),('ci24_state','CI24')):
            if source.get(key) is not None:proof.append(_row(label,source[key]))
    ci24_observation = source.get('ci24_observation')
    if kind == 'overlay' and isinstance(ci24_observation, Mapping):
        for key, label in (('source_sha','CI24 source'),('pr_number','CI24 PR'),('run_id','CI24 run'),
                           ('attempt','CI24 attempt'),('workflow_id','CI24 workflow'),
                           ('provider_state','CI24 provider state'),('provider_conclusion','CI24 provider conclusion'),
                           ('archive_progress','CI24 archive bytes verified'),('receipt_state','CI24 native receipt'),
                           ('efficiency_status','QRE observation status'),
                           ('efficiency_summary','QRE efficiency (observed)'),
                           ('efficiency_reasons','QRE invalidation reasons'),
                           ('efficiency_provenance','QRE provenance'),
                           ('efficiency_savings','QRE estimated savings'),
                           ('efficiency_overhead','QRE verification overhead')):
            if ci24_observation.get(key) is not None:
                proof.append(_row(label, ci24_observation[key]))
        verified = ci24_observation.get('exact_verified') is True
        proof.append(_row('CI24 exact-source qualification', 'VERIFIED NATIVE RECEIPT' if verified else 'NOT VERIFIED',
                          style=status_style('PASS' if verified else 'UNVERIF')))
    for key in ('pr_url','pr_head','ci_state'):
        if evidence.get(key) is not None:
            proof.append(_row(key,evidence[key]))
    if credential:
        from .m6_credential_evidence import freshness
        proof.append(_row('M4 evidence freshness', freshness(credential)))
        # Only explicitly supplied *public* fields from existing M4 diagnostics.
        for key in ('auth_mode','app_name','installation_id','repository_coverage',
                    'status','reason','identity_verified','effective_read_verified',
                    'observed_at','probe_expires_at',
                    'required_capability','granted_capability','expiry_state','permission_drift',
                    'fork_access','base_access','authenticated','authorized_for_operation',
                    'remote_verified','required_ci_qualified'):
            if credential.get(key) is not None:
                label = 'M4 recorded ' if credential.get('schema') and key in ('status','reason','identity_verified','effective_read_verified') else 'M4 '
                proof.append(_row(label+key,credential[key],key=key))
    if not credential and kind != 'execution':
        proof.append(_row('Credential health', 'UNVERIFIED; no M4 provider diagnostic supplied'))
    elif credential:
        for name in ('authenticated', 'authorized_for_operation', 'remote_verified', 'required_ci_qualified'):
            if name not in credential:
                proof.append(_row('M4 ' + name, 'UNVERIFIED; no evidence'))
    if kind == 'ci' and state == 'REQUIRED_CHECKS_PASSED':
        proof.extend((_row('Native required checks passed'),_row('release NOT qualified')))
    else:
        proof.append(_row(status_msg))
    hints = ('j/k navigate · Enter detail · v verbose · l logs · [ prev  ] next · r refresh · q detach'
             if kind!='overlay' else 'Native lifecycle events only · original logs preserved')

    if kind == 'execution' or (kind == 'overlay' and source.get('overlay_navigation') is not True):
        hints = 'Ctrl+C native interrupt · native input and output retained'
    elif kind == 'overlay':
        hints = '0–5 pages · ↑↓ · [ prev  ] next · g/G · a · r refresh · Ctrl+C native interrupt'
    if kind=='ci' and source.get('m6_drilldown_available') is True:
        hints='↑↓ select · →/Enter open run · l run logs · b back · r refresh · q detach'
    output_block = _segment('OUTPUT','logs',mode,output)
    blocks = [title,
              _segment('IDENTITY','repo',mode,
                       identity[:(5 if kind=='run' else 4 if kind=='overlay' else 3)]
                       if width<60 and kind != 'execution' else identity[:5] if kind == 'execution' else identity),
              _segment('STAGES','stage',mode,stages),
              _segment('EVENTS','events',mode,events),
              output_block,
              _segment('EVIDENCE','evidence',mode,proof[:5 if width<60 else len(proof)]),
              _segment(hints,'keys',mode,[]) if verbose or width>=60 or kind=='execution' else _row(hints if kind=='overlay' else '↑↓ · →/Enter open run · l · r · q' if kind=='ci' and source.get('m6_drilldown_available') is True else 'j/k · Enter · l · v · r · q')]
    feedback_messages = {
        'REFRESH_REQUESTED': 'Refresh requested · native bounded interval only',
        'REFRESH_CONSUMED': 'Refresh shortcut consumed · awaiting native observation',
        'NATIVE_OBSERVATION_RENDERED': 'Native observation rendered · provider verdict unchanged',
    }
    feedback_code = source.get('m6_ui_feedback')
    feedback = feedback_messages.get(feedback_code) if isinstance(feedback_code, str) else None
    if feedback:
        blocks.insert(1, _row('UI', feedback, style='cyan'))

    if verbose and kind in ('run', 'ci'):
        extra = []
        if kind == 'run':
            extra.append(_row('Run status', _facts(remote, 'status')))
        else:
            extra.append(_row('CI state', _facts(source, 'state')))
        if rows:
            current = rows[min(max(0, selected), len(rows)-1)]
            extra.extend([
                _row('Selected', f'{min(max(0, selected),len(rows)-1)+1}/{len(rows)}'),
                _row('Item status', _facts(current, 'status')),
                _row('Item conclusion', _facts(current, 'conclusion')),
            ])
            if kind == 'run':
                extra.append(_row('Recorded steps',len(_as_rows(current.get('steps')))))
        blocks.insert(len(blocks)-1,
                      _segment('VERBOSE DETAILS · VERBOSE ON','evidence',mode,extra))

    if logs and kind in ('run', 'ci'):
        # A requested log inspection must be visible on short portrait PTYs.
        # Preserve every panel, but move OUTPUT directly after IDENTITY;
        # otherwise Live(vertical_overflow='ellipsis') hides the log pages.
        output_index = next(i for i, block in enumerate(blocks)
                            if block is output_block)
        blocks.insert(2 + bool(feedback) + 2 * bool(verbose),
                      blocks.pop(output_index))

    if logs and kind in ('ci','run'):
        # Log-focus mode prevents short portrait PTYs from clipping requested
        # evidence beneath stages, events and expanded verbose metadata.
        # 'l' restores the complete vertical view, without changing source.
        focused = [title]
        if feedback:
            focused.append(_row('UI',feedback,style='cyan'))
        # Do not displace log data with a redundant verbose banner.
        if kind == 'run':
            focused.extend((_row('Run',_facts(remote,'id')),
                            _row('Attempt',_facts(remote,'run_attempt')),
                            _row('Source',_facts(remote,'head_sha'))))
        else:
            focused.append(_row('Native CI',_facts(source,'state')))
        focused.extend((output_block, _row(status_msg), _row(hints)))
        blocks = focused

    # Focus pages work for CI, provider runs AND overlays. They are pure
    # projections; only the existing CI monitor handles keyboard/provider GET.
    # Overlay navigation is leased only within input-free native file loops.
    page_labels={'identity':'IDENTITY','stages':'STAGES','events':'EVENTS',
                 'output':'OUTPUT','evidence':'EVIDENCE'}
    if kind == 'execution' and height is not None and focus == 'overview' and viewport is None:
        from .workspace_viewport import FocusViewport
        # Execution owns no navigation keys; prioritize actual progress and
        # current output, never imply that hidden journal data is absent.
        viewport = FocusViewport()
        entries = list(stages)
        if has_events:
            entries.extend((_header('EVENTS','events',mode), *events))
        entries.extend((_header('EVIDENCE','evidence',mode), *proof))
        # A noninteractive execution screen cannot open page 1. Keep the
        # remaining diagnostics in the body, without repeating sticky rows.
        sticky = {row.plain for row in sticky_identity}
        diagnostics = [row for row in identity if row.plain not in sticky]
        if diagnostics:
            entries.extend((_header('DETAILS','repo',mode), *diagnostics))
        return _compact_live_view(title=title,label='STAGES',entries=entries,
            viewport=viewport,width=width,height=height,controls=hints,
            identity=sticky_identity,color=color,short_controls='Ctrl+C native interrupt',
            pinned_output=log_lines)
    if viewport is not None and height is not None:
        # Live-only compact frame: source anchors survive reflow and all
        # retained rows are reachable. Keep critical controls outside body.
        sections = {'identity':identity, 'stages':stages, 'events':events,
                    'output':output, 'evidence':proof}
        if logs and focus == 'output':
            sections['output'] = [output[0]]
            if log_error:
                sections['output'].append(_row('Log GET refused', log_error, style='yellow'))
            elif log_lines:
                pass  # sanitized immutable log rows are paged below
            else:
                sections['output'].append(_row('Logs not fetched; press l'))
        if focus == 'overview':
            # Overview is a stage-first summary. Full identity, unobserved
            # sections and logs remain on their existing numbered pages.
            entries = []
            overview_keys = ['stages']
            if has_events:
                overview_keys.append('events')
            if log_lines or log_error:
                overview_keys.append('output')
            overview_keys.append('evidence')
            for key in overview_keys:
                entries.append(_header(page_labels[key], 'stage', mode))
                if key == 'stages' and selected_stage_row is not None and reveal_selection:
                    viewport.reveal_row = len(entries) + selected_stage_row
                if key == 'evidence' and (kind in ('ci','run') or source.get('overlay_navigation')):
                    entries.append(_row(status_msg))
                else:
                    entries.extend(sections[key])
        else:
            entries = list(sections[focus])
            if focus == 'stages' and selected_stage_row is not None and reveal_selection:
                viewport.reveal_row = selected_stage_row
        if verbose and kind in ('ci','run') and focus in ('overview','stages','evidence'):
            entries.extend([Text('VERBOSE DETAILS · VERBOSE ON'), *extra])
        controls = ('0–5 · ↑↓ · [] · g/G · a · r' if source.get('overlay_navigation') is True else 'Native input retained · Ctrl+C native interrupt') if kind=='overlay' else '0–5 · ↑↓ · [] · g/G · a · l · r · q'
        if kind == 'execution':
            controls = hints
        log_view = focus=='output' and (logs or kind=='overlay') and bool(log_lines) and not log_error
        raw_output = _safe_log_rows(log_lines) if log_view else ()
        filter_notice = ''
        if focus == 'output' and (logs or kind=='overlay'):
            if kind=='overlay':
                # Keep the three native context rows and all retained preview
                # text reachable instead of shortening to 140 characters.
                entries = list(output[:3])
            if output_filter is not None:
                original = raw_output
                raw_output = output_filter.project(original)
                if output_filter.query or output_filter.draft is not None:
                    filter_notice = output_filter.summary(len(raw_output),len(original))
                if not raw_output and original:
                    entries.append(Text('No matching retained lines',style='yellow'))
                if kind in ('ci','run') or (kind=='overlay' and source.get('overlay_navigation') is True):
                    controls += ' · / filter'

        supplemental = []
        if focus == 'stages':
            # Default stage focus should still expose nearby real observations
            # when there is room, rather than an almost empty terminal.
            if provided:
                supplemental.extend((_header('EVENTS','events',mode), *events[-3:]))
            if log_lines and kind == 'overlay' and source.get('overlay_navigation') is True:
                supplemental.extend((_header('OUTPUT','logs',mode), *output[-3:]))
            supplemental.extend((_header('EVIDENCE','evidence',mode), *proof[:4]))
        short_controls = ('Ctrl+C native interrupt' if kind=='execution' or (kind=='overlay' and source.get('overlay_navigation') is not True)
                          else '0–5 ↑↓ [] / r' if kind=='overlay' and focus=='output' and output_filter is not None else '0–5 ↑↓ [] a r' if kind=='overlay' else '0–5 ↑↓ [] / l r q ?' if focus=='output' and output_filter is not None else '0–5 ↑↓ [] a l r q ?')
        return _compact_live_view(title=title,label=focus.upper(),entries=entries,
            viewport=viewport,width=width,height=height,controls=controls,
            raw_lines=raw_output,feedback=feedback or '',notice=filter_notice,
            output_editor=output_filter if focus=='output' else None,
            identity=() if focus == 'identity' else sticky_identity,
            color=color,short_controls=short_controls,supplemental=supplemental,
            pinned_output=log_lines if (kind == 'overlay' and focus in ('overview','stages')
                and source.get('overlay_navigation') is not True) else ())
    if focus != 'overview':
        entries = {'identity':identity, 'stages':stages, 'events':events,
                   'output':output, 'evidence':proof}[focus]
        if focus != 'output':
            # Preserve exact identities and long native rows in focus pages.
            if height is not None:
                folded = []
                wrapping_console = Console(width=width,color_system=None)
                for row in entries:
                    if isinstance(row,Text):
                        folded.extend(row.wrap(wrapping_console,max(1,width-4),overflow='fold',no_wrap=False))
                    else:folded.append(row)
                entries = folded
            # Height-aware paging is based on the same native rows at every width.
            page_size = 10 if width < 100 else 18
            if height is not None:page_size=min(page_size,max(1,height-13))
            page_count = max(1,(len(entries)+page_size-1)//page_size)
            current = min(max(0,int(focus_page)),page_count-1)
            visible = entries[current*page_size:(current+1)*page_size]
            page_info = _row('Page',f'{current+1}/{page_count} · recorded {len(entries)}')
        else:
            visible = entries
            page_info = _row('Details',f'{len(entries)} native rows')
        content=list(visible)
        # The details drawer is anchored BELOW the selected section; never
        # flood the top of a portrait screen with verbose metadata.
        if verbose and kind in ('ci','run') and focus in ('stages','evidence'):
            content.append(_segment('VERBOSE DETAILS · VERBOSE ON','evidence',mode,extra))
        navigation=('0 overview · 1 identity · 2 stages · 3 events · 4 output · 5 evidence')
        shortcuts=('↑↓ select · →/Enter details · [ prev  ] next · l verified logs · r refresh · q detach'
                   if kind!='overlay' else 'Native apply runs unmodified · prompts remain native')
        blocks=[title,_row('PAGE',page_labels[focus],style='bold cyan'),page_info,
                _segment(page_labels[focus],
                         {'identity':'repo','stages':'stage','events':'events',
                          'output':'logs','evidence':'evidence'}[focus],mode,content)]
        if feedback and focus!='output':
            blocks.append(_row('UI',feedback,style='cyan'))
        if kind=='execution' or (kind=='overlay' and source.get('overlay_navigation') is not True):
            blocks.append(_row(hints))
        else:
            blocks.extend((_row(navigation),_row(hints if kind=='overlay' else shortcuts)))
    elif kind not in ('overlay','execution'):
        # Keep all section shortcuts discoverable in the full-width overview.
        blocks.append(_row('0 overview · 1 identity · 2 stages · 3 events · 4 output · 5 evidence'))

    color='red' if observed_status(state).style == 'bold red' else 'cyan'
    return Group(shared_panel('M6 · NATIVE LIVE',blocks,color=color,width=width))


class OverlayLiveProjection(ForegroundLiveController):
    """One local view across the actual native overlay invocation.

    Boundary attempts are observer-local, not synthetic EXO nodes. The native
    store supplies canonical child rows. No execution result is written here.
    Input is leased only inside explicitly input-free file mutation loops.
    """
    accepts_captured_output = True
    _PAGES = ('overview','identity','stages','events','output','evidence')

    def __init__(self, *, source: Mapping[str, Any], enabled: bool | None = None,
                 console: Console | None = None, env: Mapping[str,str] | None = None,
                 auto_start: bool = False):
        from .delivery_rich import terminal_rich_enabled
        from .workspace_viewport import FocusViewport
        self.enabled = terminal_rich_enabled(env=env) if enabled is None else bool(enabled)
        super().__init__(console or Console())
        self.data = dict(source)
        self.data.setdefault('completion_status', 'in_progress')
        self.stages: deque[dict[str,Any]] = deque()
        self.events: deque[dict[str,Any]] = deque(maxlen=30)
        self._broken = False
        self._opened = False
        self._finished = False
        self._prompt_depth = 0
        self._output = deque(maxlen=400)
        self._output_filter = OutputFilter()
        from .logstore import StreamingLogRedactor
        self._output_redactor = StreamingLogRedactor()
        self._output_seen = 0
        self._last_output_at = None
        self._auto_start = auto_start
        self._state_lock = threading.RLock()
        self._started = time.monotonic()
        self._next = 0
        self._active_tokens: list[int] = []
        self._bound_nodes: set[tuple[str,str]] = set()
        self._hook_tokens: dict[tuple[str,str],int] = {}
        self._viewports = {page:FocusViewport() for page in self._PAGES}
        self.focus = 'stages'
        self.selected = 0
        self._selected_id = None
        self._follow = True
        self._detail = False
        self._reveal = True
        self._navigation = False
        self._rows: list[dict[str,Any]] = []

    def _native_rows(self) -> list[dict[str,Any]]:
        run_id = self.data.get('run_id')
        if not run_id:
            return []
        from .core.events import get_execution_store
        snapshot = get_execution_store().snapshot(run_id)
        if snapshot is None or snapshot.run_id != run_id:
            return []
        self.data['execution_sequence'] = snapshot.last_sequence
        # The immutable snapshot remains canonical. Never splice another run's
        # nodes into this invocation or replace a native boundary verdict with
        # a child hook's success before integrity checks finish.
        rows = []
        for node in snapshot.nodes:
            if (run_id,node.node_id) in self._bound_nodes:
                continue
            row = {'name':safe(node.label,limit=180),'status':node.status,
                   'id':('exo',run_id,node.node_id),'node_id':node.node_id,
                   'run_id':run_id,'exit_code':node.exit_code}
            done,total = node.progress.current,node.progress.total
            if type(done) is int and type(total) is int and 0 <= done <= total and total > 0:
                row.update(completed=done,total=total)
            rows.append(row)
        # Keep active children in the bounded view; native history is unbounded
        # by presentation and retains earlier rows independently.
        active = [row for row in rows if row['status']=='running']
        finished = [row for row in rows if row['status']!='running']
        return (finished[-80:] + active[-80:])[-160:]

    def _render(self) -> BoundedLiveFrame:
        with self._state_lock:
            rows = [dict(row) for row in self.stages] + self._native_rows() + getattr(self, '_ci24_rows', [])
            now = time.monotonic()
            for row in rows:
                if 'started_mono' in row:
                    row['elapsed'] = f"{max(0,row.get('finished_mono',now)-row['started_mono']):.1f}s"
            matches = [i for i,row in enumerate(rows) if row['id']==self._selected_id]
            self.selected = matches[0] if matches else max(0,min(self.selected,len(rows)-1))
            if self._follow and rows:
                running = [i for i,row in enumerate(rows) if row['status'] in ('running','in_progress')]
                # Prefer the actual most recently entered native boundary, then
                # a running child; terminal rows remain reachable on demand.
                wanted = running[-1] if running else len(rows)-1
                if wanted != self.selected or not matches:
                    self.selected = wanted
                    self._reveal = True
            if rows:
                self._selected_id = rows[self.selected]['id']
            self._rows = rows
            self.data.update(stages=rows,events=list(self.events),
                             elapsed=f'{max(0,now-self._started):.1f}s',
                             overlay_navigation=self._navigation, output_seen=self._output_seen,
                             last_output_age=None if self._last_output_at is None else f'{max(0,now-self._last_output_at):.1f}s ago')
            # Preserve the terminal evidence in the last frame, even on a
            # portrait display whose stage list is much longer than its height.
            view = build_live_view('overlay',self.data,width=self.console.width,
                                   height=self.console.height,focus=self.focus,
                                   selected=self.selected,detail=self._detail,
                                   viewport=self._viewports[self.focus],
                                   log_lines=tuple(self._output),
                                   output_filter=self._output_filter,
                                   reveal_selection=self._reveal or (self._follow and self.focus in ('overview','stages')))
            self._reveal = False
            return BoundedLiveFrame(view)

    def start(self) -> None:
        if not self.enabled or self._broken or self.live_active:return
        try:
            self.start_live(self._render)
            self._opened = True
        except Exception as exc:
            self._warn(exc)

    def identify(self, values: Mapping[str,Any]) -> None:
        with self._state_lock:
            for key in ('repository','artifact','artifact_sha256','source_sha','branch'):
                if values.get(key):
                    value=safe(values[key],limit=300)
                    if key=='artifact_sha256' and self.data.get(key) not in (None,'',value):
                        for field in ('transaction_id','session_id','commit','native_apply_state','validation_state','rollback_state','_committed_binding'):
                            self.data.pop(field,None)
                    self.data[key]=value
        self._refresh()

    def _event(self, name, state, meta=None):
        meta = meta if isinstance(meta,Mapping) else {}
        hook = meta.get('hook_event')
        moment = meta.get('timestamp') or meta.get('at') or (hook.get('ended_at') if isinstance(hook,Mapping) and not meta.get('integrity_failure') else None)
        self.events.append({'name':safe(name,limit=200),'status':state,
                            **({'at':safe(moment)} if moment is not None else {'observed_at':datetime.now(timezone.utc).isoformat()}),
                            'time_origin':'native' if moment is not None else 'observed-callback'})

    def notice(self, message):
        with self._state_lock:
            self._event(message,'observed')
        self.output_line(str(message))
        self._refresh()

    def begin(self, kind, phase, *, observed_start=True):
        if not self.enabled or self._broken:return None
        with self._state_lock:
            self._next += 1
            token = self._next
            key = (safe(kind),safe(phase))
            # Token is stable for this call occurrence, not an EXO identity.
            row = {'id':token,'stage_key':key,'name':f'{key[0]} · {key[1]}',
                   'status':'in_progress','attempt':token}
            if observed_start:row['started_mono']=time.monotonic()
            if len(self.stages)>=60:
                old=next((r for r in self.stages if r['status']!='in_progress'),None)
                if old is not None:
                    self.stages.remove(old)
                    self._bound_nodes.discard((old.get('run_id'),old.get('node_id')))
            self.stages.append(row)
            self._active_tokens.append(token)
            if observed_start:self._event(row['name'],'in_progress')
            self._reveal = self._follow
        # A native caller can catch an interrupted prompt/child and enter
        # rollback. Reacquire only at the next actual foreground boundary,
        # never while a nested native prompt owns input.
        if self._auto_start and not self.live_active and not self._prompt_depth and not self._finished and self.foreground():
            self.start()
        self._refresh()
        return token

    def _capture_result(self, result):
        meta = getattr(result,'metadata',None)
        meta = meta if isinstance(meta,Mapping) else {}
        identity = safe(meta['transaction_id'],limit=140) if meta.get('transaction_id') else None
        if identity is not None and self.data.get('transaction_id') not in (None,identity):
            for field in ('session_id','commit','native_apply_state','validation_state','rollback_state','_committed_binding'):
                self.data.pop(field,None)
        for key,target in (('transaction_id','transaction_id'),('native_delivery_session_id','session_id'),('native_apply_state','native_apply_state'),('commit','commit'),('validation_session_status','validation_state')):
            if meta.get(key) is not None:self.data[target] = safe(meta[key],limit=140)
        if meta.get('validation_deferred') is True:self.data['validation_state'] = 'deferred'
        if meta.get('rolled_back_during_apply') is True:
            self.data['rollback_state'] = 'native rollback returned '+safe(meta.get('rollback_returncode'))
        receipt = meta.get('rollback_receipt')
        if isinstance(receipt,Mapping):
            self.data['rollback_state'] = safe(receipt.get('state'))
        # Guidance is derived only from actual native metadata. Never
        # infer recovery success or suggest reapplying a committed artifact.
        if self.data.get('validation_state') in ('deferred','paused','recovery-required','rollback-failed','rollback-running'):
            self.data['recovery_guidance']='Inspect native validation session and recovery status; do not replay apply.'
        if meta.get('rolled_back_during_apply') is True or isinstance(receipt,Mapping):
            self.data['recovery_guidance']='Inspect native rollback receipt before any retry.'
        return meta

    def end(self, token, *, results=(), native_value=None, optional=False, error=None):
        if token is None or not self.enabled or self._broken:return
        with self._state_lock:
            row = next((r for r in self.stages if r['id']==token),None)
            if token in self._active_tokens:self._active_tokens.remove(token)
            if row is None or row['status']!='in_progress':return
            row['finished_mono'] = time.monotonic()
            if error is not None:
                code=130 if isinstance(error,KeyboardInterrupt) else error.code if isinstance(error,SystemExit) and type(error.code) is int else None
                state = 'interrupted' if code in (129,130,143) else 'timed_out' if code==124 else 'unverified' if code==0 else 'failure'
                if code is not None:row['exit_code']=code
                row['exception_type'] = type(error).__name__
                meta = {}
            else:
                results = list(results)
                failed = next((r for r in results if getattr(r,'returncode',None) not in (0,None)),None)
                picked = failed or (results[-1] if results else None)
                state = ('interrupted' if failed is not None and getattr(failed,'returncode',None)==130 else
                         'timed_out' if failed is not None and getattr(failed,'returncode',None)==124 else
                         'failure' if failed is not None else
                         'skipped' if results and all(getattr(r,'skipped',False) for r in results) else
                         'success' if results and all(getattr(r,'returncode',None)==0 for r in results) else
                         'not-selected' if optional and not results else 'returned')
                meta = {}
                for result in results:
                    meta = self._capture_result(result)
                if picked is not None:
                    meta = self._capture_result(picked)
                    code = getattr(picked,'returncode',None)
                    if type(code) is int:row['exit_code'] = code
                if isinstance(native_value,Mapping) and native_value.get('transaction_id'):
                    identity=safe(native_value['transaction_id'])
                    if self.data.get('transaction_id') not in (None,identity):
                        for field in ('session_id','commit','native_apply_state','validation_state','rollback_state','_committed_binding'):
                            self.data.pop(field,None)
                    self.data['transaction_id'] = identity
                if row['stage_key']==('evidence','adopt committed native history') and isinstance(native_value,Mapping):
                    receipt=native_value.get('native_apply')
                    if isinstance(receipt,Mapping) and receipt.get('state')=='COMMITTED':
                        commit,session=native_value.get('head_sha'),native_value.get('id')
                        overlay=native_value.get('overlay')
                        digest=self.data.get('artifact_sha256')
                        if (isinstance(commit,str) and re.fullmatch(r'[0-9a-f]{40}',commit)
                                and isinstance(session,str) and re.fullmatch(r'[0-9a-f]{32}',session)
                                and receipt.get('commit')==commit and receipt.get('result_commit',commit)==commit
                                and receipt.get('transaction_status')=='completed' and receipt.get('validation_status')=='ok'
                                and bool(receipt.get('transaction_id')) and isinstance(digest,str) and re.fullmatch(r'[0-9a-f]{64}',digest)
                                and receipt.get('artifact_sha256')==digest
                                and isinstance(overlay,Mapping) and overlay.get('sha256')==digest):
                            self.data.update(commit=commit,session_id=session,native_apply_state='COMMITTED',
                                             _committed_binding=(commit,session),transaction_id=safe(receipt.get('transaction_id')))
                            state='success'
                if len(results)==1:
                    node_id,run_id = meta.get('execution_node_id'),meta.get('execution_run_id')
                    if isinstance(node_id,str) and node_id and run_id==self.data.get('run_id') and (run_id,node_id) not in self._bound_nodes:
                        self._bound_nodes.add((run_id,node_id))
                        row.update(node_id=node_id,run_id=run_id)
            row['status'] = state
            self._event(row['name'],state,meta)
            self._reveal = self._follow
        self._refresh()

    def stage(self, kind: str, phase: str, result: Any = None) -> None:
        if not self.enabled or self._broken:return
        key=(kind,phase)
        if result is None:
            if key not in self._hook_tokens:
                token = self.begin(kind,phase)
                if token is not None:self._hook_tokens[key]=token
            return
        token = self._hook_tokens.pop(key,None)
        # Ignore replayed terminal callback only when no new entry exists and
        # the exact callback already ended. A new start always forms an attempt.
        if token is None:
            meta = getattr(result,'metadata',{}) or {}
            node,run = meta.get('execution_node_id'),meta.get('execution_run_id')
            if node and run and (run,node) in self._bound_nodes:return
            previous = next((r for r in reversed(self.stages) if r['stage_key']==(safe(kind),safe(phase))),None)
            if previous is not None and previous.get('status')!='in_progress' and not node:return
            token = self.begin(kind,phase,observed_start=False)
        self.end(token,results=[result])

    def key(self, key):
        # The keyboard thread only changes local view state. No terminal write,
        # provider GET, native control, approval, or mutation is reachable here.
        with self._state_lock:
            if self.focus == 'output' and self._navigation:
                consumed, changed = self._output_filter.handle(key)
                if consumed:
                    if changed:
                        self._viewports['output'].reset()
                    return
                if key in ('j','down','k','up'):
                    self._viewports['output'].step(key in ('j','down'))
                    return
            if key in '012345' and len(key)==1:
                self.focus=self._PAGES[int(key)]
                if self.focus=='stages':self._reveal=True
            elif key in ('\t','shift-tab'):
                self.focus=self._PAGES[(self._PAGES.index(self.focus)+(1 if key=='\t' else -1))%len(self._PAGES)]
            elif key in ('j','down','k','up') and self.focus=='stages' and self._rows:
                self._follow=False
                self.selected=max(0,min(self.selected+(1 if key in ('j','down') else -1),len(self._rows)-1))
                self._selected_id=self._rows[self.selected]['id'];self._reveal=True
            elif key in ('j','down',']','k','up','['):
                self._follow=False;self._reveal=False;self._viewports[self.focus].move(key in ('j','down',']'))
            elif key=='g':
                self._follow=False;self._viewports[self.focus].reset()
            elif key=='G':
                self._follow=False;self._viewports[self.focus].follow_tail=True
            elif key=='a':
                self._follow=True;self.focus='stages';self._viewports['stages'].follow_tail=False;self._reveal=True
            elif key in ('enter','right','v'):
                self._detail=not self._detail;self._reveal=True
            elif key in ('left','b','\x1b'):
                self._detail=False;self.focus='stages';self._reveal=True
            # r is a local redraw request, serviced by the next foreground tick.

    @contextmanager
    def prompt_display(self):
        """Nested prompt scopes release the terminal once, never read input."""
        self._prompt_depth += 1
        with self._state_lock:
            self._output_filter.cancel()
        try:
            with self.suspended():
                yield
        finally:
            self._prompt_depth -= 1

    def prompt_result(self, token, answer):
        if token is None:return
        self.end(token, native_value=answer)
        with self._state_lock:
            row = next((r for r in self.stages if r['id']==token), None)
            if row is not None and type(answer) is bool:
                row['status'] = 'accepted' if answer else 'declined'
                self.data['prompt_state'] = row['status']
                self._event(row['name'],row['status'])
        if self._auto_start and not self.live_active and not self._prompt_depth and not self._finished and self.foreground():
            self.start()
        self._refresh()

    def recovery_result(self, payload, code):
        if not isinstance(payload,Mapping) or payload.get('action')!='recover' or type(code) is not int:return
        with self._state_lock:
            for key,target in (('session_id','validation_session_id'),('state','validation_state'),('revision','validation_revision')):
                if payload.get(key) is not None:self.data[target]=safe(payload[key],limit=140)
            data=payload.get('data');data=data if isinstance(data,Mapping) else {}
            rollback=data.get('rollback')
            if isinstance(rollback,Mapping) and type(rollback.get('returncode')) is int:
                self.data['rollback_state']='native rollback returned '+str(rollback['returncode'])
            recovered=data.get('recovered_phases')
            if isinstance(recovered,list):self.data['recovered_phases']=len(recovered)
            self.data['recovery_guidance']='Inspect the existing validation session and transaction before resuming; do not replay apply.'
            self.data['recovery_result']='returned' if code==0 else 'recovery-required'
            self._event('Native recovery returned',self.data['recovery_result'])
        self._refresh()

    def note_child_output(self):
        with self._state_lock:
            self._last_output_at = time.monotonic()

    def output_line(self, line):
        if not self.enabled or self._broken:return
        with self._state_lock:
            # Stateful redaction before storage, including split PEM blocks.
            for item in self._output_redactor.redact(_ANSI.sub('',str(line))).splitlines():
                if len(self._output)==self._output.maxlen:
                    if self._output_filter.matches(self._output[0]):
                        self._viewports['output'].discard_rows(3,1)
                self._output.append(safe(item,limit=2000))
                self._output_seen += 1
        self._refresh(force=False)

    @contextmanager
    def file_navigation(self):
        """Only native file loops (no child/prompt) opt in to the key lease."""
        from .posix_input import KeyboardWorker
        worker = None
        if self.live_active and not self._broken and self.foreground():
            try:
                worker=KeyboardWorker(self);self._keyboard=worker;worker.start()
                self._navigation=worker.lease is not None
                self._refresh()
            except Exception as exc:
                self._warn(exc)
        try:
            yield
        finally:
            try:
                if worker is not None and self._keyboard is worker:
                    self._keyboard=None
                    worker.stop()
            except Exception as exc:
                self._warn(exc)
            finally:
                self._navigation=False
                self._output_filter.cancel()
                self._refresh()

    def tick(self, *, completed=None,total=None,unit_label="plan entries inspected"):
        if not self.enabled or self._broken:return
        with self._state_lock:
            if type(completed) is int and type(total) is int and 0<=completed<=total and total>0 and self._active_tokens:
                token=self._active_tokens[-1]
                row=next((r for r in reversed(self.stages) if r['id']==token),None)
                if row is not None:row.update(completed=completed,total=total,unit_label=safe(unit_label))
        self._refresh(force=False)

    def finish(self, result: Any) -> None:
        self.finish_results([result])

    def finish_results(self, results):
        if not self.enabled or self._broken:return
        with self._state_lock:
            results=list(results)
            failed=next((r for r in results if getattr(r,'returncode',None) not in (0,None)),None)
            for result in results:self._capture_result(result)
            code=getattr(failed or (results[-1] if results else None),'returncode',None)
            if type(code) is int:self.data['native_exit']=code
            state=('interrupted' if failed is not None and code in (130,143,129) else 'cancelled' if failed is not None and self.data.get('prompt_state')=='declined' and getattr(failed,'name',None) in ('apply-cancelled','artifact-cancelled') else 'timed_out' if failed is not None and code==124 else 'failure' if failed is not None else 'skipped' if results and all(getattr(r,'skipped',False) for r in results) else
                   'success' if results and all(getattr(r,'returncode',None)==0 for r in results) else 'unverified')
            if state=='success' and self.data.get('validation_state')=='deferred':state='VALIDATION_DEFERRED'
            if state=='success' and not (re.fullmatch(r'[0-9a-f]{40}',str(self.data.get('commit') or '')) and
                   re.fullmatch(r'[0-9a-f]{32}',str(self.data.get('session_id') or '')) and self.data.get('native_apply_state')=='COMMITTED'
                   and self.data.get('_committed_binding')==(self.data.get('commit'),self.data.get('session_id'))):
                state='APPLY_RETURNED_COMMIT_SESSION_UNVERIFIED'
            self.data['completion_status']=state
            self._finished=True
            self._event('Native operation returned',state)
            # Incomplete start/end callbacks remain explicitly unobserved,
            # never converted to success by a zero aggregate return.
            for row in self.stages:
                if row['status']=='in_progress':row['status']='unverified'
            self._active_tokens.clear();self._hook_tokens.clear()
            self.focus='evidence';self._viewports['evidence'].reset()
        self._refresh()

    def finish_return(self, code):
        with self._state_lock:
            self._finished=True
            self.data['native_exit']=code
            self.data['completion_status']='interrupted' if code in (130,143,129) else 'timed_out' if code==124 else 'failure' if code else 'unverified'
            self._event('Native CLI returned without aggregate result',self.data['completion_status'])
            for row in self.stages:
                if row['status']=='in_progress':row['status']='unverified'
            self._active_tokens.clear();self._hook_tokens.clear()
            self.focus='evidence';self._viewports['evidence'].reset()
        self._refresh()

    def abort(self, error):
        with self._state_lock:
            code=130 if isinstance(error,KeyboardInterrupt) else error.code if isinstance(error,SystemExit) and type(error.code) is int else None
            if code is not None:self.data['native_exit']=code
            self.data['completion_status']='interrupted' if code in (130,143,129) else 'timed_out' if code==124 else 'unverified' if code==0 else 'failure'
            self._finished=True
            for row in self.stages:
                if row['status']=='in_progress':row['status']=self.data['completion_status']
            self._active_tokens.clear();self._hook_tokens.clear()
            self._event(type(error).__name__,self.data['completion_status'])
            self.focus='evidence'
        self._refresh()

    def _refresh(self, *, force=True) -> None:
        if self._live is None or self._broken:return
        try:
            if force:self.refresh_live(self._render)
            else:self.refresh_live(self._render,force=False)
        except Exception as exc:self._warn(exc)

    def _warn(self, exc: BaseException) -> None:
        self._broken = True
        try:self.close()
        finally:print('M6_PRESENTATION_WARNING '+type(exc).__name__+'; native execution/result unaffected',file=sys.stderr,flush=True)

    def close(self) -> None:
        if self._live is not None:
            try:self.close_live()
            except Exception as exc:print('M6_PRESENTATION_WARNING '+type(exc).__name__+'; native execution/result unaffected',file=sys.stderr,flush=True)


__all__ = ['safe','icon_mode','log_page_size','log_display_rows','shared_panel','build_live_view','BoundedLiveFrame','OverlayLiveProjection']
