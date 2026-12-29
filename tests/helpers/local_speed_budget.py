"""Plan 55 LS-14 (CPU half): the local warm path's CPU regression budget.

This is the standing *gate* the R14 plan asked for, rebuilt for Release 19 where
the R14 meter is absent. It is deliberately test-only: it installs narrow
observers on the product seams the budget names (process starts, sleeps and
polls, workflow compiles, hash passes over output bytes, forced disk writes) and
compares one warm job's counts against an accepted reference. A change that adds
a process start or a poll to the warm path moves a counter past the reference and
the check refuses — which is exactly the pull-request failure the card describes.

Scope and honesty, copied from the R14 meter's own ``coverage`` block: only this
process is observed. The Runtime, the pack worker and ComfyUI are separate
processes here, so their starts, sleeps and flushes are *unobserved*, never
zero. ComfyUI's own validation span and queue wait are not measured here; the
attached transport's request paths are.
"""

from __future__ import annotations

import dataclasses
from collections import Counter
from typing import Any, Mapping

#: The accepted reference for one warm job (second job on one target, same
#: fast-lane key) on the offline attached stand-in. Captured 2026-12-29 on
#: ``banodoco/astrid-agent:release/19/plan-55`` @ 81d4f561f, Linux, Python 3.12,
#: network limited to loopback. A candidate may only be accepted after it passes
#: against this reference; a new reference is re-captured the same way.
#:
#: ``process_starts: 1`` is VibeComfy's own ``git rev-parse HEAD`` checkout probe
#: (``vibecomfy.runtime.session.current_source_revision``), which runs once per
#: job on an editable checkout — the Plan 55 LS-12 target "source identity without
#: a git process per file", not yet reached. The gate admits exactly that one and
#: refuses any *additional* start. ``bundle_loads`` re-loads the canonical bundle
#: twice per job (the LS-4 template cache is not yet wired); ``fsync`` is the local
#: receipt's forced writes, the LS-3 budget's local-side count.
REFERENCE: Mapping[str, int] = {
    "process_starts": 1,
    "sleeps": 0,
    "async_sleeps": 0,
    "workflow_compiles": 0,
    "bundle_loads": 2,
    "hash_passes_over_outputs": 0,
    "output_hash_bytes": 0,
    "fsync": 48,
    "fdatasync": 0,
    "polls": 0,
}

#: Counters a *regression* must not add to. Named so a failure reads plainly.
_ADDITIVE = (
    "process_starts", "sleeps", "async_sleeps",
    "workflow_compiles", "hash_passes_over_outputs", "fsync", "fdatasync",
)


class WarmPathBudgetError(AssertionError):
    """One warm job exceeded the accepted CPU budget."""


@dataclasses.dataclass(frozen=True, slots=True)
class WarmPathCounts:
    """One warm job's CPU counts, as the budget names them."""

    process_starts: int = 0
    sleeps: int = 0
    async_sleeps: int = 0
    workflow_compiles: int = 0
    bundle_loads: int = 0
    hash_passes_over_outputs: int = 0
    output_hash_bytes: int = 0
    fsync: int = 0
    fdatasync: int = 0
    requests_by_path: Mapping[str, int] = dataclasses.field(default_factory=dict)

    @property
    def queue_polls(self) -> int:
        """Requests that probe the engine's queue instead of waiting for its event."""
        return sum(count for path, count in self.requests_by_path.items()
                   if path.startswith("GET /queue"))

    @property
    def polls(self) -> int:
        """Requests that are a poll of the engine rather than one terminal read.

        A healthy warm path waits for the completion event and then reads the
        engine's history exactly once; a queue probe, or a second history read,
        is a poll.
        """
        history = sum(count for path, count in self.requests_by_path.items()
                      if path.startswith("GET /history"))
        return self.queue_polls + max(0, history - 1)

    def as_dict(self) -> dict[str, Any]:
        counts = dataclasses.asdict(self)
        counts["requests_by_path"] = dict(sorted(self.requests_by_path.items()))
        counts["polls"] = self.polls
        return counts


def check_warm_budget(counts: WarmPathCounts, reference: Mapping[str, int] = REFERENCE) -> None:
    """Refuse a warm job that exceeded the accepted CPU budget.

    Raises :class:`WarmPathBudgetError` naming every counter past its reference,
    so an added process start or poll is reported as the failure it is.
    """
    violations: list[str] = []
    for name in _ADDITIVE:
        observed, allowed = getattr(counts, name), int(reference.get(name, 0))
        if observed > allowed:
            violations.append(f"{name}: {observed} > accepted {allowed}")
    for name in ("bundle_loads", "output_hash_bytes"):
        observed, allowed = getattr(counts, name), int(reference.get(name, 0))
        if observed > allowed:
            violations.append(f"{name}: {observed} > accepted {allowed}")
    if counts.polls > int(reference.get("polls", 0)):
        violations.append(f"polls: {counts.polls} > accepted {int(reference.get('polls', 0))}")
    if violations:
        raise WarmPathBudgetError(
            "the warm path exceeded the CPU regression budget: " + "; ".join(violations)
        )


