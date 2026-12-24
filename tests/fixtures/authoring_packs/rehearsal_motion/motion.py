"""A small, independent, constant-frame-rate movement analyser — Plan 149 MOD-10.

It is pure, host-neutral and CPU-only: standard library plus the published
signal SDK, no I/O, no engine, no GPU and no process state. It exists for the
**rehearsal-video swap**, where a rehearsal take is replaced between draws and
its motion must be re-measured the same way every time.

What it admits, and what it refuses, is the whole point:

* It admits a **constant-frame-rate** movement curve whose **time authority is
  the frame index** (``cfr_video_frames``). One movement key is emitted per
  frame, at that frame's index, so the curve is a pure function of the frame
  index and a repeated or skipped step reads the same value.
* It refuses, **by name**, the authorities v1 does not support for exact sync:
  VFR presentation timestamps, optical flow and MIDI. A caller that hands it a
  per-frame timestamp table is refused too, because that is VFR whatever the
  declared authority says.
* It makes **no onset-accuracy claim**. Movement is a frame-index quantity, not
  an onset; it reports no tempo, no phase and no beat, and its
  ``timing_uncertainty`` stays ``unknown``. (``ONSET_ACCURACY_CLAIMED`` is
  ``False`` and is asserted so.)

Authority: ``plans/149-composable-signals-and-modulation/plan.md`` ("Proposed
first release"), ``tasks.md`` MOD-4 and MOD-10, and the candidate contract at
``evidence/149-mod2-contract/contract.md`` §1 (the plan's own list of
authorities is open; ``cfr_video_frames`` is the one this analyser declares).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from astrid.sdk import signals as sig

__all__ = [
    "MOVEMENT_ACTION",
    "MOVEMENT_QUANTITY",
    "ONSET_ACCURACY_CLAIMED",
    "REFUSED_AUTHORITIES",
    "TIME_AUTHORITY",
    "MotionRefusal",
    "analyse_movement",
    "build_movement_envelope",
]

TIME_AUTHORITY = "cfr_video_frames"
"""The one time authority this analyser declares: the frame index of a CFR take."""

MOVEMENT_QUANTITY = "movement"
"""A frame-index movement magnitude — deliberately not an onset and not a beat."""

MOVEMENT_ACTION = "rehearsal.movement"
"""The action identity that enters ``made_by`` and the analysis key."""

ONSET_ACCURACY_CLAIMED = False
"""This analyser claims no onset accuracy: it measures per-frame movement only."""

REFUSED_AUTHORITIES: dict[str, str] = {
    "vfr_video_frames": "a variable-frame-rate take has no single frame index to sample on",
    "vfr": "a variable-frame-rate take has no single frame index to sample on",
    "optical_flow": "optical flow needs its own time authority and is out of scope for v1",
    "midi": "MIDI is a musical clock, not a frame index, and is out of scope for v1",
}
"""Authorities this analyser refuses **by name**, with the reason it names.

Refusing by name (rather than approximating on the frame index) is what keeps a
VFR, optical-flow or MIDI producer from being silently sampled as if it were
constant-frame-rate, which would misplace every movement in time.
"""


class MotionRefusal(ValueError):
    """A named refusal from the movement analyser.

    Mirrors :class:`astrid.sdk.signals.SignalContractError`: a stable ``code``,
    the controls involved and one concrete remedy — never a silent default and
    never a coercion.
    """

    def __init__(self, code: str, detail: str, *, controls: Iterable[str] = (), remedy: str) -> None:
        super().__init__(f"[{code}] {detail} — {remedy}")
        self.code = code
        self.detail = detail
        self.controls = tuple(controls)
        self.remedy = remedy


def _refuse(code: str, detail: str, *, controls: Iterable[str], remedy: str) -> MotionRefusal:
    return MotionRefusal(code, detail, controls=controls, remedy=remedy)


def _require_authority(authority: str) -> None:
    """Admit ``cfr_video_frames``; refuse everything else **by name**."""
    reason = REFUSED_AUTHORITIES.get(authority)
    if reason is not None:
        raise _refuse(
            f"{authority}_not_supported",
            f"movement time authority {authority!r} is not supported: {reason}",
            controls=(authority,),
            remedy="declare cfr_video_frames, or bring a producer that measures against it",
        )
    # Delegate the remaining vocabulary check to the contract, so an unknown
    # authority is refused with the same code everywhere.
    try:
        sig.validate_time_authority(authority, supported=(TIME_AUTHORITY,))
    except sig.SignalContractError as exc:
        raise _refuse(exc.code, str(exc), controls=exc.controls, remedy=exc.fix) from exc


def _movement_curve(levels: Sequence[float]) -> list[sig.CurveKey]:
    """One movement key per frame, at the frame index.

    Movement between frame ``n-1`` and ``n`` is the absolute change in the
    measured level; the first frame has no predecessor and reads ``0.0``. The
    curve is indexed by frame, so a repeated or skipped step reads the same
    value a full run would have produced — no call counter is consulted.
    """
    keys: list[sig.CurveKey] = []
    previous: float | None = None
    for index, level in enumerate(levels):
        value = float(level)
        keys.append(sig.CurveKey(at=index, value=0.0 if previous is None else abs(value - previous)))
        previous = value
    return keys


def analyse_movement(
    levels: Sequence[float],
    *,
    time_authority: str = TIME_AUTHORITY,
    timestamps: Sequence[float] | None = None,
) -> tuple[sig.CurveKey, ...]:
    """Admit a constant-frame-rate movement curve over ``levels``.

    ``levels`` is one scalar per frame in presentation order (a per-frame
    luminance, centroid or other cheap CPU measure). The result is one
    :class:`~astrid.sdk.signals.CurveKey` per frame, keyed by frame index.

    ``timestamps`` is refused when supplied: a per-frame presentation-time
    table is a VFR take, whatever ``time_authority`` was declared.
    """
    _require_authority(time_authority)
    if timestamps is not None:
        raise _refuse(
            "vfr_not_supported",
            "a per-frame timestamp table describes a variable-frame-rate take",
            controls=("timestamps",),
            remedy="measure a constant-frame-rate take, or bind the shift through a VFR-aware authority",
        )
    if not levels:
        raise _refuse(
            "empty_movement_curve",
            "no frames were supplied, so no movement curve exists",
            controls=("levels",),
            remedy="pass at least one frame level",
        )
    return tuple(_movement_curve(list(levels)))


def build_movement_envelope(
    levels: Sequence[float],
    *,
    host: sig.HostFill,
    time_authority: str = TIME_AUTHORITY,
) -> sig.SignalEnvelope:
    """Wrap :func:`analyse_movement` in a ``curve`` :class:`SignalEnvelope`.

    The envelope keeps ``timing_uncertainty`` at ``unknown`` (the SDK fixes it)
    and carries the frame-index curve, so the rehearsal-video swap can bind it
    without this analyser ever claiming onset accuracy.
    """
    keys = analyse_movement(levels, time_authority=time_authority)
    declaration = sig.SignalDeclaration(
        id="rehearsal_movement",
        kind="curve",
        quantity=MOVEMENT_QUANTITY,
        time_authority=TIME_AUTHORITY,
        normalization_range=(0, max(len(levels), 1)),
    )
    return sig.build_envelope(declaration, keys, host=host)
