"""Deterministic colour consumer for Plan 149 signals — the MOD-4 thin proof.

Plan 149 *Composable signals and modulation*, card **MOD-4** ("Prove timing with
two consumers", route X), consumes the candidate revision
``astrid.signal/candidate-1`` together with ``binding_version: 2`` that
:mod:`astrid.sdk.signals` authors. This module is the **colour consumer**: it maps
one :class:`~astrid.sdk.signals.SignalEnvelope` onto exactly one output colour per
decoded frame, so the existing FFmpeg colour effect can be driven from a signal
instead of a hand-authored marker list.

It is **fixture-level**. Nothing in the render path imports it, no installed
production adapter exists yet (those land after ``149-RS1``), and it performs no
I/O, no audio analysis, no model call and no GPU work. It exists to prove the
timing behaviour and the refusals the plan scopes, and to be replayed
deliberately when the candidate revision changes.

Refuse on the declared authority, never on the producer's type
--------------------------------------------------------------
The declared ``time_authority`` is the fact that decides whether exact sync is
possible at all, so the consumer refuses on it rather than on the producer's
action, name or ``kind``. v1 exact sync is limited to decoded audio at a constant
positive speed, constant frame rate and a single pass:

========================  ===============================  =====================
declared authority        refusal code                     admitted
========================  ===============================  =====================
``decoded_audio``         —                                exact sync
``cfr_video_frames``      —                                rehearsal movement
                                                           curve, frame-index
                                                           time authority, no
                                                           onset-accuracy claim
``optical_flow``          ``optical_flow_time_authority``  refused by name
``midi``                  ``midi_time_authority``          refused by name
``vfr_video_frames``      ``vfr_time_authority``           refused by name
``live_osc``              ``live_osc_time_authority``      refused by name
========================  ===============================  =====================

Any other authority is refused by name through the SDK's own
``unknown_time_authority`` refusal, which names the missing authority and one
remedy. Every refusal is a :class:`~astrid.sdk.signals.SignalContractError` with a
stable ``code``, the controls involved and one concrete remedy.

The reducer and the cells belong to the target and the host
-----------------------------------------------------------
The consumer's own :class:`ColourTarget` descriptor supplies the ``reduction``
(``peak``, ``mean`` or ``center``). It is a **required** field: it is never
defaulted and it is never inferred from the signal, so retargeting one signal
cannot carry the wrong reduction. The **host** supplies the canvas-to-sampled
:class:`FrameMap`, and a one-to-many canvas-to-sampled map is refused by name
before any sampling happens (T33), while a well-formed one-to-one map is
accepted. The map's sampled frames, grouped by the host's own group sizes, are what
name each output frame's cell.

Reduction over a cell's sampled frames
--------------------------------------
A cell's coefficient is the target's ``reduction`` over the cell's **own sampled
frames** — one value per frame of the cell in sampled-frame order, the sample's
value where one landed and 0.0 where none did. A momentary unit pulse on one
frame of a four-frame cell therefore reads ``peak == 1.0`` and ``mean == 0.25``
rather than 1.0 for every reducer, and two samples on one sampled frame are
themselves reduced with the target's reducer, so that frame contributes exactly
one value. ``center`` is the value at the sampled frame nearest the middle of the
cell; an even count has no single middle frame, so the tie breaks to the
**earlier** of the two middle frames. The Steerable Motion ``h3.timing_fixture``
consumer reduces over the same per-frame list for the same cell.

Colour collisions advance state for every event
-----------------------------------------------
State advances once per event, in canvas-frame order, and an output frame emits
the **final** colour after every one of its events has advanced. Dropping a cue
would shift every later colour, so the advancing rule is kept, each event keeps
its lineage in :attr:`ResolvedColourFrame.lineage`, and an output frame whose cell
has not fired yet repeats the previous frame's value without ever refiring an
event (T10, T12).
"""

from __future__ import annotations