class LocalSpeedMeter:
    """Counts the operations the warm-path budget names, at their product seams.

    Install with :meth:`install` (which owns the ``monkeypatch`` it is given),
    run the job, then read :meth:`counts`. The observers are narrow: only the
    named seams are wrapped, so unrelated threads and imports are untouched.
    """

    def __init__(self) -> None:
        self._counts: Counter[str] = Counter()
        self._output_root: str = ""

    # -- installation -----------------------------------------------------

    def install(self, monkeypatch: Any, *, output_root: Any = None) -> "LocalSpeedMeter":
        """Wrap the named product seams for the life of the test."""
        import asyncio
        import os
        import subprocess
        import time

        self._output_root = str(output_root) if output_root is not None else ""
        counts = self._counts

        popen_init = subprocess.Popen.__init__

        def observed_popen(process, *args, **kwargs):
            counts["process_starts"] += 1
            return popen_init(process, *args, **kwargs)

        real_sleep = time.sleep

        def observed_sleep(seconds):
            counts["sleeps"] += 1
            return real_sleep(seconds)

        real_async_sleep = asyncio.sleep

        async def observed_async_sleep(delay, *args, **kwargs):
            counts["async_sleeps"] += 1
            return await real_async_sleep(delay, *args, **kwargs)

        monkeypatch.setattr(subprocess.Popen, "__init__", observed_popen)
        monkeypatch.setattr(time, "sleep", observed_sleep)
        monkeypatch.setattr(asyncio, "sleep", observed_async_sleep)

        from astrid.core.foundation import hash as hash_module

        real_sha256_file = hash_module.sha256_file

        def observed_sha256_file(path):
            counts["hash_passes_over_outputs"] += 1
            try:
                counts["output_hash_bytes"] += os.path.getsize(path)
            except OSError:
                pass
            return real_sha256_file(path)

        real_fsync, real_fdatasync = os.fsync, getattr(os, "fdatasync", None)

        def observed_fsync(fd):
            counts["fsync"] += 1
            return real_fsync(fd)

        def observed_fdatasync(fd):
            counts["fdatasync"] += 1
            return real_fdatasync(fd)

        monkeypatch.setattr(hash_module, "sha256_file", observed_sha256_file)
        monkeypatch.setattr(os, "fsync", observed_fsync)
        if real_fdatasync is not None:
            monkeypatch.setattr(os, "fdatasync", observed_fdatasync)

        from vibecomfy import workflow_bundle
        from vibecomfy.porting import import_service

        real_import = import_service.import_workflow_bytes
        real_load_bundle = workflow_bundle.load_bundle

        def observed_import(*args, **kwargs):
            counts["workflow_compiles"] += 1
            return real_import(*args, **kwargs)

        def observed_load_bundle(*args, **kwargs):
            counts["bundle_loads"] += 1
            return real_load_bundle(*args, **kwargs)

        monkeypatch.setattr(import_service, "import_workflow_bytes", observed_import)
        monkeypatch.setattr(workflow_bundle, "load_bundle", observed_load_bundle)
        return self

    # -- reading ----------------------------------------------------------

    def reset(self) -> None:
        """Zero the counters, so one job can be measured on its own."""
        self._counts.clear()

    def counts(self, requests: Any = None) -> WarmPathCounts:
        """This meter's counts; *requests* is the stand-in's ``(method, path, ...)`` log."""
        by_path: Counter[str] = Counter()
        for row in requests or ():
            method, path = row[0], row[1]
            by_path[f"{method} {path}"] += 1
        return WarmPathCounts(
            process_starts=self._counts["process_starts"],
            sleeps=self._counts["sleeps"],
            async_sleeps=self._counts["async_sleeps"],
            workflow_compiles=self._counts["workflow_compiles"],
            bundle_loads=self._counts["bundle_loads"],
            hash_passes_over_outputs=self._counts["hash_passes_over_outputs"],
            output_hash_bytes=self._counts["output_hash_bytes"],
            fsync=self._counts["fsync"],
            fdatasync=self._counts["fdatasync"],
            requests_by_path=dict(by_path),
        )


__all__ = ["LocalSpeedMeter", "REFERENCE", "WarmPathBudgetError", "WarmPathCounts", "check_warm_budget"]
