"""Authoring SDK for Plan 149 signals — the ``@signal`` envelope.

Plan 149 *Composable signals and modulation*, card **MOD-2** ("Specify the
smallest transferable result and the authoring surface", route S), ships the
authoring surface a pack uses to publish a **Signal** — the producer-authored
record of *what changes, and when*. The candidate revision is
``astrid.signal/candidate-1`` together with ``binding_version: 2``; it is
**not frozen** — ``149-RS1`` evaluates it, and a change bumps the version
and replays the consumers deliberately. No persisted format exists before
that review passes.

The module is deliberately tiny and pure: it imports no execution, pack or
loader machinery, performs no I/O, and holds no process state. It carries the
envelope and the refusals the contract attributes to the authoring surface,
and nothing else:

* :func:`signal` — the ``@signal(kind=..., quantity=..., time_authority=...)``
  decorator a producer applies to its action. It records a
  :class:`SignalDeclaration`; it never runs the producer.
* :class:`SignalEnvelope` — the full ``signal:`` block of the worked example,
  with the fields the **host** fills (source digest, rational timebase,
  provenance, settings and UI parameter controls) kept separate from the
  fields the **author** declares. ``timing_uncertainty`` is always
  ``unknown`` and is never inferred from resolution or time authority.
* :func:`operator` / :class:`OperatorDeclaration` — the agent-owned, pure
  ``operator`` extension point: named inputs, no I/O, no undeclared
  randomness, recomputed under ``follow``.
* :class:`TargetDescriptor` — the pack-owned sampling spec and lowering
  preset, including the target-owned ``reduction`` (``mean`` / ``peak`` /
  ``center``) that retargeting must not carry wrongly. The target id is a
  namespaced, versioned reference (``acme.dial@1``) and the grouping is host
  data (:class:`SamplingSpec` requires ``cells``), so the SDK's own defaults
  carry no resource or H3 term.

Every refusal is a :class:`SignalContractError` that names a stable ``code``,
the controls or fields involved, and one concrete remedy — never a silent
default and never a coercion. A value authored on a frozen scalar operation
outside its declared domain is refused rather than clamped
(``scalar_operation_out_of_range``); a dynamic binding sent to a scalar-only
operation is refused before submission (``dynamic_binding_on_scalar``).

Authority: ``plans/149-composable-signals-and-modulation/plan.md``
("Developer extension surface", "One pipeline, three stages",
"Pre-RS1 host-neutral resource contract") and
``evidence/149-mod2-contract/contract.md`` in ``banodoco/astrid-agent``.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Callable, TypeVar, cast

from astrid.core.receipts.canonical import canonical_json, parse_json

__all__ = [
    "BINDING_VERSION",
    "NAMED_TIME_AUTHORITIES",
    "LOWERING_PRESETS",
    "REDUCERS",
    "SIGNAL_KINDS",
    "SIGNAL_SCHEMA",
    "TIMING_UNCERTAINTY_UNKNOWN",
    "CurveKey",
    "HostFill",
    "Lowering",
    "Normalization",
    "OperatorDeclaration",
    "ParameterControl",
    "Provenance",
    "RationalRate",
    "SamplingSpec",
    "SignalContractError",
    "SignalDeclaration",
    "SignalEnvelope",
    "SignalEvent",
    "Source",
    "TargetDescriptor",
    "Timebase",
    "build_envelope",
    "operator",
    "signal",
    "validate_declaration",
    "validate_envelope",
    "validate_events",
    "validate_operator",
    "validate_scalar_operation",
    "validate_target_id",
    "validate_time_authority",
]

# ---------------------------------------------------------------------------
# Candidate revision constants
# ---------------------------------------------------------------------------

SIGNAL_SCHEMA = "astrid.signal/candidate-1"
"""The candidate schema id this module authors (``149-RS1`` approves or rejects it)."""

BINDING_VERSION = 2
"""The candidate ``binding_version``; approved together with :data:`SIGNAL_SCHEMA`."""

SIGNAL_KINDS: tuple[str, ...] = ("events", "curve")
"""v1 supports time-stamped ``events`` and scalar ``curve`` signals."""

NAMED_TIME_AUTHORITIES: tuple[str, ...] = ("decoded_audio", "cfr_video_frames")
"""Time authorities the plan names. The set is **open** — a producer MUST declare
its authority rather than let a consumer infer one — but these are the two values
in scope for v1 exact sync."""

TIMING_UNCERTAINTY_UNKNOWN = "unknown"
"""``timing_uncertainty`` is always ``unknown`` in the candidate: it MUST NOT be
inferred from the observation resolution or the time authority."""

REDUCERS: tuple[str, ...] = ("mean", "peak", "center")
"""Permitted target-owned reducers. The reducer belongs to the target, never to
the creator, so retargeting cannot carry the wrong reduction."""

LOWERING_PRESETS: tuple[str, ...] = (
    "scalar_per_frame",
    "scalar_per_group",
    "constant_only",
    "events_per_frame",
    "custom",
)
"""Permitted lowering presets plus the custom-lowering escape hatch.