import colorsys
import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from astrid.core.receipts.canonical import canonical_json
from astrid.sdk.signals import (
    LOWERING_PRESETS,
    REDUCERS,
    UNKNOWN_LOWERING_PRESET,
    UNKNOWN_REDUCER,
    UNKNOWN_TIME_AUTHORITY,
    RationalRate,
    SignalContractError,
    SignalEnvelope,
)

from .audio_reactive_colour import ColourEvent

__all__ = [
    "ADMISSION_BY_AUTHORITY",
    "CFR_VIDEO_FRAMES",
    "DECODED_AUDIO",
    "EXACT_SYNC",
    "H3_GROUP_SIZES",
    "LIVE_OSC_TIME_AUTHORITY",
    "MALFORMED_FRAME_MAP",
    "MIDI_TIME_AUTHORITY",
    "MOVEMENT_CURVE_NO_ONSET_CLAIM",
    "MULTIPLE_PASSES",
    "NAMED_TIME_AUTHORITY_REFUSALS",
    "NON_CONSTANT_SPEED",
    "ONE_TO_MANY_FRAME_MAP",
    "OPTICAL_FLOW_TIME_AUTHORITY",
    "SUPPORTED_TIME_AUTHORITIES",
    "VFR_TIME_AUTHORITY",
    "ColourProjection",
    "ColourTarget",
    "FrameMap",
    "ResolvedColourFrame",
    "SourceClock",
    "project_colour",
    "validate_frame_map",
    "validate_target",
    "validate_time_authority",
]

# ---------------------------------------------------------------------------
# Refusal codes — one stable code per condition, never a silent default
# ---------------------------------------------------------------------------

OPTICAL_FLOW_TIME_AUTHORITY = "optical_flow_time_authority"
MIDI_TIME_AUTHORITY = "midi_time_authority"
VFR_TIME_AUTHORITY = "vfr_time_authority"
LIVE_OSC_TIME_AUTHORITY = "live_osc_time_authority"
NON_CONSTANT_SPEED = "non_constant_speed"
MULTIPLE_PASSES = "multiple_passes"
MALFORMED_FRAME_MAP = "malformed_frame_map"
ONE_TO_MANY_FRAME_MAP = "one_to_many_canvas_to_sampled_map"

# ---------------------------------------------------------------------------
# Time authorities: the two v1 admits, the four names it refuses, and the
# admission each admit records
# ---------------------------------------------------------------------------

DECODED_AUDIO = "decoded_audio"
CFR_VIDEO_FRAMES = "cfr_video_frames"

SUPPORTED_TIME_AUTHORITIES: tuple[str, ...] = (DECODED_AUDIO, CFR_VIDEO_FRAMES)
"""The authorities v1 exact sync admits. The set is **open** — a producer declares
its own authority — but a value outside this tuple is refused by name."""

EXACT_SYNC = "exact_sync"
MOVEMENT_CURVE_NO_ONSET_CLAIM = "movement_curve_no_onset_claim"

ADMISSION_BY_AUTHORITY: Mapping[str, str] = {
    DECODED_AUDIO: EXACT_SYNC,
    CFR_VIDEO_FRAMES: MOVEMENT_CURVE_NO_ONSET_CLAIM,
}
"""The admission each supported authority records. The rehearsal movement curve is
admitted as a movement curve with a frame-index time authority and makes **no**
onset-accuracy claim, because the analyser is MOD-10."""

