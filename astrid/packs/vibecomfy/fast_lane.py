"""The VibeComfy pack's warm-job session state (Plan 55 LS-15).

Today's local execution answers, on every job, questions whose answer only
changes when something is installed, updated, added, removed or restarted:
which workflows exist, where they run, what nodes and models the running ComfyUI
has, whether Astrid's own managed ComfyUI matches its lock. LS-8 gives packs a
long-lived session; this module is the state that session holds *per target*, so
those answers are computed once and reused.

The key is the whole identity of a job that can force a recomputation: the
workflow, the *shape* of its inputs (which optional inputs are present, list
lengths — never their values, so a new prompt or seed re-checks nothing), where
it runs, the running ComfyUI, and the Astrid installation. The first job with a
key runs the full path and leaves the facts it verified behind; every later job
with that key takes the fast lane. A changed workflow, input shape, placement,
ComfyUI or installation builds a different key and falls back to the full path,
and :meth:`FastLaneSession.invalidate` drops everything a restarted or
re-installed target can no longer be trusted for.

Neither object here fences, prepares or settles anything: launch, supervision,
custody and admission stay with the host's session owner, and the per-job
process state (environment overlay, stop handlers) is exactly the landed
:mod:`astrid.packs.vibecomfy.job_state`. This module only decides *what may be
reused* and records which lane each job took.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from astrid.packs.vibecomfy.job_state import pin_environment

__all__ = [
    "FAST_LANE",
    "FULL_PATH",
    "RESIDENT_ENV",
    "FastLaneError",
    "FastLaneKey",
    "FastLaneSession",
    "JobRecord",
    "LocalFastLane",
    "PreparedFacts",
    "fast_lane_key",
    "installation_identity",
    "input_shape",
    "local_fast_lane",
    "resident_session",
]

#: The lane a job took. Named where a job record is written and read.
FULL_PATH = "full"
FAST_LANE = "fast"

#: The marker the retained generation child (LS-8) sets in its own process.
RESIDENT_ENV = "ASTRID_GENERATION_SESSION"


class FastLaneError(RuntimeError):
    """A job asked the session for facts it cannot hold or reuse."""


def _digest(value: Any) -> str:
    """A stable content digest of one identity component."""
    return "sha256:" + hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()


def _identity(value: Any) -> str:
    """One identity component as a stable string: kept when already one."""
    return value if isinstance(value, str) and value else _digest(value)


def input_shape(inputs: Mapping[str, Any] | None) -> dict[str, Any]:
    """The *shape* of a job's inputs: which are present and how long they are.

    Never the values: a new prompt or seed re-checks nothing, so two jobs that
    differ only in their values share a key and share the fast lane.
    """
    shape: dict[str, Any] = {}
    for name in sorted(inputs or {}):
        value = inputs[name]
        if isinstance(value, (list, tuple)):
            shape[str(name)] = ["sequence", len(value)]
        elif isinstance(value, Mapping):
            shape[str(name)] = ["mapping", sorted(str(key) for key in value)]
        else:
            shape[str(name)] = type(value).__name__
    return shape


@dataclass(frozen=True, slots=True)
class FastLaneKey:
    """The whole identity of a job that can force a recomputation."""

    workflow: str
    inputs: str
    placement: str
    engine: str
    installation: str

    def as_dict(self) -> dict[str, str]:
        return {
            "workflow": self.workflow,
            "inputs": self.inputs,
            "placement": self.placement,
            "engine": self.engine,
            "installation": self.installation,
        }


def fast_lane_key(
    *, workflow: Any, inputs: Mapping[str, Any] | None, placement: Any, engine: Any, installation: Any,
) -> FastLaneKey:
    """Compose one job's key from the identities that force a recomputation."""
    return FastLaneKey(
        workflow=_identity(workflow),
        inputs=_digest(input_shape(inputs)),
        placement=_identity(placement),
        engine=_identity(engine),
        installation=_identity(installation),
    )