``scalar_per_group`` names the *shape* of the result — one scalar per cell. The
grouping itself is host data, named by :class:`SamplingSpec`'s ``cells``, so no
preset carries a resource or pack identity. ``custom`` defers to a pack
lowering, which :class:`Lowering` requires by versioned reference.
"""

# ---------------------------------------------------------------------------
# Refusal codes
# ---------------------------------------------------------------------------

UNKNOWN_KIND = "unknown_kind"
MISSING_TIME_AUTHORITY = "missing_time_authority"
UNKNOWN_TIME_AUTHORITY = "unknown_time_authority"
NON_RATIONAL_TIMEBASE = "non_rational_timebase"
DUPLICATE_EVENT_ID = "duplicate_event_ids"
EMPTY_EVENT_ID = "empty_event_id"
INCOMPATIBLE_UNITS = "incompatible_units"
SCALAR_OPERATION_OUT_OF_RANGE = "scalar_operation_out_of_range"
DYNAMIC_BINDING_ON_SCALAR = "dynamic_binding_on_scalar"
OPERATOR_IO_DECLARED = "operator_io_declared"
OPERATOR_UNDECLARED_RANDOMNESS = "operator_undeclared_randomness"
UNKNOWN_LOWERING_PRESET = "unknown_lowering_preset"
UNKNOWN_REDUCER = "unknown_reducer"
EMPTY_CELLS = "empty_cells"
UNQUALIFIED_TARGET_ID = "unqualified_target_id"
MISSING_CUSTOM_LOWERING = "missing_custom_lowering"
UNQUALIFIED_CUSTOM_LOWERING = "unqualified_custom_lowering"
UNEXPECTED_CUSTOM_LOWERING = "unexpected_custom_lowering"


class SignalContractError(ValueError):
    """A refusal from the signal authoring contract.

    ``code`` is a stable identifier; ``controls`` names the controls or fields
    involved (both sides of a conflict where there is one); ``fix`` is one
    concrete remedy. The message renders all three so a caller never has to
    re-derive them.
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


def _refuse(
    code: str,
    message: str,
    *,
    controls: Iterable[str] = (),
    fix: str | None = None,
) -> "SignalContractError":
    return SignalContractError(code, message, controls=controls, fix=fix)


# ---------------------------------------------------------------------------
# Rational time primitives
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RationalRate:
    """An exact rational rate, ``numerator / denominator`` samples per second.

    Rational ticks do not repair timestamps already rounded to milliseconds, so
    the rate is declared, never reconstructed by rounding.
    """

    numerator: int
    denominator: int = 1

    def __post_init__(self) -> None:
        if not isinstance(self.numerator, int) or isinstance(self.numerator, bool):
            raise _refuse(
                NON_RATIONAL_TIMEBASE,
                f"rate numerator {self.numerator!r} is not an int",
                fix="declare the rate as integer numerator/denominator",
            )
        if not isinstance(self.denominator, int) or isinstance(self.denominator, bool):
            raise _refuse(
                NON_RATIONAL_TIMEBASE,
                f"rate denominator {self.denominator!r} is not an int",
                fix="declare the rate as integer numerator/denominator",
            )
        if self.denominator <= 0:
            raise _refuse(
                NON_RATIONAL_TIMEBASE,
                f"rate denominator {self.denominator} is not positive",
                fix="use a positive integer denominator",
            )
        if self.numerator <= 0:
            raise _refuse(
                NON_RATIONAL_TIMEBASE,
                f"rate numerator {self.numerator} is not positive",
                fix="use a positive integer numerator",
            )

    def as_pair(self) -> tuple[int, int]:
        return (self.numerator, self.denominator)

    @classmethod
    def from_pair(cls, pair: Sequence[int]) -> "RationalRate":
        if len(pair) != 2:
            raise _refuse(
                NON_RATIONAL_TIMEBASE,
                f"rate {list(pair)!r} is not a [numerator, denominator] pair",
                fix="declare the rate as [numerator, denominator]",
            )
        return cls(int(pair[0]), int(pair[1]))


