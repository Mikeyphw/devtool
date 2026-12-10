"""Hermetic provider fixture for chroot command-planning tests only.

No process may be executed using a plan from this fixture. Real privilege
provider and policy tests must not use it.
"""
from __future__ import annotations

from contextlib import contextmanager
import os
from unittest.mock import patch

from devtool.privilege import (
    HOST_CHROOT_ENTER,
    PrivilegePolicy,
    PrivilegeProviderQualification,
)


@contextmanager
def chroot_planning_provider(*, ready: bool = True):
    """Supply a controlled direct-root qualification without probing the host."""
    policy = PrivilegePolicy(provider_order=("direct-root",))

    def qualify(request, *, host, env, providers, probe, allow_interactive_authorization):
        if (
            request.capability_id != HOST_CHROOT_ENTER
            or request.scope != "host"
            or request.mutation
            or request.reversible is not True
            or request.requested_by != "chroot-execution"
            or tuple(providers) != ("direct-root",)
            or not probe
        ):
            raise AssertionError("Unexpected privilege request in chroot planning fixture")
        return (
            PrivilegeProviderQualification(
                provider="direct-root",
                state="ready" if ready else "denied",
                detail="Test-only planning qualification; no host privilege exercised",
                capability_id=HOST_CHROOT_ENTER,
            ),
        )

    with (
        patch.dict(os.environ, {}, clear=False),
        patch("devtool.execution.load_global_privilege_policy", return_value=policy),
        patch("devtool.privilege._qualify_privilege_providers_cached", side_effect=qualify) as provider,
    ):
        # Eliminate host-process overrides for command shapes built from os.environ.
        for key in ("DEVTOOL_CHROOT_SUDO", "DEVTOOL_CHROOTCTL", "DEVTOOL_CHROOT_PATH_PREFIX"):
            os.environ.pop(key, None)
        yield
        if not provider.called:
            raise AssertionError("Chroot planning unexpectedly bypassed the privilege broker")
