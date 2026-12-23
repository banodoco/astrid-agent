"""The fixture-level ``rhythm`` producer — Plan 149 MOD-3, pre-RS1.

Detection belongs to an **optional** ``rhythm`` pack: the ``understanding`` pack
is left untouched and a kick list is never reported as a beat grid
(``plans/149-composable-signals-and-modulation/plan.md``, "Boundaries this
revision fixes"). Before ``149-RS1`` the pack proves itself on **fixtures only**:
it reads an authorized selection of an already-decoded PCM fixture, derives kick
*events* and freezes them into an ``astrid.signal/candidate-1`` envelope through
:mod:`astrid.sdk.signals`. The installed audio-analysis adapter lands after RS1,
so this module claims no model, no GPU and no onset accuracy.

What the producer guarantees, and what its focused test proves:

* **Silent analysis.** Analysis reads ``fixture.pcm`` and nothing else: it adds
  no guide track, no conditioning entry and no soundtrack change, so the audible
  output and the model conditioning stay byte-identical.
* **Drawn overrides are their own layer.** They are never stored inside the
  analysed signal — :mod:`astrid.packs.rhythm.overrides` keeps them beside it and
  re-matches them on ``match`` after a re-analysis.
* **Cache reuse under the analysis key.** Source digest + stream + range + decode
  policy + implementation + settings form the analysis key; a second analysis of
  the same key returns the first observation byte-identically.
* **Provenance is frozen.** ``made_by`` (action, digest, settings) is filled from
  the fixture and the resolved settings, so the same fixture reproduces the
  envelope byte-for-byte.

Deliberately open: ``made_by.digest`` is the digest of the *fixture
implementation identity*, not of this module's code bytes. Code-digest custody is
the gap MOD-2 recorded (``evidence/149-mod2-contract/extension-points.md``, item
4); the installed adapter must close it after RS1.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Any

from astrid.core.receipts.canonical import canonical_json
from astrid.sdk import signals as sig

__all__ = [
    "ANALYSIS_IMPLEMENTATION",
    "DEFAULT_SETTINGS",
    "GRID_NOT_REPORTED",
    "SELECTION_EMPTY",
    "SELECTION_NOT_AUTHORIZED",
    "SELECTION_OUT_OF_RANGE",
    "SELECTION_SOURCE_MISMATCH",
    "UNKNOWN_SETTING",
    "Authorization",
    "AuthorizedRange",
    "Conditioning",
    "DecodedFixture",
    "Observation",
    "RhythmRefusal",
    "Selection",
    "Session",
    "analyze",
    "analysis_key",
    "beat_grid",
    "detect_kick_events",
    "resolve_settings",
    "source_digest",
]

# ---------------------------------------------------------------------------
# Refusal codes
# ---------------------------------------------------------------------------

SELECTION_NOT_AUTHORIZED = "selection_not_authorized"
"""The selection reads a source the creator did not authorize."""

SELECTION_SOURCE_MISMATCH = "selection_source_mismatch"
"""The selection declares a source that is not the session's decoded audio."""

SELECTION_OUT_OF_RANGE = "selection_out_of_range"
"""The selection is outside the authorized range, or outside the decoded fixture."""

SELECTION_EMPTY = "selection_empty"
"""The selection is not a non-empty half-open range."""

UNKNOWN_SETTING = "unknown_setting"
"""A producer setting the fixture implementation does not read."""

GRID_NOT_REPORTED = "beat_grid_not_reported"
"""A beat grid was asked of a kick list. A kick list is not a beat grid."""

# ---------------------------------------------------------------------------
# Implementation identity
# ---------------------------------------------------------------------------

DETECTION_ACTION = "rhythm.detect"
IMPLEMENTATION_VERSION = "fixture-1"
ANALYSIS_IMPLEMENTATION = f"{DETECTION_ACTION}@{IMPLEMENTATION_VERSION}"
"""The identity that enters the analysis key and ``made_by``."""

IMPLEMENTATION_DIGEST = (
    "sha256:" + hashlib.sha256(ANALYSIS_IMPLEMENTATION.encode("utf-8")).hexdigest()
)
"""The fixture implementation stamp. See the module docstring: this is not a code digest."""

DEFAULT_OBSERVATION_RESOLUTION = 480
"""The observation granularity in samples (10 ms at 48 kHz).

Declared, and never used to infer ``timing_uncertainty`` or a time authority.
"""