@dataclass(frozen=True, slots=True)
class Timebase:
    """A rational rate plus a half-open tick range ``[start, end)``."""

    rate: RationalRate
    range: tuple[int, int]

    def __post_init__(self) -> None:
        start, end = self.range
        if start >= end:
            raise _refuse(
                NON_RATIONAL_TIMEBASE,
                f"half-open range [{start}, {end}) is empty",
                fix="give the timebase a non-empty half-open range",
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "rate": list(self.rate.as_pair()),
            "range": [int(self.range[0]), int(self.range[1])],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Timebase":
        rng = data.get("range") or (0, 0)
        return cls(RationalRate.from_pair(data["rate"]), (int(rng[0]), int(rng[1])))


# ---------------------------------------------------------------------------
# Host-filled value objects
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Source:
    """The ``source`` of a signal: digest + stream + decode policy.

    ``source`` + ``stream`` + range + ``decode_policy`` + implementation +
    settings together form the **analysis key** that decides cache reuse.
    """

    digest: str
    stream: str | None = None
    decode_policy: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"digest": self.digest}
        if self.stream is not None:
            out["stream"] = self.stream
        if self.decode_policy is not None:
            out["decode_policy"] = self.decode_policy
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Source":
        return cls(data["digest"], data.get("stream"), data.get("decode_policy"))


@dataclass(frozen=True, slots=True)
class Provenance:
    """``made_by`` provenance: the action, its digest and its settings."""

    action: str
    digest: str | None = None
    settings: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"action": self.action, "digest": self.digest, "settings": dict(self.settings)}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Provenance":
        return cls(data["action"], data.get("digest"), dict(data.get("settings") or {}))


@dataclass(frozen=True, slots=True)
class Normalization:
    """``normalization``: the ``range`` and the ``rule`` (``min_max`` in v1)."""

    range: tuple[int, int]
    rule: str = "min_max"

    def to_dict(self) -> dict[str, Any]:
        return {"range": [int(self.range[0]), int(self.range[1])], "rule": self.rule}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Normalization":
        rng = data.get("range") or (0, 0)
        return cls((int(rng[0]), int(rng[1])), data.get("rule", "min_max"))


@dataclass(frozen=True, slots=True)
class ParameterControl:
    """A UI parameter control the host fills in for a signal's declared settings."""

    name: str
    kind: str
    label: str | None = None
    default: Any = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"name": self.name, "kind": self.kind}
        if self.label is not None:
            out["label"] = self.label
        out["default"] = self.default
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ParameterControl":
        return cls(data["name"], data["kind"], data.get("label"), data.get("default"))


@dataclass(frozen=True, slots=True)
class HostFill:
    """The fields the **host** supplies for a signal.

    The author declares *what changes and when*; the host owns the source
    digest, the rational timebase, provenance, resolved settings and the UI
    parameter controls. Keeping them in one value object is what lets the
    authoring surface be pure and testable with no live host.
    """

    source: Source
    timebase: Timebase
    made_by: Provenance
    settings: Mapping[str, Any] = field(default_factory=dict)
    parameters: tuple[ParameterControl, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source.to_dict(),
            "timebase": self.timebase.to_dict(),
            "made_by": self.made_by.to_dict(),
            "settings": dict(self.settings),
            "parameters": [p.to_dict() for p in self.parameters],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "HostFill":
        return cls(
            source=Source.from_dict(data["source"]),
            timebase=Timebase.from_dict(data["timebase"]),
            made_by=Provenance.from_dict(data["made_by"]),
            settings=dict(data.get("settings") or {}),
            parameters=tuple(ParameterControl.from_dict(p) for p in data.get("parameters") or ()),
        )


# ---------------------------------------------------------------------------
# Payload
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SignalEvent:
    """A time-stamped event. ``id`` is durable: identity survives holds, padding
    and overlapping windows, and is never a positional index."""

    id: str
    at: int
    value: float

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "at": int(self.at), "value": self.value}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SignalEvent":
        return cls(str(data["id"]), int(data["at"]), float(data["value"]))


