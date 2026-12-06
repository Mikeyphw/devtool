"""Shared *display-only* status vocabulary for native presentation adapters.

A completed provider job, observed event, permission, or skipped check is not
an independently qualified result. Callers must establish their own native
proof boundaries before choosing a status. Nothing here alters canonical data,
execution, provider calls, or machine output.
"""
from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Mapping


@dataclass(frozen=True)
class DisplayStatus:
    label: str
    style: str
    icon: str


# A single palette for human-facing native surfaces. These labels do not form
# an execution-state enum; unknown producer statuses stay unknown.
_PALETTE = {
    'PASS': DisplayStatus('PASS', 'green', 'done'),
    'FAIL': DisplayStatus('FAIL', 'bold red', 'failed'),
    'CANCEL': DisplayStatus('CANCEL', 'bold red', 'failed'),
    'TIMEOUT': DisplayStatus('TIMEOUT', 'bold red', 'failed'),
    'BLOCK': DisplayStatus('BLOCK', 'bold red', 'failed'),
    'RUN': DisplayStatus('RUN', 'cyan', 'active'),
    'WAIT': DisplayStatus('WAIT', 'yellow', 'pending'),
    'SKIP': DisplayStatus('SKIP', 'yellow', 'pending'),
    'ACCEPT': DisplayStatus('ACCEPT', 'green', 'done'),
    'DECLINE': DisplayStatus('DECLINE', 'yellow', 'pending'),
    'SEEN': DisplayStatus('SEEN', 'dim', 'pending'),
    'UNVERIF': DisplayStatus('UNVERIF', 'yellow', 'pending'),
    'NEUTRAL': DisplayStatus('NEUTRAL', 'yellow', 'pending'),
    'DONE': DisplayStatus('DONE', 'yellow', 'pending'),
    'READY': DisplayStatus('READY', 'cyan', 'pending'),
    'VERIF': DisplayStatus('VERIF', 'cyan', 'pending'),
    'UNKNOWN': DisplayStatus('UNKNOWN', 'yellow', 'pending'),
}

_GROUPS = {
    'PASS': ('success', 'succeeded', 'passed', 'pass', 'ok', 'completed_successfully', 'required_checks_passed'),
    'FAIL': ('failure', 'failed', 'interrupted', 'error', 'checks_failed', 'conflict', 'rejected'),
    'CANCEL': ('cancel', 'cancelled', 'canceled'),
    'TIMEOUT': ('timed_out', 'timeout', 'registration_timed_out'),
    'BLOCK': ('blocked', 'refused', 'refuse'),
    'RUN': ('in_progress', 'running', 'checks_running', 'active'),
    'WAIT': ('queued', 'waiting', 'pending', 'requested', 'waiting_registration', 'checks_evidence_pending', 'planned', 'not_started', 'working'),
    'SKIP': ('skipped', 'not_selected'),
    'ACCEPT': ('accepted',),
    'DECLINE': ('declined',),
    'SEEN': ('observed',),
    'UNVERIF': ('unverified', 'missing', 'uncertain', 'branch_rules_unverified', 'registration_provider_unavailable', 'dispatch_uncorrelated', 'apply_returned_commit_session_unverified'),
    'NEUTRAL': ('neutral',),
    'DONE': ('completed', 'complete', 'done', 'command_returned'),
    'READY': ('ready',),
    'VERIF': ('verified',),
}
_ALIASES = {state: label for label, states in _GROUPS.items() for state in states}
STATUS_ORDER = ('PASS', 'RUN', 'WAIT', 'FAIL', 'CANCEL', 'TIMEOUT', 'BLOCK', 'SKIP',
                'NEUTRAL', 'DONE', 'ACCEPT', 'DECLINE', 'SEEN', 'UNVERIF', 'READY', 'VERIF', 'UNKNOWN')


def status_key(value: object) -> str:
    return value.strip().casefold().replace(' ', '_').replace('-', '_') if isinstance(value, str) else ''


def observed_status(value: object) -> DisplayStatus:
    state = status_key(value)
    label = 'BLOCK' if state == 'blocked' or state.startswith('blocked_') else _ALIASES.get(state, 'UNKNOWN')
    return _PALETTE[label]


def status_style(label: str) -> str:
    return _PALETTE.get(label, _PALETTE['UNKNOWN']).style


def observed_row_state(row: Mapping[str, object]) -> object:
    """Do not promote a pending/running item from a stale conclusion.

    Provider conclusions are meaningful on a completed provider row. Native
    rows with a direct status retain that status. Older conclusion-only rows
    remain readable, and a missing conclusion never implies success.
    """
    state = next((row.get(key) for key in ('status', 'state') if row.get(key) not in (None, '')), None)
    conclusion = row.get('conclusion')
    if conclusion not in (None, '') and (state is None or status_key(state) == 'completed'):
        return conclusion
    return state if state is not None else row.get('result')
