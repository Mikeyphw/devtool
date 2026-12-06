"""Height-bounded Rich workspace projection with a sticky command footer.

A row or log source position is independent of the physical terminal geometry.
Rendering consumes only native snapshots; it does not poll or change selection.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from collections import deque
from typing import Any

from rich.cells import cell_len
from rich.console import Group
from rich.text import Text

from .operator_rich import _secure, _style, operator_items
from .display_graphemes import display_clusters


@dataclass(frozen=True)
class LogCursor:
    line: int = 0
    offset: int = 0


def _chunks(line: str, width: int, offset: int = 0):
    """Yield width-bounded slices from one source line, including empty lines."""
    if not line:
        yield '', 0
        return
    start = offset
    end = offset
    used = 0
    for cluster in display_clusters(line,offset=offset):
        cells = cell_len(cluster)
        if end > start and used + cells > width:
            yield line[start:end], end
            start = end
            used = 0
        used += cells
        end += len(cluster)
        if cells > width:
            # Never split a cluster or let it overflow a one-cell viewport.
            yield '…', end
            start = end
            used = 0
    if end > start:
        yield line[start:end], end


def log_page(lines: Sequence[str], cursor: LogCursor, width: int, height: int) -> tuple[list[str], LogCursor | None]:
    """Fold only the visible source lines and retain the next source anchor."""
    width, height = max(1, width), max(1, height)
    if not lines:
        return [], None
    line_no = max(0, min(cursor.line, len(lines)-1))
    output: list[str] = []
    for i in range(line_no, len(lines)):
        offset = min(max(0, cursor.offset), len(lines[i])) if i == line_no else 0
        for piece, end in _chunks(lines[i], width, offset):
            output.append(piece)
            if len(output) == height:
                next_cursor = (LogCursor(i,end) if end < len(lines[i]) else
                               LogCursor(i+1) if i+1 < len(lines) else None)
                return output, next_cursor
    return output, None


@dataclass
class FocusViewport:
    """One page's logical source anchor, independent of terminal geometry.

    The native foreground renderer supplies already sanitized logical rows.
    The keyboard only changes this local cursor; it cannot fetch evidence.
    """
    cursor: LogCursor = field(default_factory=LogCursor)
    lines: tuple[str, ...] = ()
    width: int = 1
    capacity: int = 1
    reveal_row: int | None = None
    follow_tail: bool = False
    selection_row: int | None = None

    def update(self, lines: Sequence[str], width: int, capacity: int) -> list[str]:
        self.lines = tuple(lines)
        geometry_changed = (self.width, self.capacity) != (max(1, width), max(1, capacity))
        self.width, self.capacity = max(1, width), max(1, capacity)
        if not self.lines:
            self.cursor = LogCursor()
            self.selection_row = None
            return []
        reveal = self.reveal_row
        self.reveal_row = None
        if reveal is not None:
            self.selection_row = reveal
        elif geometry_changed and not self.follow_tail:
            reveal = self.selection_row
        line = min(max(0, self.cursor.line), len(self.lines)-1)
        offset = min(max(0, self.cursor.offset), max(0, len(self.lines[line])-1))
        # A refreshed row may no longer contain the old cluster boundary.
        pos = 0
        for cluster in display_clusters(self.lines[line]):
            if pos + len(cluster) > offset:
                break
            pos += len(cluster)
        self.cursor = LogCursor(line, pos)
        if self.follow_tail:
            self.cursor = self._previous(None)
        elif reveal is not None:
            self._reveal(reveal)
        return log_page(self.lines, self.cursor, self.width, self.capacity)[0]

    def _reveal(self, row: int) -> None:
        """Reveal selection without discarding preceding context or manual pages."""
        row = max(0, min(row, len(self.lines)-1))
        target = LogCursor(row)
        visible, end = log_page(self.lines, self.cursor, self.width, self.capacity)
        start_key = (self.cursor.line, self.cursor.offset)
        target_key = (row, 0)
        end_key = (end.line, end.offset) if end is not None else (len(self.lines), 0)
        selected, after = log_page(self.lines, target, self.width, self.capacity)
        own = sum(1 for _ in _chunks(self.lines[row], self.width))
        following = min(2, max(0, len(selected)-own))
        required = min(self.capacity, own+following)
        _, needed_end = log_page(self.lines, target, self.width, required)
        # Keep the existing full page if both the selection and its available
        # adjacent status/progress rows fit. Do not shift merely to center it.
        enough = end is None or (needed_end is not None and
                                 end_key >= (needed_end.line, needed_end.offset))
        if start_key <= target_key < end_key and len(visible) == self.capacity and enough:
            return
        preceding = max(0, self.capacity-required)
        self.cursor = self._previous(target, capacity=preceding) if preceding else target
        if len(selected) < self.capacity and after is None:
            # Near the end, prefer a full page so completed stages stay visible.
            tail = self._previous(None)
            if (tail.line, tail.offset) <= target_key:
                self.cursor = tail

    def _previous(self, stop: LogCursor | None, *, capacity: int | None = None) -> LogCursor:
        capacity = self.capacity if capacity is None else capacity
        recent: deque[LogCursor] = deque(maxlen=capacity)
        last = len(self.lines)-1 if stop is None else min(stop.line,len(self.lines)-1)
        # Visit only enough preceding source rows to fill a viewport.
        remaining = capacity
        for number in range(last, -1, -1):
            line = self.lines[number]
            if stop is not None and number == stop.line:
                if not stop.offset:
                    continue
                line = line[:stop.offset]
            offsets: deque[int] = deque(maxlen=remaining)
            start = 0
            for _, end in _chunks(line, self.width):
                offsets.append(start)
                start = end
            for offset in reversed(offsets):
                recent.appendleft(LogCursor(number, offset))
            remaining -= len(offsets)
            if remaining <= 0:
                break
        return recent[0] if recent else LogCursor()

    def move(self, forward: bool) -> None:
        self.follow_tail = False
        self.reveal_row = None
        self.selection_row = None
        if forward:
            _, next_cursor = log_page(self.lines, self.cursor, self.width, self.capacity)
            if next_cursor is not None:
                self.cursor = next_cursor
        else:
            self.cursor = self._previous(self.cursor)

    def step(self, forward: bool) -> None:
        """Scroll a single wrapped display row, preserving source anchors."""
        self.follow_tail = False
        self.reveal_row = None
        self.selection_row = None
        if forward:
            _, following = log_page(self.lines, self.cursor, self.width, 1)
            if following is not None:
                self.cursor = following
        else:
            self.cursor = self._previous(self.cursor, capacity=1)

    def discard_rows(self, start: int, count: int) -> None:
        """Retain an anchor when the bounded logical source drops old rows."""
        if count <= 0:return
        if self.cursor.line >= start + count:
            self.cursor = LogCursor(self.cursor.line-count, self.cursor.offset)
        elif self.cursor.line >= start:
            self.cursor = LogCursor(start)
        if self.reveal_row is not None and self.reveal_row >= start:
            self.reveal_row = max(start,self.reveal_row-count)
        if self.selection_row is not None and self.selection_row >= start:
            self.selection_row = max(start,self.selection_row-count)
        self.lines = self.lines[:start] + self.lines[start+count:]

    def reset(self) -> None:
        self.cursor = LogCursor()
        self.lines = ()
        self.reveal_row = None
        self.selection_row = None
        self.follow_tail = False


def _row(item: Any) -> Mapping[str, Any]:
    if not isinstance(item, Mapping):
        return {'name': item}
    if isinstance(item.get('run'), Mapping):
        return {**item, **item['run']}
    return item


def row_label(item: Any) -> str:
    row = _row(item)
    return _secure('name', next((row[k] for k in ('name','label','title','command_id','workflow','path','kind','id','run_id','session_id','event_id') if row.get(k) not in (None,'')), 'Unnamed record'), limit=300)


def row_status(item: Any) -> str:
    row = _row(item)
    return _secure('status', next((row[k] for k in ('conclusion','status','state','classification','result','disposition') if row.get(k) not in (None,'')), 'unknown'), limit=36)


def _one(text: str, width: int, style: str = '') -> Text:
    return Text(text, style=style, no_wrap=True, overflow='ellipsis', end='\n')


def detail_lines(item: Any) -> tuple[str,...]:
    row = _row(item)
    fields = ('name','label','title','command_id','kind','path','id','run_id','run_attempt','number','session_id','event_id','workflow_id','repository','head_sha','source_sha','status','conclusion','state','provider','created_at','started_at','completed_at','finished_at','timestamp','message','reason','advice','event','domain','chronology','revision','update_count')
    lines = [f'{key.replace("_"," ")}: {_secure(key,row[key],limit=2000)}' for key in fields if row.get(key) is not None]
    if isinstance(row.get('detail'), Mapping):
        for key, value in row['detail'].items():
            lines.append(f'{_secure("field",key,limit=100)}: {_secure(key,value,limit=1000)}')
    return tuple(lines) or (row_label(row),)


HELP_LINES = ('1–5 tabs · j/k or arrows: select', 'Enter: details / cached children',
           'g: explicit Actions/SSH GET · w: workflows', 'l: lineage / selected job log',
           '[ / ]: previous / next page', 'b: back · r: refresh local · a: auto',
           'Events: f/s filters · / search · c clear', '?: help · q: detach (no cancel)')


def page_capacity(height: int, warning: bool, help_open: bool) -> int:
    height=max(1,height)
    chrome=min(3+int(warning),max(0,height-2))
    available=max(0,height-chrome-1)
    return max(1,available-int(available>1 and not help_open))

def render_workspace(*, width: int, height: int, heading: str, status: str,
                     warning: str, tab: str, snapshot: Mapping[str,Any],
                     selected: int, rows: Sequence[Any] | None = None,
                     detail: bool = False, help_open: bool = False,
                     cursor: LogCursor = LogCursor(), footer: str = '') -> Group:
    width, height = max(1,width), max(1,height)
    rows = list(operator_items(snapshot) if rows is None else rows)
    selected = max(0,min(selected,len(rows)-1))
    # The compact footer always occupies exactly one physical line. At very
    # small heights preserve controls before optional chrome.
    chrome = [_one(heading,width,'bold cyan'), _one(status,width,'dim')]
    if warning:
        chrome.append(_one(warning,width,'bold yellow'))
    label = _secure('kind',snapshot.get('kind') or tab,limit=60).replace('-',' ').upper()
    title = f'{label} · {len(rows)} records' if rows else label
    if snapshot.get('state'):
        title += ' · '+_secure('state',snapshot['state'],limit=36)
    chrome.append(_one(title,width,'bold'))
    chrome = chrome[:max(0,height-2)]
    available = max(0,height-len(chrome)-1)
    body: list[Text] = []
    if help_open:
        content = HELP_LINES
        rendered, _ = log_page(content,cursor,width,max(1,available))
        body.extend(_one(x,width) for x in rendered[:available])
    elif 'log_lines' in snapshot or (detail and rows) or (not rows and snapshot.get('read_only') is True):
        lines = snapshot.get('log_lines', ()) if 'log_lines' in snapshot else detail_lines(rows[selected] if rows else snapshot)
        if available>1:
            body.append(_one(f'Line {min(cursor.line+1,max(1,len(lines)))}/{len(lines)} · [ / ] page',width,'dim'))
        rendered,_ = log_page(lines,cursor,width,max(1,available-len(body)))
        body.extend(_one(x,width) for x in rendered[:max(0,available-len(body))])
    elif rows and available:
        # Reserve a readable selected record when there is room, and place the
        # list window around it. Every list row is one physical display line.
        list_height = max(1,available-(2 if available>=4 else 0))
        first = max(0,min(selected-list_height//2,len(rows)-list_height))
        for i,item in enumerate(rows[first:first+list_height],first):
            state=row_status(item)
            marker='›' if i==selected else ' '
            value=Text(f'{marker} {state.upper()} · {row_label(item)}',no_wrap=True,overflow='ellipsis',style='bold' if i==selected else '')
            if state:
                value.stylize(_style(state),2,2+len(state))
            body.append(value)
        if available-len(body)>=1:
            body.append(_one(f'Selected {selected+1}/{len(rows)} · {row_label(rows[selected])}',width,'bold'))
        if available-len(body)>=1:
            row=_row(rows[selected]); identity=next((row[k] for k in ('id','run_id','session_id','event_id','number') if row.get(k) is not None),'—')
            body.append(_one(f'ID {_secure("id",identity)} · {row_status(row)}',width,'dim'))
    elif available:
        body.append(_one(_secure('message',snapshot.get('message') or snapshot.get('note') or 'No records observed',limit=300),width,'dim'))
    footer_text = footer or 'q detach · ? help · j/k · Enter · b back'
    return Group(*chrome,*body[:available],_one(footer_text,width,'reverse'))