@dataclass(frozen=True, slots=True)
class CurveKey:
    """A scalar curve key, mirroring the override layer's ``{at, value}`` shape."""

    at: int
    value: float

    def to_dict(self) -> dict[str, Any]:
        return {"at": int(self.at), "value": self.value}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "CurveKey":
        return cls(int(data["at"]), float(data["value"]))


# ---------------------------------------------------------------------------
# Declaration + decorator
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SignalDeclaration:
    """What a producer declares with ``@signal(...)``, before the host fills it.

    ``resolution``, ``timing_uncertainty``, ``quantity`` and ``normalization``
    stay distinct facts; none may be inferred from another.
    """

    id: str
    kind: str
    quantity: str
    time_authority: str
    unit: str = "normalized"
    normalization_rule: str = "min_max"
    normalization_range: tuple[int, int] | None = None
    observation_resolution: int | None = None

    def __post_init__(self) -> None:
        validate_declaration(self)

    @property
    def timing_uncertainty(self) -> str:
        return TIMING_UNCERTAINTY_UNKNOWN

    def signature(self) -> str:
        """The ``kind/quantity/time_authority`` triple the decorator declares."""
        return f"{self.kind}/{self.quantity}/{self.time_authority}"


_F = TypeVar("_F", bound=Callable[..., Any])


def signal(
    *,
    kind: str,
    quantity: str,
    time_authority: str,
    id: str | None = None,
    unit: str = "normalized",
    normalization: Normalization | None = None,
    observation_resolution: int | None = None,
) -> Callable[[_F], _F]:
    """Declare a producer action as a **Signal**.

    Attaches a :class:`SignalDeclaration` as ``fn.astrid_signal_declaration``
    and returns ``fn`` unchanged — the decorator records the declaration and
    never runs the producer. ``kind`` and ``time_authority`` are validated at
    decoration time so a mis-declared producer fails at import, not at use.
    """

    def decorate(fn: _F) -> _F:
        declaration = SignalDeclaration(
            id=str(id or getattr(fn, "__name__", "signal")),
            kind=kind,
            quantity=quantity,
            time_authority=time_authority,
            unit=unit,
            normalization_rule=normalization.rule if normalization else "min_max",
            normalization_range=normalization.range if normalization else None,
            observation_resolution=observation_resolution,
        )
        setattr(fn, "astrid_signal_declaration", declaration)
        return fn

    return decorate