NAMED_TIME_AUTHORITY_REFUSALS: Mapping[str, tuple[str, str]] = {
    "optical_flow": (
        OPTICAL_FLOW_TIME_AUTHORITY,
        "bring an optical-flow authority that states its own frame correspondence, "
        "or bind from a decoded_audio signal",
    ),
    "midi": (
        MIDI_TIME_AUTHORITY,
        "bring a MIDI authority with an explicit tempo map, or measure the events "
        "onto decoded_audio first",
    ),
    "vfr_video_frames": (
        VFR_TIME_AUTHORITY,
        "re-time the source to a constant frame rate and declare cfr_video_frames, "
        "or bring a timestamp-aware VFR authority",
    ),
    "live_osc": (
        LIVE_OSC_TIME_AUTHORITY,
        "capture the live OSC stream into an authorized audio range and bind from "
        "decoded_audio",
    ),
}
"""The four authorities v1 refuses **by name**, each with its own code and the one
remedy the refusal offers. Exact sync is refused rather than approximated."""

H3_GROUP_SIZES: tuple[int, ...] = (1, 4, 4, 4, 4)
"""The host's default grouping: 124 sampled frames in repeating groups of 1, 4, 4, 4, 4."""

_HUE_STEP_DEGREES = 47.0
"""Degrees the colour state advances per event; every event advances it once."""


def _refuse(
    code: str,
    message: str,
    *,
    controls: Sequence[str] = (),
    fix: str | None = None,
) -> SignalContractError:
    return SignalContractError(code, message, controls=controls, fix=fix)


# ---------------------------------------------------------------------------
# Consumer-owned value objects
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ColourTarget:
    """The consumer's own target descriptor: the pack declares the reducer.

    ``reduction`` is required, so a caller can never fall back to an implicit
    reduction, and it is read from this descriptor alone — never from the signal.
    """

    target: str
    reduction: str
    lowering: str = "events_per_frame"

    def __post_init__(self) -> None:
        validate_target(self)

    def to_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "reduction": self.reduction,
            "lowering": self.lowering,
        }


def validate_target(target: ColourTarget) -> None:
    """The reducer belongs to the target, and the target must declare one."""
    if target.reduction not in REDUCERS:
        raise _refuse(
            UNKNOWN_REDUCER,
            f"target {target.target!r} declares reduction {target.reduction!r}",
            controls=(target.reduction, *REDUCERS),
            fix="declare one of the permitted target-owned reducers",
        )
    if target.lowering not in LOWERING_PRESETS:
        raise _refuse(
            UNKNOWN_LOWERING_PRESET,
            f"target {target.target!r} declares lowering {target.lowering!r}",
            controls=(target.lowering, *LOWERING_PRESETS),
            fix="colour lowers to events_per_frame, or declares 'custom'",
        )


@dataclass(frozen=True, slots=True)
class SourceClock:
    """The host's declared clock facts v1 exact sync is limited to.

    ``canvas_fps`` is the decoded output rate the colour is emitted at and
    ``sampled_fps`` is the rate of the cells the host frame map names. A host that
    knows the speed varies declares ``constant_speed=False`` rather than letting
    the consumer assume a constant one.
    """

    canvas_fps: int
    sampled_fps: int
    speed: RationalRate = RationalRate(1, 1)
    constant_speed: bool = True
    passes: int = 1

    def __post_init__(self) -> None:
        if not self.constant_speed:
            raise _refuse(
                NON_CONSTANT_SPEED,
                f"exact sync needs a constant positive speed, got {self._speed_text()}",
                controls=("speed", "constant_speed"),
                fix="use a constant positive speed, or refuse exact sync and declare "
                "the authority the varying speed needs",
            )
        if self.canvas_fps <= 0 or self.sampled_fps <= 0:
            raise _refuse(
                MALFORMED_FRAME_MAP,
                f"frame rates must be positive, got canvas {self.canvas_fps} and "
                f"sampled {self.sampled_fps}",
                controls=("canvas_fps", "sampled_fps"),
                fix="declare the positive canvas and sampled frame rates",
            )
        if self.passes != 1:
            raise _refuse(
                MULTIPLE_PASSES,
                f"exact sync is limited to a single pass, got {self.passes}",
                controls=("passes",),
                fix="project one pass; a second pass is its own resolved request",
            )

    def _speed_text(self) -> str:
        numerator, denominator = self.speed.as_pair()
        return f"{numerator}/{denominator}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "canvas_fps": self.canvas_fps,
            "sampled_fps": self.sampled_fps,
            "speed": list(self.speed.as_pair()),
            "constant_speed": self.constant_speed,
            "passes": self.passes,
        }


