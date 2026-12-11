"""Read-only projection of existing CI24 verification, never a provider client."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

_ACTIVE: ContextVar[Any] = ContextVar('ci24_native_presentation', default=None)


@contextmanager
def project(callback):
    token = _ACTIVE.set(callback)
    try:
        yield
    finally:
        _ACTIVE.reset(token)


def observed(record, *, run=None, jobs=None, archives=None, receipt=None):
    """Publish only bounded fields already read or verified by native CI24."""
    callback = _ACTIVE.get()
    if callback is None:
        return
    try:
        payload = {k: record.get(k) for k in ('repository', 'source_sha', 'pr_number', 'event')}
        if run is not None:
            if (run.get('head_sha') != record.get('source_sha') or
                    run.get('repository', '').casefold() != str(record.get('repository', '')).casefold()):
                return
            payload.update(run_id=run['id'], attempt=run['run_attempt'],
                           workflow_id=run['workflow_id'], provider_state=run['status'],
                           provider_conclusion=run.get('conclusion'))
        if jobs is not None:
            payload['jobs'] = [{k: j.get(k) for k in ('id', 'name', 'status', 'conclusion')} for j in jobs[:199]]
        if archives is not None:
            payload['archives'] = archives
        if receipt is not None:
            proof = receipt.get('verification') or {}
            if (receipt.get('source_sha') != record.get('source_sha') or
                    receipt.get('repository') != record.get('repository')):
                return
            payload.update(run_id=receipt.get('run_id'), attempt=proof.get('run_attempt'),
                           receipt_state=receipt.get('state'),
                           exact_verified=(receipt.get('ci_verified') is True and
                                           receipt.get('qualification_complete') is True and
                                           receipt.get('qualification_scope') == 'exact-source' and
                                           receipt.get('tested_source_sha') == record.get('source_sha') and
                                           receipt.get('state') == 'PASS_CI24_VERIFIED' and
                                           type(receipt.get('run_id')) is int and receipt['run_id'] > 0 and
                                           proof.get('run_id') == receipt['run_id'] and
                                           type(proof.get('run_attempt')) is int and proof['run_attempt'] > 0))
        if receipt is not None and receipt.get('workflow') == 'CI24':
            # QRE11 is presentation only: a malformed optional diagnostic must
            # never discard a native receipt observation or affect its verdict.
            try:
                from .qualification_efficiency import ci24_report, display_details
                payload.update(display_details(ci24_report(receipt)))
            except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
                payload['efficiency_status'] = 'Telemetry unavailable'
        callback(payload)
    except Exception:
        # Presentation cannot cause a retry, change a receipt, or fail a native read.
        pass


def message(text):
    callback = _ACTIVE.get()
    if callback is None:
        return False
    try:
        return callback({'message': text}) is True
    except Exception:
        return False


def wait(seconds, *, sleep):
    """Keep local navigation responsive during the existing native interval.

    The duration is owned by the tracker; this cannot request an early poll.
    No interactive observer means the original single native sleep call.
    """
    if _ACTIVE.get() is None:
        sleep(seconds)
        return
    from time import monotonic
    deadline = monotonic() + seconds
    while True:
        remaining = deadline - monotonic()
        if remaining <= 0:
            return
        sleep(min(0.2, remaining))
        callback = _ACTIVE.get()
        try:
            active = callback({'redraw': True}) if callback is not None else False
        except Exception:
            active = False
        if not active:
            sleep(max(0, deadline - monotonic()))
            return