# ---------------------------------------------------------------------------
# Envelope
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SignalEnvelope:
    """The full ``signal:`` block — declaration joined with the host's fill.

    Serializes losslessly through :meth:`to_json` / :meth:`from_json` using the
    kernel bounded canonical encoder, so an envelope round-trips byte-for-byte
    in canonical (key-sorted, compact) form.
    """

    id: str
    kind: str
    source: Source
    time_authority: str
    timebase: Timebase
    quantity: str
    unit: str
    normalization: Normalization
    observation_resolution: int | None
    timing_uncertainty: str
    payload: tuple[SignalEvent, ...] | tuple[CurveKey, ...]
    made_by: Provenance
    settings: Mapping[str, Any] = field(default_factory=dict)
    parameters: tuple[ParameterControl, ...] = ()
    schema: str = SIGNAL_SCHEMA

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "schema": self.schema,
            "id": self.id,
            "kind": self.kind,
            "source": self.source.to_dict(),
            "time_authority": self.time_authority,
            "timebase": self.timebase.to_dict(),
            "quantity": self.quantity,
            "unit": self.unit,
            "normalization": self.normalization.to_dict(),
            "observation_resolution": self.observation_resolution,
            "timing_uncertainty": self.timing_uncertainty,
            "made_by": self.made_by.to_dict(),
            "settings": dict(self.settings),
        }
        if self.kind == "events":
            out["events"] = [e.to_dict() for e in self.payload]
        else:
            out["keys"] = [k.to_dict() for k in self.payload]
        if self.parameters:
            out["parameters"] = [p.to_dict() for p in self.parameters]
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SignalEnvelope":
        kind = str(data["kind"])
        if kind == "events":
            payload: tuple[Any, ...] = tuple(
                SignalEvent.from_dict(e) for e in data.get("events") or ()
            )
        elif kind == "curve":
            payload = tuple(CurveKey.from_dict(k) for k in data.get("keys") or ())
        else:
            raise _refuse(
                UNKNOWN_KIND,
                f"signal kind {kind!r} is not one of {list(SIGNAL_KINDS)}",
                fix="use kind: events or kind: curve",
            )
        envelope = cls(
            id=str(data["id"]),
            kind=kind,
            source=Source.from_dict(data["source"]),
            time_authority=str(data["time_authority"]),
            timebase=Timebase.from_dict(data["timebase"]),
            quantity=str(data["quantity"]),
            unit=str(data["unit"]),
            normalization=Normalization.from_dict(data["normalization"]),
            observation_resolution=data.get("observation_resolution"),
            timing_uncertainty=str(data.get("timing_uncertainty", TIMING_UNCERTAINTY_UNKNOWN)),
            payload=payload,
            made_by=Provenance.from_dict(data["made_by"]),
            settings=dict(data.get("settings") or {}),
            parameters=tuple(ParameterControl.from_dict(p) for p in data.get("parameters") or ()),
            schema=str(data.get("schema", SIGNAL_SCHEMA)),
        )
        validate_envelope(envelope)
        return envelope

    def to_json(self) -> str:
        return canonical_json(self.to_dict())

    @classmethod
    def from_json(cls, text: str | bytes) -> "SignalEnvelope":
        return cls.from_dict(parse_json(text))


def build_envelope(
    declaration: SignalDeclaration,
    payload: Sequence[SignalEvent] | Sequence[CurveKey],
    *,
    host: HostFill,
) -> SignalEnvelope:
    """Join an author's :class:`SignalDeclaration` and payload with the host's fill.

    ``timing_uncertainty`` is fixed to ``unknown``; the caller cannot set it.
    """
    if declaration.kind == "events":
        events = cast("tuple[SignalEvent, ...]", tuple(payload))
        validate_events(events)
        normalized_payload: tuple[Any, ...] = events
    else:
        normalized_payload = tuple(payload)
    normalization = Normalization(
        range=declaration.normalization_range or (0, 0),
        rule=declaration.normalization_rule,
    )
    envelope = SignalEnvelope(
        id=declaration.id,
        kind=declaration.kind,
        source=host.source,
        time_authority=declaration.time_authority,
        timebase=host.timebase,
        quantity=declaration.quantity,
        unit=declaration.unit,
        normalization=normalization,
        observation_resolution=declaration.observation_resolution,
        timing_uncertainty=TIMING_UNCERTAINTY_UNKNOWN,
        payload=normalized_payload,
        made_by=host.made_by,
        settings=dict(host.settings),
        parameters=host.parameters,
    )
    validate_envelope(envelope)
    return envelope


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def validate_declaration(declaration: SignalDeclaration) -> None:
    """A declaration must name a supported kind and declare a time authority."""
    if declaration.kind not in SIGNAL_KINDS:
        raise _refuse(
            UNKNOWN_KIND,
            f"signal kind {declaration.kind!r} is not one of {list(SIGNAL_KINDS)}",
            controls=(f"kind={declaration.kind}",),
            fix="use kind: events or kind: curve",
        )
    if not declaration.time_authority or not str(declaration.time_authority).strip():
        raise _refuse(
            MISSING_TIME_AUTHORITY,
            "every @signal must declare time_authority; it is never inferred",
            controls=("time_authority",),
            fix="pass time_authority=decoded_audio|cfr_video_frames|...",
        )