def installation_identity(pack_root: Path | None = None) -> str:
    """The Astrid installation identity for this pack: its pinned source revisions.

    An install or update rewrites these, so a job after one builds a different
    key and recomputes; an unchanged installation reuses what it holds.
    """
    root = pack_root if pack_root is not None else Path(__file__).resolve().parent
    pins = root / "pins.json"
    try:
        document = json.loads(pins.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise FastLaneError(f"the pack's pins are unreadable: {pins}") from exc
    sources = document.get("sources") if isinstance(document, Mapping) else None
    if not isinstance(sources, Mapping):
        raise FastLaneError(f"the pack's pins name no sources: {pins}")
    return _digest({
        str(name): {"repository": str(row.get("repository")), "revision": str(row.get("revision"))}
        for name, row in sorted(sources.items())
        if isinstance(row, Mapping)
    })


@dataclass(frozen=True, slots=True)
class PreparedFacts:
    """What the full path verified, held so a later job with the key skips it.

    ``prepared_identity`` identifies the prepared template (the compiled
    workflow and the pin revisions it was compiled against); a different one
    invalidates the held facts even under the same key. ``object_info`` is the
    running ComfyUI's node list as it answered for this workflow. ``managed``
    carries Astrid's own managed ComfyUI results (its audits, node restore,
    dependency sync and doctor), recomputed only when the installation changes.
    """

    prepared_identity: str
    catalogue: Any = None
    placement: Any = None
    template: Any = None
    object_info: Mapping[str, Any] | None = None
    managed: Mapping[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class JobRecord:
    """One job's outcome: which lane it took and what it produced."""

    key: FastLaneKey
    lane: str
    prepared_identity: str
    outputs: tuple[str, ...]
    reused: bool


class FastLaneSession:
    """One target's warm-job state, alive while its source is unchanged.

    Holds the prepared facts per key, and the one transport pair this target
    keeps while its source is unchanged (LS-15.1). A job either reuses the facts
    the first job with its key left behind (``fast_lane_runs``), or runs the full
    path itself (``full_path_runs``). Thread-safe: a lookup is a read, a first
    job's record is a write, and neither job ever sees another's per-job process
    state (that is the landed :mod:`astrid.packs.vibecomfy.job_state`).
    """

    def __init__(self, *, target: str, installation: str) -> None:
        if not isinstance(target, str) or not target.strip():
            raise FastLaneError("a fast-lane session requires a non-empty target")
        if not isinstance(installation, str) or not installation.strip():
            raise FastLaneError("a fast-lane session requires a non-empty installation identity")
        self.target = target
        self.installation = installation
        self._lock = threading.Lock()
        self._entries: dict[FastLaneKey, PreparedFacts] = {}
        self._transport: Any = None
        self._records: list[JobRecord] = []
        self._generation = 0
        self._full_path_runs = 0
        self._fast_lane_runs = 0
        self._surface_reads = 0
        self._surface_reuses = 0

    # -- identity ---------------------------------------------------------

    def engine(self) -> str:
        """The running ComfyUI's identity: this target and this generation.

        A restart or a reinstall invalidates the session and bumps the
        generation, so every key built from it changes and the next job
        recomputes.
        """
        return f"{self.target}#{self._generation}"

    def key(
        self, *, workflow: Any, inputs: Mapping[str, Any] | None, placement: Any = None, engine: Any = None,
    ) -> FastLaneKey:
        """This job's key: the target's placement and engine unless the caller names them."""
        return fast_lane_key(
            workflow=workflow,
            inputs=inputs,
            placement=self.target if placement is None else placement,
            engine=self.engine() if engine is None else engine,
            installation=self.installation,
        )

    # -- the held facts ---------------------------------------------------

    def lookup(self, key: FastLaneKey) -> PreparedFacts | None:
        """The facts this key left behind, if any."""
        with self._lock:
            return self._entries.get(key)

    def record(self, key: FastLaneKey, facts: PreparedFacts) -> PreparedFacts:
        """Hold *facts* under *key* for later jobs with the same identity."""
        if not isinstance(facts, PreparedFacts):
            raise FastLaneError("a fast-lane session holds PreparedFacts")
        with self._lock:
            self._entries[key] = facts
        return facts

    def surface_for(self, key: FastLaneKey, read: Callable[[], Mapping[str, Any]]) -> Mapping[str, Any]:
        """The running ComfyUI's node list for this job: read once per key.

        The first job with *key* calls *read* and holds the answer; a later job
        with the same key reuses it (``surface_reuses``), so a warm job fetches
        no schema. A different key — a changed workflow, input shape, placement,
        ComfyUI or installation — reads again.
        """
        with self._lock:
            held = self._entries.get(key)
            if held is not None and held.object_info is not None:
                self._surface_reuses += 1
                return held.object_info
        observed = read()
        if not isinstance(observed, Mapping):
            raise FastLaneError("a ComfyUI node list is an object")
        with self._lock:
            held = self._entries.get(key)
            base = held if held is not None else PreparedFacts(prepared_identity="")
            self._entries[key] = replace(base, object_info=dict(observed))
            self._surface_reads += 1
        return observed

    # -- the held transport (the LS-5 pair) -------------------------------

    def held_transport(self, open_transport: Callable[[], Any]) -> Any:
        """The one transport pair this target holds, shared by every job on it.

        Plan 55 LS-15.1, from the LS-5 review: the pair is per *target*, not per
        job. The first job on this target opens it, and every later job — a later
        job, or one running beside an earlier job — is given the same pair, so
        neither opens a pair of its own and neither waits for the other to open
        one. ComfyUI restarting drops that pair through its own generation latch;
        this session only decides that there is exactly one.
        """
        with self._lock:
            if self._transport is None:
                self._transport = open_transport()
            return self._transport

    # -- the two lanes ----------------------------------------------------

    def resolve(
        self, key: FastLaneKey, prepare: Callable[[], PreparedFacts], *, prepared_identity: str | None = None,
    ) -> tuple[PreparedFacts, bool]:
        """The facts for one job, running *prepare* only if nothing may be reused.

        Returns ``(facts, reused)``. ``reused`` is True when the held facts were
        returned and *prepare* was never called. A held entry is reused only when
        its ``prepared_identity`` still matches the caller's (when the caller
        names one): a changed prepared template invalidates it under the same key.
        """
        with self._lock:
            held = self._entries.get(key)
            if held is not None and self._matches(held, prepared_identity):
                self._fast_lane_runs += 1
                return held, True
        facts = prepare()
        if not isinstance(facts, PreparedFacts):
            raise FastLaneError("the full path must return PreparedFacts")
        with self._lock:
            held = self._entries.get(key)
            if held is not None and held.object_info is not None and facts.object_info is None:
                # Keep the node list this job already read under the same key.
                facts = replace(facts, object_info=held.object_info)
            self._entries[key] = facts
            self._full_path_runs += 1
        return facts, False

    def run(
        self, key: FastLaneKey, *, prepare: Callable[[], PreparedFacts], execute: Callable[[PreparedFacts], Any],
        pins: Mapping[str, Any] | None = None, prepared_identity: str | None = None,
    ) -> tuple[PreparedFacts, JobRecord]:
        """Serve one job: reuse or prepare the facts, run it, write its record.

        The preparation runs under the landed per-job environment pin, so two
        jobs in one interpreter never observe each other's values.
        """
        with self.job_scope(pins):
            facts, reused = self.resolve(key, prepare, prepared_identity=prepared_identity)
            outputs = tuple(str(item) for item in (execute(facts) or ()))
        record = JobRecord(
            key=key,
            lane=FAST_LANE if reused else FULL_PATH,
            prepared_identity=facts.prepared_identity,
            outputs=outputs,
            reused=reused,
        )
        return facts, self.record_job(record)

    def record_job(self, record: JobRecord) -> JobRecord:
        """Write one job's record: which lane it took and what it produced."""
        with self._lock:
            self._records.append(record)
        return record

    # -- invalidation -----------------------------------------------------

    def invalidate(self) -> None:
        """ComfyUI restarted or was reinstalled: nothing held may be trusted.

        Drops every entry and bumps the engine generation, so the next job with
        any key runs the full path.
        """
        with self._lock:
            self._entries.clear()
            self._generation += 1

    # -- per-job process state (the landed job_state) ---------------------

    @contextmanager
    def job_scope(self, pins: Mapping[str, Any] | None = None) -> Iterator[None]:
        """Apply one job's own environment overlay for its duration, then restore it.

        The overlay and its exact restoration are the landed
        :func:`astrid.packs.vibecomfy.job_state.pin_environment`; this only
        states that a session's jobs each own their process environment.
        """
        pin = pin_environment(pins or {})
        pin.apply()
        try:
            yield
        finally:
            pin.restore()

    # -- evidence ---------------------------------------------------------

    @property
    def full_path_runs(self) -> int:
        return self._full_path_runs

    @property
    def fast_lane_runs(self) -> int:
        return self._fast_lane_runs

    @property
    def surface_reads(self) -> int:
        return self._surface_reads

    @property
    def surface_reuses(self) -> int:
        return self._surface_reuses

    @property
    def generation(self) -> int:
        return self._generation

    @property
    def records(self) -> tuple[JobRecord, ...]:
        with self._lock:
            return tuple(self._records)

    def held(self) -> tuple[FastLaneKey, ...]:
        """The keys this session currently holds facts for."""
        with self._lock:
            return tuple(self._entries)

    @staticmethod
    def _matches(held: PreparedFacts, prepared_identity: str | None) -> bool:
        if held.prepared_identity == "":
            # A partial entry (a held node list) is not a full-path result.
            return False
        return prepared_identity is None or held.prepared_identity == prepared_identity


class LocalFastLane:
    """The process-wide registry of per-target sessions (the resident session).

    One interpreter serves many jobs; a session per target lives exactly as long
    as the process, so a warm job finds the facts the first job with its key left
    behind. ``invalidate`` on one target leaves every other target untouched.
    """

    def __init__(self, *, installation: str | None = None) -> None:
        self._installation = installation
        self._lock = threading.Lock()
        self._sessions: dict[tuple[str, str], FastLaneSession] = {}

    def session_for(self, *, target: str, installation: str | None = None) -> FastLaneSession:
        identity = installation if installation is not None else self._installation
        if identity is None:
            identity = installation_identity()
        with self._lock:
            session = self._sessions.get((target, identity))
            if session is None:
                session = FastLaneSession(target=target, installation=identity)
                self._sessions[(target, identity)] = session
            return session


_PROCESS_LANE: LocalFastLane | None = None
_PROCESS_LANE_LOCK = threading.Lock()


def local_fast_lane() -> LocalFastLane:
    """This interpreter's fast-lane registry, created once."""
    global _PROCESS_LANE
    with _PROCESS_LANE_LOCK:
        if _PROCESS_LANE is None:
            _PROCESS_LANE = LocalFastLane()
        return _PROCESS_LANE


def resident_session(target: str) -> FastLaneSession | None:
    """This interpreter's fast-lane session for *target*, or ``None`` outside one.

    Only the retained generation child (LS-8, ``ASTRID_GENERATION_SESSION=1``)
    serves several jobs in one interpreter, so only there can a later job reuse
    an earlier one's facts. Every per-job process answers ``None`` and keeps
    today's full path.
    """
    if os.environ.get(RESIDENT_ENV) != "1":
        return None
    return local_fast_lane().session_for(target=target)