@dataclass(frozen=True, slots=True)
class FrameMap:
    """The host-supplied canvas-to-sampled frame map and its grouping.

    ``entries`` are ``(canvas_frame, sampled_frame)`` pairs and ``group_sizes`` is
    the host's own repeating grouping of the sampled frames. The map is **host
    data**, so the consumer validates it — and refuses a one-to-many map by name —
    before it samples anything: see :func:`validate_frame_map`.
    """

    entries: tuple[tuple[int, int], ...]
    group_sizes: tuple[int, ...] = H3_GROUP_SIZES

    @classmethod
    def each_canvas_frame(
        cls, count: int, *, canvas_fps: int, sampled_fps: int
    ) -> "FrameMap":
        """The natural one-to-one map: every canvas frame reads its own sampled frame."""
        return cls(
            entries=tuple(
                (frame, frame * sampled_fps // canvas_fps) for frame in range(count)
            )
        )

    def canvas_frames(self) -> tuple[int, ...]:
        return tuple(canvas for canvas, _ in self.entries)

    def sampled_for(self, canvas_frame: int) -> int:
        for canvas, sampled in self.entries:
            if canvas == canvas_frame:
                return sampled
        raise KeyError(canvas_frame)

    def to_dict(self) -> dict[str, Any]:
        return {
            "entries": [[canvas, sampled] for canvas, sampled in self.entries],
            "group_sizes": list(self.group_sizes),
        }


def validate_frame_map(frame_map: FrameMap) -> None:
    """Refuse a canvas-to-sampled map that is not a one-to-one function (T33).

    The host supplies the map, and a **one-to-many** canvas-to-sampled map is
    refused **by name** before any sampling happens. A well-formed one-to-one map
    is accepted; many canvas frames may share one sampled cell.
    """
    if not frame_map.entries:
        raise _refuse(
            MALFORMED_FRAME_MAP,
            "the host frame map has no entries",
            controls=("frame_map",),
            fix="supply one (canvas_frame, sampled_frame) pair per canvas frame",
        )
    if not frame_map.group_sizes or any(
        isinstance(size, bool) or not isinstance(size, int) or size <= 0
        for size in frame_map.group_sizes
    ):
        raise _refuse(
            MALFORMED_FRAME_MAP,
            f"group sizes {list(frame_map.group_sizes)!r} are not positive integers",
            controls=("group_sizes",),
            fix="supply the host's repeating group sizes as positive integers",
        )
    sampled_by_canvas: dict[int, int] = {}
    for index, entry in enumerate(frame_map.entries):
        if len(tuple(entry)) != 2:
            raise _refuse(
                MALFORMED_FRAME_MAP,
                f"frame_map.entries[{index}] is not a (canvas, sampled) pair",
                controls=(f"frame_map.entries[{index}]",),
                fix="supply (canvas_frame, sampled_frame) integer pairs",
            )
        canvas, sampled = entry
        if (
            isinstance(canvas, bool)
            or isinstance(sampled, bool)
            or not isinstance(canvas, int)
            or not isinstance(sampled, int)
            or canvas < 0
            or sampled < 0
        ):
            raise _refuse(
                MALFORMED_FRAME_MAP,
                f"frame_map.entries[{index}] is not a pair of non-negative integers",
                controls=(f"frame_map.entries[{index}]",),
                fix="supply (canvas_frame, sampled_frame) integer pairs",
            )
        previous = sampled_by_canvas.get(canvas)
        if previous is not None and previous != sampled:
            raise _refuse(
                ONE_TO_MANY_FRAME_MAP,
                f"canvas frame {canvas} maps to both sampled frame {previous} and "
                f"sampled frame {sampled}",
                controls=(
                    f"canvas_frame={canvas}",
                    f"sampled_frame={previous}",
                    f"sampled_frame={sampled}",
                ),
                fix="give each canvas frame exactly one sampled frame: a one-to-many "
                "canvas-to-sampled map has no single colour to emit",
            )
        if previous is None:
            sampled_by_canvas[canvas] = sampled


def validate_time_authority(authority: str, *, supported: Sequence[str] | None = None) -> None:
    """Refuse an authority this consumer does not admit, **by name**.

    The four plan-named authorities are refused with their own code and remedy, and
    anything else outside ``supported`` is refused with the SDK's own
    ``unknown_time_authority`` refusal.
    """
    refusal = NAMED_TIME_AUTHORITY_REFUSALS.get(authority)
    if refusal is not None:
        code, fix = refusal
        raise _refuse(
            code,
            f"time authority {authority!r} needs its own time authority; v1 refuses "
            "exact sync rather than approximating it",
            controls=(authority, *SUPPORTED_TIME_AUTHORITIES),
            fix=fix,
        )
    if supported is not None and authority not in tuple(supported):
        raise _refuse(
            UNKNOWN_TIME_AUTHORITY,
            f"time authority {authority!r} is not supported by this consumer",
            controls=(authority, *tuple(sorted(set(supported)))),
            fix="bind from a supported authority, or bring its own authority in a new "
            "adapter",
        )


# ---------------------------------------------------------------------------
# The projection
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ResolvedColourFrame:
    """One output frame: its colour, its cell, and the events that advanced it."""

    frame: int
    sampled_frame: int
    cell: int
    value: float
    color: str
    lineage: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "frame": self.frame,
            "sampled_frame": self.sampled_frame,
            "cell": self.cell,
            "value": self.value,
            "color": self.color,
            "lineage": list(self.lineage),
        }