def validate_time_authority(authority: str, *, supported: Iterable[str] | None = None) -> None:
    """Refuse an authority the consumer does not support, **by name**.

    ``supported`` is the set the consumer advertises; an authority outside it is
    refused rather than approximated, and the refusal names the missing
    authority and the remedy.
    """
    if not authority or not str(authority).strip():
        raise _refuse(
            MISSING_TIME_AUTHORITY,
            "no time authority declared",
            controls=("time_authority",),
            fix="declare the time authority the producer measured against",
        )
    if supported is not None and authority not in set(supported):
        raise _refuse(
            UNKNOWN_TIME_AUTHORITY,
            f"time authority {authority!r} is not supported by this consumer",
            controls=(authority, *sorted(set(supported))),
            fix="bind from a supported authority, or bring its own authority in a new adapter",
        )


def validate_events(events: Sequence[SignalEvent]) -> None:
    """Event ids are durable and unique; a positional index is not an identity."""
    seen: dict[str, int] = {}
    for index, event in enumerate(events):
        if not event.id or not str(event.id).strip():
            raise _refuse(
                EMPTY_EVENT_ID,
                f"event at index {index} has no durable id",
                controls=(f"events[{index}]",),
                fix="give every event a stable id that survives reorder and hold",
            )
        if event.id in seen:
            raise SignalContractError(
                DUPLICATE_EVENT_ID,
                f"two events share id {event.id!r}",
                controls=(f"events[{seen[event.id]}]", f"events[{index}]"),
                fix="give each event its own durable id; ids are never reused across occurrences",
            )
        seen[event.id] = index


def validate_envelope(envelope: SignalEnvelope) -> None:
    """A built envelope must match the candidate revision in every fixed field."""
    if envelope.schema != SIGNAL_SCHEMA:
        raise _refuse(
            UNKNOWN_KIND,
            f"schema {envelope.schema!r} is not the candidate {SIGNAL_SCHEMA!r}",
            controls=(envelope.schema,),
            fix=f"author schema: {SIGNAL_SCHEMA}",
        )
    validate_declaration(
        SignalDeclaration(
            id=envelope.id,
            kind=envelope.kind,
            quantity=envelope.quantity,
            time_authority=envelope.time_authority,
            unit=envelope.unit,
            normalization_rule=envelope.normalization.rule,
            normalization_range=envelope.normalization.range,
            observation_resolution=envelope.observation_resolution,
        )
    )
    if envelope.timing_uncertainty != TIMING_UNCERTAINTY_UNKNOWN:
        raise _refuse(
            INCOMPATIBLE_UNITS,
            f"timing_uncertainty {envelope.timing_uncertainty!r} must be {TIMING_UNCERTAINTY_UNKNOWN!r}",
            controls=("timing_uncertainty",),
            fix="never infer uncertainty from resolution or time authority; leave it unknown",
        )
    if envelope.kind == "events":
        validate_events(envelope.payload)  # type: ignore[arg-type]


