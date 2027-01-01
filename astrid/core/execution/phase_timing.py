"""One phase-timing block for a machine job (``astrid.generation.phase-timing.v1``).

The controller stamps UTC epoch seconds as each phase starts and ends; the
derived block is the same on success and failure and lands in
``terminal["machine"]["timing"]``. Every phase is ``None`` when it did not run.

The same collector owns the job's one meter (``counts``) and the job-path wall
clock (``wall``); ``unaccounted`` is whatever the named phases do not cover, so
the phases plus ``unaccounted`` are the wall. The pod's own progress phases
become named spans (``pod``) between the controller's polls.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable

SCHEMA = "astrid.generation.phase-timing.v1"
#: phase -> (start stamp, end stamp)
PHASES = {
    "capacity_wait": ("capacity_wait_started_at", "claimed_at"),
    "preparation": ("preparation_started_at", "preparation_ended_at"),
    "execution": ("job_started_at", "job_ended_at"),
    "collection": ("collection_started_at", "collection_ended_at"),
    "release": ("release_started_at", "released_at"),
}


class PhaseTiming:
    """Thread-safe stamp collector and meter; ``block()`` is the JSON-safe result."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        #: The job path opens at process entry and closes when its output is flushed.
        self.stamps: dict[str, float] = {"job_path_started_at": float(self._clock())}
        #: Controller-observed first time each pod phase (align, run, ...) was seen by a poll.
        self.pod_phases: list[dict[str, Any]] = []
        #: The job's one meter: operation category -> count (remote ops, polls, ...).
        self.counts: dict[str, int] = {}
        self.paid_started_at: float | None = None
        self.idle_before_s: float | None = None

    def stamp(self, name: str, at: float | None = None, *, first: bool = False) -> None:
        with self._lock:
            if first and name in self.stamps:
                return
            self.stamps[name] = float(self._clock() if at is None else at)

    def count(self, name: str, n: int = 1) -> None:
        """Add ``n`` to one meter category; the single place every count lands."""
        if not isinstance(name, str) or not name:
            return
        with self._lock:
            self.counts[name] = self.counts.get(name, 0) + int(n)

    def finish(self) -> None:
        """Close the job-path wall clock after the job's output was flushed."""
        self.stamp("job_path_ended_at", first=True)

    def pod_phase(self, phase: Any) -> None:
        if not isinstance(phase, str) or not phase:
            return
        with self._lock:
            if not self.pod_phases or self.pod_phases[-1]["phase"] != phase:
                self.pod_phases.append({"phase": phase, "at": float(self._clock())})

    def block(self) -> dict[str, Any]:
        with self._lock:
            stamps = dict(self.stamps)
            pod_phases = [dict(row) for row in self.pod_phases]
            counts = dict(self.counts)
            paid, idle = self.paid_started_at, self.idle_before_s
            now = float(self._clock())
        phases: dict[str, Any] = {}
        for name, (start, end) in PHASES.items():
            began, ended = stamps.get(start), stamps.get(end)
            phases[name] = (None if began is None else
                            {"start": began, "end": ended,
                             "seconds": None if ended is None else round(max(0.0, ended - began), 3)})
        released = stamps.get("released_at")
        phases["paid_clock"] = (None if paid is None else
                                {"start": paid, "end": released,
                                 "seconds": None if released is None else round(max(0.0, released - paid), 3)})
        phases["idle"] = None if idle is None else {"before_s": round(float(idle), 3)}
        return {"schema": SCHEMA, "stamps": stamps, "phases": phases, "pod_phases": pod_phases,
                "counts": counts, "pod": _pod_job(pod_phases),
                **_complete_clock(stamps, phases, now)}


def _complete_clock(stamps: dict[str, float], phases: dict[str, Any],
                    fallback_end: float) -> dict[str, Any]:
    """Wall time from process entry to output flush, and what the phases miss.

    ``unaccounted`` is the wall minus the named phases, so the phases and the
    remainder are the wall to the rounding recorded here.
    """
    started = stamps.get("job_path_started_at")
    if started is None:
        return {"wall": None, "accounted_seconds": None, "unaccounted": None}
    ended = stamps.get("job_path_ended_at", fallback_end)
    seconds = round(max(0.0, ended - started), 3)
    accounted = round(sum(row["seconds"] for name, row in phases.items()
                          if name in PHASES and isinstance(row, dict)
                          and row.get("seconds") is not None), 3)
    return {"wall": {"start": started, "end": ended, "seconds": seconds},
            "accounted_seconds": accounted, "unaccounted": round(seconds - accounted, 3)}


def _pod_job(pod_phases: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The pod's whole job as one span, split into the phases the controller saw.

    Each observed pod phase runs until the next observation, so a stretch between
    two polls belongs to the phase that was running rather than going missing.
    """
    if not pod_phases:
        return None
    start, end = pod_phases[0]["at"], pod_phases[-1]["at"]
    phases = []
    for index, row in enumerate(pod_phases):
        nxt = pod_phases[index + 1]["at"] if index + 1 < len(pod_phases) else end
        phases.append({"phase": row["phase"], "start": row["at"], "end": nxt,
                       "seconds": round(max(0.0, nxt - row["at"]), 3)})
    return {"start": start, "end": end, "seconds": round(max(0.0, end - start), 3), "phases": phases}


def stamp(timing: Any, name: str, **kw: Any) -> None:
    """Stamp when a timing collector exists; never let a stamp fail a job."""
    if timing is None:
        return
    try:
        timing.stamp(name, **kw)
    except Exception:  # noqa: BLE001 - timing must not fail a job
        pass


def count(timing: Any, name: str, n: int = 1) -> None:
    """Count into the job's one meter; never let a count fail a job."""
    if timing is None:
        return
    try:
        timing.count(name, n)
    except Exception:  # noqa: BLE001 - timing must not fail a job
        pass


def attach(machine: dict[str, Any] | None, timing: Any) -> None:
    """Close the wall clock, then refresh ``machine["timing"]`` from the collector."""
    if machine is None or timing is None:
        return
    try:
        timing.finish()
        machine["timing"] = timing.block()
    except Exception:  # noqa: BLE001 - timing reporting must not fail a job
        pass


__all__ = ["PhaseTiming", "SCHEMA", "attach", "count", "stamp"]
