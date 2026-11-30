"""Shared exact-attempt identity and job inventory checks; read-only."""
from __future__ import annotations
from typing import Any, Mapping
from .github_actions import GitHubActionsError


def assert_same_run(initial: Mapping[str, Any], final: Mapping[str, Any], *,
                    attempt_key: str = 'run_attempt') -> None:
    keys = ('id', 'head_sha', 'head_branch', 'event', 'workflow_id',
            attempt_key, 'status', 'conclusion')
    if any(initial.get(key) != final.get(key) for key in keys):
        raise GitHubActionsError('GitHub run identity/attempt/status changed during verification')


def validate_jobs(jobs: Any, run_id: int, attempt: int, *,
                  require_ids: bool = True, maximum: int = 200) -> list[dict]:
    if not isinstance(jobs, list) or not jobs or len(jobs) >= maximum:
        raise GitHubActionsError('Incomplete or unbounded exact-attempt job inventory')
    seen = set()
    for job in jobs:
        if not isinstance(job, dict):
            raise GitHubActionsError('Invalid exact-attempt job entry')
        jid = job.get('id')
        if jid is not None or require_ids:
            if type(jid) is not int or jid <= 0 or jid in seen:
                raise GitHubActionsError('Invalid or duplicate exact-attempt job identity')
            seen.add(jid)
        if job.get('run_id') not in (None, run_id) or job.get('run_attempt') not in (None, attempt):
            raise GitHubActionsError('Wrong run or attempt job identity')
    return jobs