def validate_scalar_operation(
    value: Any,
    *,
    operation: str,
    low: float = 0.0,
    high: float = 1.0,
) -> float:
    """Admit exactly one number inside ``[low, high]`` for a frozen scalar op.

    Never defaults and never coerces an object, a numeric string, a boolean or
    an out-of-range number. Returns the admitted float.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _refuse(
            SCALAR_OPERATION_OUT_OF_RANGE,
            f"{operation} requires a number, got {type(value).__name__}",
            controls=(operation,),
            fix=f"author {operation} as a number in [{low}, {high}]",
        )
    number = float(value)
    if not (low <= number <= high):
        raise _refuse(
            SCALAR_OPERATION_OUT_OF_RANGE,
            f"{operation} received {number} outside [{low}, {high}]",
            controls=(operation,),
            fix=f"clamp the authored value into [{low}, {high}] or pick another operation",
        )
    return number


def require_static_binding(operation: str, *, is_dynamic: bool) -> None:
    """A dynamic binding sent to a scalar-only operation is refused before submission (T14)."""
    if is_dynamic:
        raise _refuse(
            DYNAMIC_BINDING_ON_SCALAR,
            f"dynamic binding sent to the scalar-only operation {operation}",
            controls=(operation,),
            fix="bind the dynamic signal to a target that declares a sampling spec, not a frozen scalar op",
        )


# ---------------------------------------------------------------------------
# Operator extension point (agent-owned, pure)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class OperatorDeclaration:
    """The ``operator`` extension point: a *pure* action over Signals.

    Authored inside ``shape`` as ``{use: <pack>.<op>@<version>, with: {...},
    inputs: {...}}``. An operator declares named inputs, no I/O and no
    undeclared randomness, and is recomputed under ``follow``. One that needs
    I/O, models or hidden state is not an operator — it becomes an action.
    """

    name: str
    version: str
    inputs: tuple[str, ...] = ()
    io: bool = False
    randomness: str | None = None

    def __post_init__(self) -> None:
        validate_operator(self)

    @property
    def ref(self) -> str:
        return f"{self.name}@{self.version}"


def operator(
    *,
    name: str,
    version: str = "1",
    inputs: Sequence[str] = (),
    io: bool = False,
    randomness: str | None = None,
) -> Callable[[_F], _F]:
    """Declare a pure ``operator`` extension point, validated at decoration time."""

    def decorate(fn: _F) -> _F:
        setattr(
            fn,
            "astrid_operator_declaration",
            OperatorDeclaration(
                name=name, version=version, inputs=tuple(inputs), io=io, randomness=randomness
            ),
        )
        return fn

    return decorate


def validate_operator(declaration: OperatorDeclaration) -> None:
    """An operator is pure: no I/O and no undeclared randomness."""
    if declaration.io:
        raise _refuse(
            OPERATOR_IO_DECLARED,
            f"operator {declaration.ref} declares I/O",
            controls=(declaration.ref,),
            fix="make it an action with the same recompute rule instead of an operator",
        )
    if declaration.randomness not in (None, "", "declared"):
        raise _refuse(
            OPERATOR_UNDECLARED_RANDOMNESS,
            f"operator {declaration.ref} uses undeclared randomness ({declaration.randomness!r})",
            controls=(declaration.ref,),
            fix="remove the randomness, or declare it as an input so it enters the projection key",
        )


# ---------------------------------------------------------------------------
# Target descriptor (pack-owned)
# ---------------------------------------------------------------------------


_QUALIFIED_REF = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z0-9_]+)+@[0-9]+")
"""A namespaced, versioned reference: ``<namespace>.<name>@<version>``.