DEFAULT_SETTINGS: Mapping[str, Any] = {"min_onset_gap": 0}
"""Declared defaults: two onsets closer than ``min_onset_gap`` frames are one kick."""


class RhythmRefusal(ValueError):
    """A named refusal from the rhythm producer.

    Mirrors :class:`astrid.sdk.signals.SignalContractError`: a stable ``code``,
    the controls involved, and one concrete remedy — never a silent default and
    never a coercion.
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        controls: Iterable[str] = (),
        fix: str | None = None,
    ) -> None:
        self.code = code
        self.controls = tuple(controls)
        self.fix = fix
        detail = message
        if self.controls:
            detail += f" (controls: {', '.join(self.controls)})"
        if fix:
            detail += f" — {fix}"
        super().__init__(f"{code}: {detail}")


def _sha256(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def source_digest(fixture: DecodedFixture) -> str:
    """The digest of a fixture's decoded sample data; the ``source.digest`` of its signals."""
    return "sha256:" + hashlib.sha256(fixture.pcm).hexdigest()


def resolve_settings(settings: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """The producer's resolved settings: the declared defaults with the overrides applied.

    An unknown setting is refused by name rather than ignored, so a typo can
    never silently change nothing.
    """
    resolved = dict(DEFAULT_SETTINGS)
    for name, value in dict(settings or {}).items():
        if name not in resolved:
            raise RhythmRefusal(
                UNKNOWN_SETTING,
                f"{ANALYSIS_IMPLEMENTATION} does not read the setting {name!r}",
                controls=(name, *sorted(resolved)),
                fix=f"use one of {sorted(resolved)}, or declare the setting in the producer",
            )
        resolved[name] = value
    return resolved


# ---------------------------------------------------------------------------
# Authorized selections
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class AuthorizedRange:
    """One half-open range of one source the creator has authorized for analysis."""

    source_digest: str
    start: int
    end: int


@dataclass(frozen=True, slots=True)
class Authorization:
    """The selections a creator authorized. Analysis may read these and nothing else."""

    ranges: tuple[AuthorizedRange, ...] = ()

    def knows(self, source_digest: str) -> bool:
        """True when this source carries an authorized range at all."""
        return any(item.source_digest == source_digest for item in self.ranges)

    def permits(self, selection: "Selection") -> bool:
        """True when one authorized range of *selection*'s source contains it entirely."""
        return any(
            item.source_digest == selection.source_digest
            and item.start <= selection.start
            and selection.end <= item.end
            for item in self.ranges
        )


@dataclass(frozen=True, slots=True)
class Selection:
    """The creator's selection: one stream of one source, on the decoded-audio timebase."""

    source_digest: str
    start: int
    end: int
    stream: str | None = None
    decode_policy: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "digest": self.source_digest,
            "stream": self.stream,
            "decode_policy": self.decode_policy,
            "range": [self.start, self.end],
        }


# ---------------------------------------------------------------------------
# The fixture and the session
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Conditioning:
    """One model-conditioning input (the song used as H3 conditioning, say)."""

    name: str
    digest: str

    def to_dict(self) -> dict[str, str]:
        return {"name": self.name, "digest": self.digest}


@dataclass(frozen=True, slots=True)
class DecodedFixture:
    """An already-decoded PCM fixture the analysis reads.

    The fixture stands in for a decoder **and** a detector until the installed
    adapter lands after RS1: ``pcm`` is the decoded sample data, ``frames`` its
    true length, and ``kick_onsets`` the onsets a detector would have found. The
    producer measures nothing else from it, and infers no tempo or phase from
    ``kick_onsets`` — a kick list is not a beat grid. ``measured_tempo_bpm`` is
    reported only when the fixture itself carries a measured tempo.
    """

    pcm: bytes
    frames: int
    kick_onsets: tuple[int, ...] = ()
    sample_rate: int = 48_000
    measured_tempo_bpm: float | None = None

    def timebase(self) -> sig.Timebase:
        """The rational timebase of the decoded audio, ``[0, frames)``."""
        return sig.Timebase(rate=sig.RationalRate(self.sample_rate, 1), range=(0, self.frames))


