"""Bounded public M7 read evidence; never grants authorization or mints tokens."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
import re
from typing import Any

_SCHEMA = 'devtool.m6.credential-observation.v1'
_STATUSES = frozenset({'VALID', 'UNVERIFIED', 'EXPIRED', 'WRONG_INSTALLATION',
                       'MISSING_REPOSITORY', 'PERMISSION_DENIED', 'PROVIDER_UNAVAILABLE'})
_REASONS = frozenset({
    'PROBE_NOT_PERFORMED', 'APP_TOKEN_EXPIRED_OR_TOO_CLOSE_TO_EXPIRY',
    'APP_INSTALLATION_IDENTITY_UNVERIFIED', 'APP_REPOSITORY_ACCESS_UNVERIFIED',
    'APP_REQUIRED_PERMISSION_MISSING', 'APP_LOCAL_CONFIGURATION_INVALID',
    'APP_AUTHENTICATION_UNVERIFIED', 'APP_REDIRECT_REFUSED', 'APP_PROVIDER_PROBE_FAILED',
    'TOKEN_UNAUTHORIZED_OR_EXPIRED', 'TOKEN_PERMISSION_OR_SSO_DENIED',
    'REPOSITORY_HIDDEN_OR_UNAVAILABLE', 'GITHUB_API_PROBE_UNAVAILABLE',
    'LOCAL_PREFLIGHT_UNVERIFIED', 'INSTALLATION_PERMISSIONS_UNVERIFIED',
    'INSTALLATION_SELECTION_UNVERIFIED', 'INSTALLATION_ACCOUNT_NUMERIC_ID_UNVERIFIED',
    'INSTALLATION_PERMISSIONS_MISSING', 'READ_ACCESS_VERIFIED_WRITE_METADATA_ONLY',
    'INSTALLATION_METADATA_ONLY_EFFECTIVE_ACCESS_UNVERIFIED', 'M7_DIAGNOSTIC_UNAVAILABLE',
})


def _time(value: Any) -> datetime | None:
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        result = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return result.astimezone(timezone.utc) if result.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def _positive(value: Any) -> int | None:
    return value if type(value) is int and 0 < value < 2**63 else None


def capture(health: Mapping[str, Any], *, repository: str, source_sha: str,
            session_id: str) -> dict[str, Any] | None:
    """Accept only the native probe's matching repository and fixed public fields."""
    if (not isinstance(health, Mapping) or not isinstance(repository, str)
            or not re.fullmatch(r'[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}', repository)
            or not re.fullmatch(r'[a-f0-9]{40}', str(source_sha))
            or not re.fullmatch(r'[a-f0-9]{32}', str(session_id))
            or str(health.get('repository', '')).casefold() != repository.casefold()):
        return None
    observed = _time(health.get('observed_at'))
    expiry = _time(health.get('probe_token_expires_at'))
    identity = health.get('identity_verified') is True
    read = (identity and health.get('effective_read_verified') is True
            and health.get('token_expiry_verified') is True
            and observed is not None and expiry is not None and expiry > observed
            and health.get('probe_token_capability') == 'repository_read')
    status = health.get('status')
    reason = health.get('reason')
    selection = health.get('repository_selection')
    return {'schema': _SCHEMA, 'auth_mode': 'app', 'repository': repository,
            'source_sha': source_sha, 'session_id': session_id,
            'observed_at': observed.isoformat() if observed else None,
            'probe_expires_at': expiry.isoformat() if read else None,
            'installation_id': _positive(health.get('installation_id')),
            'repository_coverage': selection if selection in ('selected', 'all') else None,
            'status': status if isinstance(status, str) and status in _STATUSES and (status != 'VALID' or read) else 'UNVERIFIED',
            'reason': reason if isinstance(reason, str) and reason in _REASONS else 'M7_DIAGNOSTIC_UNAVAILABLE',
            'identity_verified': identity, 'effective_read_verified': read}


def bound(snapshot: Any, *, repository: str, source_sha: str, session_id: str) -> dict[str, Any] | None:
    """Revalidate a stored snapshot against the native receipt; reject extra fields."""
    if not isinstance(snapshot, Mapping) or snapshot.get('schema') != _SCHEMA:
        return None
    if (snapshot.get('repository') != repository or snapshot.get('source_sha') != source_sha
            or snapshot.get('session_id') != session_id):
        return None
    candidate = capture({**snapshot, 'probe_token_expires_at': snapshot.get('probe_expires_at'),
                         'token_expiry_verified': snapshot.get('effective_read_verified'),
                         'probe_token_capability': 'repository_read',
                         'repository_selection': snapshot.get('repository_coverage')},
                        repository=repository, source_sha=source_sha, session_id=session_id)
    return candidate if candidate == dict(snapshot) else None


def freshness(snapshot: Mapping[str, Any], *, historical: bool = False,
              now: datetime | None = None) -> str:
    """An earlier successful read is evidence, not a current credential grant."""
    if snapshot.get('schema') != _SCHEMA:
        return 'UNVERIFIED; unbound diagnostic'
    observed = _time(snapshot.get('observed_at'))
    expiry = _time(snapshot.get('probe_expires_at'))
    now = now if now is not None else datetime.now(timezone.utc)
    if observed is None or observed > now or expiry is None or snapshot.get('effective_read_verified') is not True:
        return 'UNVERIFIED; no valid timed read observation'
    if expiry <= now:
        return 'EXPIRED; prior read evidence only'
    if historical:
        return 'HISTORICAL; prior read evidence only'
    return 'OBSERVED; prior read, current access unverified'