The namespace is what lets a resource vocabulary be versioned independently of
the core schema (``acme.dial@1``, ``my_pack.lowerings@1``), so a reference
never resolves against a term the core itself carries. Match it with
``fullmatch``; a bare name such as ``foo`` is not one.
"""


def validate_target_id(target_id: str) -> None:
    """A target id is a **namespaced, versioned** reference (``acme.dial@1``).

    A bare name (``foo``) is refused **by name**: it would put one host's
    resource vocabulary into a core format that carries none, and it could not
    be versioned apart from the schema.
    """
    if not isinstance(target_id, str) or _QUALIFIED_REF.fullmatch(target_id) is None:
        raise _refuse(
            UNQUALIFIED_TARGET_ID,
            f"target id {target_id!r} is not a namespaced, versioned reference",
            controls=(str(target_id),),
            fix="name the target as <namespace>.<name>@<version>, e.g. acme.dial@1",
        )


@dataclass(frozen=True, slots=True)
class SamplingSpec:
    """The consumer's sampling spec, applied by ``Project``.

    The pack owns this; the creator never chooses a reduction or a precision.
    Grouping is **host data**: ``cells`` is required and names the grouping the
    host supplies (``group``, a pack's own temporal grouping, …), so the SDK
    ships no grouping default at all and a non-media resource groups through the
    same open field rather than through a core term.
    """

    stage: str = "project"
    axis: str = "frame"
    origin: str = "clip_start"
    cells: str = field(kw_only=True)
    reduction: str = "mean"
    interpolation: str = "hold"
    event_assignment: str = "floor"
    precision: str = "f32"
    held: str = "repeat_value_no_refire"
    kept: str = "keep_event_ids"
    padded: str = "pad_with_last_value"
    outside: str = "clamp"

    def __post_init__(self) -> None:
        if not isinstance(self.cells, str) or not self.cells.strip():
            raise _refuse(
                EMPTY_CELLS,
                f"sampling cells is empty ({self.cells!r})",
                controls=("cells",),
                fix='name the grouping the host supplies, e.g. cells="group"',
            )

        if self.reduction not in REDUCERS:
            raise _refuse(
                UNKNOWN_REDUCER,
                f"reduction {self.reduction!r} is not one of {list(REDUCERS)}",
                controls=(self.reduction,),
                fix="declare one of the permitted target-owned reducers",
            )
        if self.event_assignment != "floor":
            raise _refuse(
                UNKNOWN_REDUCER,
                f"event_assignment {self.event_assignment!r} is not floor (v1)",
                controls=(self.event_assignment,),
                fix="v1 assigns an event to the cell containing its start time: event_assignment: floor",
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "axis": self.axis,
            "origin": self.origin,
            "cells": self.cells,
            "reduction": self.reduction,
            "interpolation": self.interpolation,
            "event_assignment": self.event_assignment,
            "precision": self.precision,
            "held": self.held,
            "kept": self.kept,
            "padded": self.padded,
            "outside": self.outside,
        }


@dataclass(frozen=True, slots=True)
class Lowering:
    """``Lower`` turns projected coefficients into the consumer's representation.

    ``preset`` names the *shape* of the result, never the resource: the grouping
    stays host data on :class:`SamplingSpec`. ``custom`` defers to a pack
    lowering, which MUST be named by a **versioned pack reference**
    (``my_pack.lowerings@1``), so the wire never carries an unversioned name and
    the core gains no pack vocabulary.
    """

    preset: str = "scalar_per_group"
    custom_ref: str | None = None

    def __post_init__(self) -> None:
        if self.preset not in LOWERING_PRESETS:
            raise _refuse(
                UNKNOWN_LOWERING_PRESET,
                f"lowering preset {self.preset!r} is not one of {list(LOWERING_PRESETS)}",
                controls=(self.preset,),
                fix="use a declared preset, or 'custom' with an explicit lowering",
            )
        if self.preset == "custom":
            ref = self.custom_ref
            if not ref:
                raise _refuse(
                    MISSING_CUSTOM_LOWERING,
                    "the custom lowering preset names no lowering",
                    controls=("custom",),
                    fix=(
                        "name the pack lowering it defers to, as a versioned "
                        "reference: custom_ref='my_pack.lowerings@1'"
                    ),
                )
            if not isinstance(ref, str) or _QUALIFIED_REF.fullmatch(ref) is None:
                raise _refuse(
                    UNQUALIFIED_CUSTOM_LOWERING,
                    f"custom lowering {ref!r} is not a namespaced, versioned reference",
                    controls=(str(ref),),
                    fix="qualify it as <pack>.<name>@<version>, e.g. my_pack.lowerings@1",
                )
        elif self.custom_ref is not None:
            raise _refuse(
                UNEXPECTED_CUSTOM_LOWERING,
                f"lowering preset {self.preset!r} carries a custom lowering ({self.custom_ref!r})",
                controls=(self.preset, str(self.custom_ref)),
                fix="drop custom_ref, or declare preset='custom'",
            )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"preset": self.preset}
        if self.custom_ref is not None:
            out["custom_ref"] = self.custom_ref
        return out


@dataclass(frozen=True, slots=True)
class TargetDescriptor:
    """The pack's ``target_descriptor``: what can be controlled and how it samples.

    ``target`` is a namespaced, versioned reference (``acme.dial@1``) and
    ``sampling`` is required: the grouping is host data, so there is no sampling
    the SDK can invent on the host's behalf.
    """

    target: str
    sampling: SamplingSpec
    lowering: Lowering = field(default_factory=Lowering)

    def __post_init__(self) -> None:
        validate_target_id(self.target)

    def to_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "sampling": self.sampling.to_dict(),
            "lowering": self.lowering.to_dict(),
        }