class Session:
    """One song session: the fixture, the authorization, and the outputs to leave alone.

    The producer is handed the whole session so the focused test can prove what it
    does **not** touch: analysis reads ``fixture.pcm`` and never changes
    ``soundtrack``, ``conditioning`` or ``guide_tracks``.
    """

    def __init__(
        self,
        *,
        fixture: DecodedFixture,
        authorization: Authorization,
        settings: Mapping[str, Any] | None = None,
        soundtrack: bytes = b"",
        conditioning: Iterable[Conditioning] = (),
    ) -> None:
        self.fixture = fixture
        self.authorization = authorization
        self.settings = resolve_settings(settings)
        self._soundtrack = bytes(soundtrack)
        self._conditioning = tuple(conditioning)
        self._cache: dict[str, Observation] = {}
        # Real analyses run; a cache hit is not one.
        self.analyses = 0
        # Observations served from the cache under the analysis key.
        self.cache_hits = 0

    @property
    def soundtrack(self) -> bytes:
        """The audible output. Analysis never writes it."""
        return self._soundtrack

    @property
    def conditioning(self) -> tuple[Conditioning, ...]:
        """The model conditioning. Analysis never adds to it."""
        return self._conditioning

    @property
    def guide_tracks(self) -> tuple[bytes, ...]:
        """The guide tracks. Always empty: the producer never adds one to reach the audio."""
        return ()

    def outputs_digest(self) -> str:
        """A digest over everything analysis must leave byte-identical."""
        payload = {
            "soundtrack": self._soundtrack.hex(),
            "conditioning": [item.to_dict() for item in self._conditioning],
            "guide_tracks": [item.hex() for item in self.guide_tracks],
        }
        return _sha256(canonical_json(payload))

    def with_source(self, fixture: DecodedFixture, authorization: Authorization) -> "Session":
        """Point a fresh session at a replaced source (a song swap), keeping the outputs.

        The replaced source carries its own analysis key, so it re-analyses; the
        session it came from keeps its cached observations.
        """
        return Session(
            fixture=fixture,
            authorization=authorization,
            settings=self.settings,
            soundtrack=self._soundtrack,
            conditioning=self._conditioning,
        )


@dataclass(frozen=True, slots=True)
class Observation:
    """One analysis result: the frozen envelope plus the identities kept apart from it.

    ``analysis_key`` decides cache reuse; ``observation_digest`` identifies the
    observation. ``tempo_bpm`` and ``phase`` stay ``None`` unless the fixture
    measured them — never inferred from the resolution or from a kick list.
    """

    envelope: sig.SignalEnvelope
    analysis_key: str
    observation_digest: str
    tempo_bpm: float | None = None
    phase: int | None = None


# ---------------------------------------------------------------------------
# The declared producer
# ---------------------------------------------------------------------------


@sig.signal(
    kind="events",
    quantity="kick_onset",
    time_authority="decoded_audio",
    id="kick_events_v1",
    observation_resolution=DEFAULT_OBSERVATION_RESOLUTION,
)
def detect_kick_events(
    fixture: DecodedFixture,
    selection: Selection,
    *,
    min_onset_gap: int = 0,
) -> tuple[sig.SignalEvent, ...]:
    """The pack's declared producer: the kick onsets of *selection*, and nothing more.

    Onsets are returned on the decoded-audio timebase with a durable,
    time-derived id. The event carries the fixture's unit onset strength, because
    the fixture measures onsets and not amplitudes. No tempo, no phase and no
    grid is derived here.
    """
    events: list[sig.SignalEvent] = []
    previous: int | None = None
    for at in sorted(fixture.kick_onsets):
        if not selection.start <= at < selection.end:
            continue
        if previous is not None and at - previous < min_onset_gap:
            continue
        events.append(sig.SignalEvent(id=f"kick@{at}", at=at, value=1.0))
        previous = at
    return tuple(events)


# ---------------------------------------------------------------------------
# Analysis
# ---------------------------------------------------------------------------


def analysis_key(session: Session, selection: Selection) -> str:
    """The analysis key: source + stream + range + decode policy + implementation + settings.

    Cache reuse is decided by this key alone, so a replaced source or a changed
    setting re-analyses while an unchanged one does not.
    """
    payload = {
        "implementation": ANALYSIS_IMPLEMENTATION,
        "source": selection.to_dict(),
        "settings": dict(session.settings),
    }
    return _sha256(canonical_json(payload))


