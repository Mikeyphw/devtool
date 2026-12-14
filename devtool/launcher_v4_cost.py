"""Reviewed, conservative planning costs for exact Termux pytest selectors.

This is author-side scheduling input, never proof of execution or acceptance.
The native validation profile remains the sole owner of executable argv.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re

from . import launcher_v4_package as package

SCHEMA = 'devtool.termux-validation-cost.v1'
REPORT_SCHEMA = 'devtool.termux-validation-cost-plan.v1'
MAX_INPUT_BYTES = 1 << 20
MAX_AGE = timedelta(days=30)
MAX_MS = 86_400_000
DEFAULT_BUDGET_MS = 60_000
PREFERRED_BUDGET_MS = 30_000


def _require(condition, message):
    package.require(condition, message, code='VALIDATION_DURATION_REVIEW_REFUSED')


def _object(pairs):
    result = {}
    for key, value in pairs:
        _require(key not in result, 'duplicate timing review key')
        result[key] = value
    return result


def _sha(value):
    return isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value) is not None


def _bounded_text(value, limit=240):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= limit and all(c.isprintable() for c in value)


def _bound(value, label):
    _require(isinstance(value, dict) and set(value) == {'upper_ms', 'kind', 'reference', 'evidence_sha256'},
             'invalid timing bound: ' + label)
    _require(type(value['upper_ms']) is int and 0 < value['upper_ms'] <= MAX_MS,
             'invalid positive duration upper bound: ' + label)
    _require(value['kind'] in ('reviewed-estimate', 'reviewed-observation')
             and _bounded_text(value['reference']), 'unreviewed timing provenance: ' + label)
    _require(_sha(value['evidence_sha256']) if value['kind'] == 'reviewed-observation'
             else value['evidence_sha256'] is None or _sha(value['evidence_sha256']),
             'missing or invalid timing evidence reference: ' + label)
    return value


def read_review(path: Path, reviewed_sha256: str) -> bytes:
    """Read the independently pinned input without executing anything in it."""
    _require(_sha(reviewed_sha256), 'independent timing review SHA-256 required')
    return package.pinned_read(path, reviewed_sha256, limit=MAX_INPUT_BYTES)


def select(*, raw: bytes, reviewed_sha256: str, repository: str, base: str, post: str,
           tree: str, environment_sha256: str, mandatory: set[str], optional: set[str],
           local_budget: int, time_budget_ms: int, exception: str | None,
           now: datetime | None = None) -> tuple[set[str], dict]:
    """Select only reviewed optional nodes; mandatory nodes never move to CI.

    Fixed startup/collection and per-selector bounds must cover collection,
    setup, call, teardown and all parametrizations of the exact invocation.
    Unknown optional costs are deferred; unknown mandatory costs or a mandatory
    overrun require an explicit exception. An exception is never a time limit.
    """
    _require(isinstance(raw, bytes) and len(raw) <= MAX_INPUT_BYTES and _sha(reviewed_sha256)
             and hashlib.sha256(raw).hexdigest() == reviewed_sha256,
             'timing review size or independently pinned SHA-256 mismatch')
    _require(_sha(environment_sha256), 'exact reviewed Termux environment SHA-256 required')
    _require(type(time_budget_ms) is int and 0 < time_budget_ms <= MAX_MS, 'invalid duration planning budget')
    _require(exception is None or _bounded_text(exception), 'invalid duration exception reason')
    _require(bool(mandatory) and not mandatory & optional and len(mandatory) <= local_budget,
             'mandatory duration roster overlaps optional selectors or exceeds count ceiling')
    try:
        review = json.loads(raw.decode('utf-8'), object_pairs_hook=_object)
    except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise package.PackageError('malformed timing review JSON', code='VALIDATION_DURATION_REVIEW_REFUSED') from exc
    _require(isinstance(review, dict) and set(review) == {
        'schema', 'repository', 'base', 'post', 'tree', 'environment_class',
        'environment_sha256', 'reviewed_at', 'startup_collection', 'selectors'},
        'invalid timing review schema')
    _require(review['schema'] == SCHEMA and review['repository'] == repository
             and review['base'] == base and review['post'] == post and review['tree'] == tree,
             'timing review belongs to another repository or source identity')
    _require(review['environment_class'] == 'termux' and review['environment_sha256'] == environment_sha256,
             'timing review belongs to another execution environment')
    stamp = review['reviewed_at']
    _require(isinstance(stamp, str) and re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z', stamp) is not None,
             'timing review requires a UTC review timestamp')
    try:
        reviewed_at = datetime.strptime(stamp, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise package.PackageError('invalid UTC timing review timestamp', code='VALIDATION_DURATION_REVIEW_REFUSED') from exc
    now = now if now is not None else datetime.now(timezone.utc)
    _require(now.tzinfo is not None and timedelta(0) <= now - reviewed_at <= MAX_AGE,
             'stale or future-dated timing review')
    startup = _bound(review['startup_collection'], 'startup/collection')
    costs = review['selectors']
    _require(isinstance(costs, dict) and set(costs) <= mandatory | optional,
             'timing review contains foreign selectors')
    for selector, value in costs.items():
        _bound(value, selector)
    local = set(mandatory)
    unknown = sorted(mandatory - costs.keys())
    known_total = startup['upper_ms'] + sum(costs[n]['upper_ms'] for n in mandatory if n in costs)
    overruns = known_total > time_budget_ms
    needs_exception = bool(unknown or overruns)
    _require(not needs_exception or exception is not None,
             'mandatory duration unknown or over budget; explicit reviewed exception required')
    _require(needs_exception or exception is None, 'unnecessary duration budget exception')
    decisions = {n: {'placement': 'LOCAL_REQUIRED', 'reason': 'mandatory-local',
                     'cost': costs.get(n)} for n in sorted(mandatory)}
    optional_budget_ms = min(time_budget_ms, PREFERRED_BUDGET_MS)
    for n in sorted(optional, key=lambda name: (name not in costs, costs.get(name, {}).get('upper_ms', 0), name)):
        cost = costs.get(n)
        if cost is None:
            reason = 'unknown-cost'
        elif needs_exception:
            reason = 'mandatory-exception-no-optional-expansion'
        elif len(local) >= local_budget:
            reason = 'selector-count-budget'
        elif known_total + cost['upper_ms'] > time_budget_ms:
            reason = 'duration-budget'
        elif known_total + cost['upper_ms'] > optional_budget_ms:
            reason = 'preferred-duration-budget'
        else:
            local.add(n)
            known_total += cost['upper_ms']
            reason = 'within-reviewed-budgets'
        decisions[n] = {'placement': 'LOCAL_OPTIONAL' if n in local else 'HOSTED',
                        'reason': reason, 'cost': cost}
    return local, {
        'schema': REPORT_SCHEMA, 'timing_review_sha256': reviewed_sha256,
        'repository': repository, 'base': base, 'post': post, 'tree': tree,
        'environment_class': 'termux', 'environment_sha256': environment_sha256,
        'reviewed_at': stamp, 'budget_ms': time_budget_ms,
        'preferred_budget_ms': PREFERRED_BUDGET_MS, 'optional_budget_ms': optional_budget_ms,
        'startup_collection': startup, 'known_upper_ms': known_total,
        'estimated_upper_ms': None if unknown else known_total,
        'unknown_mandatory': unknown, 'mandatory_over_budget': overruns,
        'preferred_budget_exceeded': None if unknown else known_total > PREFERRED_BUDGET_MS,
        'exception': exception, 'decisions': decisions,
        'qualification_evidence': False,
    }