@dataclass(frozen=True, slots=True)
class ColourProjection:
    """The deterministic result: one colour per output frame, plus its markers."""

    target: str
    reduction: str
    lowering: str
    time_authority: str
    admission: str
    onset_accuracy_claimed: bool
    canvas_fps: int
    sampled_fps: int
    frames: tuple[ResolvedColourFrame, ...]

    @property
    def initial_color(self) -> str:
        return self.frames[0].color

    def markers(self) -> tuple[ColourEvent, ...]:
        """The discrete colour events the FFmpeg renderer consumes.

        One marker per output frame whose colour differs from the frame before it,
        so two events inside one frame still emit one marker — that frame's final
        colour — and the marker list stays strictly increasing. ``event_id`` is the
        last event that advanced that frame; the full lineage stays on the frame.
        """
        markers: list[ColourEvent] = []
        previous: str | None = None
        for resolved in self.frames:
            if previous is not None and resolved.color != previous:
                markers.append(
                    ColourEvent(
                        frame=resolved.frame,
                        color=resolved.color,
                        event_id=resolved.lineage[-1] if resolved.lineage else None,
                    )
                )
            previous = resolved.color
        return tuple(markers)

    def to_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "reduction": self.reduction,
            "lowering": self.lowering,
            "time_authority": self.time_authority,
            "admission": self.admission,
            "onset_accuracy_claimed": self.onset_accuracy_claimed,
            "canvas_fps": self.canvas_fps,
            "sampled_fps": self.sampled_fps,
            "initial_color": self.initial_color,
            "frames": [frame.to_dict() for frame in self.frames],
        }

    def to_json(self) -> str:
        return canonical_json(self.to_dict())

    def digest(self) -> str:
        return hashlib.sha256(self.to_json().encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class _Sample:
    """One declared sample: its lineage token, its tick and its value."""

    lineage: str
    tick: int
    value: float


def _samples(envelope: SignalEnvelope) -> tuple[_Sample, ...]:
    """Read the payload as (lineage, tick, value) samples.

    An event's durable id is its lineage. A curve key has no id, so its declared
    tick is its identity — a positional index is never used as one.
    """
    if envelope.kind == "events":
        return tuple(
            _Sample(lineage=str(event.id), tick=int(event.at), value=float(event.value))
            for event in envelope.payload  # type: ignore[union-attr]
        )
    return tuple(
        _Sample(lineage=f"key@{key.at}", tick=int(key.at), value=float(key.value))
        for key in envelope.payload  # type: ignore[union-attr]
    )


def _frame_of(tick: int, fps: int, clock: SourceClock, rate: RationalRate) -> int:
    """Place a tick on a frame rate exactly, with ``event_assignment: floor``.

    Exact integer arithmetic: the constant speed is applied as a rational, so a
    half-frame lands on its floor rather than on a rounded millisecond.
    """
    numerator, denominator = clock.speed.as_pair()
    return (tick * denominator * fps) // (rate.numerator * numerator)


def _cell_of(sampled_frame: int, group_sizes: Sequence[int]) -> int:
    """The repeating group index that contains a sampled frame."""
    position = sampled_frame % sum(group_sizes)
    for cell, size in enumerate(group_sizes):
        if position < size:
            return cell
        position -= size
    raise AssertionError("group sizes must cover the sampled period")


def _assign_samples(
    samples: Sequence[_Sample], clock: SourceClock, rate: RationalRate
) -> dict[int, tuple[_Sample, ...]]:
    """Assign every sample to its canvas frame, in (tick, lineage) order.

    This is the sampling step the frame-map refusal precedes.
    """
    by_frame: dict[int, list[_Sample]] = {}
    for sample in sorted(samples, key=lambda item: (item.tick, item.lineage)):
        by_frame.setdefault(
            _frame_of(sample.tick, clock.canvas_fps, clock, rate), []
        ).append(sample)
    return {frame: tuple(items) for frame, items in by_frame.items()}


def _group_frames(sampled_frame: int, group_sizes: Sequence[int]) -> tuple[int, ...]:
    """Every sampled frame of the repeating group (cell) containing ``sampled_frame``.

    The same grouping :func:`_cell_of` indexes: cell ``c`` owns ``group_sizes[c]``
    sampled frames starting at that cell's offset in the ``sum(group_sizes)``
    period. This is the list a cell's coefficient reduces over, so both consumers
    reduce over one value per sampled frame of the cell.
    """
    period = sum(group_sizes)
    start = (sampled_frame // period) * period
    for size in group_sizes:
        if sampled_frame - start < size:
            return tuple(range(start, start + size))
        start += size
    raise AssertionError("group sizes must cover the sampled period")


def _cell_values(
    fired: Mapping[int, Sequence[_Sample]], frames: Sequence[int], reduction: str
) -> tuple[float, ...]:
    """One coefficient per sampled frame of a cell, in sampled-frame order.

    A frame that has fired samples takes the target's reduction over just those
    samples — the collision rule, so two samples on one frame still give one
    coefficient — and every other frame takes 0.0. A cell's own coefficient is
    :func:`_reduce` over this list: the same input the Steerable Motion
    ``h3.timing_fixture`` consumer reduces for the same cell.
    """
    values: list[float] = []
    for frame in frames:
        samples = fired.get(frame)
        values.append(
            _reduce([sample.value for sample in samples], reduction) if samples else 0.0
        )
    return tuple(values)


def _reduce(values: Sequence[float], reduction: str) -> float:
    """The target-owned reduction over one cell's per-sampled-frame values.

    ``values`` is exactly one coefficient per sampled frame of the cell, in
    sampled-frame order — 0.0 where no sample landed — so ``peak`` reads the
    loudest frame, ``mean`` spreads a pulse over the cell's frame count, and
    ``center`` reads the frame nearest the middle of the cell.
    """
    if reduction == "peak":
        return max(values)
    if reduction == "mean":
        return sum(values) / len(values)
    # `center` is the value at the sampled frame nearest the middle of the cell.
    # An odd count has one middle frame; an even count has none, so the tie breaks
    # to the earlier of the two middle frames: `center` reads frames, never events.
    return values[(len(values) - 1) // 2]


def _colour_hex(hue_degrees: float, value: float) -> str:
    """A deterministic ``#RRGGBB`` for an advanced hue and a reduced value."""
    clamped = 0.0 if value < 0.0 else 1.0 if value > 1.0 else value
    red, green, blue = colorsys.hsv_to_rgb((hue_degrees % 360.0) / 360.0, 1.0, clamped)
    return "#{:02X}{:02X}{:02X}".format(
        round(red * 255), round(green * 255), round(blue * 255)
    )


def project_colour(
    envelope: SignalEnvelope,
    *,
    target: ColourTarget,
    frame_map: FrameMap,
    clock: SourceClock,
) -> ColourProjection:
    """Project one signal onto one colour per output frame, deterministically.

    The same envelope, target descriptor and frame map always produce the same
    bytes. The declared time authority is refused first, then the target's reducer
    is read and validated, then the host frame map is refused if it is one-to-many —
    and only then does any sampling happen.
    """
    validate_time_authority(envelope.time_authority, supported=SUPPORTED_TIME_AUTHORITIES)
    validate_target(target)
    validate_frame_map(frame_map)

    rate = envelope.timebase.rate
    by_frame = _assign_samples(_samples(envelope), clock, rate)

    frames: list[ResolvedColourFrame] = []
    fired = 0
    held_value = 0.0
    fired_by_frame: dict[int, list[_Sample]] = {}
    pending = sorted(by_frame)
    pending_index = 0
    for canvas_frame in sorted(canvas for canvas, _ in frame_map.entries):
        # Every sample that has already fired joins its own sampled frame, so the
        # projection is causal: a later event never changes an earlier frame.
        while pending_index < len(pending) and pending[pending_index] <= canvas_frame:
            for sample in by_frame[pending[pending_index]]:
                fired_by_frame.setdefault(
                    _frame_of(sample.tick, clock.sampled_fps, clock, rate), []
                ).append(sample)
            pending_index += 1
        sampled_frame = frame_map.sampled_for(canvas_frame)
        cell = _cell_of(sampled_frame, frame_map.group_sizes)
        cell_frames = _group_frames(sampled_frame, frame_map.group_sizes)
        # The cell's coefficient is the target's reduction over one value per
        # sampled frame of the cell, 0.0 where no sample landed. A cell that has
        # fired nothing yet holds the previous frame's value, so a colour changes
        # where a cell fires and never merely where a cell begins.
        if any(frame in fired_by_frame for frame in cell_frames):
            held_value = _reduce(
                _cell_values(fired_by_frame, cell_frames, target.reduction),
                target.reduction,
            )
        lineage = tuple(sample.lineage for sample in by_frame.get(canvas_frame, ()))
        # Every event advances the state once, then the frame emits the final
        # colour: a cue is never deferred, and a collision still emits one colour.
        fired += len(lineage)
        frames.append(
            ResolvedColourFrame(
                frame=canvas_frame,
                sampled_frame=sampled_frame,
                cell=cell,
                value=held_value,
                color=_colour_hex(fired * _HUE_STEP_DEGREES, held_value),
                lineage=lineage,
            )
        )

    return ColourProjection(
        target=target.target,
        reduction=target.reduction,
        lowering=target.lowering,
        time_authority=envelope.time_authority,
        admission=ADMISSION_BY_AUTHORITY[envelope.time_authority],
        onset_accuracy_claimed=False,
        canvas_fps=clock.canvas_fps,
        sampled_fps=clock.sampled_fps,
        frames=tuple(frames),
    )