def analyze(session: Session, selection: Selection) -> Observation:
    """Read *selection* and return its observation, reusing the cached one under its analysis key.

    The selection is authorized **and matched to the session's decoded audio**
    before the cache is consulted, so an unauthorized read, or a selection
    naming another song, is refused rather than served.
    """
    _authorize(
        session.authorization,
        selection,
        frames=session.fixture.frames,
        session_digest=source_digest(session.fixture),
    )
    key = analysis_key(session, selection)
    cached = session._cache.get(key)
    if cached is not None:
        session.cache_hits += 1
        return cached
    observation = _observe(session, selection, key)
    session._cache[key] = observation
    session.analyses += 1
    return observation


def beat_grid(observation: Observation) -> None:
    """Refuse to report a beat grid from a kick list, by name.

    A kick list carries onsets, not a tempo/phase grid; the producer never
    approximates a grid it did not measure.
    """
    raise RhythmRefusal(
        GRID_NOT_REPORTED,
        "a kick list is not a beat grid, and no grid was measured",
        controls=(observation.envelope.id,),
        fix="measure tempo and phase in the analysis implementation, or author a curve signal",
    )


def _authorize(
    authorization: Authorization,
    selection: Selection,
    *,
    frames: int,
    session_digest: str,
) -> None:
    if selection.start >= selection.end:
        raise RhythmRefusal(
            SELECTION_EMPTY,
            f"selection [{selection.start}, {selection.end}) is empty",
            controls=("start", "end"),
            fix="select a non-empty half-open range on the decoded-audio timebase",
        )
    if not authorization.knows(selection.source_digest):
        raise RhythmRefusal(
            SELECTION_NOT_AUTHORIZED,
            f"source {selection.source_digest} is not authorized for analysis",
            controls=(selection.source_digest,),
            fix="authorize the source the creator chose, or select an authorized source",
        )

    if selection.source_digest != session_digest:
        raise RhythmRefusal(
            SELECTION_SOURCE_MISMATCH,
            f"selection declares source {selection.source_digest} but the session's decoded "
            f"audio is {session_digest}",
            controls=(selection.source_digest, session_digest),
            fix="select the source the session decoded, or load the authorized source first",
        )
    if not authorization.permits(selection):
        raise RhythmRefusal(
            SELECTION_OUT_OF_RANGE,
            f"selection [{selection.start}, {selection.end}) is outside the authorized range "
            f"of {selection.source_digest}",
            controls=(f"{selection.source_digest}[{selection.start},{selection.end})",),
            fix="select a range inside the authorized range, or authorize this one",
        )
    if selection.start < 0 or selection.end > frames:
        raise RhythmRefusal(
            SELECTION_OUT_OF_RANGE,
            f"selection [{selection.start}, {selection.end}) is outside the decoded "
            f"fixture [0, {frames})",
            controls=(f"[{selection.start},{selection.end})", f"[0,{frames})"),
            fix="select a range inside the decoded audio",
        )


def _observe(session: Session, selection: Selection, key: str) -> Observation:
    fixture = session.fixture
    declaration: sig.SignalDeclaration = replace(
        detect_kick_events.astrid_signal_declaration,  # type: ignore[attr-defined]
        normalization_range=(0, fixture.frames),
    )
    payload = detect_kick_events(
        fixture, selection, min_onset_gap=session.settings["min_onset_gap"]
    )
    host = sig.HostFill(
        source=sig.Source(
            digest=selection.source_digest,
            stream=selection.stream,
            decode_policy=selection.decode_policy,
        ),
        timebase=fixture.timebase(),
        made_by=sig.Provenance(
            action=DETECTION_ACTION,
            digest=IMPLEMENTATION_DIGEST,
            settings=_provenance_settings(fixture, payload, session.settings),
        ),
        settings=dict(session.settings),
    )
    envelope = sig.build_envelope(declaration, payload, host=host)
    return Observation(
        envelope=envelope,
        analysis_key=key,
        observation_digest=_sha256(envelope.to_json()),
        tempo_bpm=fixture.measured_tempo_bpm,
    )


def _provenance_settings(
    fixture: DecodedFixture,
    events: tuple[sig.SignalEvent, ...],
    settings: Mapping[str, Any],
) -> dict[str, Any]:
    """The provenance ``settings``: what was resolved, plus what was actually measured.

    The measured counts change with the source, so a replaced source changes the
    frozen provenance along with the source digest.
    """
    return {
        "resolved": dict(settings),
        "decoded_frames": fixture.frames,
        "sample_rate": [fixture.sample_rate, 1],
        "onset_count": len(events),
    }
