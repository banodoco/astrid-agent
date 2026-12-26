"""Fence a local managed engine after a post-result clean-up failure.

A local managed job's result is durable at the Runtime before its engine
preparation is closed.  When that close cannot confirm clean-up, the doubt
cannot be re-run as that job's failure; it means this machine cannot be shown
clean, so no further local managed job is served here until the host is
restarted or the installation is recovered explicitly.  Holding the fence
beside ``generic_host`` keeps ``astrid/core/execution/generic_host.py`` within
its execution-size budget (banodoco/astrid-dev#2324).
"""
from __future__ import annotations

from typing import Any

from astrid.core.execution.host_errors import HostError


def fence_after_result(host: Any, reason: str) -> None:
    """Fence the next job after a clean-up failure that followed the result.

    The local managed job's result is already durable at the Runtime by the
    time ``ManagedEnginePreparation.close`` runs, so the doubt is neither
    withdrawn nor re-run as that job's failure.  What it means is that this
    machine cannot be shown clean: the preparation kept the installation
    lock because its owned command or prompt drainage was never confirmed, so
    a later job that prepared here could run against, or mutate, an
    installation whose last job never drained.  The control plane's answer is
    that no further local managed job is served from this host until it is
    restarted or the installation is recovered explicitly.  ``astrid
    doctor`` keeps showing the same doubt through the cleanup latch; this
    fence is what stops the next job.
    """
    note = reason or "local managed clean-up failed after the result was reported"
    owner = host._handoff_accounting_owner
    if getattr(owner, "_local_engine_fence", None) is None:
        owner._local_engine_fence = note


def fence_reason(host: Any) -> str | None:
    """Why this host serves no further local managed job, or ``None``."""
    return getattr(host._handoff_accounting_owner, "_local_engine_fence", None)


def refuse_if_fenced(host: Any) -> None:
    """Refuse the next local managed job while this host carries a fence."""
    fence = fence_reason(host)
    if fence is not None:
        raise HostError(
            f"local managed engine is fenced: {fence}; restart the host or "
            "recover the installation before the next job"
        )
